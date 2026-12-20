#!/usr/bin/env python3
"""Exposure service, stage 3: requirements, top-level packages (via), requirement-aware plans
and reads of the past (as_of), on top of stage 2 (ecosystems, shared slots, yanks, freezes,
import of earlier exports, dashboard).

Single process, standard library only. All state lives in memory and every state-changing
request is appended to an fsync'd journal before its response is sent, so every response the
service has sent survives a SIGKILL. A reset or an import rewrites the journal atomically.
"""
import bisect
import functools
import gc
import hashlib
import heapq
import json
import os
import re
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qsl, unquote, urlsplit

NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
ID_RE = re.compile(r"[A-Za-z0-9_.:-]{1,64}")
UINT_RE = re.compile(r"[0-9]+")
EXPORT_FORMAT = "exposure-state"
EXPORT_VERSION = 4
READABLE_VERSIONS = (1, 2, 3, 4)
GAP_POW = float(os.environ.get("GAP_POW", "0.4"))
SLOW_LOG = float(os.environ.get("SLOW_LOG", "0"))
VERIFY = os.environ.get("STAGE4_VERIFY") == "1"
TOUCH_BLOCKERS = os.environ.get("PLAN_TOUCH", "1") == "1"
ECOS = ("plain", "wren", "heron", "crane")
LONGEST = 64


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


# --------------------------------------------------------------------------- versions

