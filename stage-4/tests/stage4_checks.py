"""Stage-4 behaviour checks against a running service (stdlib only): python stage4_checks.py URL"""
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
        key = "q%d" % n[0]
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


def check(name, cond, detail=""):
    if not cond:
        fails.append(name)
        print("FAIL", name, detail)


reset = {"teams": [{"team_id": "t1", "token": "tt1"}, {"team_id": "t2", "token": "tt2"}],
         "deployments": [{"deployment_id": "d1", "team_id": "t1", "criticality": 3, "windows": [0, 1, 2, 3, 4, 5, 6]},
                         {"deployment_id": "d2", "team_id": "t2", "criticality": 2, "windows": [0, 1, 2, 3, 4, 5, 6]},
                         {"deployment_id": "d3", "team_id": "t1", "criticality": 1, "windows": [0, 1, 2, 3, 4, 5, 6]}],
         "feed_token": "F", "scanner_token": "S", "ops_token": "O"}


def post(path, body, tok, key="auto"):
    return call("POST", path, body, tok, key)


def fresh():
    ok("reset", call("POST", "/_test/reset", reset, key=None), 204)
    for v in ("1.0.0", "1.1.0", "1.2.0"):
        ok("release", post("/releases", {"package": "libz", "version": v, "day": 0}, "F"), 201)
    ok("adv", post("/advisories", {"advisory_id": "A1", "package": "libz", "severity": 50, "likelihood": 10,
                                   "ranges": [{"introduced": None, "fixed": "1.1.0"}], "day": 0}, "F"), 201)


def scan(dep, day, version=None, status=200):
    pk = [] if version is None else [{"package": "libz", "version": version}]
    return ok("scan %s %s" % (dep, day), post(f"/deployments/{dep}/scans", {"day": day, "packages": pk}, "S"), status)


def exps(**params):
    q = "&".join(f"{k}={v}" for k, v in params.items())
    s, b = call("GET", "/exposures" + ("?" + q if q else ""), tok="O")
    assert s == 200, (s, b)
    return b["exposures"]


def summ(**params):
    q = "&".join(f"{k}={v}" for k, v in params.items())
    s, b = call("GET", "/summary" + ("?" + q if q else ""), tok="O")
    assert s == 200, (s, b)
    return b


# ---- amendments and withdrawals: validation and order
fresh()
scan("d3", 0, "1.0.0")
ok("amend no key", call("POST", "/advisories/A1/amendments", {"day": 1, "severity": 60}, "F", key=None), 422)
ok("amend role", post("/advisories/A1/amendments", {"day": 1, "severity": 60}, "O"), 403)
ok("amend unknown 404 first", post("/advisories/NOPE/amendments", {"zz": 1}, "F"), 404)
for name, body in (("empty", {"day": 1}), ("extra", {"day": 1, "severity": 5, "x": 1}), ("no day", {"severity": 5}),
                   ("sev 101", {"day": 1, "severity": 101}), ("sev str", {"day": 1, "severity": "5"}),
                   ("ranges []", {"day": 1, "ranges": []}),
                   ("range order", {"day": 1, "ranges": [{"introduced": "1.2.0", "fixed": "1.0.0"}]}),
                   ("range key", {"day": 1, "ranges": [{"introduced": None}]}),
                   ("range list", {"day": 1, "ranges": [{"introduced": ["1.0.0"], "fixed": None}]}),
                   ("ranges null", {"day": 1, "ranges": None}), ("neg day", {"day": -1, "severity": 5})):
    ok("amend " + name, post("/advisories/A1/amendments", body, "F"), 422, "validation_failed")
b = ok("amend", post("/advisories/A1/amendments", {"day": 2, "severity": 95}, "F"), 200)["advisory"]
check("amend record", b["severity"] == 95 and b["amended_day"] == 2 and b["withdrawn_day"] is None and
      b["ranges"] == [{"introduced": None, "fixed": "1.1.0"}] and b["published_day"] == 0, b)
