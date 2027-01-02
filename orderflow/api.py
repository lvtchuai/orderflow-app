"""HTTP API: accepts orders and queues them for the worker."""

import asyncio
import logging
import random
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated

import redis.asyncio as redis
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse
from opentelemetry import propagate
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Histogram, generate_latest
from pydantic import BaseModel, Field
from redis.exceptions import RedisError

from orderflow.config import Settings, get_settings
from orderflow.logs import setup_logging
from orderflow.metrics import APP_INFO
from orderflow.store import QUEUE_KEY, now_iso, order_key
from orderflow.tracing import instrument_api, setup_tracing

setup_logging("api", get_settings().app_version, get_settings().log_level)
log = logging.getLogger("orderflow.api")

HTTP_REQUESTS = Counter(
    "http_requests_total", "HTTP requests handled", ["method", "path", "status"]
)
HTTP_DURATION = Histogram(
    "http_request_duration_seconds",
    "HTTP request duration",
    ["method", "path"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5),
)
ORDERS_CREATED = Counter("orders_created_total", "Orders accepted and queued")

# Probes, scrapes and the demo page itself are excluded from request metrics
# and logs: they would inflate the request rate and hide real user latency.
# The requests the demo page sends to /orders are counted like any other.
OPS_PATHS = {"/healthz", "/readyz", "/metrics", "/demo"}

DEMO_PAGE = (Path(__file__).parent / "demo.html").read_text(encoding="utf-8")


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    app.state.redis = redis.from_url(
        settings.redis_url, decode_responses=True, socket_connect_timeout=2, socket_timeout=2
    )
    APP_INFO.labels("api", settings.app_version).set(1)
    log.info("api started")
    yield
    await app.state.redis.aclose()
    log.info("api stopped")


app = FastAPI(title="orderflow", lifespan=lifespan)
if setup_tracing("api", get_settings().app_version):
    instrument_api(app)


def get_redis(request: Request) -> redis.Redis:
    return request.app.state.redis


RedisDep = Annotated[redis.Redis, Depends(get_redis)]
SettingsDep = Annotated[Settings, Depends(get_settings)]


@app.middleware("http")
async def observe(request: Request, call_next):
    start = time.perf_counter()
    status = 500
    try:
        response = await call_next(request)
        status = response.status_code
        # Every answer says who gave it, failures included. During a canary
        # release this is how a client can tell the two versions apart.
        settings = get_settings()
        response.headers["X-App-Version"] = settings.app_version
        if settings.app_revision:
            response.headers["X-App-Revision"] = settings.app_revision
        return response
    finally:
        # Label by route template ("/orders/{order_id}"), never the raw URL:
        # one time series per order id would blow up Prometheus.
        route = request.scope.get("route")
        path = route.path if route else "unmatched"
        if path not in OPS_PATHS:
            elapsed = time.perf_counter() - start
            HTTP_REQUESTS.labels(request.method, path, str(status)).inc()
            HTTP_DURATION.labels(request.method, path).observe(elapsed)
            log.info(
                "request",
                extra={
                    "method": request.method,
                    "route": path,
                    "status": status,
                    "duration_ms": round(elapsed * 1000, 1),
                },
            )


@app.exception_handler(RedisError)
async def redis_unavailable(request: Request, exc: RedisError):
    log.error("redis unavailable", extra={"error": str(exc)})
    return JSONResponse(status_code=503, content={"detail": "datastore unavailable"})


async def inject_faults(settings: SettingsDep) -> None:
    """Add latency and random 500s when ERROR_RATE / LATENCY_MS are set."""
    if settings.latency_ms:
        await asyncio.sleep(settings.latency_ms / 1000)
    if settings.error_rate and random.random() < settings.error_rate:
        raise HTTPException(status_code=500, detail="injected fault")


class OrderIn(BaseModel):
    item: str = Field(min_length=1, max_length=100)
    quantity: int = Field(ge=1, le=1000)


orders = APIRouter(prefix="/orders", dependencies=[Depends(inject_faults)])


@orders.post("", status_code=202)
async def create_order(order: OrderIn, r: RedisDep, settings: SettingsDep):
    order_id = uuid.uuid4().hex
    fields = {
        "id": order_id,
        "item": order.item,
        "quantity": order.quantity,
        "status": "pending",
        "created_at": now_iso(),
    }
    # No HTTP call connects the API to the worker, so there is no header to
    # carry the trace. The trace context travels with the order instead, and
    # the worker continues the same trace when it picks the order up.
    # With tracing off the carrier stays empty and nothing is stored.
    carrier: dict[str, str] = {}
    propagate.inject(carrier)
    if "traceparent" in carrier:
        fields["traceparent"] = carrier["traceparent"]
    # Save the order and queue it in one transaction, so there is never a
    # queued id without an order behind it.
    async with r.pipeline(transaction=True) as pipe:
        pipe.hset(order_key(order_id), mapping=fields)
        # Orders expire, so Redis does not grow without bound.
        pipe.expire(order_key(order_id), settings.order_ttl_seconds)
        pipe.lpush(QUEUE_KEY, order_id)
        await pipe.execute()
    ORDERS_CREATED.inc()
    return {"id": order_id, "status": "pending"}


@orders.get("/{order_id}")
async def get_order(order_id: str, r: RedisDep):
    order = await r.hgetall(order_key(order_id))
    if not order:
        raise HTTPException(status_code=404, detail="order not found")
    order["quantity"] = int(order["quantity"])
    # Plumbing for tracing, not part of the order.
    order.pop("traceparent", None)
    return order


app.include_router(orders)


@app.get("/")
async def root(settings: SettingsDep):
    return {"service": "orderflow-api", "version": settings.app_version}


@app.get("/demo", response_class=HTMLResponse, include_in_schema=False)
async def demo():
    """A page that calls the API in a loop and draws who answered."""
    return DEMO_PAGE


@app.get("/healthz")
async def healthz():
    """Liveness: the process is up. Must not depend on Redis."""
    return {"status": "ok"}


@app.get("/readyz")
async def readyz(r: RedisDep):
    """Readiness: we can reach Redis, so we can serve traffic."""
    try:
        await r.ping()
    except RedisError:
        raise HTTPException(status_code=503, detail="redis unavailable") from None
    return {"status": "ready"}


@app.get("/metrics")
async def metrics():
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)
