# orderflow-app

[![ci](https://github.com/lvtchuai/orderflow-app/actions/workflows/ci.yml/badge.svg)](https://github.com/lvtchuai/orderflow-app/actions/workflows/ci.yml)

A small order service used as the workload for a GitOps platform project.
It is deliberately simple; what matters is that it is **observable** and that
it can be **broken on purpose**.

```
client ──POST /orders──▶ API (FastAPI) ──LPUSH──▶ Redis ──BRPOP──▶ worker
                          │                                         │
                          └── /metrics :8000                        └── /metrics :9100
```

Deployment manifests live in a separate repository:
[orderflow-gitops](https://github.com/lvtchuai/orderflow-gitops).

## Run it

Requires Docker.

```bash
docker compose up --build

curl -X POST localhost:8000/orders \
  -H 'content-type: application/json' -d '{"item":"book","quantity":2}'
curl localhost:8000/orders/<id>     # status goes pending -> processing -> done
curl localhost:8000/metrics         # API metrics
curl localhost:9100/metrics         # worker metrics
```

## Endpoints

| Endpoint | Purpose |
|---|---|
| `POST /orders` | Accept an order and queue it (returns `202`) |
| `GET /orders/{id}` | Read an order and its status |
| `GET /healthz` | Liveness: the process is up |
| `GET /readyz` | Readiness: Redis is reachable |
| `GET /metrics` | Prometheus metrics |
| `GET /demo` | A page that calls the API five times a second and draws who answered |

Every response carries `X-App-Version` (the image version). When `APP_REVISION` is set,
responses also carry `X-App-Revision`. In Kubernetes the Helm chart sets it to the
Rollout's pod template hash, which tells the old version from the new one during a
canary release even when both run the same image.

### The demo page

`/demo` reads one order in a loop and draws each request as a square, coloured by the
revision (or version) that answered it. A failed request is red with a cross and keeps
an outline in its version's colour. A table above it shows each version's share of the
last 60 seconds and how much of that failed.

The page uses relative URLs, so it also works behind a path prefix. That matters in
Kubernetes: `kubectl port-forward` connects to a single pod and would show one version
only, while the API server's service proxy picks a pod per request:

```bash
kubectl proxy --port 8001
# then open
# http://localhost:8001/api/v1/namespaces/dev/services/orderflow-api:8000/proxy/demo
```

The page itself is left out of request metrics, logs and traces, like the probes. The
requests it sends to `/orders` are real and are counted.

## Simulating a bad release

| Variable | Effect |
|---|---|
| `ERROR_RATE` | Fraction of `/orders` requests that return `500` (0 to 1) |
| `LATENCY_MS` | Delay added to every `/orders` request |

Other settings: `ORDER_TTL_SECONDS` (default 86400) is how long an order stays readable before Redis removes it.

```bash
ERROR_RATE=0.5 docker compose up --build
```

Health and metrics endpoints are never affected, so the pod stays "healthy"
while users see errors. That is the situation the canary analysis has to catch.

## Metrics

| Metric | Type | Service |
|---|---|---|
| `http_requests_total{method,path,status}` | counter | API |
| `http_request_duration_seconds{method,path}` | histogram | API |
| `orders_created_total` | counter | API |
| `orders_processed_total{result}` | counter | worker |
| `order_processing_duration_seconds` | histogram | worker |
| `orders_queue_depth` | gauge | worker |
| `app_info{service,version}` | gauge | both |

## Tracing

Tracing uses OpenTelemetry and is off by default. It is switched on by one
environment variable, read by both the API and the worker:

| Variable | Effect |
|---|---|
| `OTEL_EXPORTER_OTLP_ENDPOINT` | Send spans over OTLP gRPC to this address, e.g. `http://tempo.monitoring:4317` |
| `OTEL_RESOURCE_ATTRIBUTES` | Extra attributes on every span, e.g. `deployment.environment.name=dev` |

One order is one trace, although the API and the worker only talk through a
Redis queue. The API stores its trace context (`traceparent`) with the order
and the worker continues that trace when it picks the order up:

```
orderflow-api     POST /orders            1.2 ms
orderflow-api       HSET EXPIRE LPUSH     0.3 ms
orderflow-worker    process order       201.9 ms   (started 339 ms later: time in the queue)
orderflow-worker      EXISTS              0.1 ms
orderflow-worker      HSET                0.1 ms
orderflow-worker      HSET                0.4 ms
```

Every log line written while a request or an order is handled carries the
`trace_id` and `span_id` of the span it was written in, so a log line leads
to its trace and a trace leads to its log lines:

```json
{"level": "INFO", "msg": "order processed", "service": "worker", "order_id": "6f1c...", "trace_id": "a593503ddf0e2dfbb47286d643978c9f", "span_id": "5b0e..."}
```

Probes, metric scrapes and the worker's polling of the queue produce no
traces: the three ops paths are excluded, and a sampler drops Redis calls
that are not part of a request or an order.

## CI pipeline

Defined in [`.github/workflows/ci.yml`](.github/workflows/ci.yml).

| Job | Runs on | What it does |
|---|---|---|
| lint and test | every pull request and push to `main` | `ruff`, `pytest` |
| build and scan image | after tests pass | builds the image, boots it and calls `/healthz`, scans it with Trivy |
| publish image | push to `main` only | pushes `ghcr.io/lvtchuai/orderflow-app:<git sha>` for amd64 and arm64 |
| update dev in gitops repo | push to `main` only | writes the new image tag to [orderflow-gitops](https://github.com/lvtchuai/orderflow-gitops); Argo CD then deploys it to `dev` |

- The scan fails the build on HIGH or CRITICAL vulnerabilities that have a fix.
- Images are tagged with the commit SHA only. There is no `latest`.
- Actions are pinned to commit SHAs, and only the publish job can write packages.
- CI never talks to the cluster. The last job only commits to the gitops repository, using a deploy key that can write to that one repository.

## Design decisions

- **One image, two commands.** The API and the worker ship in the same image,
  so there is one build, one scan and one version to promote.
- **`path` label uses the route template**, not the raw URL, to keep metric
  cardinality bounded.
- **Probes and scrapes are excluded from request metrics**, so they do not
  dilute the error rate or the latency histogram.
- **Liveness does not check Redis.** If it did, a Redis outage would restart
  every API pod and make recovery slower. Readiness checks Redis instead.
- **The worker handles `SIGTERM`**: it finishes the order in hand, then exits.

## Known limitations

- The queue uses `BRPOP`, so an order is lost if the worker is killed
  (`SIGKILL`, OOM) while processing it. A reliable queue would move the id to
  a processing list with `BLMOVE` and re-queue it on failure.
- Redis is the only datastore and has no persistence configured.
- Orders expire after `ORDER_TTL_SECONDS`; this is a queue demo, not a system of record.

## Development

```bash
make venv    # create .venv (needs uv)
make test
make lint
make lock    # re-pin dependencies after editing requirements*.in
```