_N = r"(?:0|[1-9][0-9]{0,8})"
_PLAIN = re.compile(rf"({_N})\.({_N})\.({_N})")
_WREN = re.compile(rf"({_N})\.({_N})\.({_N})(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
                   r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?")
_HERON = re.compile(rf"(?:({_N})!)?({_N}(?:\.{_N}){{0,4}})(?:(a|b|rc)({_N})|\.(post|dev)({_N}))?")
_CRANE = re.compile(rf"(?:({_N}):)?([0-9][0-9A-Za-z.+~]*)(?:-([0-9A-Za-z.+~]+))?")
_NUMBER = re.compile(_N)
_RANK = {"dev": 0, "a": 1, "b": 2, "rc": 3, None: 4, "post": 5}
_END = ((0,), 0)
_RUNS = re.compile(r"([^0-9]*)([0-9]*)")


def _plain(text):
    m = _PLAIN.fullmatch(text)
    if not m:
        raise ValueError(text)
    return tuple(int(p) for p in m.groups())


def _wren(text):
    m = _WREN.fullmatch(text)
    if not m:
        raise ValueError(text)
    core = tuple(int(n) for n in m.groups()[:3])
    if m[4] is None:
        return core, 1, ()
    ids = []
    for ident in m[4].split("."):
        if ident.isdigit():
            if not _NUMBER.fullmatch(ident):
                raise ValueError(text)
            ids.append((1, int(ident)))
        else:
            ids.append((0, ident))
    return core, 0, tuple(ids)


def _heron(text):
    m = _HERON.fullmatch(text)
    if not m:
        raise ValueError(text)
    epoch, release, pre, pre_n, other, other_n = m.groups()
    numbers = [int(n) for n in release.split(".")]
    while numbers and numbers[-1] == 0:
        numbers.pop()
    kind, n = (pre, pre_n) if pre else (other, other_n)
    return int(epoch or 0), tuple(numbers), _RANK[kind], int(n or 0)


def _crane_weight(ch):
    return {"~": -1, ".": 300, "+": 301}.get(ch, ord(ch))


def _crane_part(text):
    runs = [((*map(_crane_weight, letters), 0), int(digits or 0))
            for letters, digits in _RUNS.findall(text) if letters or digits]
    return (*runs, _END)


def _crane(text):
    m = _CRANE.fullmatch(text)
    if not m or re.search(r"[0-9]{10}", text):
        raise ValueError(text)
    epoch, upstream, revision = m.groups()
    return int(epoch or 0), _crane_part(upstream), _crane_part(revision or "0")


_PARSERS = {"plain": _plain, "wren": _wren, "heron": _heron, "crane": _crane}


@functools.lru_cache(maxsize=1 << 18)
def _parse_cached(eco, text):
    try:
        return _PARSERS[eco](text)
    except ValueError:
        return None


def parse_version(eco, text):
    """Sort key of a version of an ecosystem, or None when the text is not one."""
    if not isinstance(text, str) or len(text) > LONGEST or not text.isascii():
        return None
    return _parse_cached(eco, text)


# --------------------------------------------------------------------------- validation

def is_int(x):
    return isinstance(x, int) and not isinstance(x, bool)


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


def check_day(v, what="day"):
    if not is_int(v) or v < 0:
        raise invalid(f"{what} must be an integer 0 or more")


def check_windows(w):
    if not isinstance(w, list) or not w or not all(is_int(x) and 0 <= x <= 6 for x in w) \
            or len(set(w)) != len(w):
        raise invalid("windows must be a non-empty list of distinct integers from 0 to 6")


def check_criticality(c):
    if not is_int(c) or not 1 <= c <= 5:
        raise invalid("criticality must be an integer from 1 to 5")


def eco_of(obj):
    """The ecosystem a record names: plain when it names none; 422 for anything else."""
    if "ecosystem" not in obj:
        return "plain"
    e = obj["ecosystem"]
    if not isinstance(e, str) or e not in ECOS:
        raise invalid("ecosystem must be plain, wren, heron or crane")
    return e


def check_version(eco, text, what="version"):
    k = parse_version(eco, text)
    if k is None:
        raise invalid(f"{what} is not a {eco} version")
    return k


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
        if not isinstance(d["team_id"], str) or d["team_id"] not in team_ids:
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


class Rel:
    """The releases of one package, oldest first; versions that are the same are one release."""
    __slots__ = ("keys", "texts", "yanked", "yank_day", "reqs")

    def __init__(self):
        self.keys, self.texts, self.yanked, self.yank_day = [], [], [], []
        self.reqs = []          # per release: (as given, [(package name, lo key, hi key)])

    def find(self, key):
        i = bisect.bisect_left(self.keys, key)
        if i < len(self.keys) and self.keys[i] == key:
            return i
        return -1

    def add(self, key, text, requires=(), parsed=()):
        i = bisect.bisect_left(self.keys, key)
        self.keys.insert(i, key)
        self.texts.insert(i, text)
        self.yanked.insert(i, False)
        self.yank_day.insert(i, None)
        self.reqs.insert(i, (list(requires), list(parsed)))


class ScanRec:
    """One accepted scan: what a deployment ran from its moment (day, aseq) until the next
    scan after it."""
    __slots__ = ("dep", "day", "aseq", "key", "items", "pk", "vk", "_via")

    def __init__(self, dep, day, aseq, items):
        self.dep, self.day, self.aseq = dep, day, aseq
        self.key = (day, aseq)
        self.items = items                              # ((eco, package, version), ...) in order
        self.pk = {(e, p): v for e, p, v in items}
        self.vk = {(e, p): parse_version(e, v) for e, p, v in items}   # the versions' sort keys
        self._via = None

    def via(self, st):
        """For each package the scan reports, the names of the top-level packages above it."""
        if self._via is None:
            self._via = st.tops(self.pk)
        return self._via


class Iv:
    """One exposure, from the day it opens to the day it closes. What the deployment ran
    meanwhile is read off its scans."""
    __slots__ = ("P", "opened", "closed")

    def __init__(self, P, opened):
        self.P, self.opened, self.closed = P, opened, None


def cover_at(adv, key):
    """What an advisory covers at the moment `key`: (range keys, severity) or None."""
    got = None
    for k, cover in adv["cev"]:
        if k > key:
            break
        got = cover
    return got


def sev_on(adv, day):
    """An advisory's severity at the end of `day` (by day, whatever the order of requests
    within it)."""
    sev = adv["revs"][0][3]
    for d, _, _, s, _r in adv["revs"]:
        if d > day:
            break
        sev = s
    return sev


def step_pair(aid, P, pr, day, vk, cover, current):
    """Bring a pair (deployment, advisory) up to a moment of day `day`, where the deployment
    runs the version with sort key `vk` of the advisory's package (None: not at all) and the
    advisory has `cover`. `pr` is [intervals, open interval]; `current` is the map of open
    exposures to keep, or None for a scratch replay."""
    iv = pr[1]
    if vk is not None and cover is not None and covers(cover[0], vk):
        if iv is None:
            iv = pr[1] = Iv(P, day)
            pr[0].append(iv)
            if current is not None:
                current[aid] = iv
    elif iv is not None:
        iv.closed = day
        pr[1] = None
        if current is not None:
            current.pop(aid, None)


def scan_runs(scans):
    """For each package, where what a deployment runs of it changes: [(moment, day, version
    sort key or None when it is not run)] over the deployment's `scans` (sorted by moment)."""
    runs, last = {}, {}
    for scan in scans:
        pk = scan.pk
        for P, text in pk.items():
            if last.get(P) != text:
                runs.setdefault(P, []).append((scan.key, scan.day, scan.vk[P]))
                last[P] = text
        for P in [P for P, text in last.items() if text is not None and P not in pk]:
            runs[P].append((scan.key, scan.day, None))
            last[P] = None
    return runs


def replay_pair(st, aid, runs):
    """The intervals of one pair worked out from the deployment's changes of what it runs
    of the package (`scan_runs`) and the advisory's own events: [intervals, open interval]."""
    adv = st.adv[aid]
    P = (adv["ecosystem"], adv["package"])
    cev = adv["cev"]
    ch = runs.get(P, ())
    pr = [[], None]
    i = j = 0
    vk = None
    cover = None
    n, m = len(ch), len(cev)
    while i < n or j < m:
        if j >= m or (i < n and ch[i][0] < cev[j][0]):
            day, vk = ch[i][1], ch[i][2]
            i += 1
        else:
            cover = cev[j][1]
            day = cev[j][0][0]
            j += 1
        if pr[1] is None and (cover is None or vk is None):
            continue                    # nothing holds and nothing can start to
        step_pair(aid, P, pr, day, vk, cover, None)
    return pr


class State:
    """Everything the service knows. JSON-serialisable through export_doc()."""

    def __init__(self):
        self.reset_body = None
        self.tok = {}            # token -> caller ("feed", "scanner", "ops", "team:<id>")
        self.feed_token = self.scanner_token = self.ops_token = None
        self.team_token = {}     # team_id -> token
        self.ever = set()        # every token ever held
        self.new_tokens = []     # log
        self.dep = {}            # deployment_id -> dict; packages: {(eco, pkg): version text}
        self.dep_order = []
        self.rel = {}            # (eco, pkg) -> Rel
        self.releases = []       # log
        self.yanks = []          # log
        self.freezes = {}        # deployment_id -> [(from, until)]
        self.freeze_log = []
        self.adv = {}            # advisory_id -> dict
        self.adv_rt = {}         # advisory_id -> [(lo|None, hi|None)] sort keys
        self.adv_by_pkg = {}     # (eco, pkg) -> [advisory_id]
        self.sc = {}             # deployment_id -> [ScanRec] sorted by moment (day, aseq)
        self.sc_days = {}        # deployment_id -> [day] parallel to sc
        self.pairs = {}          # deployment_id -> {advisory_id: [intervals, open interval]}
        self.cur = {}            # deployment_id -> {advisory_id: open Iv}: the exposures that hold now
        self.acc = {}            # (deployment_id, advisory_id) -> [(from, until, aseq)]
        self.acc_log = []        # log of acceptances
        self.aseq = 0            # accepted requests so far: their order
        self.cur_aseq = 0        # the sequence number of the request being run
        self.raises = []         # [(aseq, new highest day)]: when the highest day rose
        self.late_scans = []     # scans accepted with a day below the highest
        self.scan_floor = 0      # no scan dated below it after an import of an older document
        self.known_from = 0      # `known` may not name a day below it
        self.known_cache = {}    # (as_of, cut) -> what late scans change in that view
        self.kview_cache = {}    # (as_of, cut) -> the whole view
        self.dep_hist = {}       # deployment_id -> [(day, criticality, windows)]
        self.history_from = 0    # the earliest day as_of may name
        self.plans = {}          # day -> plan
        self.changes = []        # log
        self.highest = 0
        self.idem = {}           # (caller, key) -> (path, canonical body, status, response)
        self.runs_cache = {}     # (eco, pkg) -> profile runs
        self.ver = 0             # bumped by every request that changes anything
        self.asof_cache = {}     # day -> (ver, highest, rows, keys, summary): the fleet at its end
        self.aids_cache = {}     # deployment -> (count, sorted advisory ids)
        self.pepoch = {}         # package -> bumped by its releases, advisories and yanks
        self.noset = {}          # (deployment, package) -> (stamp, {package: epoch}, slots): no upgrade set
        self.midnone = {}        # the same for "none found within the bounded second look"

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
                "wset": frozenset(d["windows"]), "packages": {}, "last_scan_day": None,
                "stamp": 0}
            st.sc[d["deployment_id"]] = []
            st.sc_days[d["deployment_id"]] = []
            st.pairs[d["deployment_id"]] = {}
            st.cur[d["deployment_id"]] = {}
            st.dep_hist[d["deployment_id"]] = [(-1, d["criticality"], list(d["windows"]))]
            st.freezes[d["deployment_id"]] = []
        st.dep_order = sorted(st.dep)
        return st

    # -- derived data ---------------------------------------------------------------

    def is_frozen(self, dep_id, day):
        for a, b in self.freezes[dep_id]:
            if a <= day <= b:
                return True
        return False

    def runs(self, P):
        """The released versions of a package split into runs covered by the same advisories:
        [(frozenset(advisory ids), first index, last index)]."""
        got = self.runs_cache.get(P)
        if got is not None:
            return got
        rel = self.rel.get(P)
        keys = rel.keys if rel else []
        advs = [(a, self.adv_rt[a]) for a in self.adv_by_pkg.get(P, ())
                if self.adv[a]["wd"] is None]
        runs, prev = [], None
        for i, t in enumerate(keys):
            prof = frozenset(a for a, rs in advs if covers(rs, t))
            if prev is not None and prof == prev:
                runs[-1] = (prof, runs[-1][1], i)
            else:
                runs.append((prof, i, i))
            prev = prof
        self.runs_cache[P] = runs
        return runs

    def weight(self, crit, adv, fix_by, day):
        w = crit * adv["severity"]
        if adv["exploited_day"] is not None and adv["exploited_day"] <= day:
            w *= 10
        if day > fix_by:
            w *= 5
        return w

    def add_release(self, P, text, key, day, requires=(), parsed=()):
        rel = self.rel.setdefault(P, Rel())
        rel.add(key, text, requires, parsed)
        self.pepoch[P] = self.pepoch.get(P, 0) + 1
        self.releases.append({"ecosystem": P[0], "package": P[1], "version": text, "day": day,
                              "requires": [dict(r) for r in requires]})
        self.runs_cache.pop(P, None)

    def release_index(self, P, text):
        """Index of the release the version `text` is the same as, or -1."""
        rel = self.rel.get(P)
        if rel is None:
            return -1
        k = parse_version(P[0], text)
        return -1 if k is None else rel.find(k)

    def requirements(self, P, text):
        """What the release of the version `text` of P lists: [(package name, lo, hi)]."""
        i = self.release_index(P, text)
        return self.rel[P].reqs[i][1] if i >= 0 else []

    def tops(self, packages):
        """For each package of `packages` ({(eco, pkg): version text}), the names of the
        top-level packages that reach it."""
        edges = {}
        for P, v in packages.items():
            edges[P] = [(P[0], name) for name, _, _ in self.requirements(P, v)
                        if (P[0], name) in packages]
        required = {t for lst in edges.values() for t in lst}
        via = {P: set() for P in packages}
        for top in sorted(set(packages) - required):
            seen, stack = set(), [top]
            while stack:
                node = stack.pop()
                if node not in seen:
                    seen.add(node)
                    via[node].add(top[1])
                    stack.extend(edges[node])
        return {P: sorted(names) for P, names in via.items()}

    def last_scan_at(self, dep_id, t):
        """The scan the deployment runs at the end of day t (the last by moment), or None."""
        lo = bisect.bisect_right(self.sc_days[dep_id], t)
        return self.sc[dep_id][lo - 1] if lo else None

    def packages_at(self, dep_id, t):
        """(packages as the latest scan up to day t reported, that scan's day or None)."""
        scan = self.last_scan_at(dep_id, t)
        return (scan.pk, scan.day) if scan else ({}, None)

    def sorted_aids(self, dep_id, pairs=None):
        """The advisories the deployment has had exposures to, in order."""
        if pairs is not None:
            return sorted(pairs)
        pr = self.pairs[dep_id]
        got = self.aids_cache.get(dep_id)
        if got is None or got[0] != len(pr):
            got = self.aids_cache[dep_id] = (len(pr), sorted(pr))
        return got[1]

    def pair_of(self, dep_id, aid):
        pr = self.pairs[dep_id].get(aid)
        if pr is None:
            pr = self.pairs[dep_id][aid] = [[], None]
        return pr

    def cut_for(self, known):
        """The sequence number of the first accepted request dated after day `known`, or None:
        the view of what was known then holds the requests accepted before it."""
        raises = self.raises
        lo, hi = 0, len(raises)
        while lo < hi:
            mid = (lo + hi) // 2
            if raises[mid][1] > known:
                hi = mid
            else:
                lo = mid + 1
        return raises[lo][0] if lo < len(raises) else None

    def add_scan(self, dep_id, scan):
        """Put a scan among the deployment's, in order of moment; True when it came last."""
        sc, days = self.sc[dep_id], self.sc_days[dep_id]
        last = not sc or scan.key > sc[-1].key
        if last:
            sc.append(scan)
            days.append(scan.day)
        else:
            i = bisect.bisect_right([x.key for x in sc], scan.key)
            sc.insert(i, scan)
            days.insert(i, scan.day)
        d = self.dep[dep_id]
        d["packages"] = sc[-1].pk
        d["last_scan_day"] = sc[-1].day
        d["stamp"] += 1
        return last

    def rebuild_dep(self, dep_id):
        """Work all the deployment's exposures out again from its scans and the advisories'
        revisions, moment by moment."""
        scans = self.sc[dep_id]
        runs = scan_runs(scans)
        aids = set()
        for P in runs:
            aids.update(self.adv_by_pkg.get(P, ()))
        self.pairs[dep_id] = {}
        self.cur[dep_id] = {}
        self.aids_cache.pop(dep_id, None)
        for aid in aids:
            pr = replay_pair(self, aid, runs)
            if pr[0]:
                self.pairs[dep_id][aid] = pr
                if pr[1] is not None:
                    self.cur[dep_id][aid] = pr[1]

    def late_rebuild(self, dep_id, scan):
        """A scan came in below the deployment's later ones: work out again the pairs of the
        packages it runs differently from the scan before it (the rest are as they were)."""
        sc = self.sc[dep_id]
        i = sc.index(scan)
        prev = sc[i - 1].pk if i else {}
        runs = scan_runs(sc)
        aids = set()
        for P in set(scan.pk) | set(prev):
            if scan.pk.get(P) != prev.get(P):
                aids.update(self.adv_by_pkg.get(P, ()))
        pairs, cur = self.pairs[dep_id], self.cur[dep_id]
        for aid in aids:
            pr = replay_pair(self, aid, runs)
            if pr[0]:
                pairs[aid] = pr
            else:
                pairs.pop(aid, None)
            if pr[1] is not None:
                cur[aid] = pr[1]
            else:
                cur.pop(aid, None)
        self.aids_cache.pop(dep_id, None)

    def advisory_event(self, aid, day):
        """An advisory changed at the highest moment: bring every deployment that runs its
        package up to date."""
        adv = self.adv[aid]
        P = (adv["ecosystem"], adv["package"])
        cover = adv["cev"][-1][1]
        for dep_id in self.dep_order:
            sc = self.sc[dep_id]
            if sc and (P in sc[-1].pk or aid in self.cur[dep_id]):
                step_pair(aid, P, self.pair_of(dep_id, aid), day, sc[-1].vk.get(P), cover,
                          self.cur[dep_id])

    def setting_at(self, dep_id, t):
        """(criticality, windows) at the end of day t."""
        for day, crit, windows in reversed(self.dep_hist[dep_id]):
            if day <= t:
                return crit, windows
        return self.dep_hist[dep_id][0][1:]

    # -- export / import ------------------------------------------------------------

    def export_doc(self):
        scans = []
        for dep in self.dep_order:
            for sc in self.sc[dep]:
                scans.append({"deployment_id": dep, "day": sc.day, "aseq": sc.aseq,
                              "packages": [{"ecosystem": e, "package": p, "version": v}
                                           for e, p, v in sc.items]})
        scans.sort(key=lambda x: x["aseq"])
        advisories = []
        for a in self.adv.values():
            advisories.append({
                "advisory_id": a["advisory_id"], "ecosystem": a["ecosystem"],
                "package": a["package"], "ranges": a["ranges"], "severity": a["severity"],
                "likelihood": a["likelihood"], "published_day": a["published_day"],
                "exploited_day": a["exploited_day"], "amended_day": a["amended_day"],
                "withdrawn_day": a["withdrawn_day"], "exploit_aseq": a["ex_aseq"],
                "withdrawn": None if a["wd"] is None else {"day": a["wd"][0], "aseq": a["wd"][1]},
                "revisions": [{"day": d, "aseq": q, "ranges": rg, "severity": sv}
                              for d, q, _rt, sv, rg in a["revs"]]})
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
                 "packages": [{"ecosystem": e, "package": p, "version": v}
                              for (e, p), v in sorted(d["packages"].items())],
                 "last_scan_day": d["last_scan_day"]}
                for d in (self.dep[i] for i in self.dep_order)],
            "scans": scans,
            "changes": self.changes,
            "releases": self.releases,
            "yanks": self.yanks,
            "freezes": self.freeze_log,
            "advisories": advisories,
            "acceptances": self.acc_log,
            "plans": list(self.plans.values()),
            "highest_day": self.highest,
            "history_from": self.history_from,
            "known_from": self.known_from,
            "scan_floor": self.scan_floor,
            "aseq": self.aseq,
            "raises": [list(r) for r in self.raises],
            "idempotency": [{"caller": c, "key": k, "path": v[0], "body": v[1],
                             "status": v[2], "response": v[3]}
                            for (c, k), v in self.idem.items()],
        }
        doc["checksum"] = hashlib.sha256(canon(doc).encode()).hexdigest()
        return doc

    @classmethod
    def from_doc(cls, doc):
        """Rebuild a State from an export document of stage 1 to 4. Raises on anything that
        this service (or an earlier stage's service) did not produce."""
        if not isinstance(doc, dict) or doc.get("format") != EXPORT_FORMAT \
                or doc.get("version") not in READABLE_VERSIONS:
            raise ValueError("not an export of this service")
        version = doc["version"]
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
                st.tok[t["token"]] = "team:" + t["team_id"]
            if set(st.team_token) != {t["team_id"] for t in reset["teams"]} \
                    or len(st.tok) != 3 + len(st.team_token):
                raise ValueError("credentials do not match the teams")
        st.ever = set(doc["tokens_ever"])
        if not all(isinstance(x, str) for x in st.ever) or not set(st.tok) <= st.ever:
            raise ValueError("bad tokens_ever")
        st.new_tokens = list(doc["new_tokens"])

        def pkg_of(rec):
            e = rec.get("ecosystem", "plain")
            if e not in ECOS or not is_name(rec["package"]):
                raise ValueError("bad package")
            return e, rec["package"]

        for r in doc["releases"]:
            P = pkg_of(r)
            k = parse_version(P[0], r["version"])
            if k is None or (P in st.rel and st.rel[P].find(k) >= 0):
                raise ValueError("bad release")
            check_day(r["day"])
            requires = r.get("requires", [])
            parsed = check_requires(P[0], P[1], requires)
            st.add_release(P, r["version"], k, r["day"], requires, parsed)
        for y in doc.get("yanks", ()):
            P = pkg_of(y)
            rel = st.rel[P]
            i = rel.find(parse_version(P[0], y["version"]))
            if i < 0 or rel.yanked[i]:
                raise ValueError("bad yank")
            rel.yanked[i], rel.yank_day[i] = True, y["day"]
            st.yanks.append({"ecosystem": P[0], "package": P[1], "version": rel.texts[i],
                             "day": y["day"]})
        for d in doc["deployments"]:
            cur = st.dep[d["deployment_id"]]
            if d["team_id"] != cur["team_id"]:
                raise ValueError("deployment team mismatch")
            check_criticality(d["criticality"])
            check_windows(d["windows"])
            cur["criticality"], cur["windows"] = d["criticality"], list(d["windows"])
            cur["wset"] = frozenset(d["windows"])
        if len(doc["deployments"]) != len(st.dep):
            raise ValueError("deployments differ")
        st.changes = list(doc["changes"])
        for c in st.changes:
            hist = st.dep_hist[c["deployment_id"]]
            _, crit, windows = hist[-1]
            hist.append((c["day"], c.get("criticality", crit), c.get("windows", windows)))
        for f in doc.get("freezes", ()):
            check_keys(f, ("deployment_id", "from", "until", "day"))
            st.freezes[f["deployment_id"]].append((f["from"], f["until"]))
            st.freeze_log.append(dict(f))
        st.highest = doc["highest_day"]
        check_day(st.highest)
        # advisories
        for a in doc["advisories"]:
            eco, _ = pkg_of(a)
            aid, P = a["advisory_id"], (eco, a["package"])
            if not is_id(aid) or aid in st.adv:
                raise ValueError("bad advisory")
            check_ranges(eco, a["ranges"])
            if version >= 4:
                for r in a["revisions"]:
                    check_ranges(eco, r["ranges"])
                revs = [(r["day"], r["aseq"], to_rt(eco, r["ranges"]), r["severity"], r["ranges"])
                        for r in a["revisions"]]
                wd = a["withdrawn"]
                wd = None if wd is None else (wd["day"], wd["aseq"])
            else:
                rt0 = to_rt(eco, a["ranges"])
                revs = [(a["published_day"], 0, rt0, a["severity"], a["ranges"])]
                wd = None
            cev = [((d, q), (rt, sv)) for d, q, rt, sv, _rg in revs]
            if wd is not None:
                cev.append((wd, None))
            rec = {"advisory_id": aid, "ecosystem": eco, "package": a["package"],
                   "ranges": a["ranges"], "severity": a["severity"],
                   "likelihood": a["likelihood"], "published_day": a["published_day"],
                   "exploited_day": a["exploited_day"],
                   "amended_day": a.get("amended_day"), "withdrawn_day": a.get("withdrawn_day"),
                   "ex_aseq": (a.get("exploit_aseq") if version >= 4 else
                               (0 if a["exploited_day"] is not None else None)),
                   "wd": wd, "revs": revs, "cev": cev}
            st.adv[aid] = rec
            st.adv_rt[aid] = revs[-1][2]
            st.adv_by_pkg.setdefault(P, []).append(aid)
        # scans, in the order they were accepted
        scans = doc["scans"]
        for n, sc in enumerate(scans):
            dep = sc["deployment_id"]
            items = tuple(sorted((*pkg_of(p), p["version"]) for p in sc["packages"]))
            for e, p, v in items:
                if parse_version(e, v) is None:
                    raise ValueError("bad package")
            check_day(sc["day"])
            rec = ScanRec(dep, sc["day"], sc["aseq"] if version >= 4 else n + 1, items)
            st.add_scan(dep, rec)
        # the rest of the accepted requests' bookkeeping
        if version >= 4:
            st.aseq = doc["aseq"]
            st.raises = [tuple(r) for r in doc["raises"]]
            st.history_from = doc["history_from"]
            st.known_from = doc["known_from"]
            st.scan_floor = doc["scan_floor"]
            for a in doc["acceptances"]:
                st.acc.setdefault((a["deployment_id"], a["advisory_id"]), []).append(
                    (a["from"], a["until"], a["aseq"]))
                st.acc_log.append(dict(a))
        else:
            st.aseq = len(scans) + 1
            st.history_from = doc["history_from"] if version >= 3 else st.highest
            st.known_from = st.highest
            st.scan_floor = st.highest
        check_day(st.history_from, "history_from")
        # late scans of an earlier life: the ones whose day is below an earlier highest day
        if version >= 4:
            aseqs = [q for q, _ in st.raises]
            for sc in sorted((x for sl in st.sc.values() for x in sl), key=lambda x: x.aseq):
                i = bisect.bisect_left(aseqs, sc.aseq)
                if i and sc.day < st.raises[i - 1][1]:
                    st.late_scans.append(sc)
        for dep_id in st.dep_order:
            st.rebuild_dep(dep_id)
        for p in doc["plans"]:
            st.plans[p["day"]] = p
        for i in doc["idempotency"]:
            st.idem[(i["caller"], i["key"])] = (i["path"], i["body"], i["status"], i["response"])
        st.runs_cache = {}
        return st


