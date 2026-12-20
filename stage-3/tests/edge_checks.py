import json, sys, urllib.request, urllib.error, threading, time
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
        s = r.status
        t = r.read()
    except urllib.error.HTTPError as e:
        s = e.code
        t = e.read()
    return s, (json.loads(t) if t else None)


fails = []


def ok(name, got, want_status, want_code=None):
    s, b = got
    good = s == want_status and (want_code is None or (b and b.get("error", {}).get("code") == want_code))
    if not good:
        fails.append(name)
        print("FAIL", name, got)


reset = {"teams": [{"team_id": "t1", "token": "tt1"}, {"team_id": "t2", "token": "tt2"}],
         "deployments": [{"deployment_id": "d1", "team_id": "t1", "criticality": 3, "windows": [0, 3]},
                         {"deployment_id": "d2", "team_id": "t2", "criticality": 5, "windows": [0, 1, 2, 3, 4, 5, 6]},
                         {"deployment_id": "d3", "team_id": "t1", "criticality": 1, "windows": [2]}],
         "feed_token": "F", "scanner_token": "S", "ops_token": "O"}
ok("reset", call("POST", "/_test/reset", reset), 204)
ok("reset extra", call("POST", "/_test/reset", {**reset, "extra": 1}), 422, "validation_failed")
ok("reset dup tokens", call("POST", "/_test/reset", {**reset, "ops_token": "F"}), 422)
ok("reset bad window", call("POST", "/_test/reset", {**reset, "deployments": [{"deployment_id": "d1", "team_id": "t1", "criticality": 3, "windows": [7]}]}), 422)
ok("reset malformed", call("POST", "/_test/reset", raw=b"{"), 422)
ok("health", call("GET", "/health"), 200)
ok("no token", call("GET", "/summary"), 401, "unauthenticated")
ok("bad token", call("GET", "/summary", tok="zzz"), 401)
ok("team summary", call("GET", "/summary", tok="tt1"), 403, "forbidden")
ok("team post release invalid body", call("POST", "/releases", {"x": 1}, "tt1", "k"), 403)
ok("feed invalid body", call("POST", "/releases", {"x": 1}, "F", "k"), 422)
ok("release no key", call("POST", "/releases", {"package": "libz", "version": "1.0.0", "day": 0}, "F"), 422)
ok("release bad ver", call("POST", "/releases", {"package": "libz", "version": "01.0.0", "day": 0}, "F", "a"), 422)
ok("release bad ver2", call("POST", "/releases", {"package": "libz", "version": "1.0", "day": 0}, "F", "a"), 422)
ok("release 10 digits", call("POST", "/releases", {"package": "libz", "version": "1234567890.0.0", "day": 0}, "F", "a"), 422)
ok("release bool day", call("POST", "/releases", {"package": "libz", "version": "1.0.0", "day": True}, "F", "a"), 422)
ok("release neg day", call("POST", "/releases", {"package": "libz", "version": "1.0.0", "day": -1}, "F", "a"), 422)
ok("release bad pkg", call("POST", "/releases", {"package": "Libz", "version": "1.0.0", "day": 0}, "F", "a"), 422)
ok("release unknown field", call("POST", "/releases", {"package": "libz", "version": "1.0.0", "day": 0, "x": 1}, "F", "a"), 422)
for i, v in enumerate(["1.0.0", "1.1.0", "1.2.0", "1.10.0", "1.9.0"]):
    ok("release " + v, call("POST", "/releases", {"package": "libz", "version": v, "day": 0}, "F", "r%d" % i), 201)
