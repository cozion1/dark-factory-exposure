# Exposure service (stage 2)

Pure Python 3.12 standard library: no dependencies to install, no network needed at run time.

## Build and start

```sh
docker build -t exposure-s2 .
docker run -d --name exposure -e PORT=8080 -p 8080:8080 exposure-s2
curl http://127.0.0.1:8080/health
# dashboard: open http://127.0.0.1:8080/dashboard in a browser and paste the ops token
```

## Configuration

| Variable   | Default | Meaning |
|------------|---------|---------|
| `PORT`     | `8080`  | TCP port the service listens on (all interfaces). |
| `DATA_DIR` | `/data` | Directory holding the durable journal (`journal.log`). Declared as a `VOLUME`; it survives `docker restart` / `docker kill` + `docker start`. |
| `GAP_POW`  | `0.4`   | Tuning of the planner's next-window weighting (leave as is). |
| `PLAN_POLICY` | (unset) | `baseline` runs the spec's starting policy instead of the default planner (for comparing losses). |

## What stage 2 adds

* Ecosystems `plain`, `wren`, `heron`, `crane`: a package is `(ecosystem, package)`; four
  version parsers/orders; "same version" (neither older) is used everywhere (releases, scans,
  ranges, yanks); records keep the version text as given.
* Plans count slots (one per plain upgrade, one per non-plain package+version however many
  deployments), skip yanked releases and deployments frozen on the plan's day.
* `POST /yanks`, `POST /freezes`, `GET /exposures?ecosystem=`.
* `GET /dashboard`: one self-contained page (inline CSS/JS, no external hosts); it fetches
  `/summary` and `/exposures?limit=50[&ecosystem=..]` from the same origin with the ops token.
* `POST /_test/import` accepts this service's export (`format: exposure-state`, `version: 2`)
  and the stage-1 service's export (`version: 1`; every package is plain; responses completed
  before the export are repeated verbatim, i.e. without ecosystem fields). Anything else, or
  any tampered document, is `422 validation_failed` and changes nothing.

## Durability

Every state-changing request is appended to `journal.log` and `fsync`ed (group commit) before
the response is sent, so everything the service has answered survives a SIGKILL. On start the
journal is replayed (a torn, never-acknowledged final line is discarded). `POST /_test/reset`
and `POST /_test/import` atomically replace the journal with a single snapshot record.

## Own tests

`tests/edge_checks.py <base-url>` (stage-1 behaviour), `tests/stage2_checks.py <base-url>`
(ecosystems, versions, slots, yanks, freezes, dashboard served), `tests/run_quarter.py
<base-url> <seed> small|large [stage]` (harness simulator, `EXPOSURE_TEST_DIR` = the harness
`challenges/exposure/test` folder, needs `httpx`).
`tests/dashboard_browser.py <base-url>` drives `/dashboard` in headless Chromium (needs
playwright and `httpx`): empty page, bad/non-ops token, ops token, ecosystem filter, refresh.