def to_rt(eco, ranges):
    return [(parse_version(eco, r["introduced"]) if r["introduced"] is not None else None,
             parse_version(eco, r["fixed"]) if r["fixed"] is not None else None)
            for r in ranges]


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

PLAN_OVERRIDE = None       # while the journal is replayed: the plan as it was made


class Raw:
    """A non-JSON response body."""

    def __init__(self, content_type, data):
        self.content_type, self.data = content_type, data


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
                global PLAN_OVERRIDE
                PLAN_OVERRIDE = rec.get("plan")      # a plan is not worked out again
                try:
                    self.execute(rec["c"], rec["m"], rec["p"], {}, rec["k"],
                                 rec["b"].encode("utf-8"))
                except ApiError:
                    pass
                finally:
                    PLAN_OVERRIDE = None

    # -- entry point -----------------------------------------------------------------

    def process(self, method, rawpath, query, auth, key, raw):
        """Returns (status, body or None)."""
        path = unquote(rawpath)
        if len(path) > 1 and path.endswith("/"):
            path = path.rstrip("/")
        try:
            segs = path.split("/")[1:]
            if segs == ["health"]:
                if method != "GET":
                    raise ApiError(405, "method_not_allowed", "method not allowed")
                return 200, {"status": "ok"}
            if segs == ["dashboard"]:
                if method != "GET":
                    raise ApiError(405, "method_not_allowed", "method not allowed")
                return 200, Raw("text/html; charset=utf-8", DASHBOARD.encode())
            if segs and segs[0] == "_test":
                return self.test_endpoint(method, segs, raw)
            caller = self.authenticate(auth, segs, method)
            status, obj, dirty = self.execute(caller, method, path, query, key, raw)
            if dirty:
                rec = {"t": "req", "c": caller, "m": method, "p": path, "k": key,
                       "b": raw.decode("utf-8", "replace")}
                if status == 201 and isinstance(obj, dict) and "plan" in obj:
                    rec["plan"] = obj["plan"]["upgrades"]
                self.journal.append(rec)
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
            try:
                check_reset_body(body)
            except ApiError:
                raise
            except Exception:  # pylint: disable=broad-except
                raise invalid("malformed body")
            self.journal.compact({"t": "reset", "body": body})
            self.st = State.from_reset(body)
            return 204, None
        if name == "export" and method == "GET":
            return 200, self.st.export_doc()
        if name == "import" and method == "POST":
            doc = parse_json(raw, strict=False)
            try:
                st = State.from_doc(doc)
            except (ValueError, KeyError, TypeError, AttributeError, IndexError, ApiError):
                raise invalid("not a document this service produced")
            self.journal.compact({"t": "import", "doc": doc})
            self.st = st
            gc.collect()
            gc.freeze()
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
        try:
            route["validate"](body, args)
        except ApiError:
            raise
        except Exception:  # pylint: disable=broad-except
            raise invalid("malformed body")
        if key is None or not (1 <= len(key) <= 200):
            raise invalid("Idempotency-Key header must be 1 to 200 characters")
        sig, cbody = f"{method} {path}", canon(body)
        known = st.idem.get((caller, key))
        if known is not None:
            if known[0] != sig or known[1] != cbody:
                raise ApiError(409, "idempotency_key_reuse", "key used for another request")
            return known[2], known[3], False
        try:
            late = route.get("late", 0)
            if body["day"] < (max(st.highest - late, st.scan_floor) if late else st.highest):
                raise ApiError(409, "stale_time", "day is lower than the lowest day accepted")
            st.cur_aseq = st.aseq + 1
            status, obj = route["run"](st, caller, args, body, None)
            if status in (200, 201):
                st.ver += 1
                st.aseq = st.cur_aseq
                if body["day"] > st.highest:
                    st.highest = body["day"]
                    st.raises.append((st.aseq, st.highest))
        except ApiError as e:
            status, obj = e.status, e.body()
        st.idem[(caller, key)] = (sig, cbody, status, obj)
        return status, obj, True


def parse_json(raw, strict=True):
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
        return json.loads(raw.decode("utf-8"), object_pairs_hook=no_dups if strict else None,
                          parse_constant=no_const)
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise invalid("malformed body")


# --------------------------------------------------------------------------- routes

def deployment_obj(d):
    return {"deployment_id": d["deployment_id"], "team_id": d["team_id"],
            "criticality": d["criticality"], "windows": d["windows"],
            "packages": [{"ecosystem": e, "package": p, "version": v}
                         for (e, p), v in sorted(d["packages"].items())],
            "last_scan_day": d["last_scan_day"]}


def advisory_obj(a):
    return {"advisory_id": a["advisory_id"], "ecosystem": a["ecosystem"],
            "package": a["package"], "ranges": a["ranges"], "severity": a["severity"],
            "likelihood": a["likelihood"], "published_day": a["published_day"],
            "exploited_day": a["exploited_day"], "amended_day": a["amended_day"],
            "withdrawn_day": a["withdrawn_day"]}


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

def check_requires(eco, pkg, req):
    """Validate a release's `requires`; returns [(package name, lo key, hi key)]."""
    if not isinstance(req, list) or len(req) > 10:
        raise invalid("requires must be a list of at most 10 requirements")
    names, parsed = set(), []
    for r in req:
        check_keys(r, ("package", "range"), what="requirement")
        name = r["package"]
        if not is_name(name) or name == pkg or name in names:
            raise invalid("a requirement names another package, once")
        names.add(name)
        rg = r["range"]
        check_keys(rg, ("introduced", "fixed"), what="range")
        lo = hi = None
        if rg["introduced"] is not None:
            lo = check_version(eco, rg["introduced"], "introduced version")
        if rg["fixed"] is not None:
            hi = check_version(eco, rg["fixed"], "fixed version")
        if lo is not None and hi is not None and not lo < hi:
            raise invalid("introduced must be older than fixed")
        parsed.append((name, lo, hi))
    return parsed