ok("already released", call("POST", "/releases", {"package": "libz", "version": "1.0.0", "day": 0}, "F", "rx"), 409, "already_released")
ok("already released replay", call("POST", "/releases", {"package": "libz", "version": "1.0.0", "day": 0}, "F", "rx"), 409, "already_released")
ok("reuse other path", call("POST", "/advisories", {"advisory_id": "A1", "package": "libz", "ranges": [{"introduced": None, "fixed": "1.2.0"}], "severity": 75, "likelihood": 1, "day": 0}, "F", "rx"), 409, "idempotency_key_reuse")
adv = {"advisory_id": "A1", "package": "libz", "ranges": [{"introduced": "1.0.0", "fixed": "1.2.0"}], "severity": 75, "likelihood": 1, "day": 0}
ok("adv bad range order", call("POST", "/advisories", {**adv, "ranges": [{"introduced": "1.2.0", "fixed": "1.0.0"}]}, "F", "a1"), 422)
ok("adv eq range", call("POST", "/advisories", {**adv, "ranges": [{"introduced": "1.2.0", "fixed": "1.2.0"}]}, "F", "a1"), 422)
ok("adv missing fixed", call("POST", "/advisories", {**adv, "ranges": [{"introduced": "1.2.0"}]}, "F", "a1"), 422)
ok("adv 11 ranges", call("POST", "/advisories", {**adv, "ranges": [{"introduced": None, "fixed": None}] * 11}, "F", "a1"), 422)
ok("adv 0 ranges", call("POST", "/advisories", {**adv, "ranges": []}, "F", "a1"), 422)
ok("adv sev 101", call("POST", "/advisories", {**adv, "severity": 101}, "F", "a1"), 422)
ok("adv lik 1001", call("POST", "/advisories", {**adv, "likelihood": 1001}, "F", "a1"), 422)
ok("scan d1", call("POST", "/deployments/d1/scans", {"day": 0, "packages": [{"package": "libz", "version": "1.0.0"}]}, "S", "s1"), 200)
ok("scan d2", call("POST", "/deployments/d2/scans", {"day": 0, "packages": [{"package": "libz", "version": "1.1.0"}]}, "S", "s2"), 200)
ok("adv A1", call("POST", "/advisories", adv, "F", "a1"), 201)
ok("adv dup", call("POST", "/advisories", adv, "F", "a1b"), 409, "already_exists")
s, b = call("GET", "/exposures", tok="O")
assert s == 200 and len(b["exposures"]) == 2, b
s, b = call("GET", "/exposures?limit=1", tok="O")
assert b["has_more"] and len(b["exposures"]) == 1, b
s, b2 = call("GET", "/exposures?limit=1&after=d1/A1", tok="O")
assert not b2["has_more"] and b2["exposures"][0]["deployment_id"] == "d2", b2
ok("limit 0", call("GET", "/exposures?limit=0", tok="O"), 422)
ok("limit 501", call("GET", "/exposures?limit=501", tok="O"), 422)
ok("after bad", call("GET", "/exposures?after=d1", tok="O"), 422)
ok("after bad2", call("GET", "/exposures?after=d1/a/b", tok="O"), 422)
ok("dep unknown", call("GET", "/exposures?deployment_id=nope", tok="O"), 404)
ok("dep other team", call("GET", "/exposures?deployment_id=d2", tok="tt1"), 404)
s, b = call("GET", "/exposures", tok="tt1")
assert [e["deployment_id"] for e in b["exposures"]] == ["d1"], b
ok("team get other dep", call("GET", "/deployments/d2", tok="tt1"), 404)
ok("scanner get dep", call("GET", "/deployments/d2", tok="S"), 403)
ok("team get adv", call("GET", "/advisories/A1", tok="tt1"), 403)
ok("ops get adv", call("GET", "/advisories/A1", tok="O"), 200)
ok("ops get adv unknown", call("GET", "/advisories/Z", tok="O"), 404)
ok("scan dup pkg", call("POST", "/deployments/d1/scans", {"day": 0, "packages": [{"package": "libz", "version": "1.0.0"}, {"package": "libz", "version": "1.1.0"}]}, "S", "s9"), 422)
ok("scan unknown release", call("POST", "/deployments/d1/scans", {"day": 0, "packages": [{"package": "libz", "version": "9.0.0"}]}, "S", "s10"), 409, "unknown_release")
ok("scan unknown dep", call("POST", "/deployments/zz/scans", {"day": 0, "packages": []}, "S", "s11"), 404)
ok("scan unknown dep invalid body", call("POST", "/deployments/zz/scans", {"nope": 0}, "S", "s11"), 404)
ok("exploit", call("POST", "/advisories/A1/exploited", {"day": 2}, "F", "e1"), 200)
ok("exploit again", call("POST", "/advisories/A1/exploited", {"day": 2}, "F", "e2"), 409, "already_exploited")
ok("exploit unknown", call("POST", "/advisories/ZZ/exploited", {"day": 2}, "F", "e3"), 404)
s, b = call("GET", "/summary", tok="O")
print(b)
assert b == {"day": 2, "open_exposures": 2, "overdue": 0, "exploited_open": 2, "risk": (3 + 5) * 75 * 10}, b
ok("stale", call("POST", "/releases", {"package": "libq", "version": "1.0.0", "day": 1}, "F", "st"), 409, "stale_time")
ok("stale replay", call("POST", "/releases", {"package": "libq", "version": "1.0.0", "day": 1}, "F", "st"), 409, "stale_time")
ok("stale retry earlier", call("POST", "/releases", {"package": "libz", "version": "1.0.0", "day": 0}, "F", "rx"), 409, "already_released")
ok("change none", call("POST", "/deployments/d1/changes", {"day": 2}, "O", "c0"), 422)
ok("change", call("POST", "/deployments/d1/changes", {"day": 3, "criticality": 5, "windows": [1, 4]}, "O", "c1"), 200)
ok("plan day3", call("POST", "/plans", {"day": 3, "slots": 5}, "O", "p3"), 201)
s, b = call("POST", "/plans", {"day": 3, "slots": 5}, "O", "p3b")
assert b["error"]["code"] == "already_planned", b
s, b = call("POST", "/plans", {"day": 4, "slots": 5}, "O", "p4")
print(b)
ok("plan slots 1001", call("POST", "/plans", {"day": 9, "slots": 1001}, "O", "p5"), 422)
ok("tokens exactly one", call("POST", "/tokens", {"day": 9, "token": "x", "team_id": "t1", "role": "feed"}, "O", "t0"), 422)
ok("tokens none", call("POST", "/tokens", {"day": 9, "token": "x"}, "O", "t0"), 422)
ok("tokens unknown team", call("POST", "/tokens", {"day": 9, "token": "x", "team_id": "zz"}, "O", "t1"), 404)
ok("tokens taken (old)", call("POST", "/tokens", {"day": 9, "token": "tt2", "team_id": "t1"}, "O", "t2"), 409, "token_taken")
ok("tokens ok", call("POST", "/tokens", {"day": 9, "token": "tt1b", "team_id": "t1"}, "O", "t3"), 200)
ok("tokens old now taken", call("POST", "/tokens", {"day": 9, "token": "tt1", "team_id": "t2"}, "O", "t4"), 409, "token_taken")
ok("old token unknown", call("GET", "/deployments/d1", tok="tt1"), 401)
ok("new token works", call("GET", "/deployments/d1", tok="tt1b"), 200)
ok("tokens feed flag", call("POST", "/tokens", {"day": 9, "token": "F9", "feed": True}, "O", "t5"), 200)
ok("tokens scanner role", call("POST", "/tokens", {"day": 9, "token": "S9", "role": "scanner"}, "O", "t6"), 200)
s, doc = call("GET", "/_test/export")
ok("reset2", call("POST", "/_test/reset", reset), 204)
ok("summary reset", call("GET", "/summary", tok="O"), 200)
ok("import junk", call("POST", "/_test/import", {**doc, "highest_day": 0}), 422)
ok("import junk2", call("POST", "/_test/import", [1]), 422)
ok("still reset", call("GET", "/summary", tok="O"), 200)
ok("import", call("POST", "/_test/import", doc), 204)
ok("replay after import", call("POST", "/tokens", {"day": 9, "token": "tt1b", "team_id": "t1"}, "O", "t3"), 200)
ok("old again", call("GET", "/deployments/d1", tok="tt1b"), 200)
s, b = call("GET", "/summary", tok="O")
print(b)
res = []


def worker(i):
    t = time.time()
    r = call("POST", "/releases", {"package": "libc", "version": "%d.0.0" % i, "day": 10}, "F9", "c%d" % i)
    r2 = call("GET", "/exposures", tok="O")
    res.append((r[0], r2[0], time.time() - t))


ths = [threading.Thread(target=worker, args=(i,)) for i in range(50)]
[t.start() for t in ths]
[t.join() for t in ths]
print("concurrent", sorted(set((a, b) for a, b, _ in res)), "max", round(max(c for *_, c in res), 3))
print("FAILS", len(fails), fails)
