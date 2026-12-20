"""Stage-2 behaviour checks against a running service (stdlib only): python stage2_checks.py URL"""
import json
import sys
import urllib.error
import urllib.request

BASE = sys.argv[1]


def call(m, p, body=None, tok=None, key=None, raw=None):
    h = {}
    if tok:
        h["Authorization"] = "Bearer " + tok
    if key:
        h["Idempotency-Key"] = key
    data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
    req = urllib.request.Request(BASE + p, data=data, method=m, headers=h)
    try:
        r = urllib.request.urlopen(req)
        s, t, ct = r.status, r.read(), r.headers.get("Content-Type")
    except urllib.error.HTTPError as e:
        s, t, ct = e.code, e.read(), e.headers.get("Content-Type")
    if ct and "json" in ct and t:
        return s, json.loads(t)
    return s, t


fails = []
n = [0]


def ok(name, got, status, code=None):
    s, b = got
    good = s == status and (code is None or (isinstance(b, dict) and b.get("error", {}).get("code") == code))
    if not good:
        fails.append(name)
        print("FAIL", name, got)
    return b


def key():
    n[0] += 1
    return "k%d" % n[0]


def post(path, body, tok, k=None):
    return call("POST", path, body, tok, k or key())


reset = {"teams": [{"team_id": "t1", "token": "tt1"}, {"team_id": "t2", "token": "tt2"}],
         "deployments": [{"deployment_id": "d%d" % i, "team_id": "t1" if i % 2 else "t2",
                          "criticality": 3, "windows": [0, 1, 2, 3, 4, 5, 6]} for i in range(1, 6)],
         "feed_token": "F", "scanner_token": "S", "ops_token": "O"}


def fresh():
    ok("reset", call("POST", "/_test/reset", reset), 204)


def rel(eco, pkg, ver, day=0, status=201):
    body = {"package": pkg, "version": ver, "day": day}
    if eco:
        body["ecosystem"] = eco
    return ok(f"release {eco} {ver}", post("/releases", body, "F"), status)


def adv(aid, eco, pkg, fixed, intro=None, day=0, sev=50):
    body = {"advisory_id": aid, "package": pkg, "ranges": [{"introduced": intro, "fixed": fixed}],
            "severity": sev, "likelihood": 10, "day": day}
    if eco:
        body["ecosystem"] = eco
    return post("/advisories", body, "F")


def scan(dep, items, day=0):
    return post(f"/deployments/{dep}/scans", {"day": day, "packages": [
        {"ecosystem": e, "package": p, "version": v} for e, p, v in items]}, "S")


