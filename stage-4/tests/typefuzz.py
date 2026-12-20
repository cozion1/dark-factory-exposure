"""Type-confusion sweep: no body, path or query value may produce a 5xx.
usage: typefuzz.py URL"""
import copy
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
        key = "z%d" % n[0]
    if key:
        h["Idempotency-Key"] = key
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE + p, data=data, method=m, headers=h)
    try:
        r = urllib.request.urlopen(req)
        return r.status
    except urllib.error.HTTPError as e:
        return e.code


reset = {"teams": [{"team_id": "t1", "token": "tt1"}],
         "deployments": [{"deployment_id": "d1", "team_id": "t1", "criticality": 3, "windows": [0, 1]}],
         "feed_token": "F", "scanner_token": "S", "ops_token": "O"}
BAD = [[1], {"a": 1}, None, True, 1, 1.5, "", "x" * 300, [], {}, "\u00e9", -1, 10 ** 30]
cases = [
    ("POST", "/_test/reset", None, reset),
    ("POST", "/releases", "F", {"ecosystem": "wren", "package": "libz", "version": "1.0.0", "day": 0}),
    ("POST", "/releases", "F", {"ecosystem": "wren", "package": "app", "version": "1.0.0", "day": 0,
                                "requires": [{"package": "libz", "range": {"introduced": "1.0.0", "fixed": "2.0.0"}}]}),
    ("POST", "/yanks", "F", {"ecosystem": "wren", "package": "libz", "version": "1.0.0", "day": 0}),
    ("POST", "/advisories", "F", {"advisory_id": "A9", "ecosystem": "wren", "package": "libz",
                                  "ranges": [{"introduced": "1.0.0", "fixed": "1.1.0"}],
                                  "severity": 5, "likelihood": 5, "day": 0}),
    ("POST", "/advisories/A9/exploited", "F", {"day": 0}),
    ("POST", "/advisories/A9/exploited", "F", {"day": 1, "since": 0}),
    ("POST", "/advisories/A9/amendments", "F", {"day": 0, "severity": 5,
                                                "ranges": [{"introduced": "1.0.0", "fixed": "1.1.0"}]}),
    ("POST", "/advisories/A9/withdrawal", "F", {"day": 0}),
    ("POST", "/acceptances", "O", {"deployment_id": "d1", "advisory_id": "A9", "until": 3, "day": 0}),
    ("POST", "/deployments/d1/scans", "S", {"day": 0, "packages": [
        {"ecosystem": "wren", "package": "libz", "version": "1.0.0"}]}),
    ("POST", "/deployments/d1/changes", "O", {"day": 0, "criticality": 2, "windows": [1, 2]}),
    ("POST", "/freezes", "O", {"deployment_id": "d1", "from": 1, "until": 2, "day": 0}),
    ("POST", "/tokens", "O", {"team_id": "t1", "token": "new", "day": 0}),
    ("POST", "/plans", "O", {"day": 0, "slots": 3}),
]


def mutations(obj, path=()):
    """Every copy of obj with exactly one value (at any depth) replaced, or one key added/removed."""
    if isinstance(obj, dict):
        for k in list(obj):
            for bad in BAD:
                c = copy.deepcopy(obj); c[k] = bad; yield c
            c = copy.deepcopy(obj); del c[k]; yield c
            for sub in mutations(obj[k]):
                c = copy.deepcopy(obj); c[k] = sub; yield c
        c = copy.deepcopy(obj); c["zz"] = [1]; yield c
    elif isinstance(obj, list):
        for i in range(len(obj)):
            for bad in BAD:
                c = copy.deepcopy(obj); c[i] = bad; yield c
            for sub in mutations(obj[i]):
                c = copy.deepcopy(obj); c[i] = sub; yield c
        yield []
        yield obj + obj


bad_status = []
total = 0
for method, path, tok, body in cases:
    for whole in BAD:
        total += 1
        st = call(method, path, whole, tok)
        if st >= 500:
            bad_status.append((path, whole, st))
    for mut in mutations(body):
        if path == "/_test/reset":
            st = call(method, path, mut, tok, key=None)
            call("POST", "/_test/reset", reset, None, key=None)
        else:
            call("POST", "/_test/reset", reset, None, key=None)
            for pre in cases[1:4]:
                if pre[1] != path:
                    call(pre[0], pre[1], pre[3], pre[2])
            st = call(method, path, mut, tok)
        total += 1
        if st >= 500:
            bad_status.append((path, mut, st))
call("POST", "/_test/reset", reset, None, key=None)
for q in ("as_of=0&known=%5B1%5D", "as_of=0&known=%7B%7D", "as_of=0&known=-1", "known=1", "known=%5B%5D",
          "as_of=%5B%5D&known=1", "as_of=0&known=0&known=1", "as_of=0&known=99999999999999999999",
          "as_of=%5B1%5D", "as_of=%7B%7D", "as_of=-1", "as_of=1.5", "as_of=99999999999999999999", "as_of=0&limit=%5B%5D",
          "limit=%5B1%5D", "after=%7B%7D", "ecosystem=%5B%5D", "deployment_id=%5B%5D", "limit=1&limit=2", "after=a/b/c", "x=1"):
    total += 1
    st = call("GET", "/exposures?" + q, None, "O", key=None)
    if st >= 500:
        bad_status.append((q, st))
for tok in ("", "Bearer", "x" * 5000):
    pass
for path in ("/summary?as_of=0&known=%5B%5D", "/summary?known=%7B%7D", "/summary?as_of=0&known=zz",
             "/summary?as_of=%5B%5D", "/summary?as_of=zz", "/deployments/d1?as_of=%7B%7D", "/deployments/d1?as_of=-5"):
    total += 1
    st = call("GET", path, None, "O", key=None)
    if st >= 500:
        bad_status.append((path, st))
# import with garbage documents
for doc in ([1], {"format": "exposure-state", "version": [1]}, {"format": ["x"], "version": 1}, {"format": "exposure-state", "version": 2, "checksum": {}}, "x", None, 5):
    total += 1
    st = call("POST", "/_test/import", doc, None, key=None)
    if st >= 500:
        bad_status.append(("import", doc, st))
print("cases", total, "5xx", len(bad_status))
for b in bad_status[:20]:
    print(b)
sys.exit(1 if bad_status else 0)