b = ok("amend ranges", post("/advisories/A1/amendments", {"day": 3, "ranges": [{"introduced": "1.0.0", "fixed": "1.2.0"}]}, "F"), 200)["advisory"]
check("ranges kept severity", b["severity"] == 95 and b["ranges"][0]["fixed"] == "1.2.0" and b["amended_day"] == 3, b)
ok("amend stale", post("/advisories/A1/amendments", {"day": 1, "severity": 5}, "F"), 409, "stale_time")
ok("withdraw 422", post("/advisories/A1/withdrawal", {"day": 4, "x": 1}, "F"), 422)
ok("withdraw role", post("/advisories/A1/withdrawal", {"day": 4}, "O"), 403)
b = ok("withdraw", post("/advisories/A1/withdrawal", {"day": 4}, "F"), 200)["advisory"]
check("withdrawn record", b["withdrawn_day"] == 4 and b["amended_day"] == 3, b)
ok("amend withdrawn", post("/advisories/A1/amendments", {"day": 5, "severity": 5}, "F"), 409, "withdrawn")
ok("withdraw again", post("/advisories/A1/withdrawal", {"day": 5}, "F"), 409, "withdrawn")
ok("flag withdrawn", post("/advisories/A1/exploited", {"day": 5}, "F"), 409, "withdrawn")
s, b = call("GET", "/advisories/A1", tok="O")
check("GET advisory", b["advisory"]["withdrawn_day"] == 4 and b["advisory"]["amended_day"] == 3, b)
check("withdrawn closes", exps() == [] and len(exps(as_of=3)) == 1, exps())

# ---- fix_by follows the severity of the day read
fresh()
scan("d3", 0, "1.0.0")
ok("amend sev", post("/advisories/A1/amendments", {"day": 10, "severity": 95}, "F"), 200)
e = exps()[0]
check("fix_by now", e["opened_day"] == 0 and e["fix_by"] == 7, e)
e = exps(as_of=9)[0]
check("fix_by as of 9 (old severity)", e["fix_by"] == 90, e)
check("overdue at 9? no", e["overdue"] is False, e)
e = exps(as_of=10)[0]
check("fix_by as of 10", e["fix_by"] == 7 and e["overdue"] is True, e)
check("summary overdue", summ()["overdue"] == 1 and summ(as_of=9)["overdue"] == 0, summ())
check("summary risk", summ()["risk"] == 1 * 95 * 5, summ())

# ---- since
fresh()
scan("d3", 0, "1.0.0")
ok("since str", post("/advisories/A1/exploited", {"day": 5, "since": "2"}, "F"), 422)
ok("since neg", post("/advisories/A1/exploited", {"day": 5, "since": -1}, "F"), 422)
ok("since > day", post("/advisories/A1/exploited", {"day": 5, "since": 6}, "F"), 422)
ok("since float", post("/advisories/A1/exploited", {"day": 5, "since": 2.0}, "F"), 422)
ok("since bool", post("/advisories/A1/exploited", {"day": 5, "since": True}, "F"), 422)
ok("amend publish day 3", post("/advisories", {"advisory_id": "A2", "package": "libz", "severity": 50, "likelihood": 10,
                                               "ranges": [{"introduced": None, "fixed": "1.1.0"}], "day": 3}, "F"), 201)
ok("before publication", post("/advisories/A2/exploited", {"day": 5, "since": 2}, "F"), 409, "before_publication")
b = ok("since", post("/advisories/A2/exploited", {"day": 5, "since": 3}, "F"), 200)["advisory"]
check("since sets exploited_day", b["exploited_day"] == 3, b)
ok("already", post("/advisories/A2/exploited", {"day": 6}, "F"), 409, "already_exploited")
check("past exploited flag", [e["exploited"] for e in exps(as_of=4) if e["advisory_id"] == "A2"] == [True] and
      [e["exploited"] for e in exps(as_of=2) if e["advisory_id"] == "A2"] == [], exps(as_of=4))

# ---- late scans
fresh()
ok("raise highest", post("/releases", {"package": "libq", "version": "1.0.0", "day": 20}, "F"), 201)
scan("d1", 6, "1.0.0")
check("late scan answer", exps(deployment_id="d1")[0]["opened_day"] == 6)
scan("d2", 6, None, 200)
scan("d2", 5, None, 409)
s, b = call("GET", "/summary", tok="O")
check("late scans do not raise highest", b["day"] == 20, b)
check("as_of 5 vs 6", [e["deployment_id"] for e in exps(as_of=5)] == [] and
      [e["deployment_id"] for e in exps(as_of=6)] == ["d1"], exps(as_of=6))