def v_release(b, args=None):
    check_keys(b, ("package", "version", "day"), ("ecosystem", "requires"))
    eco = eco_of(b)
    if not is_name(b["package"]):
        raise invalid("bad package name")
    check_version(eco, b["version"])
    check_day(b["day"])
    if "requires" in b:
        check_requires(eco, b["package"], b["requires"])


def v_yank(b, args=None):
    check_keys(b, ("package", "version", "day"), ("ecosystem",))
    eco = eco_of(b)
    if not is_name(b["package"]):
        raise invalid("bad package name")
    check_version(eco, b["version"])
    check_day(b["day"])


def run_release(st, caller, args, b, _):
    P = (b.get("ecosystem", "plain"), b["package"])
    key = parse_version(P[0], b["version"])
    rel = st.rel.get(P)
    if rel is not None and rel.find(key) >= 0:
        raise ApiError(409, "already_released", "package and version already released")
    requires = [{"package": r["package"],
                 "range": {"introduced": r["range"]["introduced"], "fixed": r["range"]["fixed"]}}
                for r in b.get("requires", [])]
    parsed = check_requires(P[0], P[1], requires)
    st.add_release(P, b["version"], key, b["day"], requires, parsed)
    return 201, {"release": {"ecosystem": P[0], "package": P[1], "version": b["version"],
                             "day": b["day"], "requires": requires}}


# -- yanks

def run_yank(st, caller, args, b, _):
    P = (b.get("ecosystem", "plain"), b["package"])
    rel = st.rel.get(P)
    i = rel.find(parse_version(P[0], b["version"])) if rel is not None else -1
    if i < 0:
        raise ApiError(409, "unknown_release", "that version has not been released")
    if rel.yanked[i]:
        raise ApiError(409, "already_yanked", "that release is already yanked")
    rel.yanked[i], rel.yank_day[i] = True, b["day"]
    st.pepoch[P] = st.pepoch.get(P, 0) + 1
    out = {"ecosystem": P[0], "package": P[1], "version": rel.texts[i], "day": b["day"]}
    st.yanks.append(dict(out))
    return 200, {"yank": out}


# -- advisories

def check_ranges(eco, rs):
    if not isinstance(rs, list) or not 1 <= len(rs) <= 10:
        raise invalid("ranges must hold 1 to 10 ranges")
    for r in rs:
        check_keys(r, ("introduced", "fixed"), what="range")
        ks = {}
        for k in ("introduced", "fixed"):
            if r[k] is not None:
                ks[k] = check_version(eco, r[k], f"{k} version")
        if len(ks) == 2 and not ks["introduced"] < ks["fixed"]:
            raise invalid("introduced must be older than fixed")


def v_advisory(b, args=None):
    check_keys(b, ("advisory_id", "package", "ranges", "severity", "likelihood", "day"),
               ("ecosystem",))
    eco = eco_of(b)
    if not is_id(b["advisory_id"]):
        raise invalid("bad advisory_id")
    if not is_name(b["package"]):
        raise invalid("bad package name")
    check_ranges(eco, b["ranges"])
    if not is_int(b["severity"]) or not 0 <= b["severity"] <= 100:
        raise invalid("severity must be an integer from 0 to 100")
    if not is_int(b["likelihood"]) or not 0 <= b["likelihood"] <= 1000:
        raise invalid("likelihood must be an integer from 0 to 1000")
    check_day(b["day"])


def new_advisory_record(aid, eco, package, ranges, severity, likelihood, day, aseq):
    rt = to_rt(eco, ranges)
    return {"advisory_id": aid, "ecosystem": eco, "package": package, "ranges": ranges,
            "severity": severity, "likelihood": likelihood, "published_day": day,
            "exploited_day": None, "amended_day": None, "withdrawn_day": None,
            "ex_aseq": None, "wd": None, "revs": [(day, aseq, rt, severity, ranges)],
            "cev": [((day, aseq), (rt, severity))]}


def run_advisory(st, caller, args, b, _):
    if b["advisory_id"] in st.adv:
        raise ApiError(409, "already_exists", "advisory already exists")
    aid, eco = b["advisory_id"], b.get("ecosystem", "plain")
    P = (eco, b["package"])
    adv = new_advisory_record(
        aid, eco, b["package"],
        [{"introduced": r["introduced"], "fixed": r["fixed"]} for r in b["ranges"]],
        b["severity"], b["likelihood"], b["day"], st.cur_aseq)
    st.adv[aid] = adv
    st.pepoch[P] = st.pepoch.get(P, 0) + 1
    st.adv_rt[aid] = adv["revs"][0][2]
    st.adv_by_pkg.setdefault(P, []).append(aid)
    st.runs_cache.pop(P, None)
    st.advisory_event(aid, b["day"])
    return 201, {"advisory": advisory_obj(adv)}


def v_exploited(b, args=None):
    check_keys(b, ("day",), ("since",))
    check_day(b["day"])
    if "since" in b and (not is_int(b["since"]) or not 0 <= b["since"] <= b["day"]):
        raise invalid("since must be a day from 0 to day")


def run_exploited(st, caller, adv, b, _):
    if adv["wd"] is not None:
        raise ApiError(409, "withdrawn", "the advisory is withdrawn")
    if adv["exploited_day"] is not None:
        raise ApiError(409, "already_exploited", "advisory already flagged")
    since = b.get("since", b["day"])
    if since < adv["published_day"]:
        raise ApiError(409, "before_publication", "since is before the advisory's publication")
    adv["exploited_day"] = since
    adv["ex_aseq"] = st.cur_aseq
    if since < b["day"]:
        st.asof_cache.clear()           # earlier days now show it exploited
    return 200, {"advisory": advisory_obj(adv)}


def v_amend(b, args=None):
    check_keys(b, ("day",), ("ranges", "severity"))
    check_day(b["day"])
    if "ranges" not in b and "severity" not in b:
        raise invalid("an amendment carries ranges or severity")
    if "ranges" in b:
        check_ranges(args["ecosystem"], b["ranges"])
    if "severity" in b and (not is_int(b["severity"]) or not 0 <= b["severity"] <= 100):
        raise invalid("severity must be an integer from 0 to 100")


def run_amend(st, caller, adv, b, _):
    if adv["wd"] is not None:
        raise ApiError(409, "withdrawn", "the advisory is withdrawn")
    aid, eco = adv["advisory_id"], adv["ecosystem"]
    P = (eco, adv["package"])
    if "ranges" in b:
        adv["ranges"] = [{"introduced": r["introduced"], "fixed": r["fixed"]}
                         for r in b["ranges"]]
        st.adv_rt[aid] = to_rt(eco, adv["ranges"])
    if "severity" in b:
        adv["severity"] = b["severity"]
    adv["amended_day"] = b["day"]
    cover = (st.adv_rt[aid], adv["severity"])
    adv["revs"].append((b["day"], st.cur_aseq, *cover, adv["ranges"]))
    adv["cev"].append(((b["day"], st.cur_aseq), cover))
    st.pepoch[P] = st.pepoch.get(P, 0) + 1
    st.runs_cache.pop(P, None)
    st.advisory_event(aid, b["day"])
    return 200, {"advisory": advisory_obj(adv)}


def v_withdraw(b, args=None):
    check_keys(b, ("day",))
    check_day(b["day"])


def run_withdraw(st, caller, adv, b, _):
    if adv["wd"] is not None:
        raise ApiError(409, "withdrawn", "the advisory is already withdrawn")
    aid = adv["advisory_id"]
    P = (adv["ecosystem"], adv["package"])
    adv["wd"] = (b["day"], st.cur_aseq)
    adv["withdrawn_day"] = b["day"]
    adv["cev"].append((adv["wd"], None))
    st.pepoch[P] = st.pepoch.get(P, 0) + 1
    st.runs_cache.pop(P, None)
    st.advisory_event(aid, b["day"])
    return 200, {"advisory": advisory_obj(adv)}


def run_get_advisory(st, caller, adv, query, _):
    return 200, {"advisory": advisory_obj(adv)}


# -- deployments

def v_scan(b, args=None):
    check_keys(b, ("day", "packages"))
    check_day(b["day"])
    if not isinstance(b["packages"], list):
        raise invalid("packages must be a list")
    seen = set()
    for p in b["packages"]:
        check_keys(p, ("package", "version"), ("ecosystem",), what="package entry")
        eco = eco_of(p)
        if not is_name(p["package"]):
            raise invalid("bad package name")
        check_version(eco, p["version"])
        if (eco, p["package"]) in seen:
            raise invalid("package listed twice")
        seen.add((eco, p["package"]))


def snapshot_pairs(pairs):
    return {aid: [[(iv.P, iv.opened, iv.closed) for iv in pr[0]], pr[1] is not None]
            for aid, pr in pairs.items() if pr[0]}


def check_rebuild(st, dep_id):
    """Debugging aid (STAGE4_VERIFY=1): the partial rebuild gives what a full one gives."""
    got = snapshot_pairs(st.pairs[dep_id])
    cur = {a: i.opened for a, i in st.cur[dep_id].items()}
    st.rebuild_dep(dep_id)
    want = snapshot_pairs(st.pairs[dep_id])
    if got != want or cur != {a: i.opened for a, i in st.cur[dep_id].items()}:
        diff = [a for a in set(got) | set(want) if got.get(a) != want.get(a)]
        print("REBUILD MISMATCH", dep_id, diff[:5], flush=True)
        raise AssertionError("partial rebuild differs")


def run_scan(st, caller, d, b, _):
    new = {}
    for p in b["packages"]:
        P = (p.get("ecosystem", "plain"), p["package"])
        rel = st.rel.get(P)
        if rel is None or rel.find(parse_version(P[0], p["version"])) < 0:
            raise ApiError(409, "unknown_release", "package and version are not released")
        new[P] = p["version"]
    dep_id, day = d["deployment_id"], b["day"]
    scan = ScanRec(dep_id, day, st.cur_aseq, tuple((e, p, v) for (e, p), v in sorted(new.items())))
    late = day < st.highest
    last = st.add_scan(dep_id, scan)
    if late or not last:
        st.late_rebuild(dep_id, scan)   # it changes what the deployment ran from its own moment
        if VERIFY:
            check_rebuild(st, dep_id)
        st.late_scans.append(scan)
        st.asof_cache.clear()
    else:
        cur = st.cur[dep_id]
        aids = set(cur)
        for P in scan.pk:
            aids.update(st.adv_by_pkg.get(P, ()))
        for aid in aids:
            adv = st.adv[aid]
            P = (adv["ecosystem"], adv["package"])
            step_pair(aid, P, st.pair_of(dep_id, aid), day, scan.vk.get(P),
                      adv["cev"][-1][1], cur)
    return 200, {"deployment": deployment_obj(d)}


# -- acceptances

def v_accept(b, args=None):
    check_keys(b, ("deployment_id", "advisory_id", "until", "day"))
    if not is_id(b["deployment_id"]) or not is_id(b["advisory_id"]):
        raise invalid("bad id")
    check_day(b["day"])
    check_day(b["until"], "until")
    if b["until"] < b["day"]:
        raise invalid("until must be at least day")


