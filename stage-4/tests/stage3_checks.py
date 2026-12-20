"""Stage-3 behaviour checks against a running service (stdlib only): python stage3_checks.py URL"""
import json
import sys
import urllib.error
import urllib.request

BASE = sys.argv[1]
n = [0]


def call(m, p, body=None, tok=None, key="auto"):
    h = {}
    if tok:
        h["Authorization"] = "Bearer " + tok
    if key == "auto":
        n[0] += 1
        key = "c%d" % n[0]
    if key:
        h["Idempotency-Key"] = key
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE + p, data=data, method=m, headers=h)
    try:
        r = urllib.request.urlopen(req)
        s, t = r.status, r.read()
    except urllib.error.HTTPError as e:
        s, t = e.code, e.read()
    return s, (json.loads(t) if t else None)


fails = []


def ok(name, got, status, code=None):
    s, b = got
    good = s == status and (code is None or (isinstance(b, dict) and b.get("error", {}).get("code") == code))
    if not good:
        fails.append(name)
        print("FAIL", name, got)
    return b


reset = {"teams": [{"team_id": "t1", "token": "tt1"}, {"team_id": "t2", "token": "tt2"}],
         "deployments": [{"deployment_id": "d1", "team_id": "t1", "criticality": 3, "windows": [0, 1, 2, 3, 4, 5, 6]},
                         {"deployment_id": "d2", "team_id": "t2", "criticality": 2, "windows": [0, 1, 2, 3, 4, 5, 6]}],
         "feed_token": "F", "scanner_token": "S", "ops_token": "O"}


def post(path, body, tok):
    return call("POST", path, body, tok)


def rel(pkg, ver, *req, eco="wren", day=0, status=201):
    body = {"ecosystem": eco, "package": pkg, "version": ver, "day": day,
            "requires": [{"package": p, "range": {"introduced": i, "fixed": f}} for p, i, f in req]}
    return ok(f"release {pkg} {ver}", post("/releases", body, "F"), status)


def scan(dep, day, **running):
    return post(f"/deployments/{dep}/scans", {"day": day, "packages": [
        {"ecosystem": "wren", "package": p, "version": v} for p, v in sorted(running.items())]}, "S")


def fresh():
    ok("reset", call("POST", "/_test/reset", reset, key=None), 204)


# ---- requires
fresh()
b = rel("api", "1.0.0", ("libz", "1.0.0", "2.0.0"))
assert b["release"]["requires"] == [{"package": "libz", "range": {"introduced": "1.0.0", "fixed": "2.0.0"}}], b
b = ok("no requires", post("/releases", {"ecosystem": "wren", "package": "libz", "version": "1.0.0", "day": 0}, "F"), 201)
assert b["release"]["requires"] == [], b
base = {"ecosystem": "wren", "package": "w", "version": "1.0.0", "day": 0}
for name, req, status in (
        ("not a list", "x", 422), ("dict", {"a": 1}, 422), ("list in list", [[1]], 422),
        ("11 requirements", [{"package": "p%d" % i, "range": {"introduced": None, "fixed": None}} for i in range(11)], 422),
        ("10 requirements", [{"package": "p%d" % i, "range": {"introduced": None, "fixed": None}} for i in range(10)], 201),
        ("self", [{"package": "w", "range": {"introduced": None, "fixed": None}}], 422),
        ("repeat", [{"package": "x", "range": {"introduced": None, "fixed": None}}] * 2, 422),
        ("missing range key", [{"package": "x", "range": {"introduced": None}}], 422),
        ("extra key", [{"package": "x", "range": {"introduced": None, "fixed": None}, "z": 1}], 422),
        ("bad package", [{"package": "X", "range": {"introduced": None, "fixed": None}}], 422),
        ("list package", [{"package": ["x"], "range": {"introduced": None, "fixed": None}}], 422),
        ("list bound", [{"package": "x", "range": {"introduced": ["1.0.0"], "fixed": None}}], 422),
        ("wrong order", [{"package": "x", "range": {"introduced": "2.0.0", "fixed": "1.0.0"}}], 422),
        ("equal bounds", [{"package": "x", "range": {"introduced": "1.0.0", "fixed": "1.0.0+b"}}], 422),
        ("bad version", [{"package": "x", "range": {"introduced": "1.0", "fixed": None}}], 422),
        ("unknown package ok", [{"package": "nothing-yet", "range": {"introduced": "1.0.0", "fixed": None}}], 201)):
    ok("requires " + name, post("/releases", {**base, "version": "1.0.%d" % n[0], "requires": req}, "F"), status)