scan("d1", 8, "1.1.0")
check("closes at 8", exps() == [] and [e["version"] for e in exps(as_of=7)] == ["1.0.0"], exps())
scan("d1", 7, "1.0.0")      # a late scan between: running 1.0.0 only on day 7
check("scan between rewrites", exps() == [] and exps(as_of=7)[0]["opened_day"] == 6, exps(as_of=7))
s, d = call("GET", "/deployments/d1", tok="O")
check("deployment packages = last scan", d["deployment"]["packages"][0]["version"] == "1.1.0" and
      d["deployment"]["last_scan_day"] == 8, d)
s, d = call("GET", "/deployments/d1?as_of=7", tok="O")
check("deployment as of 7", d["deployment"]["packages"][0]["version"] == "1.0.0" and
      d["deployment"]["last_scan_day"] == 7, d)
# scan older than 14 below the highest
ok("release 25", post("/releases", {"package": "libq", "version": "1.1.0", "day": 25}, "F"), 201)
scan("d3", 11, None, 200)
scan("d3", 10, None, 409)
# other requests keep the plain rule
ok("release 24 stale", post("/releases", {"package": "libq", "version": "1.2.0", "day": 24}, "F"), 409, "stale_time")

# ---- known
fresh()
ok("known without as_of", call("GET", "/exposures?known=0", tok="O"), 422)
ok("known without as_of summary", call("GET", "/summary?known=0", tok="O"), 422)
scan("d1", 2, "1.1.0")
ok("release d5", post("/releases", {"package": "libq", "version": "1.0.0", "day": 5}, "F"), 201)
ok("release d8", post("/releases", {"package": "libq", "version": "1.1.0", "day": 8}, "F"), 201)
scan("d3", 6, "1.0.0")                  # late: accepted when the highest day is 8
ok("release d12", post("/releases", {"package": "libq", "version": "1.2.0", "day": 12}, "F"), 201)
ok("known < as_of", call("GET", "/summary?as_of=7&known=6", tok="O"), 422)
ok("known > highest", call("GET", "/summary?as_of=7&known=13", tok="O"), 422)
ok("known junk", call("GET", "/summary?as_of=7&known=x", tok="O"), 422)
ok("as_of before known", call("GET", "/summary?known=7&as_of=x", tok="O"), 422)
check("now", [e["deployment_id"] for e in exps(as_of=7)] == ["d3"], exps(as_of=7))
check("known 7: the late scan was not yet accepted", exps(as_of=7, known=7) == [] and
      summ(as_of=7, known=7)["open_exposures"] == 0, exps(as_of=7, known=7))
check("known 8: the late scan came before the first request after day 8",
      [e["deployment_id"] for e in exps(as_of=7, known=8)] == ["d3"])
check("known 12 = now", [e["deployment_id"] for e in exps(as_of=7, known=12)] == ["d3"])
# the flag
ok("flag since", post("/advisories/A1/exploited", {"day": 12, "since": 6}, "F"), 200)
check("known before the flag", all(e["exploited"] is False for e in exps(as_of=7, known=11)) and
      all(e["exploited"] is True for e in exps(as_of=7, known=12)) and
      all(e["exploited"] is True for e in exps(as_of=7)), exps(as_of=7))

# ---- acceptances
fresh()
scan("d1", 0, "1.0.0")
scan("d3", 0, "1.0.0")
ok("acc no key", call("POST", "/acceptances", {"deployment_id": "d1", "advisory_id": "A1", "until": 9, "day": 1}, "tt1", key=None), 422)
ok("acc role", post("/acceptances", {"deployment_id": "d1", "advisory_id": "A1", "until": 9, "day": 1}, "F"), 403)
ok("acc scanner", post("/acceptances", {"deployment_id": "d1", "advisory_id": "A1", "until": 9, "day": 1}, "S"), 403)
for name, body in (("until < day", {"deployment_id": "d1", "advisory_id": "A1", "until": 0, "day": 1}),
                   ("extra", {"deployment_id": "d1", "advisory_id": "A1", "until": 9, "day": 1, "from": 1}),
                   ("missing", {"deployment_id": "d1", "advisory_id": "A1", "day": 1}),
                   ("bad id", {"deployment_id": "d 1", "advisory_id": "A1", "until": 9, "day": 1}),
                   ("bad advisory id", {"deployment_id": "d1", "advisory_id": "A 1", "until": 9, "day": 1}),
                   ("list id", {"deployment_id": ["d1"], "advisory_id": "A1", "until": 9, "day": 1})):
    ok("acc " + name, post("/acceptances", body, "tt1"), 422, "validation_failed")