def run_accept(st, caller, args, b, _):
    d = st.dep.get(b["deployment_id"])
    if d is None or (caller.startswith("team:") and d["team_id"] != caller[5:]):
        raise not_found("no such deployment")
    aid = b["advisory_id"]
    if aid not in st.cur[d["deployment_id"]]:
        raise ApiError(409, "not_exposed", "the deployment has no open exposure to it")
    st.acc.setdefault((d["deployment_id"], aid), []).append((b["day"], b["until"], st.cur_aseq))
    st.acc_log.append({"deployment_id": d["deployment_id"], "advisory_id": aid,
                       "from": b["day"], "until": b["until"], "aseq": st.cur_aseq})
    d["stamp"] += 1
    return 201, {"acceptance": {"deployment_id": d["deployment_id"], "advisory_id": aid,
                                "from": b["day"], "until": b["until"]}}


def v_change(b, args=None):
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
    d["stamp"] += 1
    st.dep_hist[d["deployment_id"]].append((b["day"], d["criticality"], list(d["windows"])))
    return 200, {"deployment": deployment_obj(d)}


def query_params(query, allowed):
    params = {}
    for k, v in query:
        if k in allowed:
            if k in params:
                raise invalid(f"{k} given twice")
            params[k] = v
    return params


def parse_as_of(st, params):
    """The day of an as_of parameter, None without one; 422 unless a day the service can read."""
    if "as_of" not in params:
        return None
    raw = params["as_of"]
    if not UINT_RE.fullmatch(raw):
        raise invalid("as_of must be a day")
    t = int(raw)
    if t > st.highest or t < st.history_from:
        raise invalid("as_of must be a day from the first readable day to the highest accepted day")
    return t


def deployment_obj_at(st, d, t):
    crit, windows = st.setting_at(d["deployment_id"], t)
    packages, day = st.packages_at(d["deployment_id"], t)
    return {"deployment_id": d["deployment_id"], "team_id": d["team_id"],
            "criticality": crit, "windows": windows,
            "packages": [{"ecosystem": e, "package": p, "version": v}
                         for (e, p), v in sorted(packages.items())],
            "last_scan_day": day}


def run_get_deployment(st, caller, d, query, _):
    t = parse_as_of(st, query_params(query, ("as_of",)))
    if t is None:
        return 200, {"deployment": deployment_obj(d)}
    return 200, {"deployment": deployment_obj_at(st, d, t)}


# -- freezes

def v_freeze(b, args=None):
    check_keys(b, ("deployment_id", "from", "until", "day"))
    if not is_id(b["deployment_id"]):
        raise invalid("bad deployment_id")
    check_day(b["day"])
    check_day(b["from"], "from")
    check_day(b["until"], "until")
    if b["from"] < b["day"]:
        raise invalid("from must be at least day")
    if b["until"] < b["from"]:
        raise invalid("until must be at least from")


def run_freeze(st, caller, args, b, _):
    d = st.dep.get(b["deployment_id"])
    if d is None or (caller.startswith("team:") and d["team_id"] != caller[5:]):
        raise not_found("no such deployment")
    st.freezes[b["deployment_id"]].append((b["from"], b["until"]))
    out = {"deployment_id": b["deployment_id"], "from": b["from"], "until": b["until"],
           "day": b["day"]}
    st.freeze_log.append(dict(out))
    return 201, {"freeze": out}


# -- tokens

def v_token(b, args=None):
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

def accepted_until(st, dep_id, aid, r):
    """The highest `until` among the acceptances that cover day r, or None."""
    best = None
    for f, u, _ in st.acc.get((dep_id, aid), ()):
        if f <= r <= u and (best is None or u > best):
            best = u
    return best


def expo_obj(dep_id, aid, P, version, opened, fix_by, exploited, overdue, via, accepted):
    return {"deployment_id": dep_id, "advisory_id": aid, "ecosystem": P[0],
            "package": P[1], "version": version, "via": via,
            "opened_day": opened, "fix_by": fix_by,
            "exploited": exploited, "overdue": overdue, "accepted_until": accepted}


def filtered_pairs(st, dep_id, cut):
    """A deployment's pairs worked out from the scans accepted before request `cut` only:
    (pairs, those scans, their days)."""
    scans = [x for x in st.sc[dep_id] if x.aseq < cut]
    key = (dep_id, len(scans))
    got = st.known_cache.get(key)
    if got is not None:
        return got
    runs = scan_runs(scans)
    aids = set()
    for P in runs:
        aids.update(st.adv_by_pkg.get(P, ()))
    pairs = {}
    for aid in aids:
        pr = replay_pair(st, aid, runs)
        if pr[0]:
            pairs[aid] = pr
    got = (pairs, scans, [x.day for x in scans])
    if len(st.known_cache) >= 64:
        st.known_cache.pop(next(iter(st.known_cache)))
    st.known_cache[key] = got
    return got


def special_pairs(st, t, cut):
    """For the view of day t as known before the request numbered `cut`: the deployments
    whose exposures differ from the plain view of day t because of scans dated up to t that
    were accepted only later (late scans), as {deployment: (pairs, scans, days)}."""
    return {dep_id: filtered_pairs(st, dep_id, cut)
            for dep_id in {x.dep for x in st.late_scans if x.aseq >= cut and x.day <= t}}


def exposure_rows(st, dep_id, t, cut=None, special=None):
    """The exposures of a deployment in advisory order, now (t None) or as they stood at the
    end of day t (as known before request `cut`): (advisory id, package, version, scan,
    opened, fix_by, exploited, overdue, accepted_until, severity)."""
    r = st.highest if t is None else t
    if t is None:
        cur = st.cur[dep_id]
        if not cur:
            return
        sc = st.sc[dep_id]
        scan = sc[-1]
        items = [(aid, cur[aid]) for aid in sorted(cur)]
    else:
        sp = special.get(dep_id) if special else None
        pairs = sp[0] if sp is not None else st.pairs[dep_id]
        if sp is not None:
            i = bisect.bisect_right(sp[2], t)
            scan = sp[1][i - 1] if i else None
        else:
            scan = st.last_scan_at(dep_id, t)
        items = []
        for aid in st.sorted_aids(dep_id, pairs if sp is not None else None):
            for iv in reversed(pairs[aid][0]):
                if iv.opened <= t:
                    if iv.closed is None or iv.closed > t:
                        items.append((aid, iv))
                    break
    for aid, iv in items:
        adv = st.adv[aid]
        sev = sev_on(adv, r)
        fix_by = iv.opened + severity_days(sev)
        acc = accepted_until(st, dep_id, aid, r)
        ed = adv["exploited_day"]
        if cut is not None and ed is not None and adv["ex_aseq"] >= cut:
            ed = None
        yield (aid, iv.P, scan.pk[iv.P], scan, iv.opened, fix_by, ed is not None and ed <= r,
               r > fix_by and acc is None, acc, sev)


def fleet_summary(st, t, cut=None):
    """The summary of day t (as known before request `cut`). A day before the highest
    accepted one can no longer change unless a late scan or a late exploit flag comes; a view
    of what was known never changes."""
    cache = st.asof_cache if cut is None else st.kview_cache
    ckey = t if cut is None else (t, cut)
    got = cache.get(ckey)
    if got is not None and (cut is not None or t < got[1] or got[0] == st.ver):
        return got[2]
    special = special_pairs(st, t, cut) if cut is not None else None
    n = overdue = exploited = risk = 0
    for dep_id in st.dep_order:
        crit = st.setting_at(dep_id, t)[0]
        for _aid, _P, _text, _scan, _opened, fix_by, flag, late, acc, sev in                 exposure_rows(st, dep_id, t, cut, special):
            n += 1
            overdue += late
            exploited += flag
            if acc is None:
                risk += crit * sev * (10 if flag else 1) * (5 if t > fix_by else 1)
    summary = {"day": t, "open_exposures": n, "overdue": overdue,
               "exploited_open": exploited, "risk": risk}
    if len(cache) >= 8:
        cache.pop(next(iter(cache)))
    cache[ckey] = (st.ver, st.highest, summary)
    return summary


def parse_known(st, params, t):
    """The `cut` of a `known` parameter: the sequence number from which requests are left out
    of the view (None: all of them are in). 422 unless it names a day the service can read."""
    if "known" not in params:
        return None, False
    if t is None:
        raise invalid("known needs as_of")
    raw = params["known"]
    if not UINT_RE.fullmatch(raw):
        raise invalid("known must be a day")
    k = int(raw)
    if k < t or k > st.highest or k < st.known_from:
        raise invalid("known must be a day from as_of to the highest accepted day")
    return st.cut_for(k), True


def run_list_exposures(st, caller, args, query, _):
    params = query_params(query, ("deployment_id", "limit", "after", "ecosystem", "as_of",
                                  "known"))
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
    eco = params.get("ecosystem")
    if eco is not None and eco not in ECOS:
        raise invalid("ecosystem must be plain, wren, heron or crane")
    t = parse_as_of(st, params)
    cut, _known = parse_known(st, params, t)
    special = special_pairs(st, t, cut) if cut is not None else None
    order = [only] if only is not None else st.dep_order
    start = bisect.bisect_left(order, after[0]) if after else 0
    out, more = [], False
    for dep_id in order[start:]:
        if team is not None and st.dep[dep_id]["team_id"] != team:
            continue
        for aid, P, text, scan, opened, fix_by, flag, late, acc, _sev in \
                exposure_rows(st, dep_id, t, cut, special):
            if after is not None and (dep_id, aid) <= after:
                continue
            if eco is not None and P[0] != eco:
                continue
            if len(out) == limit:
                more = True
                break
            out.append(expo_obj(dep_id, aid, P, text, opened, fix_by, flag, late,
                                scan.via(st).get(P, []), acc))
        if more:
            break
    return 200, {"exposures": out, "has_more": more}


def run_summary(st, caller, args, query, _):
    params = query_params(query, ("as_of", "known"))
    t = parse_as_of(st, params)
    cut, _known = parse_known(st, params, t)
    if t is not None:
        return 200, dict(fleet_summary(st, t, cut))
    day = st.highest
    n = overdue = exploited = risk = 0
    for dep_id in st.dep_order:
        crit = st.dep[dep_id]["criticality"]
        for aid, P, text, scan, opened, fix_by, flag, late, acc, sev in \
                exposure_rows(st, dep_id, None):
            n += 1
            overdue += late
            exploited += flag
            if acc is None:
                risk += crit * sev * (10 if flag else 1) * (5 if day > fix_by else 1)
    return 200, {"day": day, "open_exposures": n, "overdue": overdue,
                 "exploited_open": exploited, "risk": risk}


# -- plans

def v_plan(b, args=None):
    check_keys(b, ("day", "slots"))
    check_day(b["day"])
    if not is_int(b["slots"]) or not 0 <= b["slots"] <= 1000:
        raise invalid("slots must be an integer from 0 to 1000")


def next_window_gap(wset, day):
    for k in range(1, 8):
        if (day + k) % 7 in wset:
            return k
    return 7