ok("requires null", post("/releases", {**base, "version": "3.0.0", "requires": None}, "F"), 422)
# bounds in the release's ecosystem order
ok("heron bounds", post("/releases", {"ecosystem": "heron", "package": "h", "version": "1.0", "day": 0, "requires": [
    {"package": "g", "range": {"introduced": "1.0", "fixed": "1.0.1"}}]}, "F"), 201)
ok("heron same bounds", post("/releases", {"ecosystem": "heron", "package": "h", "version": "2.0", "day": 0, "requires": [
    {"package": "g", "range": {"introduced": "1.0", "fixed": "1.0.0"}}]}, "F"), 422)
ok("yank rejects requires", post("/yanks", {"ecosystem": "wren", "package": "api", "version": "1.0.0", "day": 0, "requires": []}, "F"), 422)

# ---- via
fresh()
for v in ("1.0.0", "1.1.0"):
    rel("libz", v)
rel("api", "1.0.0", ("libz", "1.0.0", "2.0.0"))
rel("worker", "1.0.0", ("libz", "1.0.0", None))
rel("cli", "1.0.0", ("api", None, None))
rel("a", "1.0.0", ("b", None, None))
rel("b", "1.0.0", ("a", None, None))
ok("adv", post("/advisories", {"advisory_id": "A1", "ecosystem": "wren", "package": "libz",
                               "ranges": [{"introduced": None, "fixed": "1.1.0"}], "severity": 80,
                               "likelihood": 10, "day": 0}, "F"), 201)
ok("adv a", post("/advisories", {"advisory_id": "A2", "ecosystem": "wren", "package": "a",
                                 "ranges": [{"introduced": None, "fixed": None}], "severity": 10,
                                 "likelihood": 10, "day": 0}, "F"), 201)
ok("scan", scan("d1", 0, libz="1.0.0", api="1.0.0", worker="1.0.0", cli="1.0.0", a="1.0.0", b="1.0.0"), 200)
s, b = call("GET", "/exposures", tok="O")
vias = {e["advisory_id"]: e["via"] for e in b["exposures"]}
assert vias == {"A1": ["cli", "worker"], "A2": []}, vias
ok("scan again fewer", scan("d1", 1, libz="1.0.0", api="1.0.0"), 200)
s, b = call("GET", "/exposures", tok="O")
assert [e["via"] for e in b["exposures"]] == [["api"]], b
s, b = call("GET", "/exposures?as_of=0", tok="O")
assert {e["advisory_id"]: e["via"] for e in b["exposures"]} == {"A1": ["cli", "worker"], "A2": []}, b

# ---- as_of
fresh()
for v in ("1.0.0", "1.1.0"):
    rel("libz", v)
post("/advisories", {"advisory_id": "A1", "ecosystem": "wren", "package": "libz",
                     "ranges": [{"introduced": None, "fixed": "1.1.0"}], "severity": 80, "likelihood": 10, "day": 1}, "F")
scan("d1", 2, libz="1.0.0")
ok("exploit", post("/advisories/A1/exploited", {"day": 4}, "F"), 200)
ok("change", post("/deployments/d1/changes", {"day": 5, "criticality": 5, "windows": [3]}, "O"), 200)
scan("d1", 9, libz="1.1.0+x")
for bad in ("-1", "abc", "1.5", "", "11", "10", "0x1", " 1", "1e2"):
    ok("as_of " + repr(bad), call("GET", "/summary?as_of=" + bad.replace(" ", "%20"), tok="O"), 422, "validation_failed")