ok("acc unknown dep", post("/acceptances", {"deployment_id": "zz", "advisory_id": "A1", "until": 9, "day": 1}, "tt1"), 404)
ok("acc other team", post("/acceptances", {"deployment_id": "d2", "advisory_id": "A1", "until": 9, "day": 1}, "tt1"), 404)
ok("acc not exposed (d2 runs nothing)", post("/acceptances", {"deployment_id": "d2", "advisory_id": "A1", "until": 9, "day": 1}, "O"), 409, "not_exposed")
ok("acc unknown advisory", post("/acceptances", {"deployment_id": "d1", "advisory_id": "ZZ", "until": 9, "day": 1}, "tt1"), 409, "not_exposed")
b = ok("accept", post("/acceptances", {"deployment_id": "d1", "advisory_id": "A1", "until": 9, "day": 1}, "tt1"), 201)
check("acceptance answer", b == {"acceptance": {"deployment_id": "d1", "advisory_id": "A1", "from": 1, "until": 9}}, b)
e = [x for x in exps() if x["deployment_id"] == "d1"][0]
check("accepted_until", e["accepted_until"] == 9 and e["overdue"] is False, e)
check("other not accepted", [x for x in exps() if x["deployment_id"] == "d3"][0]["accepted_until"] is None)
sm = summ()
check("summary counts accepted, weighs nothing", sm["open_exposures"] == 2 and sm["risk"] == 1 * 50, sm)
check("as_of before acceptance", [x["accepted_until"] for x in exps(as_of=0)] == [None, None] and summ(as_of=0)["risk"] == 3 * 50 + 50, exps(as_of=0))
ok("accept later again", post("/acceptances", {"deployment_id": "d1", "advisory_id": "A1", "until": 20, "day": 3}, "O"), 201)
check("highest until", [x for x in exps(as_of=3) if x["deployment_id"] == "d1"][0]["accepted_until"] == 20)
# overdue ignored on accepted days
ok("accept long", post("/acceptances", {"deployment_id": "d1", "advisory_id": "A1", "until": 100, "day": 3}, "O"), 201)
ok("release d95", post("/releases", {"package": "libq", "version": "1.0.0", "day": 95}, "F"), 201)
rows = {x["deployment_id"]: x for x in exps()}
check("overdue d3 but not accepted d1", rows["d3"]["overdue"] is True and rows["d1"]["overdue"] is False, rows)
# a plan leaves accepted exposures alone
fresh()
scan("d1", 0, "1.0.0")
ok("accept d1", post("/acceptances", {"deployment_id": "d1", "advisory_id": "A1", "until": 9, "day": 0}, "O"), 201)
s, b = post("/plans", {"day": 1, "slots": 5}, "O")
check("plan skips accepted", b["plan"]["upgrades"] == [], b)
s, b = post("/plans", {"day": 10, "slots": 5}, "O")
check("plan after the acceptance ends", [u["deployment_id"] for u in b["plan"]["upgrades"]] == ["d1"], b)

# ---- export / import keep it all
s, doc = call("GET", "/_test/export", key=None)
check("export version", doc["version"] == 4, doc.get("version"))
ok("reset", call("POST", "/_test/reset", reset, key=None), 204)
ok("import", call("POST", "/_test/import", doc, key=None), 204)
s, doc2 = call("GET", "/_test/export", key=None)
check("round trip", doc == doc2)
ok("tampered", call("POST", "/_test/import", {**doc, "aseq": 1}, key=None), 422)
print("FAILS", len(fails), fails)
