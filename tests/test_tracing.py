from dataclasses import replace

from opentelemetry.trace import SpanKind, StatusCode

from orderflow.api import app
from orderflow.config import get_settings
from orderflow.tracing import setup_tracing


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
    client.get("/readyz")
    client.get("/metrics")

    # Not even the Redis ping made by the readiness probe.
    assert spans() == ()


def test_failed_request_is_marked_as_an_error(client, spans):
    app.dependency_overrides[get_settings] = lambda: replace(get_settings(), error_rate=1.0)

    client.post("/orders", json={"item": "book", "quantity": 1})

    assert by_name(spans)["POST /orders"].status.status_code == StatusCode.ERROR