ok("as_of dup", call("GET", "/summary?as_of=1&as_of=2", tok="O"), 422)
ok("as_of 9 ok", call("GET", "/summary?as_of=9", tok="O"), 200)
ok("limit before as_of", call("GET", "/exposures?limit=0&as_of=99", tok="O"), 422)
ok("after before as_of", call("GET", "/exposures?after=x&as_of=99", tok="O"), 422)
ok("deployment 404 first", call("GET", "/exposures?deployment_id=zz&as_of=99", tok="O"), 404)
ok("dep as_of 422", call("GET", "/deployments/d1?as_of=99", tok="O"), 422)
ok("dep unknown 404", call("GET", "/deployments/zz?as_of=99", tok="O"), 404)
ok("dep other team 404", call("GET", "/deployments/d1?as_of=1", tok="tt2"), 404)
ok("dep team own", call("GET", "/deployments/d1?as_of=1", tok="tt1"), 200)
want = {1: (0, 0, 0, 0), 2: (1, 0, 0, 3 * 80), 3: (1, 0, 0, 3 * 80), 4: (1, 0, 1, 3 * 80 * 10),
        5: (1, 0, 1, 5 * 80 * 10), 8: (1, 0, 1, 5 * 80 * 10), 9: (0, 0, 0, 0)}
for t, (n_open, n_over, n_exp, risk) in want.items():
    s, b = call("GET", f"/summary?as_of={t}", tok="O")
    got = (b["open_exposures"], b["overdue"], b["exploited_open"], b["risk"])
    if b["day"] != t or got != (n_open, n_over, n_exp, risk):
        fails.append(f"summary as_of {t}")
        print("FAIL summary as_of", t, b, (n_open, n_over, n_exp, risk))
s, b = call("GET", "/exposures?as_of=4", tok="O")
e = b["exposures"][0]
assert (e["version"], e["exploited"], e["overdue"], e["opened_day"]) == ("1.0.0", True, False, 2), e
s, b = call("GET", "/exposures?as_of=3", tok="O")
assert b["exposures"][0]["exploited"] is False
s, b = call("GET", "/deployments/d1?as_of=1", tok="O")
assert b["deployment"] == {"deployment_id": "d1", "team_id": "t1", "criticality": 3, "windows": list(range(7)),
                           "packages": [], "last_scan_day": None}, b
s, b = call("GET", "/deployments/d1?as_of=6", tok="O")
assert (b["deployment"]["criticality"], b["deployment"]["windows"], b["deployment"]["last_scan_day"],
        b["deployment"]["packages"]) == (5, [3], 2, [{"ecosystem": "wren", "package": "libz", "version": "1.0.0"}]), b
s, b = call("GET", "/deployments/d1?as_of=9", tok="O")
assert b["deployment"]["packages"][0]["version"] == "1.1.0+x" and b["deployment"]["last_scan_day"] == 9, b

# ---- the spec's example: two clients and a library move together
fresh()
for v in ("1.0.0", "1.1.0", "2.0.0"):
    rel("libz", v)
rel("api", "1.0.0", ("libz", None, "1.1.0"))
rel("worker", "1.0.0", ("libz", None, "1.1.0"))
rel("api", "2.0.0", ("libz", "1.1.0", None))
rel("worker", "2.0.0", ("libz", "1.1.0", "2.0.0"))
post("/advisories", {"advisory_id": "A1", "ecosystem": "wren", "package": "libz",
                     "ranges": [{"introduced": None, "fixed": "1.1.0"}], "severity": 80, "likelihood": 10, "day": 0}, "F")
scan("d1", 0, libz="1.0.0", api="1.0.0", worker="1.0.0")
s, b = post("/plans", {"day": 0, "slots": 2}, "O")
assert b["plan"]["upgrades"] == [], b
s, b = post("/plans", {"day": 1, "slots": 3}, "O")
ups = sorted((u["package"], u["version"]) for u in b["plan"]["upgrades"])
assert ups == [("api", "2.0.0"), ("libz", "1.1.0"), ("worker", "2.0.0")], ups

# ---- history survives export/import and reset
s, doc = call("GET", "/_test/export", key=None)
assert doc["version"] == 4 and doc["history_from"] == 0
fresh()
ok("import v3", call("POST", "/_test/import", doc, key=None), 204)
s, doc2 = call("GET", "/_test/export", key=None)
assert doc == doc2
ok("as_of after import", call("GET", "/summary?as_of=0", tok="O"), 200)
ok("tampered", call("POST", "/_test/import", {**doc, "history_from": 1}, key=None), 422)
print("FAILS", len(fails), fails)
