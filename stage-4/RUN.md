# Exposure service (stage 4)

Pure Python 3.12 standard library: no dependencies to install, no network needed at run time.

## Build and start

```sh
docker build -t exposure-s4 .
docker run -d --name exposure -e PORT=8080 -p 8080:8080 exposure-s4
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
| `PLAN_ENOUGH`, `PLAN_EXTRA`, `PLAN_CHEAP`, `PLAN_MID`, `PLAN_QUALITY_WORK`, `PLAN_HARD_WORK`, `PLAN_SEARCH_WORK`, `PLAN_STOP_AFTER` | `3`, `10`, `60`, `600`, `3000`, `250000`, `150000`, `0.7` | Bounds of the planner's search (leave as is). All but the last are counts of work (pairs looked at plus nodes searched), so a plan depends only on the state. Single upgrades are always evaluated, whatever the budget. The last is a wall-clock emergency stop in seconds. |
| `SLOW_LOG` | (unset) | Seconds; requests slower than this are written to stderr (diagnostics only). |
| `STAGE4_VERIFY` | (unset) | `1` re-derives every late-scan update from scratch and reports a mismatch on stderr (testing only; slow). |

## What stage 4 adds

* **Amendments and withdrawals.** `POST /advisories/{id}/amendments` (a new revision: severity
  and/or ranges) and `POST /advisories/{id}/withdrawal` carry `amended_day` /
  `withdrawn_day`. Exposures are replayed by moment (day, then the order requests were accepted),
  so an amendment that widens or narrows the ranges opens or closes exposures on its day, and a
  withdrawal closes them all. Severity (and so `fix_by`) is the severity in force on the day read.
* **Exploited `since`.** `POST /advisories/{id}/exploited` takes an optional `since` day: `422`
  when it is not a day or is after the request's day, `409 before_publication` when it is before
  the advisory's published day (checked after `withdrawn` and `already_exploited`).
* **Late scans.** A scan may come in up to 14 days below the highest day accepted so far (older
  is `409 stale_time`); it never raises the highest day. It is placed in its deployment's scan
  history by day and the exposures between it and the next scan are worked out again (only for
  packages whose version differs from the scan before it).
* **`known=<day>`** on `GET /exposures`, `GET /summary`, `GET /deployments/{id}` (with `as_of`):
  the view as it stood after the requests accepted before the first request accepted with a day
  above `known` (late scans and exploited flags accepted afterwards are left out). `known` needs `as_of`; it is `422` unless a day from `as_of` to the
  highest accepted day (and not below the first readable day).
* **Acceptances.** `POST /acceptances` (`deployment_id`, `advisory_id`, `accepted_until`): the
  exposure stays listed with `accepted_until`, `overdue` false and weight 0 while the acceptance
  covers the day read; the planner ignores exposures accepted on the plan day.
* **Failed upgrades** change nothing.
* **Export `version: 4`**; `POST /_test/import` reads versions 1-4. After importing an older
  document the history below its highest day is unknown: late scans below that day are `409
  stale_time`, and `known` below it is `422`; `as_of` as in stage 3.
* Everything carried over from stages 1-3 (ecosystems and version rules, slot-sharing planner with
  rule 4, yanks, freezes, `requires`/`via`, `as_of`, dashboard) is unchanged.

## Durability

Every state-changing request is appended to `journal.log` and `fsync`ed (group commit) before
the response is sent, so everything the service has answered survives a SIGKILL. On start the
journal is replayed (a torn, never-acknowledged final line is discarded). Idempotent responses
are replayed from the journal too, so an `Idempotency-Key` repeat after a restart returns the
original answer. `POST /_test/reset` and `POST /_test/import` atomically replace the journal with
a single snapshot record. At the data limits (300 deployments x 30 packages, 180 days) a restart
replay takes about 5 s and an import of the service's own export about 5 s.

## Own tests (against a running service; stdlib only unless noted)

`tests/stage4_checks.py <url>` (amendments, withdrawals, since, late scans, known, acceptances,
planning, export/import round trip), `tests/stage3_checks.py <url>`, `tests/stage2_checks.py <url>`,
`tests/edge_checks.py <url>` (stage 1-3 behaviour), `tests/typefuzz.py <url>` (type confusion in
every body, query and import document; no 5xx), `tests/run_quarter.py <url> <seed> small|large
[stage [profile]]` (harness simulator, needs `httpx` and `EXPOSURE_TEST_DIR` = the harness
`challenges/exposure/test` folder), `tests/dashboard_browser.py <url>` (playwright),
`tests/latency_world.py <seed> <requires-density> <port>` (plan latency at the data limits).
