# Exposure service (stage 3)

Pure Python 3.12 standard library: no dependencies to install, no network needed at run time.

## Build and start

```sh
docker build -t exposure-s3 .
docker run -d --name exposure -e PORT=8080 -p 8080:8080 exposure-s3
curl http://127.0.0.1:8080/health
# dashboard: open http://127.0.0.1:8080/dashboard in a browser and paste the ops token
```

## Configuration

| Variable   | Default | Meaning |
|------------|---------|---------|
| `PORT`     | `8080`  | TCP port the service listens on (all interfaces). |
| `DATA_DIR` | `/data` | Directory holding the durable journal (`journal.log`). Declared as a `VOLUME`; it survives `docker restart` / `docker kill` + `docker start`. |
| `GAP_POW`  | `0.4`   | Tuning of the planner's next-window weighting (leave as is). |
| `PLAN_POLICY` | (unset) | `baseline` runs an approximation of the spec's starting policy instead of the default planner (for comparing losses; slow). |
| `PLAN_ENOUGH`, `PLAN_EXTRA`, `PLAN_CHEAP`, `PLAN_MID`, `PLAN_QUALITY_WORK`, `PLAN_HARD_WORK`, `PLAN_SEARCH_WORK`, `PLAN_STOP_AFTER` | `3`, `10`, `60`, `600`, `3000`, `250000`, `150000`, `0.7` | Bounds of the planner's search (leave as is). All but the last are counts of work (pairs looked at plus nodes searched), so a plan depends only on the state: sets kept and extra nodes once a first set is found; nodes of the first bounded search per exposure and of the second look; work after which the best-order search gives way to one ranked pass, after which no repair search is started, and after which the exhaustive rule-4 completion stops; and a wall-clock emergency stop in seconds (a last resort: the budgets normally bind first, but in the heaviest worlds measured it can still be reached). Single upgrades are always evaluated, whatever the budget. |

## What stage 3 adds

* Releases carry `requires` (up to 10 `{package, range}` of the same ecosystem; `[]` when none).
* Every exposure carries `via`: the top-level packages (run by the deployment, required by no
  other package it runs) that reach the exposed package through the requirements of the
  releases the deployment runs; package names in string order, `[]` when none reaches it.
* Plans keep every requirement of and on an upgraded package holding after a deployment's
  upgrades are carried out together (a requirement on a package the deployment does not run
  does not hold). The planner searches sets of upgrades of one deployment (repairing a broken
  requirement by moving the required package into its range or the requiring one to a newer
  release, each package at most once) and keeps adding the most valuable set that fits the
  slots (shared slots as in stage 2) until none that closes an open exposure still fits, so
  rule 4 holds exactly.
* `as_of=<day>` on `GET /exposures`, `GET /summary` and `GET /deployments/{id}`: the state at
  the end of that day. History is kept as exposure intervals (open day, close day, version
  texts per scan), per-deployment scan and change history, advisories with exploited days.
  Order of checks on `/exposures`: deployment_id 404, limit, after, ecosystem, as_of (422 when not
  plain decimal digits, above the highest accepted day, or below the first readable day).
* Export format `version: 3` (history included); `POST /_test/import` also reads versions 1 and
  2 (stage-1 / stage-2 exports). After such an import the history before the document's highest
  day is unknown, so `as_of` below that day is `422`; from that day on it works.
* Journal records for plans carry the plan, so restart replay does not search again.
* `as_of` reads: the fleet of a past day is kept (summary), listings walk the interval history
  lazily with cached `via` and sorted keys, so concurrent reads of different days stay cheap.
* A package's "no closing set exists" result is remembered per deployment and package until a scan
  or change of that deployment, or a release, yank or advisory of a package the search met.
* Plans in very large worlds are bounded by work counts (see the knobs above): past the budget the
  planner takes sets in one ranked pass and the exhaustive rule-4 completion stops, but every pending
  pair always gets a last cheap look for a single upgrade. In a pathological world (every release
  requiring others with narrow ranges, density 1.0, ten thousand open exposures) a closing set of
  3-4 upgrades can then stay unfound; at requires density up to 0.9 none was missed in the runs.
* `as_of` reads: the fleet of a past day is kept (summary), listings walk the interval history
  lazily with cached `via` and sorted keys, so concurrent reads of different days stay cheap.
* A package's "no closing set exists" result is remembered per deployment and package until a scan
  or change of that deployment, or a release, yank or advisory of a package the search met.
* Plans in very large worlds are bounded in time (see the knobs above): past the budget the
  planner takes sets in one ranked pass, and past the deadline the exhaustive rule-4 completion
  is cut off (a pathological world, every release requiring others with narrow ranges, can then
  leave a closing set unfound).

## Durability

Every state-changing request is appended to `journal.log` and `fsync`ed (group commit) before
the response is sent, so everything the service has answered survives a SIGKILL. On start the
journal is replayed (a torn, never-acknowledged final line is discarded). `POST /_test/reset`
and `POST /_test/import` atomically replace the journal with a single snapshot record.

## Own tests (against a running service; stdlib only unless noted)

`tests/stage3_checks.py <url>` (requires, via, as_of, the spec's api/worker/libz example,
export/import), `tests/stage2_checks.py <url>`, `tests/edge_checks.py <url>` (stage 1/2
behaviour), `tests/typefuzz.py <url>` (type confusion in every body, query and import
document; no 5xx), `tests/run_quarter.py <url> <seed> small|large [stage [profile]]` (harness
simulator, needs `httpx` and `EXPOSURE_TEST_DIR` = the harness `challenges/exposure/test`
folder), `tests/dashboard_browser.py <url>` (playwright), `tests/latency_world.py <seed> <requires-density> <port>` (plan latency at the data limits: 300 deployments, 3,000 releases with `requires`, 600 advisories, about 15k open exposures; the first plans must stay under the 1 s limit).