# ---- ecosystems and versions
fresh()
ok("eco pip", post("/releases", {"ecosystem": "pip", "package": "x", "version": "1.0.0", "day": 0}, "F"), 422, "validation_failed")
ok("eco null", post("/releases", {"ecosystem": None, "package": "x", "version": "1.0.0", "day": 0}, "F"), 422)
ok("eco upper", post("/releases", {"ecosystem": "Wren", "package": "x", "version": "1.0.0", "day": 0}, "F"), 422)
b = rel("heron", "libz", "2.0")
assert b["release"] == {"ecosystem": "heron", "package": "libz", "version": "2.0", "day": 0, "requires": []}, b
ok("heron 2.0.0 same", post("/releases", {"ecosystem": "heron", "package": "libz", "version": "2.0.0", "day": 0}, "F"), 409, "already_released")
ok("heron 0!2.0 same", post("/releases", {"ecosystem": "heron", "package": "libz", "version": "0!2.0.0.0.0", "day": 0}, "F"), 409, "already_released")
ok("heron other pkg", post("/releases", {"ecosystem": "heron", "package": "libq", "version": "2.0.0", "day": 0}, "F"), 201)
ok("plain same name separate", post("/releases", {"package": "libz", "version": "2.0.0", "day": 0}, "F"), 201)
ok("heron 6 numbers", post("/releases", {"ecosystem": "heron", "package": "libz", "version": "1.2.3.4.5.6", "day": 0}, "F"), 422)
ok("heron leading zero", post("/releases", {"ecosystem": "heron", "package": "libz", "version": "01.0", "day": 0}, "F"), 422)
ok("heron post", post("/releases", {"ecosystem": "heron", "package": "libz", "version": "2.0.post3", "day": 0}, "F"), 201)
ok("heron rc no num", post("/releases", {"ecosystem": "heron", "package": "libz", "version": "2.0rc", "day": 0}, "F"), 422)
ok("wren meta same", post("/releases", {"ecosystem": "wren", "package": "w", "version": "1.0.0", "day": 0}, "F"), 201)
ok("wren meta dup", post("/releases", {"ecosystem": "wren", "package": "w", "version": "1.0.0+b1", "day": 0}, "F"), 409, "already_released")
ok("wren pre leading zero", post("/releases", {"ecosystem": "wren", "package": "w", "version": "1.0.0-01", "day": 0}, "F"), 422)
ok("wren pre alnum 01a", post("/releases", {"ecosystem": "wren", "package": "w", "version": "1.0.0-01a", "day": 0}, "F"), 201)
ok("wren build leading zero ok", post("/releases", {"ecosystem": "wren", "package": "w", "version": "1.0.1+001", "day": 0}, "F"), 201)
ok("wren empty id", post("/releases", {"ecosystem": "wren", "package": "w", "version": "1.0.0-a..b", "day": 0}, "F"), 422)
ok("wren 65 chars", post("/releases", {"ecosystem": "wren", "package": "w", "version": "1.0.0-" + "a" * 59, "day": 0}, "F"), 422)
ok("wren 64 chars", post("/releases", {"ecosystem": "wren", "package": "w", "version": "1.0.0-" + "a" * 58, "day": 0}, "F"), 201)
ok("crane 1.0 / 0:1.0-0", post("/releases", {"ecosystem": "crane", "package": "c", "version": "1.0", "day": 0}, "F"), 201)
ok("crane same", post("/releases", {"ecosystem": "crane", "package": "c", "version": "0:1.00-0", "day": 0}, "F"), 409, "already_released")
ok("crane tilde older", post("/releases", {"ecosystem": "crane", "package": "c", "version": "1.0~rc1", "day": 0}, "F"), 201)
ok("crane bad char", post("/releases", {"ecosystem": "crane", "package": "c", "version": "1.0_1", "day": 0}, "F"), 422)
ok("crane starts with letter", post("/releases", {"ecosystem": "crane", "package": "c", "version": "a1.0", "day": 0}, "F"), 422)
ok("crane 10 digits", post("/releases", {"ecosystem": "crane", "package": "c", "version": "1.1234567890", "day": 0}, "F"), 422)
ok("crane two dashes", post("/releases", {"ecosystem": "crane", "package": "c", "version": "1.0-1-2", "day": 0}, "F"), 422)
ok("plain wren text", post("/releases", {"package": "p", "version": "1.0.0-rc.1", "day": 0}, "F"), 422)
ok("adv bound in eco", adv("A1", "heron", "libz", "2.0.0", intro="2.0"), 422, "validation_failed")
ok("adv bound ok", adv("A1", "heron", "libz", "2.1", intro="1.0"), 201)
ok("adv range text invalid for eco", adv("A2", "plain", "libz", "2.0"), 422)
ok("exposures eco 422", call("GET", "/exposures?ecosystem=pip", tok="O"), 422)
ok("exposures eco empty 422", call("GET", "/exposures?ecosystem=", tok="O"), 422)

# ---- deployment packages order across ecosystems
fresh()
for e, v in (("wren", "1.0.0"), ("crane", "1.0"), ("heron", "1.0"), ("plain", "1.0.0")):
    rel(e, "libz", v)
    rel(e, "abc", v)
ok("scan", scan("d1", [("wren", "libz", "1.0.0"), ("plain", "abc", "1.0.0"), ("crane", "libz", "1.0"),
                        ("heron", "abc", "1.0"), ("plain", "libz", "1.0.0")]), 200)
