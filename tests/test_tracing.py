import logging
from dataclasses import replace

from opentelemetry.trace import SpanKind, StatusCode

from orderflow.api import app
from orderflow.config import get_settings
from orderflow.store import QUEUE_KEY, order_key
from orderflow.tracing import setup_tracing
from orderflow.worker import Worker


def by_name(spans):
    return {span.name: span for span in spans()}


def test_tracing_is_off_without_an_endpoint(monkeypatch):
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)

    assert setup_tracing("api", "test") is False


def test_request_creates_a_server_span_named_after_the_route(client, spans):
    order_id = client.post("/orders", json={"item": "book", "quantity": 1}).json()["id"]
    client.get(f"/orders/{order_id}")

    found = by_name(spans)
    assert found["POST /orders"].kind == SpanKind.SERVER
    # The route template, never the raw URL: same rule as for metric labels.
    assert "GET /orders/{order_id}" in found
    assert not any(order_id in name for name in found)


def test_redis_calls_are_children_of_the_request(client, spans):
    client.post("/orders", json={"item": "book", "quantity": 1})

    request = by_name(spans)["POST /orders"]
    redis_spans = [span for span in spans() if span.kind == SpanKind.CLIENT]
    assert redis_spans, "the Redis transaction should produce a span"
    assert all(span.context.trace_id == request.context.trace_id for span in redis_spans)


def test_probes_and_scrapes_leave_no_spans(client, spans):
    client.get("/healthz")
    client.get("/demo")
    client.get("/readyz")
    client.get("/metrics")

    # Not even the Redis ping made by the readiness probe.
    assert spans() == ()


def test_failed_request_is_marked_as_an_error(client, spans):
    app.dependency_overrides[get_settings] = lambda: replace(get_settings(), error_rate=1.0)

    client.post("/orders", json={"item": "book", "quantity": 1})

    assert by_name(spans)["POST /orders"].status.status_code == StatusCode.ERROR


def test_worker_continues_the_trace_started_by_the_api(client, sync_redis, spans):
    order_id = client.post("/orders", json={"item": "pen", "quantity": 1}).json()["id"]
    worker = Worker(sync_redis, replace(get_settings(), worker_process_ms=0))

    worker.process(sync_redis.rpop(QUEUE_KEY))

    found = by_name(spans)
    request, work = found["POST /orders"], found["process order"]
    assert work.context.trace_id == request.context.trace_id
    assert work.parent.span_id == request.context.span_id
    assert work.kind == SpanKind.CONSUMER
    assert work.attributes["order.id"] == order_id


def test_worker_redis_calls_belong_to_the_order_trace(client, sync_redis, spans):
    client.post("/orders", json={"item": "pen", "quantity": 1})
    worker = Worker(sync_redis, replace(get_settings(), worker_process_ms=0))

    worker.process(sync_redis.rpop(QUEUE_KEY))

    work = by_name(spans)["process order"]
    children = [
        span for span in spans() if span.parent and span.parent.span_id == work.context.span_id
    ]
    assert children, "the status updates should be spans under the worker span"
    assert all(span.kind == SpanKind.CLIENT for span in children)


def test_trace_context_is_stored_but_not_returned(client, sync_redis):
    order_id = client.post("/orders", json={"item": "book", "quantity": 1}).json()["id"]

    assert sync_redis.hget(order_key(order_id), "traceparent").startswith("00-")
    assert "traceparent" not in client.get(f"/orders/{order_id}").json()


def test_order_without_trace_context_starts_a_new_trace(sync_redis, spans):
    sync_redis.hset(order_key("old"), mapping={"id": "old", "status": "pending"})
    worker = Worker(sync_redis, replace(get_settings(), worker_process_ms=0))

    worker.process("old")

    assert by_name(spans)["process order"].parent is None
    assert sync_redis.hget(order_key("old"), "status") == "done"


def line(log_lines, msg):
    return next(entry for entry in log_lines() if entry["msg"] == msg)


def test_request_log_line_carries_the_trace_id(client, spans, log_lines):
    client.post("/orders", json={"item": "book", "quantity": 1})

    request = by_name(spans)["POST /orders"]
    entry = line(log_lines, "request")
    assert entry["trace_id"] == format(request.context.trace_id, "032x")
    assert entry["span_id"] == format(request.context.span_id, "016x")


def test_api_and_worker_log_lines_share_one_trace_id(client, sync_redis, log_lines):
    client.post("/orders", json={"item": "pen", "quantity": 1})
    worker = Worker(sync_redis, replace(get_settings(), worker_process_ms=0))

    worker.process(sync_redis.rpop(QUEUE_KEY))

    api_line, worker_line = line(log_lines, "request"), line(log_lines, "order processed")
    assert api_line["trace_id"] == worker_line["trace_id"]
    assert api_line["span_id"] != worker_line["span_id"]


def test_log_line_outside_a_trace_has_no_trace_id(log_lines):
    logging.getLogger("orderflow.test").info("startup")

    entry = line(log_lines, "startup")
    assert "trace_id" not in entry
    assert "span_id" not in entry