class DepPlan:
    """What the planner knows about one deployment on the plan's day."""

    def __init__(self, st, d, ex, day, pl):
        self.st, self.d, self.day, self.pl = st, d, day, pl
        self.id = d["deployment_id"]
        self.crit = d["criticality"]
        self.gap = next_window_gap(d["wset"], day) ** GAP_POW
        self.by = {}                    # package -> {advisory id: exposure record}
        self.acc = {}                   # package -> advisory ids whose exposure is accepted today
        for aid, iv in ex.items():
            P = iv.P
            if accepted_until(st, self.id, aid, day) is not None:
                self.acc.setdefault(P, set()).add(aid)
                continue
            fix_by = iv.opened + severity_days(sev_on(st.adv[aid], day))
            self.by.setdefault(P, {})[aid] = [P, d["packages"].get(P), iv.opened, fix_by]
        self.wcur, self.wtot = {}, {}   # filled when a package's values are first needed
        self.run = {}                   # package -> (release index, version key)
        self.inc = {}                   # package -> {holder: (lo, hi)} as the plan leaves it
        for P, v in d["packages"].items():
            key = parse_version(P[0], v)
            self.run[P] = (st.rel[P].find(key), key)
        for P, (idx, _) in self.run.items():
            for name, lo, hi in st.rel[P].reqs[idx][1]:
                T = (P[0], name)
                if T in self.run:
                    self.inc.setdefault(T, {})[P] = (lo, hi)
        self.moved = {}                 # package -> release index, upgrades already in the plan
        self.truncated = False          # the last search was cut short before it found a set
        self.rnet = {}
        self.version = 0                # how many sets have been added for this deployment
        self._newer = {}

    def newer(self, P):
        got = self._newer.get(P)
        if got is None:
            rel = self.st.rel[P]
            got = [i for i in range(len(rel.keys) - 1, self.run[P][0], -1) if not rel.yanked[i]]
            self._newer[P] = got
        return got

    def net(self, P, idx, run=None):
        """Weight removed (minus weight opened) by moving P to release idx."""
        if run is None:
            run = self.pl.run_of(P, idx)
        got = self.rnet.get((P, run))
        if got is None:
            prof = self.pl.runs(P)[0][run][0]
            cur = self.wcur.get(P)
            if cur is None:
                st = self.st
                cur = self.wcur[P] = {aid: st.weight(self.crit, st.adv[aid], rec[3], self.day)
                                      for aid, rec in self.by.get(P, {}).items()}
                self.wtot[P] = sum(cur.values())
            resid = 0
            accepted = self.acc.get(P, ())
            for aid in prof:
                if aid in cur:
                    resid += cur[aid]
                elif aid not in accepted:
                    resid += self.st.weight(self.crit, self.st.adv[aid], self.day, self.day)
            got = self.rnet[(P, run)] = self.wtot.get(P, 0) - resid
        return got

    def apply(self, P, idx):
        """Add the upgrade of P to release idx to this deployment's plan."""
        rel = self.st.rel
        for name, _, _ in rel[P].reqs[self.run[P][0]][1]:
            holders = self.inc.get((P[0], name))
            if holders:
                holders.pop(P, None)
        self.moved[P] = idx
        for name, lo, hi in rel[P].reqs[idx][1]:
            T = (P[0], name)
            if T in self.run:
                self.inc.setdefault(T, {})[P] = (lo, hi)

    def problem(self, chosen):
        """The first requirement left broken once `chosen` joins the plan's upgrades of this
        deployment: (holder, required package, lo, hi), or None. The plan so far leaves every
        requirement holding, so only requirements of or on a chosen package can break."""
        rel = self.st.rel
        moved, run = self.moved, self.run
        for P, idx in chosen.items():
            rp = rel[P]
            for name, lo, hi in rp.reqs[idx][1]:
                T = (P[0], name)
                j = chosen.get(T)
                if j is None:
                    j = moved.get(T)
                if j is not None:
                    v = rel[T].keys[j]
                else:
                    r = run.get(T)
                    v = r[1] if r else None
                if v is None or (lo is not None and v < lo) or (hi is not None and v >= hi):
                    return P, T, lo, hi
            holders = self.inc.get(P)
            if holders:
                v = rp.keys[idx]
                for h, (lo, hi) in holders.items():
                    if h not in chosen and ((lo is not None and v < lo)
                                            or (hi is not None and v >= hi)):
                        return h, P, lo, hi
        return None

    def valid(self, items):
        """Whether a set found earlier still fits the deployment's plan as it is now."""
        chosen = dict(items)
        for P in chosen:
            if P in self.moved:
                return False
        return self.problem(chosen) is None

    def candidates(self, X, remaining, only_adv=None, keep=None, exhaustive=False, cap=None):
        """Sets of upgrades of this deployment that close an exposure of X, which rule 3
        allows to join the plan together and whose cost fits `remaining` slots: the best few,
        as [(value, ((package, release index), ...))], and the packages the search met.
        Upgrades of X alone come first; only when none fits is the search widened to sets that
        mend broken requirements, and then it is exhaustive until a first set is found."""
        pl = self.pl
        rel = self.st.rel[X]
        r0 = self.run[X][0]
        cur = self.by[X]
        runs = pl.runs(X)[0]
        found = []                      # (set as a dict, its value or None)
        touched = {X}
        free = not self.inc.get(X)
        reqs, yanked, bundles = rel.reqs, rel.yanked, pl.bundles
        plain = X[0] == "plain"
        ckey = (X, r0, frozenset(cur))  # the exposures on X that count today
        closing = pl.closing.get(ckey) if only_adv is None else None
        if closing is None:
            closing = []                # (run, release indices newest first) of the runs that close
            for r in range(len(runs) - 1, -1, -1):
                prof, start, end = runs[r]
                if end <= r0:
                    break
                if only_adv is None:
                    if prof.issuperset(cur):
                        continue
                elif only_adv not in cur or only_adv in prof:
                    continue
                closing.append((r, range(end, max(start, r0 + 1) - 1, -1)))
            if only_adv is None:
                pl.closing[ckey] = closing
        singles_first = pl.fast or exhaustive or cap is not None or pl.late()
        search = None
        lo_in = hi_in = None            # what the holders that require X accept, together
        for h_lo, h_hi in (self.inc.get(X) or {}).values():
            if h_lo is not None and (lo_in is None or h_lo > lo_in):
                lo_in = h_lo
            if h_hi is not None and (hi_in is None or h_hi < hi_in):
                hi_in = h_hi
        keys = rel.keys
        moved, run = self.moved, self.run
        if TOUCH_BLOCKERS and (lo_in is not None or hi_in is not None):
            touched.update(self.inc[X])     # what they accept decides which releases are tried
        a_idx = bisect.bisect_left(keys, lo_in) if lo_in is not None else 0
        b_idx = bisect.bisect_left(keys, hi_in) if hi_in is not None else len(keys)
        def singles():
            """Upgrades of X alone: the newest release of each closing run that fits."""
            for r, idxs in closing:
                for i in range(min(idxs.start, b_idx - 1), max(idxs.stop + 1, a_idx) - 1, -1):
                    if yanked[i]:
                        continue
                    if (1 if plain or (X, i) not in bundles else 0) > remaining:
                        continue
                    ok = True
                    v = keys[i]
                    if (lo_in is not None and v < lo_in) or (hi_in is not None and v >= hi_in):
                        ok = False
                        if TOUCH_BLOCKERS:
                            touched.update(self.inc[X])
                    else:
                        for name, lo, hi in reqs[i][1]:
                            T = (X[0], name)
                            j = moved.get(T)
                            if j is not None:
                                tv = self.st.rel[T].keys[j]
                            else:
                                rr = run.get(T)
                                tv = rr[1] if rr else None
                            if tv is None or (lo is not None and tv < lo) or (hi is not None and tv >= hi):
                                ok = False
                                if TOUCH_BLOCKERS:
                                    touched.add(T)
                                break
                    if ok:
                        found.append(({X: i}, self.net(X, i, r)))
                        break
                if len(found) >= (pl.keep_fast if pl.fast else pl.enough):
                    break
        if singles_first:
            singles()
        if not found:
            search = {"found": found, "seen": set(), "touched": touched, "nodes": 0,
                      "at": None, "remaining": remaining,
                      "cap": 200000 if exhaustive else (cap if cap is not None else
                                                        0 if pl.late() else pl.cheap_nodes),
                      "exh": exhaustive or cap is not None,
                      "halt": False}
            # sets with the fewest upgrades first: deepen the limit until some set is found
            for size in (range(1, 64) if singles_first else (64,)):
                search["maxsize"], search["cut"], search["seen"] = size, False, set()
                for r, idxs in closing:
                    if self.stop(search):
                        break
                    for i in idxs:
                        if yanked[i]:
                            continue
                        if free and not reqs[i][1]:
                            # nothing requires or is required: this upgrade alone is a valid set
                            if (1 if plain or (X, i) not in bundles else 0) <= remaining:
                                found.append(({X: i}, self.net(X, i, r)))
                                if search["at"] is None:
                                    search["at"] = search["nodes"]
                                break
                            continue
                        before = len(found)
                        self.rec(search, {X: i}, 1 if plain or (X, i) not in bundles else 0)
                        # versions of one run close the same exposures; one upgrade alone is
                        # the smallest set, so the rest of the run adds only a choice of release
                        if any(len(c[0]) == 1 for c in found[before:]) or self.stop(search):
                            break
                if found or not search["cut"] or self.stop(search):
                    break
        if not found and not singles_first:
            singles()                   # the bounded search missed what a plain upgrade does
        pl.work += 1 + (search["nodes"] if search is not None else 0)
        self.truncated = bool(not found and search is not None and search["halt"])
        scored = []
        for chosen, v in found:
            if v is None:
                v = sum(self.net(P, idx) for P, idx in chosen.items())
            sv = v * self.gap if v > 0 else v
            scored.append((-sv, len(chosen), tuple(sorted(chosen.items()))))
        scored.sort()
        return [(-nsv, items) for nsv, _, items in scored[:keep or (pl.keep_fast if pl.fast else pl.keep)]], touched

    def stop(self, sr):
        """Whether the search has used what it was allowed: before a first set is found the
        node cap (or, for an exhaustive search, the time left); after it a few more nodes."""
        if sr["halt"]:
            return True
        pl, n = self.pl, sr["nodes"]
        if sr["at"] is None:
            if n > sr["cap"] or (sr["exh"] and not n & 255 and pl.emergency()):
                sr["halt"] = True
        elif n - sr["at"] > pl.extra_nodes or len(sr["found"]) >= pl.enough:
            sr["halt"] = True
        return sr["halt"]

    def rec(self, sr, chosen, cost):
        """Depth-first search for the sets that mend every broken requirement; `cost` is what
        the upgrades of `chosen` add to the plan's slots."""
        if self.stop(sr):
            return
        key = frozenset(chosen.items())
        seen = sr["seen"]
        if key in seen:
            return
        seen.add(key)
        sr["nodes"] += 1
        if cost > sr["remaining"]:
            return
        prob = self.problem(chosen)
        if prob is None:
            sr["found"].append((dict(chosen), None))
            if sr["at"] is None:
                sr["at"] = sr["nodes"]
            return
        holder, T, lo, hi = prob
        touched = sr["touched"]
        touched.add(holder)
        touched.add(T)
        if len(chosen) >= sr["maxsize"]:
            sr["cut"] = True
            return
        run, moved = self.run, self.moved
        bundles = self.pl.bundles
        if T in run and T not in moved and T not in chosen:
            trel = self.st.rel[T]
            keys = trel.keys
            plain = T[0] == "plain"
            for i in self.newer(T):
                v = keys[i]
                if (lo is None or v >= lo) and (hi is None or v < hi):
                    chosen[T] = i
                    self.rec(sr, chosen, cost + (1 if plain or (T, i) not in bundles else 0))
                    del chosen[T]
        if holder not in moved and holder not in chosen:
            plain = holder[0] == "plain"
            for i in self.newer(holder):
                chosen[holder] = i
                self.rec(sr, chosen, cost + (1 if plain or (holder, i) not in bundles else 0))
                del chosen[holder]


