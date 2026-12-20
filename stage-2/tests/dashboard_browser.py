import sys, httpx
from playwright.sync_api import sync_playwright, expect
BASE = sys.argv[1]
c = httpx.Client(base_url=BASE, timeout=5)
reset = {"teams": [{"team_id": "t1", "token": "tt1"}], "deployments": [
    {"deployment_id": "d1", "team_id": "t1", "criticality": 3, "windows": [0]},
    {"deployment_id": "d2", "team_id": "t1", "criticality": 2, "windows": [0]}],
    "feed_token": "F", "scanner_token": "S", "ops_token": "O"}
assert c.post("/_test/reset", json=reset).status_code == 204
n = [0]
def post(path, body, tok):
    n[0] += 1
    r = c.post(path, json=body, headers={"Authorization": "Bearer " + tok, "Idempotency-Key": f"k{n[0]}"})
    assert r.status_code < 300, (path, r.text)
for e, v in (("wren", ["1.0.0", "1.1.0"]), ("heron", ["1.0", "1.1"]), ("plain", ["1.0.0", "1.1.0"])):
    for x in v: post("/releases", {"ecosystem": e, "package": "libz", "version": x, "day": 0}, "F")
for i, e in enumerate(("wren", "heron", "plain")):
    post("/advisories", {"advisory_id": f"A{i}", "ecosystem": e, "package": "libz", "ranges": [{"introduced": None, "fixed": [ "1.1.0","1.1","1.1.0"][i]}], "severity": 95 if i == 0 else 50, "likelihood": 10, "day": 0}, "F")
post("/deployments/d1/scans", {"day": 0, "packages": [{"ecosystem": "wren", "package": "libz", "version": "1.0.0"}, {"ecosystem": "heron", "package": "libz", "version": "1.0"}, {"ecosystem": "plain", "package": "libz", "version": "1.0.0"}]}, "S")
post("/deployments/d2/scans", {"day": 10, "packages": [{"ecosystem": "heron", "package": "libz", "version": "1.0.0.0"}]}, "S")
post("/advisories/A1/exploited", {"day": 10}, "F")
tid = lambda t: f'[data-testid="{t}"]'
with sync_playwright() as p:
    b = p.chromium.launch(); page = b.new_page()
    errs = []; page.on("pageerror", lambda e: errs.append(str(e))); page.on("console", lambda m: errs.append(m.text) if m.type == "error" else None)
    reqs = []; page.on("request", lambda r: reqs.append(r.url))
    page.goto(BASE + "/dashboard")
    for t in ("summary-day", "summary-open-exposures", "summary-overdue", "summary-exploited-open", "summary-risk", "exposures", "dashboard-error"):
        assert not page.locator(tid(t)).is_visible(), t
    # the filter is usable before open: no fleet, no error; open then uses it
    assert page.locator(tid("exposures-ecosystem")).is_visible()
    page.select_option(tid("exposures-ecosystem"), "heron")
    page.wait_for_timeout(300)
    assert not page.locator(tid("dashboard-error")).is_visible() and not page.locator(tid("summary-day")).is_visible()
    assert page.locator(tid("exposures-ecosystem")).input_value() == "heron"
    # bad token
    page.fill(tid("dashboard-token"), "nope"); page.click(tid("dashboard-open"))
    expect(page.locator(tid("dashboard-error"))).to_be_visible()
    print("error text:", page.locator(tid("dashboard-error")).inner_text())
    assert not page.locator(tid("summary-day")).is_visible() and not page.locator(tid("exposures")).is_visible()
    assert page.locator(tid("exposures-ecosystem")).is_visible()
    page.select_option(tid("exposures-ecosystem"), "wren")      # after an error: still no error churn
    page.wait_for_timeout(300)
    assert not page.locator(tid("summary-day")).is_visible()
    page.select_option(tid("exposures-ecosystem"), "heron")
    # non-ops token
    page.fill(tid("dashboard-token"), "S"); page.click(tid("dashboard-open"))
    expect(page.locator(tid("dashboard-error"))).to_be_visible()
    assert not page.locator(tid("exposure-d1/A0")).count()
    # ops
    page.fill(tid("dashboard-token"), "O"); page.click(tid("dashboard-open"))
    expect(page.locator(tid("summary-day"))).to_be_visible()
    assert not page.locator(tid("dashboard-error")).is_visible()
    s = c.get("/summary", headers={"Authorization": "Bearer O"}).json()
    for k, v in s.items():
        got = page.locator(tid("summary-" + k.replace("_", "-"))).inner_text().strip()
        assert got == str(v), (k, got, v)
    assert page.locator(tid("exposures") + " > *").count() == 2      # opened with the chosen filter (heron)
    page.select_option(tid("exposures-ecosystem"), "")
    page.wait_for_function("document.querySelectorAll('[data-testid=exposures] > *').length == 4")
    rows = page.locator(tid("exposures") + " > *")
    print("rows", rows.count(), [rows.nth(i).get_attribute("data-testid") for i in range(rows.count())])
    assert rows.count() == 4
    r = "exposure-d1/A0"
    assert page.locator(tid(r + "-package")).inner_text() == "wren libz"
    assert page.locator(tid(r + "-version")).inner_text() == "1.0.0"
    assert page.locator(tid(r + "-due")).inner_text() == "7"
    assert page.locator(tid(r + "-state")).inner_text() == "overdue"
    assert page.locator(tid("exposure-d2/A1-state")).inner_text() == "exploited"
    assert page.locator(tid("exposure-d2/A1-version")).inner_text() == "1.0.0.0"
    opts = page.locator(tid("exposures-ecosystem") + " option")
    print("options", [opts.nth(i).get_attribute("value") for i in range(opts.count())])
    page.select_option(tid("exposures-ecosystem"), "heron")
    page.wait_for_function("document.querySelectorAll('[data-testid=exposures] > *').length == 2")
    print("heron rows", [page.locator(tid("exposures") + " > *").nth(i).get_attribute("data-testid") for i in range(2)])
    # refresh keeps token and filter
    post("/deployments/d1/changes", {"day": 11, "criticality": 5}, "O")
    post("/plans", {"day": 12, "slots": 0}, "O")
    page.fill(tid("dashboard-token"), "garbage")
    page.click(tid("dashboard-refresh"))
    page.wait_for_function("document.querySelector('[data-testid=summary-day]').textContent == '12'")
    assert page.locator(tid("exposures") + " > *").count() == 2
    assert page.locator(tid("exposures-ecosystem")).input_value() == "heron"
    assert page.locator(tid("exposure-d1/A1-state")).inner_text() == "exploited"
    page.select_option(tid("exposures-ecosystem"), "")
    page.wait_for_function("document.querySelectorAll('[data-testid=exposures] > *').length == 4")
    assert all(u.startswith(BASE) or u.startswith("data:") for u in reqs), reqs
    print("page errors:", errs)
    b.close()
print("DASHBOARD OK")