s, b = call("GET", "/deployments/d1", tok="O")
order = [(p["ecosystem"], p["package"]) for p in b["deployment"]["packages"]]
assert order == sorted(order), order
ok("scan dup in eco", scan("d1", [("wren", "libz", "1.0.0"), ("wren", "libz", "1.0.0")]), 422)
ok("scan same pkg other eco", scan("d1", [("wren", "libz", "1.0.0"), ("crane", "libz", "1.0")]), 200)
ok("scan unknown release", scan("d1", [("wren", "libz", "9.9.9")]), 409, "unknown_release")
ok("scan other-written", scan("d1", [("heron", "abc", "1.0.0.0")]), 200)
s, b = call("GET", "/deployments/d1", tok="O")
assert b["deployment"]["packages"] == [{"ecosystem": "heron", "package": "abc", "version": "1.0.0.0"}], b

# ---- slots: three deployments share one crane slot, plain takes one each
fresh()
rel("crane", "libq", "1.0-1")
rel("crane", "libq", "1.0-2")
rel("plain", "libp", "1.0.0")
rel("plain", "libp", "1.1.0")
ok("advC", adv("A1", "crane", "libq", "1.0-2"), 201)
ok("advP", adv("A2", "plain", "libp", "1.1.0"), 201)
for d in ("d1", "d2", "d3"):
    ok("scan " + d, scan(d, [("crane", "libq", "1.0-1"), ("plain", "libp", "1.0.0")]), 200)
s, b = post("/plans", {"day": 0, "slots": 1}, "O")
ups = b["plan"]["upgrades"]
print("slots=1:", [(u["deployment_id"], u["ecosystem"]) for u in ups])
assert len(ups) == 3 and all(u["ecosystem"] == "crane" for u in ups), ups
fresh()
rel("crane", "libq", "1.0-1")
rel("crane", "libq", "1.0-2")
rel("plain", "libp", "1.0.0")
rel("plain", "libp", "1.1.0")
adv("A1", "crane", "libq", "1.0-2")
adv("A2", "plain", "libp", "1.1.0")
for d in ("d1", "d2", "d3"):
    scan(d, [("crane", "libq", "1.0-1"), ("plain", "libp", "1.0.0")])
s, b = post("/plans", {"day": 0, "slots": 2}, "O")
ups = b["plan"]["upgrades"]
assert len(ups) == 4 and sum(u["ecosystem"] == "plain" for u in ups) == 1, ups   # 1 crane slot + 1 plain slot
fresh()
rel("crane", "libq", "1.0-1")
rel("crane", "libq", "1.0-2")
rel("plain", "libp", "1.0.0")
rel("plain", "libp", "1.1.0")
adv("A1", "crane", "libq", "1.0-2")
adv("A2", "plain", "libp", "1.1.0")
for d in ("d1", "d2", "d3"):
    scan(d, [("crane", "libq", "1.0-1"), ("plain", "libp", "1.0.0")])
s, b = post("/plans", {"day": 0, "slots": 10}, "O")
assert len(b["plan"]["upgrades"]) == 6, b