class Planner:
    keep = 3
    keep_fast = int(os.environ.get("PLAN_KEEP_FAST", "1"))
    cheap_nodes = int(os.environ.get("PLAN_CHEAP", "60"))
    mid_nodes = int(os.environ.get("PLAN_MID", "600"))       # nodes per pair of the first look
    quality_work = int(os.environ.get("PLAN_QUALITY_WORK", "3000"))   # units of the best-order search
    hard_work = int(os.environ.get("PLAN_HARD_WORK", "250000"))       # units before no repair search starts
    search_work = int(os.environ.get("PLAN_SEARCH_WORK", "150000"))  # units for the rule-4 completion
    stop_after = float(os.environ.get("PLAN_STOP_AFTER", "0.7"))      # emergency wall seconds
    budget = float(os.environ.get("PLAN_BUDGET", "0.1"))    # seconds of CPU for the best sets
    extra_nodes = int(os.environ.get("PLAN_EXTRA", "10"))
    enough = int(os.environ.get("PLAN_ENOUGH", "3"))

    def __init__(self, st, day, slots):
        self.st, self.day, self.slots = st, day, slots
        self.used = 0
        self.bundles = set()
        self.pc = {}
        self.closing = {}
        self.started = time.monotonic()
        self.work = 0                   # pairs looked at plus nodes searched: the plan's budget
        self.starved = False            # a search was skipped for want of budget
        self.fast = False               # set when the search for the best sets is out of time
        self.deps = {}
        for dep_id in st.dep_order:
            d = st.dep[dep_id]
            ex = st.cur[dep_id]
            if not ex or day % 7 not in d["wset"] or st.is_frozen(dep_id, day):
                continue
            dp = DepPlan(st, d, ex, day, self)
            if dp.by:                   # an exposure accepted today does not count
                self.deps[dep_id] = dp

    def emergency(self):
        """The last resort: wall-clock time nearly gone (not reached in the worlds measured)."""
        return time.monotonic() - self.started > self.stop_after

    def late(self):
        """Out of budget: from here on the search for sets that need repairs is not started."""
        return self.work > self.hard_work or self.emergency()

    def out_of_budget(self):
        return self.work > self.search_work or self.emergency()

    def runs(self, P):
        c = self.pc.get(P)
        if c is None:
            runs = self.st.runs(P)
            c = self.pc[P] = (runs, [r[1] for r in runs])
        return c

    def run_of(self, P, idx):
        return bisect.bisect_right(self.runs(P)[1], idx) - 1

    def marginal(self, items):
        """Slots the upgrades `items` ((package, release index) pairs) add to the plan."""
        if type(items) is tuple and len(items) == 1:
            P, idx = items[0]
            return 1 if P[0] == "plain" or (P, idx) not in self.bundles else 0
        c, seen = 0, set()
        for P, idx in items:
            if P[0] == "plain":
                c += 1
            elif (P, idx) not in self.bundles and (P, idx) not in seen:
                seen.add((P, idx))
                c += 1
        return c

    def rank(self, sv, cost):
        if sv > 0:
            return (0, -sv) if cost == 0 else (1, -sv / cost)
        return (2, -sv / max(cost, 1))

    def plan(self):
        st = self.st
        heap = []
        pending = set()
        by_dep = {}                     # deployment -> its pending pairs
        for dep_id, dp in self.deps.items():
            for X in dp.by:
                pending.add((dep_id, X))
                by_dep.setdefault(dep_id, set()).add((dep_id, X))
        by_bundle = {}
        gen, touch = {}, {}

        def push(entry):
            dep_id, X, items, sv, ver, g = entry
            heapq.heappush(heap, (self.rank(sv, self.marginal(items)), dep_id, X, items, sv,
                                  ver, g))

        def known_none(pair, table=None):
            e = (table or st.noset).get(pair)
            if e is None or e[0] != self.deps[pair[0]].d["stamp"] or self.slots - self.used > e[2]                     or e[3] != frozenset(self.deps[pair[0]].by.get(pair[1], ())):
                return False
            pe = st.pepoch
            for P, n in e[1].items():
                if pe.get(P, 0) != n:
                    return False
            return True

        def compute(dep_id, X, exhaustive=False, cap=None, final=False):
            if not self.fast and self.work > self.quality_work:
                self.fast = True
            if not final and (exhaustive or cap is not None) and self.out_of_budget():
                self.starved = True         # out of budget: what is known has to do
                return 0
            dp = self.deps[dep_id]
            g = gen[(dep_id, X)] = gen.get((dep_id, X), 0) + 1
            remaining = self.slots - self.used
            pair = (dep_id, X)
            if exhaustive:
                # searched without a slot limit: "no set exists at all" then holds for any plan
                found, touch[pair] = dp.candidates(X, 10 ** 9, exhaustive=True)
                if not found and not dp.moved and not dp.truncated:
                    st.noset[pair] = (dp.d["stamp"], {P: st.pepoch.get(P, 0) for P in touch[pair]},
                                      10 ** 9, frozenset(dp.by.get(X, ())))
                fit = [f for f in found if self.marginal(f[1]) <= remaining]
                if found and not fit:
                    found, more = dp.candidates(X, remaining, exhaustive=True)
                    touch[pair] = touch[pair] | more
                else:
                    found = fit
            else:
                found, touch[pair] = dp.candidates(X, remaining, cap=cap)
                if cap is not None and cap > 0 and not found and not dp.moved:
                    st.midnone[pair] = (dp.d["stamp"], {P: st.pepoch.get(P, 0) for P in touch[pair]},
                                        remaining, frozenset(dp.by.get(X, ())))
            for sv, items in found:
                entry = (dep_id, X, items, sv, dp.version, g)
                for P, idx in items:
                    if P[0] != "plain":
                        by_bundle.setdefault((P, idx), []).append(entry)
                push(entry)
            return len(found)

        applied = 0
        t_a = time.process_time()
        for dep_id, X in sorted(pending):
            if known_none((dep_id, X)):
                touch[(dep_id, X)] = set(st.noset[(dep_id, X)][1])
                gen[(dep_id, X)] = 0
                continue
            compute(dep_id, X)
        t_b = time.process_time()
        def take(dep_id, dp, items, cost):
            """Put a set into the plan."""
            nonlocal applied
            new_bundles = []
            for P, idx in items:
                dp.apply(P, idx)
                if P[0] != "plain" and (P, idx) not in self.bundles:
                    self.bundles.add((P, idx))
                    new_bundles.append((P, idx))
            dp.version += 1
            applied += 1
            self.used += cost
            moved_now = {P for P, _ in items}
            for P in moved_now:
                pending.discard((dep_id, P))
                by_dep[dep_id].discard((dep_id, P))
            return new_bundles, moved_now

        def bulk():
            """Out of time for the best order: take the sets in the order they were ranked
            once, a few passes (a set that costs nothing once its bundle is in the plan waits
            for a later pass), without re-ranking after every set."""
            entries = sorted(heap)
            heap.clear()
            for _ in range(60):
                later, progress = [], False
                for rk, dep_id, X, items, sv, ver, g in entries:
                    if (dep_id, X) not in pending or gen[(dep_id, X)] != g:
                        continue
                    dp = self.deps[dep_id]
                    if ver != dp.version:
                        if not dp.valid(items):
                            compute(dep_id, X)
                            later.extend(heap)
                            heap.clear()
                            progress = progress or bool(later)
                            continue
                        ver = dp.version
                    cost = self.marginal(items)
                    remaining = self.slots - self.used
                    if cost > remaining or (sv <= 0 and remaining == 0):
                        if remaining > 0 or cost == 0:
                            later.append((rk, dep_id, X, items, sv, ver, g))
                        continue
                    _, moved_now = take(dep_id, dp, items, cost)
                    progress = True
                    # pairs of this deployment whose search met a package that moved start again
                    for other in sorted(by_dep[dep_id]):
                        if touch[other] & moved_now:
                            compute(*other)
                            later.extend(heap)
                            heap.clear()
                if not progress and not later:
                    break
                entries = sorted(later)
                if not progress:
                    break

        def drain():
            nonlocal applied
            if self.fast:
                bulk()
                return
            while heap:
                rk, dep_id, X, items, sv, ver, g = heapq.heappop(heap)
                if (dep_id, X) not in pending or gen[(dep_id, X)] != g:
                    continue
                dp = self.deps[dep_id]
                remaining = self.slots - self.used
                if remaining == 0 and rk[0] >= 1:
                    break
                if ver != dp.version:               # the deployment's plan moved since
                    if not dp.valid(items):
                        compute(dep_id, X)
                        continue
                    ver = dp.version
                cost = self.marginal(items)
                if cost > remaining:
                    continue
                now = self.rank(sv, cost)
                if now[0] == 2 and remaining == 0:
                    continue
                if now != rk:
                    heapq.heappush(heap, (now, dep_id, X, items, sv, ver, g))
                    continue
                new_bundles, moved_now = take(dep_id, dp, items, cost)
                for bnd in new_bundles:
                    for entry in by_bundle.get(bnd, ()):
                        e_dep, e_X = entry[0], entry[1]
                        if (e_dep, e_X) in pending and gen[(e_dep, e_X)] == entry[5]:
                            push(entry)
                # pairs of this deployment whose search met a package that moved start again
                for other in sorted(by_dep[dep_id]):
                    if touch[other] & moved_now:
                        compute(*other)
        drain()
        t_c = time.process_time()
        # rule 4: while slots are left, every pending pair is looked at again: first with a
        # generous bound, which finds the small sets quickly, then exhaustively
        verified = {}
        for exhaustive in (False, True):
            while self.slots - self.used > 0:
                progress = False
                for pair in sorted(pending):
                    dp = self.deps[pair[0]]
                    if pair not in pending or verified.get((pair, exhaustive)) == dp.version:
                        continue
                    if known_none(pair) and not (dp.moved.keys() & touch[pair]):
                        verified[(pair, exhaustive)] = dp.version
                        continue
                    if not exhaustive and known_none(pair, st.midnone)                             and not (dp.moved.keys() & touch[pair]):
                        verified[(pair, exhaustive)] = dp.version
                        continue
                    before = applied
                    if exhaustive:
                        n = compute(pair[0], pair[1], True)
                    else:
                        n = compute(pair[0], pair[1], cap=self.mid_nodes)
                    if n:
                        drain()
                    if applied == before:
                        verified[(pair, exhaustive)] = dp.version
                    else:
                        progress = True
                        if self.slots - self.used == 0:
                            break
                if not progress:
                    break
        if self.starved:
            # a budget never costs a plain upgrade: one last cheap look at every pending pair
            while self.slots - self.used > 0:
                before = applied
                for pair in sorted(pending):
                    if pair in pending and compute(pair[0], pair[1], cap=0, final=True):
                        drain()
                if applied == before:
                    break
        if os.environ.get("PLAN_TIMING"):
            print("timing initial", round(t_b - t_a, 3), "drain", round(t_c - t_b, 3), "verify",
                  round(time.process_time() - t_c, 3), "work", self.work, "starved", self.starved,
                  "fast", self.fast, flush=True)
        out = []
        for dep_id in sorted(self.deps):
            dp = self.deps[dep_id]
            for P, idx in sorted(dp.moved.items()):
                out.append({"deployment_id": dep_id, "ecosystem": P[0], "package": P[1],
                            "version": st.rel[P].texts[idx]})
        return out


