# Exposure service (stage 1)

Pure Python 3.12 standard library: no dependencies to install, no network needed at run time.

## Build and start

```sh
docker build -t exposure-s1 .
docker run -d --name exposure -e PORT=8080 -p 8080:8080 exposure-s1
curl http://127.0.0.1:8080/health
```

## Configuration

| Variable   | Default | Meaning |
|------------|---------|---------|
| `PORT`     | `8080`  | TCP port the service listens on (all interfaces). |
| `DATA_DIR` | `/data` | Directory holding the durable journal (`journal.log`). Declared as a `VOLUME`; it survives `docker restart` / `docker kill` + `docker start`. |

## Durability

Every state-changing request is appended to `journal.log` and `fsync`ed before the response is
sent, so everything the service has answered survives a SIGKILL. On start the journal is
replayed (a torn, never-acknowledged final line is discarded). `POST /_test/reset` and
`POST /_test/import` atomically replace the journal with a single snapshot record.

## Test helpers

`POST /_test/reset`, `GET /_test/export`, `POST /_test/import` (no token required). The export
document is the service's own format (`format: exposure-state`, with a checksum); anything else
imported is `422 validation_failed` and changes nothing.

## Own tests

`tests/edge_checks.py <base-url>` exercises validation, check order, idempotency, pagination,
tokens, export/import and 50-way concurrency against a running service (stdlib only).
`tests/run_quarter.py <base-url> <seed> small|large` plays a generated quarter with the
harness simulator (`EXPOSURE_TEST_DIR` = the harness `challenges/exposure/test` folder; needs
`httpx`) and audits every answer. `PLAN_POLICY=baseline` runs the spec's §14 policy instead of
the default planner (for comparing losses).