# ---- yanks
fresh()
rel("wren", "libz", "1.0.0")
rel("wren", "libz", "1.1.0")
rel("wren", "libz", "1.2.0")
adv("A1", "wren", "libz", "1.1.0")
scan("d1", [("wren", "libz", "1.0.0")])
ok("yank unknown", post("/yanks", {"ecosystem": "wren", "package": "libz", "version": "9.0.0", "day": 0}, "F"), 409, "unknown_release")
ok("yank unknown pkg", post("/yanks", {"ecosystem": "wren", "package": "nope", "version": "1.0.0", "day": 0}, "F"), 409, "unknown_release")
ok("yank bad version", post("/yanks", {"ecosystem": "wren", "package": "libz", "version": "x", "day": 0}, "F"), 422)
ok("yank role", post("/yanks", {"ecosystem": "wren", "package": "libz", "version": "1.1.0", "day": 0}, "O"), 403)
ok("yank no key", call("POST", "/yanks", {"ecosystem": "wren", "package": "libz", "version": "1.1.0", "day": 0}, "F"), 422)
k = key()
b = ok("yank", call("POST", "/yanks", {"ecosystem": "wren", "package": "libz", "version": "1.1.0+meta", "day": 3}, "F", k), 200)
assert b == {"yank": {"ecosystem": "wren", "package": "libz", "version": "1.1.0", "day": 3}}, b
ok("yank replay", call("POST", "/yanks", {"ecosystem": "wren", "package": "libz", "version": "1.1.0+meta", "day": 3}, "F", k), 200)
ok("yank twice", post("/yanks", {"ecosystem": "wren", "package": "libz", "version": "1.1.0", "day": 3}, "F"), 409, "already_yanked")
ok("yank stale", post("/yanks", {"ecosystem": "wren", "package": "libz", "version": "1.2.0", "day": 1}, "F"), 409, "stale_time")
s, b = post("/plans", {"day": 3, "slots": 5}, "O")
assert [(u["version"]) for u in b["plan"]["upgrades"]] == ["1.2.0"], b
ok("scan yanked ok", scan("d2", [("wren", "libz", "1.1.0")], day=4), 200)
s, b = call("GET", "/summary", tok="O")
assert b["day"] == 4, b

# ---- freezes
fresh()
rel("plain", "libp", "1.0.0")
rel("plain", "libp", "1.1.0")
adv("A1", "plain", "libp", "1.1.0")
for d in ("d1", "d2"):
    scan(d, [("plain", "libp", "1.0.0")])
fz = {"deployment_id": "d1", "from": 2, "until": 3, "day": 0}
ok("freeze role feed", post("/freezes", fz, "F"), 403)
ok("freeze unknown dep", post("/freezes", {**fz, "deployment_id": "zz"}, "O"), 404, "not_found")
ok("freeze other team", post("/freezes", {**fz, "deployment_id": "d2"}, "tt1"), 404)
ok("freeze unknown field", post("/freezes", {**fz, "x": 1}, "O"), 422)
ok("freeze from<day", post("/freezes", {**fz, "day": 3, "from": 2}, "O"), 422)
ok("freeze until<from", post("/freezes", {**fz, "until": 1}, "O"), 422)
ok("freeze missing", post("/freezes", {"deployment_id": "d1", "from": 2, "day": 0}, "O"), 422)
b = ok("freeze team own", post("/freezes", fz, "tt1"), 201)
assert b == {"freeze": fz}, b
ok("freeze ops", post("/freezes", {**fz, "deployment_id": "d2", "from": 3, "until": 3}, "O"), 201)
for day, want in ((1, ["d1", "d2"]), (2, ["d2"]), (3, [])):
    s, b = post("/plans", {"day": day, "slots": 10}, "O")
    got = sorted(u["deployment_id"] for u in b["plan"]["upgrades"])
    if day == 1:
        # carry out nothing: still exposed; day 2/3 plans see the freeze
        pass
    assert got == want, (day, got, want)

# ---- dashboard
s, page = call("GET", "/dashboard")
assert s == 200 and b"data-testid" in page and b"http://" not in page and b"https://" not in page
for tid in ("dashboard-token", "dashboard-open", "dashboard-refresh", "dashboard-error", "summary-day",
            "summary-open-exposures", "summary-overdue", "summary-exploited-open", "summary-risk",
            "exposures-ecosystem", "exposures"):
    assert b'data-testid="%s"' % tid.encode() in page, tid

# ---- export/import with the new records
s, doc = call("GET", "/_test/export")
fresh()
ok("import v2", call("POST", "/_test/import", doc), 204)
s, doc2 = call("GET", "/_test/export")
assert doc == doc2
ok("import tampered", call("POST", "/_test/import", {**doc, "highest_day": 99}), 422)
ok("import stage-1 shaped garbage", call("POST", "/_test/import", {"format": "exposure-state", "version": 1}), 422)
ok("import v4", call("POST", "/_test/import", {**doc, "version": 4}), 422)
print("FAILS", len(fails), fails)
