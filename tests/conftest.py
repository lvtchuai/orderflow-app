import io
import json
import logging

import fakeredis
import pytest
from fastapi.testclient import TestClient
from opentelemetry import trace
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from orderflow.api import app, get_redis
from orderflow.logs import JsonFormatter
from orderflow.tracing import build_provider, instrument_api

# Tests run with tracing on, but spans are kept in memory instead of being
# sent anywhere. The global tracer provider can only be set once per process,
# so this happens at import time, not in a fixture.
_exporter = InMemorySpanExporter()
_provider = build_provider("test", "test")
_provider.add_span_processor(SimpleSpanProcessor(_exporter))
trace.set_tracer_provider(_provider)
instrument_api(app)


@pytest.fixture
def spans():
    """The spans finished during one test."""
    _exporter.clear()
    yield _exporter.get_finished_spans
    _exporter.clear()


@pytest.fixture
def server():
    """One in-memory Redis shared by the API (async) and the worker (sync)."""
    return fakeredis.FakeServer()


@pytest.fixture
def sync_redis(server):
    return fakeredis.FakeRedis(server=server, decode_responses=True)


@pytest.fixture
def client(server):
    fake = fakeredis.FakeAsyncRedis(server=server, decode_responses=True)
    app.dependency_overrides[get_redis] = lambda: fake
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


@pytest.fixture
def log_lines():
    """The log lines written during one test, parsed from the JSON output."""
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter("test", "test"))
    root = logging.getLogger()
    root.addHandler(handler)
    yield lambda: [json.loads(line) for line in stream.getvalue().splitlines()]
    root.removeHandler(handler)
