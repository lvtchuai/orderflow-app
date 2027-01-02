"""Tracing with OpenTelemetry.

Tracing is off unless OTEL_EXPORTER_OTLP_ENDPOINT is set, so local runs and
unit tests need no trace backend. When it is on, spans are sent over OTLP gRPC
to that address (Tempo in the cluster).
"""

import os

from fastapi import FastAPI
from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.instrumentation.redis import RedisInstrumentor
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.sdk.trace.sampling import (
    ALWAYS_ON,
    Decision,
    ParentBased,
    Sampler,
    SamplingResult,
)
from opentelemetry.trace import SpanKind

# Probes, scrapes and the demo page itself get no trace, for the same reason
# they get no request metrics: they are not user traffic. Matched as regular
# expressions against the request URL.
EXCLUDED_URLS = "/healthz$,/readyz$,/metrics$,/demo$"


class DropOrphanClientSpans(Sampler):
    """Drop outgoing calls that are not part of any request.

    The readiness probe pings Redis every few seconds and the worker polls
    the queue every second. Neither happens inside a request, so each call
    would start a trace of its own: tens of thousands of one-span traces a
    day that say nothing. A client call is only kept when it has a parent.
    """

    def should_sample(
        self,
        parent_context,
        trace_id,
        name,
        kind=None,
        attributes=None,
        links=None,
        trace_state=None,
    ):
        if kind == SpanKind.CLIENT:
            return SamplingResult(Decision.DROP)
        return ALWAYS_ON.should_sample(
            parent_context, trace_id, name, kind, attributes, links, trace_state
        )

    def get_description(self) -> str:
        return "DropOrphanClientSpans"


def build_provider(service: str, version: str) -> TracerProvider:
    """A tracer provider without an exporter; the caller decides where spans go."""
    # Resource.create also reads OTEL_RESOURCE_ATTRIBUTES, which is how the
    # Helm chart tells the app which environment it runs in.
    resource = Resource.create({"service.name": f"orderflow-{service}", "service.version": version})
    # ParentBased: a span with a parent follows the parent's decision, and
    # only spans without a parent are put to the sampler above.
    return TracerProvider(resource=resource, sampler=ParentBased(root=DropOrphanClientSpans()))


def setup_tracing(service: str, version: str) -> bool:
    """Switch tracing on if an OTLP endpoint is configured. Returns whether it is on."""
    if not os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT"):
        return False
    provider = build_provider(service, version)
    # The exporter reads the endpoint from the environment. Spans are sent in
    # batches from a background thread, so a slow or missing backend never
    # delays a request; the provider flushes what is left at process exit.
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    trace.set_tracer_provider(provider)
    return True


def instrument_redis() -> None:
    """One span per Redis command or pipeline, for async and sync clients."""
    RedisInstrumentor().instrument()


def instrument_api(app: FastAPI) -> None:
    """One span per HTTP request, plus the Redis calls made while handling it."""
    FastAPIInstrumentor.instrument_app(
        app,
        excluded_urls=EXCLUDED_URLS,
        # Without this every request gets extra "http send" and "http receive"
        # spans that describe the web server, not the application.
        exclude_spans=["send", "receive"],
    )
    instrument_redis()
