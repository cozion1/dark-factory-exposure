#!/usr/bin/env python3
"""Exposure service, stage 1: what runs, what is exposed, what to patch.

Single process, standard library only. All state lives in memory and every state-changing
request is appended to an fsync'd journal before its response is sent, so every response the
service has sent survives a SIGKILL. A reset or an import rewrites the journal atomically.
"""
import bisect
import hashlib
import json
import os
import re
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qsl, unquote, urlsplit

NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
ID_RE = re.compile(r"[A-Za-z0-9_.:-]{1,64}")
VER_RE = re.compile(r"(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})")
UINT_RE = re.compile(r"[0-9]+")
EXPORT_FORMAT = "exposure-state"
EXPORT_VERSION = 1
PLAN_POLICY = os.environ.get("PLAN_POLICY", "smart")
GAP_POW = float(os.environ.get("GAP_POW", "0.4"))


# --------------------------------------------------------------------------- errors

class ApiError(Exception):
    def __init__(self, status, code, message):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message

    def body(self):
        return {"error": {"code": self.code, "message": self.message}}


def invalid(message):
    return ApiError(422, "validation_failed", message)


def not_found(message="not found"):
    return ApiError(404, "not_found", message)


# --------------------------------------------------------------------------- validation

def is_int(x):
    return isinstance(x, int) and not isinstance(x, bool)


def is_version(x):
    return isinstance(x, str) and VER_RE.fullmatch(x) is not None


def vtuple(s):
    return tuple(int(p) for p in VER_RE.fullmatch(s).groups())


def is_name(x):
    return isinstance(x, str) and NAME_RE.fullmatch(x) is not None


def is_id(x):
    return isinstance(x, str) and ID_RE.fullmatch(x) is not None


def check_keys(obj, required, optional=(), what="body"):
    if not isinstance(obj, dict):
        raise invalid(f"{what} must be an object")
    for k in obj:
        if k not in required and k not in optional:
            raise invalid(f"{what}: unknown field {k!r}")
    for k in required:
        if k not in obj:
            raise invalid(f"{what}: missing field {k!r}")


def check_day(v):
    if not is_int(v) or v < 0:
        raise invalid("day must be an integer 0 or more")


def check_windows(w):
    if not isinstance(w, list) or not w or not all(is_int(x) and 0 <= x <= 6 for x in w) \
            or len(set(w)) != len(w):
        raise invalid("windows must be a non-empty list of distinct integers from 0 to 6")


def check_criticality(c):
    if not is_int(c) or not 1 <= c <= 5:
        raise invalid("criticality must be an integer from 1 to 5")


def check_reset_body(b):
    check_keys(b, ("teams", "deployments", "feed_token", "scanner_token", "ops_token"),
               what="reset")
    if not isinstance(b["teams"], list) or not isinstance(b["deployments"], list):
        raise invalid("teams and deployments must be lists")
    tokens, team_ids = [], set()
    for t in b["teams"]:
        check_keys(t, ("team_id", "token"), what="team")
        if not is_id(t["team_id"]) or t["team_id"] in team_ids:
            raise invalid("team_id must be a unique id")
        team_ids.add(t["team_id"])
        tokens.append(t["token"])
    for k in ("feed_token", "scanner_token", "ops_token"):
        tokens.append(b[k])
    if not all(isinstance(t, str) and t for t in tokens) or len(set(tokens)) != len(tokens):
        raise invalid("tokens must be unique non-empty strings")
    dep_ids = set()
    for d in b["deployments"]:
        check_keys(d, ("deployment_id", "team_id", "criticality", "windows"), what="deployment")
        if not is_id(d["deployment_id"]) or d["deployment_id"] in dep_ids:
            raise invalid("deployment_id must be a unique id")
        dep_ids.add(d["deployment_id"])
        if d["team_id"] not in team_ids:
            raise invalid("deployment team_id must be a listed team")
        check_criticality(d["criticality"])
        check_windows(d["windows"])


def severity_days(sev):
    if sev >= 90:
        return 7
    if sev >= 70:
        return 30
    if sev >= 40:
        return 90
    return 180


# --------------------------------------------------------------------------- state

