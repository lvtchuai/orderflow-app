from dataclasses import replace

import fakeredis
import pytest
from fastapi.testclient import TestClient

from orderflow.api import app, get_redis
from orderflow.config import get_settings
from orderflow.store import QUEUE_KEY, order_key
from orderflow.worker import Worker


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


def metric_lines(client, name):
    return [line for line in client.get("/metrics").text.splitlines() if line.startswith(name)]


def test_health_endpoints(client):
    assert client.get("/healthz").json() == {"status": "ok"}
    assert client.get("/readyz").json() == {"status": "ready"}


def test_create_order_stores_and_queues_it(client, sync_redis):
    response = client.post("/orders", json={"item": "book", "quantity": 2})

    assert response.status_code == 202
    order_id = response.json()["id"]
    assert sync_redis.lrange(QUEUE_KEY, 0, -1) == [order_id]

    order = client.get(f"/orders/{order_id}").json()
    assert order["item"] == "book"
    assert order["quantity"] == 2
    assert order["status"] == "pending"


def test_unknown_order_is_404(client):
    assert client.get("/orders/does-not-exist").status_code == 404


@pytest.mark.parametrize("body", [{"item": "book", "quantity": 0}, {"item": "", "quantity": 1}, {}])
def test_invalid_order_is_rejected(client, body):
    assert client.post("/orders", json=body).status_code == 422


def test_worker_marks_order_done(client, sync_redis):
    order_id = client.post("/orders", json={"item": "pen", "quantity": 1}).json()["id"]
    worker = Worker(sync_redis, replace(get_settings(), worker_process_ms=0))

    worker.process(sync_redis.rpop(QUEUE_KEY))

    assert sync_redis.hget(order_key(order_id), "status") == "done"
    assert client.get(f"/orders/{order_id}").json()["status"] == "done"


def test_error_rate_injects_500(client):
    app.dependency_overrides[get_settings] = lambda: replace(get_settings(), error_rate=1.0)

    assert client.post("/orders", json={"item": "book", "quantity": 1}).status_code == 500
    assert client.get("/healthz").status_code == 200, "probes must not be affected"


def test_metrics_use_route_template_and_skip_probes(client):
    order_id = client.post("/orders", json={"item": "book", "quantity": 1}).json()["id"]
    client.get(f"/orders/{order_id}")
    client.get("/healthz")

    lines = "\n".join(metric_lines(client, "http_requests_total"))
    assert 'path="/orders/{order_id}"' in lines
    assert order_id not in lines
    assert "/healthz" not in lines


def test_order_expires(client, sync_redis):
    order_id = client.post("/orders", json={"item": "book", "quantity": 1}).json()["id"]

    ttl = sync_redis.ttl(order_key(order_id))

    assert 0 < ttl <= get_settings().order_ttl_seconds


def test_worker_keeps_the_expiry(client, sync_redis):
    order_id = client.post("/orders", json={"item": "pen", "quantity": 1}).json()["id"]
    worker = Worker(sync_redis, replace(get_settings(), worker_process_ms=0))

    worker.process(sync_redis.rpop(QUEUE_KEY))

    assert sync_redis.ttl(order_key(order_id)) > 0


def test_worker_skips_an_order_that_already_expired(sync_redis):
    worker = Worker(sync_redis, replace(get_settings(), worker_process_ms=0))

    worker.process("gone")

    assert not sync_redis.exists(order_key("gone"))