def plan_baseline(st, day, slots):
    """The spec's starting policy (for comparison only: PLAN_POLICY=baseline)."""
    pl = Planner(st, day, slots)
    pl.enough, pl.extra_nodes = 10 ** 9, 10 ** 9
    rows = []
    for dep_id, dp in pl.deps.items():
        for X, cur in dp.by.items():
            for aid, rec in cur.items():
                rows.append((-st.weight(dp.crit, st.adv[aid], rec[3], day), dep_id, aid, X))
    rows.sort()

    def add(dp, items):
        cost = pl.marginal(items)
        for P, idx in items:
            dp.moved[P] = idx
            if P[0] != "plain":
                pl.bundles.add((P, idx))
        pl.used += cost

    changed = True
    while changed:
        changed = False
        for _, dep_id, aid, X in rows:           # singles, oldest closing version first
            dp = pl.deps[dep_id]
            if X in dp.moved:
                continue
            rt = st.adv_rt[aid]
            rel = st.rel[X]
            for i in sorted(dp.newer(X)):
                if covers(rt, rel.keys[i]):
                    continue
                if pl.marginal([(X, i)]) <= slots - pl.used and dp.problem({X: i}) is None:
                    add(dp, [(X, i)])
                    changed = True
                    break
            if changed:
                break
        if changed:
            continue
        for _, dep_id, aid, X in rows:           # then the smallest set
            dp = pl.deps[dep_id]
            if X in dp.moved:
                continue
            sets = dp.candidates(X, slots - pl.used, only_adv=aid, keep=10 ** 6)[0]
            sets = [it for _, it in sets if any(
                not covers(st.adv_rt[aid], st.rel[X].keys[idx]) for P, idx in it if P == X)]
            if sets:
                add(dp, min(sets, key=len))
                changed = True
                break
    out = []
    for dep_id in sorted(pl.deps):
        for P, idx in sorted(pl.deps[dep_id].moved.items()):
            out.append({"deployment_id": dep_id, "ecosystem": P[0], "package": P[1],
                        "version": st.rel[P].texts[idx]})
    return out


def plan_upgrades(st, day, slots):
    """Choose upgrades taking at most `slots` slots (one slot per plain upgrade, one per
    non-plain package and version however many deployments move to it) that keep every
    requirement of and on an upgraded package holding; most valuable first, and no fewer
    slots than rule 4 leaves open: the search goes on until no set of upgrades of one
    deployment that closes an open exposure still fits."""
    if slots <= 0:
        return []
    if os.environ.get("PLAN_POLICY") == "baseline":
        return plan_baseline(st, day, slots)
    return Planner(st, day, slots).plan()


def run_plan(st, caller, args, b, _):
    if b["day"] in st.plans:
        raise ApiError(409, "already_planned", "a plan for that day exists")
    t0 = time.monotonic()
    gc.disable()                        # the search allocates a great deal that it soon drops
    try:
        plan = {"day": b["day"], "slots": b["slots"],
                "upgrades": PLAN_OVERRIDE if PLAN_OVERRIDE is not None
                else plan_upgrades(st, b["day"], b["slots"])}
    finally:
        gc.enable()
    took = time.monotonic() - t0
    if took > 0.25:
        print(f"slow plan day {b['day']}: {took:.2f}s, {len(plan['upgrades'])} upgrades", flush=True)
    st.plans[b["day"]] = plan
    return 201, {"plan": plan}


ROUTES = [
    # (method, segment pattern, spec)
    ("POST", ("tokens",), dict(roles=("ops",), path=path_none, idem=True,
                               validate=v_token, run=run_token)),
    ("POST", ("releases",), dict(roles=("feed",), path=path_none, idem=True,
                                 validate=v_release, run=run_release)),
    ("POST", ("yanks",), dict(roles=("feed",), path=path_none, idem=True,
                              validate=v_yank, run=run_yank)),
    ("POST", ("advisories",), dict(roles=("feed",), path=path_none, idem=True,
                                   validate=v_advisory, run=run_advisory)),
    ("GET", ("advisories", "*"), dict(roles=("ops",), path=path_advisory, idem=False,
                                      run=run_get_advisory)),
    ("POST", ("advisories", "*", "exploited"), dict(roles=("feed",), path=path_advisory,
                                                    idem=True, validate=v_exploited,
                                                    run=run_exploited)),
    ("POST", ("advisories", "*", "amendments"), dict(roles=("feed",), path=path_advisory,
                                                     idem=True, validate=v_amend,
                                                     run=run_amend)),
    ("POST", ("advisories", "*", "withdrawal"), dict(roles=("feed",), path=path_advisory,
                                                     idem=True, validate=v_withdraw,
                                                     run=run_withdraw)),
    ("POST", ("acceptances",), dict(roles=("team", "ops"), path=path_none, idem=True,
                                    validate=v_accept, run=run_accept)),
    ("GET", ("deployments", "*"), dict(roles=("team", "ops"), path=path_deployment,
                                       idem=False, run=run_get_deployment)),
    ("POST", ("deployments", "*", "scans"), dict(roles=("scanner",), path=path_deployment,
                                                 idem=True, validate=v_scan, run=run_scan,
                                                 late=14)),
    ("POST", ("deployments", "*", "changes"), dict(roles=("ops",), path=path_deployment,
                                                   idem=True, validate=v_change,
                                                   run=run_change)),
    ("POST", ("freezes",), dict(roles=("team", "ops"), path=path_none, idem=True,
                                validate=v_freeze, run=run_freeze)),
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


# --------------------------------------------------------------------------- dashboard

DASHBOARD = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>Exposure dashboard</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
body{font-family:system-ui,sans-serif;margin:1.5rem;color:#1b1f23}
h1{font-size:1.3rem}
.bar{display:flex;gap:.5rem;align-items:center;flex-wrap:wrap;margin-bottom:1rem}
input[type=text]{padding:.35rem;min-width:22rem}
button,select{padding:.35rem .7rem}
#err{color:#8a1c1c;background:#fde8e8;border:1px solid #e3a1a1;padding:.5rem .75rem;margin-bottom:1rem}
.sum{display:flex;gap:1.5rem;flex-wrap:wrap;margin-bottom:1rem}
.sum div{background:#f2f4f6;padding:.4rem .8rem;border-radius:4px}
.sum b{display:block;font-size:.75rem;font-weight:600;color:#556}
#rows{min-height:1.2em}
.row{display:grid;grid-template-columns:9rem 9rem 12rem 9rem 5rem 6rem;gap:.5rem;padding:.25rem 0;border-bottom:1px solid #e3e6e9}
.row span.state-exploited{color:#8a1c1c;font-weight:600}
.row span.state-overdue{color:#9a5b00;font-weight:600}
</style></head>
<body>
<h1>Exposure</h1>
<div class="bar">
<input type="text" id="token" data-testid="dashboard-token" placeholder="ops token" autocomplete="off" spellcheck="false">
<button type="button" id="open" data-testid="dashboard-open">Open</button>
<button type="button" id="refresh" data-testid="dashboard-refresh">Refresh</button>
</div>
<div class="bar"><label>Ecosystem
<select id="eco" data-testid="exposures-ecosystem">
<option value="">all</option><option value="plain">plain</option><option value="wren">wren</option>
<option value="heron">heron</option><option value="crane">crane</option>
</select></label></div>
<div id="err" role="alert" data-testid="dashboard-error" hidden></div>
<div id="fleet" hidden>
<div class="sum">
<div><b>Day</b><span data-testid="summary-day"></span></div>
<div><b>Open exposures</b><span data-testid="summary-open-exposures"></span></div>
<div><b>Overdue</b><span data-testid="summary-overdue"></span></div>
<div><b>Exploited open</b><span data-testid="summary-exploited-open"></span></div>
<div><b>Risk</b><span data-testid="summary-risk"></span></div>
</div>
<div id="rows" data-testid="exposures"></div>
</div>
<script>
(function(){
var kept=null, opened=false, seq=0;
function $(id){return document.getElementById(id);}
function T(id){return document.querySelector('[data-testid="'+id+'"]');}
function exact(text){return text.replace(/(:\\s*)(-?[0-9]{16,})(?=\\s*[,}\\]])/g,'$1"$2"');}
function fail(msg){
  $('rows').textContent='';
  $('fleet').hidden=true;
  var e=$('err'); e.textContent=msg; e.hidden=false;
}
function get(path){
  return fetch(path,{headers:{'Authorization':'Bearer '+kept},cache:'no-store'}).then(function(r){
    return r.text().then(function(t){
      if(!r.ok){var m='HTTP '+r.status; try{m+=': '+JSON.parse(t).error.message;}catch(x){} throw new Error(m);}
      return JSON.parse(exact(t));
    });
  });
}
function cell(row,id,cls,text){
  var s=document.createElement('span');
  if(id) s.setAttribute('data-testid',id);
  if(cls) s.className=cls;
  s.textContent=text; row.appendChild(s);
}
function render(sum,list){
  T('summary-day').textContent=String(sum.day);
  T('summary-open-exposures').textContent=String(sum.open_exposures);
  T('summary-overdue').textContent=String(sum.overdue);
  T('summary-exploited-open').textContent=String(sum.exploited_open);
  T('summary-risk').textContent=String(sum.risk);
  var rows=$('rows'); rows.textContent='';
  list.exposures.slice(0,50).forEach(function(x){
    var id='exposure-'+x.deployment_id+'/'+x.advisory_id;
    var row=document.createElement('div'); row.className='row';
    row.setAttribute('data-testid',id);
    var state=x.exploited?'exploited':(x.overdue?'overdue':'open');
    cell(row,null,'',x.deployment_id);
    cell(row,null,'',x.advisory_id);
    cell(row,id+'-package','',x.ecosystem+' '+x.package);
    cell(row,id+'-version','',String(x.version));
    cell(row,id+'-due','',String(x.fix_by));
    cell(row,id+'-state','state-'+state,state);
    rows.appendChild(row);
  });
  $('err').hidden=true; $('err').textContent='';
  $('fleet').hidden=false;
}
function load(){
  var mine=++seq, eco=$('eco').value;
  if(!kept){fail('Enter the ops token.');return;}
  get('/summary').then(function(sum){
    var q='/exposures?limit=50'+(eco?'&ecosystem='+encodeURIComponent(eco):'');
    return get(q).then(function(list){ if(mine===seq){opened=true;render(sum,list);} });
  }).catch(function(x){ if(mine===seq){opened=false;fail('Cannot show the fleet ('+x.message+').');} });
}
$('open').addEventListener('click',function(){kept=$('token').value.trim();load();});
$('refresh').addEventListener('click',function(){if(kept===null)kept=$('token').value.trim();load();});
$('eco').addEventListener('change',function(){if(opened)load();});
$('token').addEventListener('keydown',function(ev){if(ev.key==='Enter'){kept=$('token').value.trim();load();}});
})();
</script>
</body></html>
"""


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
        t_req = time.monotonic()
        try:
            with LOCK:
                t_lock = time.monotonic()
                status, obj = ENGINE.process(self.command, parts.path, query, auth, key, raw)
                seq = ENGINE.journal.queued
            ENGINE.journal.wait(seq)
        except Exception:  # pylint: disable=broad-except
            import traceback
            traceback.print_exc()
            status, obj = 500, {"error": {"code": "internal_error", "message": "internal error"}}
        if SLOW_LOG and time.monotonic() - t_req > SLOW_LOG:
            print(f"slow request {self.command} {self.path[:120]} {status}: "
                  f"{time.monotonic() - t_req:.2f}s (waited {t_lock - t_req:.2f}s)", flush=True)
        ctype = "application/json"
        if obj is None:
            body = b""
        elif isinstance(obj, Raw):
            body, ctype = obj.data, obj.content_type
        else:
            body = json.dumps(obj, separators=(",", ":")).encode()
        head = [f"HTTP/1.1 {status} {REASONS.get(status, 'Status')}",
                f"Content-Length: {len(body)}"]
        if body:
            head.append(f"Content-Type: {ctype}")
            if isinstance(obj, Raw):
                head.append("Cache-Control: no-store")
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
    gc.collect()
    gc.freeze()
    srv = Server(("0.0.0.0", port), Handler)
    print(f"listening on {port}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    sys.setrecursionlimit(10000)
    main()
