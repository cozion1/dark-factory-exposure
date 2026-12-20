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
| `PLAN_ENOUGH`, `PLAN_EXTRA` | `3`, `10` | Bounds of the planner's search for upgrade sets once a first set is found (leave as is). |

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