def canon(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"))


class State:
    """Everything the service knows. JSON-serialisable through export_doc()."""

    def __init__(self):
        self.reset_body = None
        self.tok = {}            # token -> caller ("feed", "scanner", "ops", "team:<id>")
        self.feed_token = self.scanner_token = self.ops_token = None
        self.team_token = {}     # team_id -> token
        self.ever = set()        # every token ever held
        self.new_tokens = []     # log
        self.dep = {}            # deployment_id -> dict
        self.dep_order = []
        self.rel_set = {}        # package -> set of versions
        self.rel_sorted = {}     # package -> sorted [(tuple, str)]
        self.releases = []       # log
        self.adv = {}            # advisory_id -> dict
        self.adv_rt = {}         # advisory_id -> [(lo|None, hi|None)] tuples
        self.adv_by_pkg = {}     # package -> [advisory_id]
        self.expo = {}           # deployment_id -> {advisory_id: [package, version, opened, fix_by]}
        self.plans = {}          # day -> plan
        self.scans = []          # log
        self.changes = []        # log
        self.highest = 0
        self.idem = {}           # (caller, key) -> (path, canonical body, status, response)
        self.runs_cache = {}     # package -> (profile runs)

    # -- construction ---------------------------------------------------------------

    @classmethod
    def from_reset(cls, b):
        st = cls()
        st.reset_body = json.loads(json.dumps(b))
        st.feed_token, st.scanner_token, st.ops_token = b["feed_token"], b["scanner_token"], \
            b["ops_token"]
        st.tok[st.feed_token], st.tok[st.scanner_token], st.tok[st.ops_token] = \
            "feed", "scanner", "ops"
        for t in b["teams"]:
            st.team_token[t["team_id"]] = t["token"]
            st.tok[t["token"]] = "team:" + t["team_id"]
        st.ever = set(st.tok)
        for d in b["deployments"]:
            st.dep[d["deployment_id"]] = {
                "deployment_id": d["deployment_id"], "team_id": d["team_id"],
                "criticality": d["criticality"], "windows": list(d["windows"]),
                "wset": frozenset(d["windows"]), "packages": {}, "last_scan_day": None}
            st.expo[d["deployment_id"]] = {}
        st.dep_order = sorted(st.dep)
        return st

    # -- derived data ---------------------------------------------------------------

    def runs(self, pkg):
        """Released versions of a package split into runs with the same covering advisories:
        (sorted [(tuple,str)], tuples, [(frozenset(advisory ids), last index of the run)])."""
        got = self.runs_cache.get(pkg)
        if got is not None:
            return got
        vs = self.rel_sorted.get(pkg, [])
        tuples = [t for t, _ in vs]
        advs = [(a, self.adv_rt[a]) for a in self.adv_by_pkg.get(pkg, ())]
        runs, prev = [], None
        for i, (t, _) in enumerate(vs):
            prof = frozenset(a for a, rs in advs if covers(rs, t))
            if prev is not None and prof == prev:
                runs[-1] = (prof, i)
            else:
                runs.append((prof, i))
            prev = prof
        got = (vs, tuples, runs)
        self.runs_cache[pkg] = got
        return got

    def weight(self, crit, adv, fix_by, day):
        w = crit * adv["severity"]
        if adv["exploited_day"] is not None and adv["exploited_day"] <= day:
            w *= 10
        if day > fix_by:
            w *= 5
        return w

    # -- export / import ------------------------------------------------------------

    def export_doc(self):
        doc = {
            "format": EXPORT_FORMAT, "version": EXPORT_VERSION,
            "reset": self.reset_body,
            "credentials": {
                "feed": self.feed_token, "scanner": self.scanner_token, "ops": self.ops_token,
                "teams": [{"team_id": t, "token": k} for t, k in self.team_token.items()]},
            "tokens_ever": sorted(self.ever),
            "new_tokens": self.new_tokens,
            "deployments": [
                {"deployment_id": d["deployment_id"], "team_id": d["team_id"],
                 "criticality": d["criticality"], "windows": d["windows"],
                 "packages": [{"package": p, "version": v}
                              for p, v in sorted(d["packages"].items())],
                 "last_scan_day": d["last_scan_day"]}
                for d in (self.dep[i] for i in self.dep_order)],
            "scans": [{"deployment_id": s[0], "day": s[1],
                       "packages": [{"package": p, "version": v} for p, v in s[2]]}
                      for s in self.scans],
            "changes": self.changes,
            "releases": self.releases,
            "advisories": [self.adv[a] for a in self.adv],
            "exposures": [{"deployment_id": dep, "advisory_id": a, "package": r[0],
                           "version": r[1], "opened_day": r[2], "fix_by": r[3]}
                          for dep in self.dep_order for a, r in sorted(self.expo[dep].items())],
            "plans": list(self.plans.values()),
            "highest_day": self.highest,
            "idempotency": [{"caller": c, "key": k, "path": v[0], "body": v[1],
                             "status": v[2], "response": v[3]}
                            for (c, k), v in self.idem.items()],
        }
        doc["checksum"] = hashlib.sha256(canon(doc).encode()).hexdigest()
        return doc

    @classmethod
    def from_doc(cls, doc):
        """Rebuild a State from an export document. Raises ValueError/KeyError/TypeError on
        anything that this service did not produce."""
        if not isinstance(doc, dict) or doc.get("format") != EXPORT_FORMAT \
                or doc.get("version") != EXPORT_VERSION:
            raise ValueError("not an export of this service")
        rest = {k: v for k, v in doc.items() if k != "checksum"}
        if doc.get("checksum") != hashlib.sha256(canon(rest).encode()).hexdigest():
            raise ValueError("checksum mismatch")
        reset = doc["reset"]
        if reset is None:
            st = cls()
        else:
            check_reset_body(reset)
            st = cls.from_reset(reset)
        cred = doc["credentials"]
        st.tok = {}
        st.feed_token, st.scanner_token, st.ops_token = cred["feed"], cred["scanner"], cred["ops"]
        st.team_token = {}
        if reset is not None:
            for role, tk in (("feed", st.feed_token), ("scanner", st.scanner_token),
                             ("ops", st.ops_token)):
                if not isinstance(tk, str) or not tk:
                    raise ValueError("bad token")
                st.tok[tk] = role
            for t in cred["teams"]:
                st.team_token[t["team_id"]] = t["token"]
                st.tok["" + t["token"]] = "team:" + t["team_id"]
            if set(st.team_token) != {t["team_id"] for t in reset["teams"]} \
                    or len(st.tok) != 3 + len(st.team_token):
                raise ValueError("credentials do not match the teams")
        st.ever = set(doc["tokens_ever"])
        if not all(isinstance(x, str) for x in st.ever) or not set(st.tok) <= st.ever:
            raise ValueError("bad tokens_ever")
        st.new_tokens = list(doc["new_tokens"])
        for d in doc["deployments"]:
            cur = st.dep[d["deployment_id"]]
            if d["team_id"] != cur["team_id"]:
                raise ValueError("deployment team mismatch")
            check_criticality(d["criticality"])
            check_windows(d["windows"])
            cur["criticality"], cur["windows"] = d["criticality"], list(d["windows"])
            cur["wset"] = frozenset(d["windows"])
            cur["packages"] = {}
            for p in d["packages"]:
                check_keys(p, ("package", "version"))
                if not is_name(p["package"]) or not is_version(p["version"]):
                    raise ValueError("bad package")
                cur["packages"][p["package"]] = p["version"]
            lsd = d["last_scan_day"]
            if lsd is not None:
                check_day(lsd)
            cur["last_scan_day"] = lsd
        if len(doc["deployments"]) != len(st.dep):
            raise ValueError("deployments differ")
        for s in doc["scans"]:
            st.scans.append((s["deployment_id"], s["day"],
                             tuple((p["package"], p["version"]) for p in s["packages"])))
        st.changes = list(doc["changes"])
        for r in doc["releases"]:
            check_keys(r, ("package", "version", "day"))
            if not is_name(r["package"]) or not is_version(r["version"]):
                raise ValueError("bad release")
            st.add_release(r["package"], r["version"], r["day"])
        for a in doc["advisories"]:
            check_keys(a, ("advisory_id", "package", "ranges", "severity", "likelihood",
                           "published_day", "exploited_day"))
            st.adv[a["advisory_id"]] = a
            st.adv_rt[a["advisory_id"]] = to_rt(a["ranges"])
            st.adv_by_pkg.setdefault(a["package"], []).append(a["advisory_id"])
        for e in doc["exposures"]:
            if e["advisory_id"] not in st.adv or e["deployment_id"] not in st.dep:
                raise ValueError("bad exposure")
            st.expo[e["deployment_id"]][e["advisory_id"]] = [
                e["package"], e["version"], e["opened_day"], e["fix_by"]]
        for p in doc["plans"]:
            st.plans[p["day"]] = p
        st.highest = doc["highest_day"]
        check_day(st.highest)
        for i in doc["idempotency"]:
            st.idem[(i["caller"], i["key"])] = (i["path"], i["body"], i["status"], i["response"])
        st.runs_cache = {}
        return st

    def add_release(self, pkg, ver, day):
        self.rel_set.setdefault(pkg, set()).add(ver)
        bisect.insort(self.rel_sorted.setdefault(pkg, []), (vtuple(ver), ver))
        self.releases.append({"package": pkg, "version": ver, "day": day})
        self.runs_cache.pop(pkg, None)


def to_rt(ranges):
    return [(vtuple(r["introduced"]) if r["introduced"] is not None else None,
             vtuple(r["fixed"]) if r["fixed"] is not None else None) for r in ranges]


def covers(rt, t):
    for lo, hi in rt:
        if (lo is None or t >= lo) and (hi is None or t < hi):
            return True
    return False


# --------------------------------------------------------------------------- journal

class Journal:
    def __init__(self, directory):
        self.dir = directory
        os.makedirs(directory, exist_ok=True)
        self.path = os.path.join(directory, "journal.log")
        self.fd = None
        self.cv = threading.Condition()
        self.buf = bytearray()
        self.queued = self.durable = 0     # records queued / records on disk
        self.flushing = False

    def load(self):
        """Parsed records; a torn final line (never acknowledged) is cut off."""
        records, good = [], 0
        if os.path.exists(self.path):
            with open(self.path, "rb") as f:
                data = f.read()
            pos = 0
            while pos < len(data):
                nl = data.find(b"\n", pos)
                if nl < 0:
                    break
                try:
                    records.append(json.loads(data[pos:nl]))
                except ValueError:
                    break
                pos = good = nl + 1
            if good != len(data):
                with open(self.path, "r+b") as f:
                    f.truncate(good)
                    f.flush()
                    os.fsync(f.fileno())
        self.fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
        self._sync_dir()
        return records

    def _sync_dir(self):
        try:
            dfd = os.open(self.dir, os.O_RDONLY)
        except OSError:
            return
        try:
            os.fsync(dfd)
        except OSError:
            pass
        finally:
            os.close(dfd)

    def append(self, rec):
        """Queue a record (call under the engine lock, so order is processing order)."""
        data = (json.dumps(rec, separators=(",", ":")) + "\n").encode()
        with self.cv:
            self.buf += data
            self.queued += 1

    def wait(self, seq):
        """Block until every record up to `seq` is on disk; the first waiter flushes the whole
        queue with one write and one fsync (group commit)."""
        with self.cv:
            while self.durable < seq:
                if self.flushing:
                    self.cv.wait()
                    continue
                self.flushing = True
                data, target = bytes(self.buf), self.queued
                self.buf.clear()
                self.cv.release()
                try:
                    view = memoryview(data)
                    while view:
                        n = os.write(self.fd, view)
                        view = view[n:]
                    os.fsync(self.fd)
                finally:
                    self.cv.acquire()
                    self.flushing = False
                    if self.durable < target:
                        self.durable = target
                    self.cv.notify_all()

    def compact(self, rec):
        """Atomically replace the journal by a single record. Queued records are superseded:
        the snapshot already holds the state they would have produced."""
        with self.cv:
            while self.flushing:
                self.cv.wait()
            self.buf.clear()
            self.durable = self.queued
        tmp = self.path + ".tmp"
        data = (json.dumps(rec, separators=(",", ":")) + "\n").encode()
        with open(tmp, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None
        try:
            os.replace(tmp, self.path)
        finally:
            self.fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
        self._sync_dir()


# --------------------------------------------------------------------------- engine

ROLES_ALL = ("feed", "scanner", "ops", "team")


class Engine:
    def __init__(self, directory):
        self.st = State()
        self.journal = Journal(directory)

    # -- startup ---------------------------------------------------------------------

    def recover(self):
        for rec in self.journal.load():
            t = rec.get("t")
            if t == "reset":
                self.st = State.from_reset(rec["body"])
            elif t == "import":
                self.st = State.from_doc(rec["doc"])
            elif t == "req":
                try:
                    self.execute(rec["c"], rec["m"], rec["p"], {}, rec["k"],
                                 rec["b"].encode("utf-8"))
                except ApiError:
                    pass

    # -- entry point -----------------------------------------------------------------

    def process(self, method, rawpath, query, auth, key, raw):
        """Returns (status, body or None)."""
        path = unquote(rawpath)
        if len(path) > 1 and path.endswith("/"):
            path = path.rstrip("/")
        try:
            segs = [s for s in path.split("/")[1:]]
            if segs == ["health"]:
                if method != "GET":
                    raise ApiError(405, "method_not_allowed", "method not allowed")
                return 200, {"status": "ok"}
            if segs and segs[0] == "_test":
                return self.test_endpoint(method, segs, raw)
            # token
            caller = self.authenticate(auth, segs, method)
            status, obj, dirty = self.execute(caller, method, path, query, key, raw)
            if dirty:
                self.journal.append({"t": "req", "c": caller, "m": method, "p": path, "k": key,
                                     "b": raw.decode("utf-8", "replace")})
            return status, obj
        except ApiError as e:
            return e.status, e.body()

    def authenticate(self, auth, segs, method):
        if route_of(method, segs) is None:
            if route_exists(segs):
                raise ApiError(405, "method_not_allowed", "method not allowed")
            raise not_found("no such route")
        if not auth:
            raise ApiError(401, "unauthenticated", "missing token")
        parts = auth.split(" ", 1)
        if len(parts) != 2 or parts[0].lower() != "bearer":
            raise ApiError(401, "unauthenticated", "bad authorization header")
        caller = self.st.tok.get(parts[1])
        if caller is None:
            raise ApiError(401, "unauthenticated", "unknown token")
        return caller

    # -- test endpoints --------------------------------------------------------------

    def test_endpoint(self, method, segs, raw):
        name = segs[1] if len(segs) == 2 else None
        if name == "reset" and method == "POST":
            body = parse_json(raw)
            check_reset_body(body)
            self.journal.compact({"t": "reset", "body": body})
            self.st = State.from_reset(body)
            return 204, None
        if name == "export" and method == "GET":
            return 200, self.st.export_doc()
        if name == "import" and method == "POST":
            doc = parse_json(raw)
            try:
                st = State.from_doc(doc)
            except (ValueError, KeyError, TypeError, AttributeError, IndexError, ApiError):
                raise invalid("not a document this service produced")
            self.journal.compact({"t": "import", "doc": doc})
            self.st = st
            return 204, None
        raise not_found("no such route")

    # -- request pipeline (after the token) ------------------------------------------

    def execute(self, caller, method, path, query, key, raw):
        """Runs role check, path ids, body, repeated key, stale_time, state. Returns
        (status, body, dirty): dirty when state or the idempotency table changed."""
        st = self.st
        segs = path.split("/")[1:]
        route = route_of(method, segs)
        role = caller.split(":", 1)[0]
        if role not in route["roles"]:
            raise ApiError(403, "forbidden", "not allowed")
        args = route["path"](st, caller, segs)
        if not route["idem"]:
            status, obj = route["run"](st, caller, args, query, None)
            return status, obj, False
        body = parse_json(raw)
        route["validate"](body)
        if key is None or not (1 <= len(key) <= 200):
            raise invalid("Idempotency-Key header must be 1 to 200 characters")
        sig, cbody = f"{method} {path}", canon(body)
        known = st.idem.get((caller, key))
        if known is not None:
            if known[0] != sig or known[1] != cbody:
                raise ApiError(409, "idempotency_key_reuse", "key used for another request")
            return known[2], known[3], False
        try:
            if body["day"] < st.highest:
                raise ApiError(409, "stale_time", "day is lower than the highest accepted day")
            status, obj = route["run"](st, caller, args, body, None)
            if status in (200, 201) and body["day"] > st.highest:
                st.highest = body["day"]
        except ApiError as e:
            status, obj = e.status, e.body()
        st.idem[(caller, key)] = (sig, cbody, status, obj)
        return status, obj, True


def parse_json(raw):
    def no_dups(pairs):
        out = {}
        for k, v in pairs:
            if k in out:
                raise ValueError("duplicate key")
            out[k] = v
        return out

    def no_const(c):
        raise ValueError(c)
    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=no_dups,
                          parse_constant=no_const)
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise invalid("malformed body")


# --------------------------------------------------------------------------- routes

def deployment_obj(d):
    return {"deployment_id": d["deployment_id"], "team_id": d["team_id"],
            "criticality": d["criticality"], "windows": d["windows"],
            "packages": [{"package": p, "version": v} for p, v in sorted(d["packages"].items())],
            "last_scan_day": d["last_scan_day"]}


def advisory_obj(a):
    return {"advisory_id": a["advisory_id"], "package": a["package"],
            "ranges": a["ranges"], "severity": a["severity"], "likelihood": a["likelihood"],
            "published_day": a["published_day"], "exploited_day": a["exploited_day"]}


def path_none(st, caller, segs):
    return None


def path_deployment(st, caller, segs):
    d = st.dep.get(segs[1])
    if d is None or (caller.startswith("team:") and d["team_id"] != caller[5:]):
        raise not_found("no such deployment")
    return d


def path_advisory(st, caller, segs):
    a = st.adv.get(segs[1])
    if a is None:
        raise not_found("no such advisory")
    return a


# -- releases

def v_release(b):
    check_keys(b, ("package", "version", "day"))
    if not is_name(b["package"]):
        raise invalid("bad package name")
    if not is_version(b["version"]):
        raise invalid("bad version")
    check_day(b["day"])


def run_release(st, caller, args, b, _):
    if b["version"] in st.rel_set.get(b["package"], ()):
        raise ApiError(409, "already_released", "package and version already released")
    st.add_release(b["package"], b["version"], b["day"])
    return 201, {"release": {"package": b["package"], "version": b["version"], "day": b["day"]}}


# -- advisories

def v_advisory(b):
    check_keys(b, ("advisory_id", "package", "ranges", "severity", "likelihood", "day"))
    if not is_id(b["advisory_id"]):
        raise invalid("bad advisory_id")
    if not is_name(b["package"]):
        raise invalid("bad package name")
    rs = b["ranges"]
    if not isinstance(rs, list) or not 1 <= len(rs) <= 10:
        raise invalid("ranges must hold 1 to 10 ranges")
    for r in rs:
        check_keys(r, ("introduced", "fixed"), what="range")
        for k in ("introduced", "fixed"):
            if r[k] is not None and not is_version(r[k]):
                raise invalid(f"bad {k} version")
        if r["introduced"] is not None and r["fixed"] is not None \
                and not vtuple(r["introduced"]) < vtuple(r["fixed"]):
            raise invalid("introduced must be older than fixed")
    if not is_int(b["severity"]) or not 0 <= b["severity"] <= 100:
        raise invalid("severity must be an integer from 0 to 100")
    if not is_int(b["likelihood"]) or not 0 <= b["likelihood"] <= 1000:
        raise invalid("likelihood must be an integer from 0 to 1000")
    check_day(b["day"])


def run_advisory(st, caller, args, b, _):
    if b["advisory_id"] in st.adv:
        raise ApiError(409, "already_exists", "advisory already exists")
    aid, pkg = b["advisory_id"], b["package"]
    adv = {"advisory_id": aid, "package": pkg,
           "ranges": [{"introduced": r["introduced"], "fixed": r["fixed"]} for r in b["ranges"]],
           "severity": b["severity"], "likelihood": b["likelihood"],
           "published_day": b["day"], "exploited_day": None}
    st.adv[aid] = adv
    rt = st.adv_rt[aid] = to_rt(adv["ranges"])
    st.adv_by_pkg.setdefault(pkg, []).append(aid)
    st.runs_cache.pop(pkg, None)
    due = b["day"] + severity_days(b["severity"])
    for dep_id in st.dep_order:
        v = st.dep[dep_id]["packages"].get(pkg)
        if v is not None and covers(rt, vtuple(v)):
            st.expo[dep_id][aid] = [pkg, v, b["day"], due]
    return 201, {"advisory": advisory_obj(adv)}


def v_exploited(b):
    check_keys(b, ("day",))
    check_day(b["day"])


def run_exploited(st, caller, adv, b, _):
    if adv["exploited_day"] is not None:
        raise ApiError(409, "already_exploited", "advisory already flagged")
    adv["exploited_day"] = b["day"]
    return 200, {"advisory": advisory_obj(adv)}


def run_get_advisory(st, caller, adv, query, _):
    return 200, {"advisory": advisory_obj(adv)}


# -- deployments

def v_scan(b):
    check_keys(b, ("day", "packages"))
    check_day(b["day"])
    if not isinstance(b["packages"], list):
        raise invalid("packages must be a list")
    seen = set()
    for p in b["packages"]:
        check_keys(p, ("package", "version"), what="package entry")
        if not is_name(p["package"]) or not is_version(p["version"]):
            raise invalid("bad package entry")
        if p["package"] in seen:
            raise invalid("package listed twice")
        seen.add(p["package"])


def run_scan(st, caller, d, b, _):
    new = {}
    for p in b["packages"]:
        if p["version"] not in st.rel_set.get(p["package"], ()):
            raise ApiError(409, "unknown_release", "package and version are not released")
        new[p["package"]] = p["version"]
    dep_id, day = d["deployment_id"], b["day"]
    hold = {}
    for pkg, v in new.items():
        t = vtuple(v)
        for aid in st.adv_by_pkg.get(pkg, ()):
            if covers(st.adv_rt[aid], t):
                hold[aid] = (pkg, v)
    old = st.expo[dep_id]
    for aid in [a for a in old if a not in hold]:
        del old[aid]
    for aid, (pkg, v) in hold.items():
        rec = old.get(aid)
        if rec is not None:
            rec[0], rec[1] = pkg, v
        else:
            old[aid] = [pkg, v, day, day + severity_days(st.adv[aid]["severity"])]
    d["packages"] = new
    d["last_scan_day"] = day
    st.scans.append((dep_id, day, tuple(sorted(new.items()))))
    return 200, {"deployment": deployment_obj(d)}


def v_change(b):
    check_keys(b, ("day",), ("criticality", "windows"))
    check_day(b["day"])
    if "criticality" not in b and "windows" not in b:
        raise invalid("a change needs criticality or windows")
    if "criticality" in b:
        check_criticality(b["criticality"])
    if "windows" in b:
        check_windows(b["windows"])


def run_change(st, caller, d, b, _):
    entry = {"deployment_id": d["deployment_id"], "day": b["day"]}
    if "criticality" in b:
        d["criticality"] = b["criticality"]
        entry["criticality"] = b["criticality"]
    if "windows" in b:
        d["windows"] = list(b["windows"])
        d["wset"] = frozenset(b["windows"])
        entry["windows"] = list(b["windows"])
    st.changes.append(entry)
    return 200, {"deployment": deployment_obj(d)}


def run_get_deployment(st, caller, d, query, _):
    return 200, {"deployment": deployment_obj(d)}


# -- tokens

def v_token(b):
    if not isinstance(b, dict):
        raise invalid("body must be an object")
    check_keys(b, ("token", "day"), ("team_id", "role", "feed", "scanner"))
    check_day(b["day"])
    if not isinstance(b["token"], str) or not b["token"]:
        raise invalid("token must be a non-empty string")
    chosen = [k for k in ("team_id", "role", "feed", "scanner") if k in b]
    if "role" in b and b["role"] == "team" and chosen == ["team_id", "role"]:
        chosen = ["team_id"]
    if len(chosen) != 1:
        raise invalid("name exactly one of team_id, role, feed, scanner")
    k = chosen[0]
    if k == "team_id":
        if not is_id(b["team_id"]):
            raise invalid("bad team_id")
    elif k == "role":
        if b["role"] not in ("feed", "scanner"):
            raise invalid("role must be feed or scanner")
    elif b[k] is not True:
        raise invalid(f"{k} must be true")


def token_target(b):
    if "team_id" in b:
        return "team", b["team_id"]
    if "role" in b:
        return b["role"], None
    return ("feed" if "feed" in b else "scanner"), None


def run_token(st, caller, args, b, _):
    kind, team = token_target(b)
    if kind == "team" and team not in st.team_token:
        raise not_found("no such team")
    new = b["token"]
    if new in st.ever:
        raise ApiError(409, "token_taken", "token is or was held")
    if kind == "team":
        old = st.team_token[team]
        st.team_token[team] = new
        who = "team:" + team
        out = {"team_id": team, "day": b["day"]}
    else:
        old = getattr(st, kind + "_token")
        setattr(st, kind + "_token", new)
        who = kind
        out = {"role": kind, "day": b["day"]}
    del st.tok[old]
    st.tok[new] = who
    st.ever.add(new)
    st.new_tokens.append({"target": kind, "team_id": team, "token": new, "day": b["day"]})
    return 200, {"token": out}


# -- exposures

def expo_obj(st, dep_id, aid, rec):
    return {"deployment_id": dep_id, "advisory_id": aid, "package": rec[0], "version": rec[1],
            "opened_day": rec[2], "fix_by": rec[3],
            "exploited": st.adv[aid]["exploited_day"] is not None,
            "overdue": st.highest > rec[3]}


def run_list_exposures(st, caller, args, query, _):
    params = {}
    for k, v in query:
        if k in ("deployment_id", "limit", "after"):
            if k in params:
                raise invalid(f"{k} given twice")
            params[k] = v
    team = caller[5:] if caller.startswith("team:") else None
    only = params.get("deployment_id")
    if only is not None:
        d = st.dep.get(only)
        if d is None or (team is not None and d["team_id"] != team):
            raise not_found("no such deployment")
    limit = 100
    if "limit" in params:
        if not UINT_RE.fullmatch(params["limit"]) or not 1 <= int(params["limit"]) <= 500:
            raise invalid("limit must be 1 to 500")
        limit = int(params["limit"])
    after = None
    if "after" in params:
        parts = params["after"].split("/")
        if len(parts) != 2 or not is_id(parts[0]) or not is_id(parts[1]):
            raise invalid("after must be <deployment_id>/<advisory_id>")
        after = (parts[0], parts[1])
    order = [only] if only is not None else st.dep_order
    start = bisect.bisect_left(order, after[0]) if after else 0
    out, more = [], False
    for dep_id in order[start:]:
        if team is not None and st.dep[dep_id]["team_id"] != team:
            continue
        for aid in sorted(st.expo[dep_id]):
            if after is not None and (dep_id, aid) <= after:
                continue
            if len(out) == limit:
                more = True
                break
            out.append(expo_obj(st, dep_id, aid, st.expo[dep_id][aid]))
        if more:
            break
    return 200, {"exposures": out, "has_more": more}


def run_summary(st, caller, args, query, _):
    day = st.highest
    n = overdue = exploited = risk = 0
    for dep_id, ex in st.expo.items():
        crit = st.dep[dep_id]["criticality"]
        for aid, rec in ex.items():
            a = st.adv[aid]
            n += 1
            if day > rec[3]:
                overdue += 1
            if a["exploited_day"] is not None:
                exploited += 1
            risk += st.weight(crit, a, rec[3], day)
    return 200, {"day": day, "open_exposures": n, "overdue": overdue,
                 "exploited_open": exploited, "risk": risk}


# -- plans

def v_plan(b):
    check_keys(b, ("day", "slots"))
    check_day(b["day"])
    if not is_int(b["slots"]) or not 0 <= b["slots"] <= 1000:
        raise invalid("slots must be an integer from 0 to 1000")


def next_window_gap(wset, day):
    for k in range(1, 8):
        if (day + k) % 7 in wset:
            return k
    return 7


def plan_upgrades(st, day, slots):
    if slots <= 0:
        return []
    if PLAN_POLICY == "baseline":
        return plan_baseline(st, day, slots)
    items = []
    for dep_id in st.dep_order:
        d = st.dep[dep_id]
        ex = st.expo[dep_id]
        if not ex or day % 7 not in d["wset"]:
            continue
        crit = d["criticality"]
        bypkg = {}
        for aid, rec in ex.items():
            bypkg.setdefault(rec[0], {})[aid] = rec
        gap = next_window_gap(d["wset"], day)
        for pkg, cur in bypkg.items():
            running = d["packages"][pkg]
            vs, tuples, runs = st.runs(pkg)
            first = bisect.bisect_right(tuples, vtuple(running))
            weights = {aid: st.weight(crit, st.adv[aid], rec[3], day) for aid, rec in cur.items()}
            total = sum(weights.values())
            best = None
            for prof, last in runs:
                if last < first:
                    continue
                if not any(aid not in prof for aid in cur):
                    continue
                resid = 0
                for aid in prof:
                    if aid in cur:
                        resid += weights[aid]
                    else:
                        a = st.adv[aid]
                        resid += st.weight(crit, a, day, day)
                net = total - resid
                if best is None or (net, last) > best[0]:
                    best = ((net, last), vs[last][1])
            if best is None:
                continue
            net = best[0][0]
            pri = net * (gap ** GAP_POW) if net > 0 else net
            items.append((-pri, dep_id, pkg, best[1]))
    items.sort()
    return [{"deployment_id": dep_id, "package": pkg, "version": ver}
            for _, dep_id, pkg, ver in items[:slots]]


def plan_baseline(st, day, slots):
    rows = []
    for dep_id in st.dep_order:
        d = st.dep[dep_id]
        if day % 7 not in d["wset"]:
            continue
        crit = d["criticality"]
        for aid, rec in st.expo[dep_id].items():
            rows.append((-st.weight(crit, st.adv[aid], rec[3], day), dep_id, aid))
    rows.sort()
    out, done = [], set()
    for _, dep_id, aid in rows:
        if len(out) >= slots:
            break
        rec = st.expo[dep_id][aid]
        pkg = rec[0]
        if (dep_id, pkg) in done:
            continue
        rt = st.adv_rt[aid]
        vs, tuples, _runs = st.runs(pkg)
        first = bisect.bisect_right(tuples, vtuple(rec[1]))
        for t, s in vs[first:]:
            if not covers(rt, t):
                out.append({"deployment_id": dep_id, "package": pkg, "version": s})
                done.add((dep_id, pkg))
                break
    return out


def run_plan(st, caller, args, b, _):
    if b["day"] in st.plans:
        raise ApiError(409, "already_planned", "a plan for that day exists")
    plan = {"day": b["day"], "slots": b["slots"],
            "upgrades": plan_upgrades(st, b["day"], b["slots"])}
    st.plans[b["day"]] = plan
    return 201, {"plan": plan}


def run_none(*a):
    raise AssertionError


ROUTES = [
    # (method, segment pattern, spec)
    ("POST", ("tokens",), dict(roles=("ops",), path=path_none, idem=True,
                               validate=v_token, run=run_token)),
    ("POST", ("releases",), dict(roles=("feed",), path=path_none, idem=True,
                                 validate=v_release, run=run_release)),
    ("POST", ("advisories",), dict(roles=("feed",), path=path_none, idem=True,
                                   validate=v_advisory, run=run_advisory)),
    ("GET", ("advisories", "*"), dict(roles=("ops",), path=path_advisory, idem=False,
                                      run=run_get_advisory)),
    ("POST", ("advisories", "*", "exploited"), dict(roles=("feed",), path=path_advisory,
                                                    idem=True, validate=v_exploited,
                                                    run=run_exploited)),
    ("GET", ("deployments", "*"), dict(roles=("team", "ops"), path=path_deployment,
                                       idem=False, run=run_get_deployment)),
    ("POST", ("deployments", "*", "scans"), dict(roles=("scanner",), path=path_deployment,
                                                 idem=True, validate=v_scan, run=run_scan)),
    ("POST", ("deployments", "*", "changes"), dict(roles=("ops",), path=path_deployment,
                                                   idem=True, validate=v_change,
                                                   run=run_change)),
    ("GET", ("exposures",), dict(roles=("team", "ops"), path=path_none, idem=False,
                                 run=run_list_exposures)),
    ("POST", ("plans",), dict(roles=("ops",), path=path_none, idem=True, validate=v_plan,
                              run=run_plan)),
    ("GET", ("summary",), dict(roles=("ops",), path=path_none, idem=False, run=run_summary)),
]


def _match(pattern, segs):
    return len(pattern) == len(segs) and all(p == "*" or p == s for p, s in zip(pattern, segs))


def route_of(method, segs):
    for m, pattern, spec in ROUTES:
        if m == method and _match(pattern, segs):
            return spec
    return None


def route_exists(segs):
    return any(_match(p, segs) for _, p, _ in ROUTES)


# --------------------------------------------------------------------------- HTTP

LOCK = threading.Lock()
ENGINE = None


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    disable_nagle_algorithm = True

    def log_message(self, *args):
        pass

    def _read_body(self):
        te = self.headers.get("Transfer-Encoding", "")
        if "chunked" in te.lower():
            out = bytearray()
            while True:
                size = int(self.rfile.readline().split(b";")[0].strip() or b"0", 16)
                if size == 0:
                    while self.rfile.readline().strip():
                        pass
                    break
                out += self.rfile.read(size)
                self.rfile.readline()
            return bytes(out)
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(n) if n > 0 else b""

    def _serve(self):
        try:
            raw = self._read_body()
        except (ValueError, OSError):
            self.close_connection = True
            return
        parts = urlsplit(self.path)
        query = parse_qsl(parts.query, keep_blank_values=True)
        auth = self.headers.get("Authorization")
        key = self.headers.get("Idempotency-Key")
        try:
            with LOCK:
                status, obj = ENGINE.process(self.command, parts.path, query, auth, key, raw)
                seq = ENGINE.journal.queued
            ENGINE.journal.wait(seq)
        except Exception:  # pylint: disable=broad-except
            import traceback
            traceback.print_exc()
            status, obj = 500, {"error": {"code": "internal_error", "message": "internal error"}}
        if obj is None:
            body = b""
        else:
            body = json.dumps(obj, separators=(",", ":")).encode()
        head = [f"HTTP/1.1 {status} {REASONS.get(status, 'Status')}",
                f"Content-Length: {len(body)}"]
        if body:
            head.append("Content-Type: application/json")
        data = ("\r\n".join(head) + "\r\n\r\n").encode() + body
        try:
            self.wfile.write(data)
        except OSError:
            self.close_connection = True

    do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = do_HEAD = _serve


REASONS = {200: "OK", 201: "Created", 204: "No Content", 401: "Unauthorized", 403: "Forbidden",
           404: "Not Found", 405: "Method Not Allowed", 409: "Conflict",
           422: "Unprocessable Entity", 500: "Internal Server Error"}


class Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 512
    allow_reuse_address = True


def main():
    global ENGINE
    port = int(os.environ.get("PORT", "8080"))
    ENGINE = Engine(os.environ.get("DATA_DIR", "/data"))
    ENGINE.recover()
    srv = Server(("0.0.0.0", port), Handler)
    print(f"listening on {port}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    sys.setrecursionlimit(10000)
    main()
