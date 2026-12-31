"""Background worker: takes order ids off the queue and marks them done."""

import logging
import signal
import time

import redis
from opentelemetry import propagate, trace
from opentelemetry.trace import SpanKind
from prometheus_client import Counter, Gauge, Histogram, start_http_server
from redis.exceptions import RedisError

from orderflow.config import Settings, get_settings
from orderflow.logs import setup_logging
from orderflow.metrics import APP_INFO
from orderflow.store import QUEUE_KEY, now_iso, order_key
from orderflow.tracing import instrument_redis, setup_tracing

log = logging.getLogger("orderflow.worker")
tracer = trace.get_tracer("orderflow.worker")

ORDERS_PROCESSED = Counter("orders_processed_total", "Orders taken off the queue", ["result"])
PROCESSING_DURATION = Histogram("order_processing_duration_seconds", "Time to process one order")
QUEUE_DEPTH = Gauge("orders_queue_depth", "Orders waiting in the queue")


class Worker:
    def __init__(self, client: redis.Redis, settings: Settings) -> None:
        self.redis = client
        self.settings = settings
        self.running = True

    def stop(self, signum, frame) -> None:
        # Kubernetes sends SIGTERM before killing a pod. We finish the order
        # in hand and then leave the loop, instead of dying mid-order.
        log.info("shutdown signal received", extra={"signal": signum})
        self.running = False

    def run(self) -> None:
        while self.running:
            try:
                QUEUE_DEPTH.set(self.redis.llen(QUEUE_KEY))
                # The 1s timeout lets the loop notice a shutdown signal.
                popped = self.redis.brpop(QUEUE_KEY, timeout=1)
                if popped:
                    self.process(popped[1])
            except RedisError as exc:
                log.error("redis error, retrying", extra={"error": str(exc)})
                time.sleep(1)

    def process(self, order_id: str) -> None:
        # The API stored its trace context with the order. Continuing it here
        # puts the API request and this work in one trace. An order without a
        # stored context (tracing was off when it was created) starts a new
        # trace.
        traceparent = self.redis.hget(order_key(order_id), "traceparent")
        parent = propagate.extract({"traceparent": traceparent} if traceparent else {})
        with tracer.start_as_current_span(
            "process order",
            context=parent,
            kind=SpanKind.CONSUMER,
            attributes={"order.id": order_id},
        ):
            self._process(order_id)

    def _process(self, order_id: str) -> None:
        start = time.perf_counter()
        key = order_key(order_id)
        # The order may have expired while it waited in the queue. Writing to
        # it now would create a new record that never expires.
        if not self.redis.exists(key):
            ORDERS_PROCESSED.labels("expired").inc()
            log.warning("order expired before processing", extra={"order_id": order_id})
            return
        try:
            self.redis.hset(key, "status", "processing")
            time.sleep(self.settings.worker_process_ms / 1000)
            self.redis.hset(key, mapping={"status": "done", "processed_at": now_iso()})
        except Exception:
            ORDERS_PROCESSED.labels("failed").inc()
            log.exception("order failed", extra={"order_id": order_id})
            raise
        elapsed = time.perf_counter() - start
        ORDERS_PROCESSED.labels("success").inc()
        PROCESSING_DURATION.observe(elapsed)
        log.info(
            "order processed",
            extra={"order_id": order_id, "duration_ms": round(elapsed * 1000, 1)},
        )


def main() -> None:
    settings = get_settings()
    setup_logging("worker", settings.app_version, settings.log_level)
    client = redis.from_url(
        settings.redis_url, decode_responses=True, socket_connect_timeout=2, socket_timeout=5
    )
    worker = Worker(client, settings)
    signal.signal(signal.SIGTERM, worker.stop)
    signal.signal(signal.SIGINT, worker.stop)
    # Redis calls made while an order is processed become spans of its
    # trace. The polling of the queue between orders does not: those calls
    # have no parent span and the sampler drops them.
    if setup_tracing("worker", settings.app_version):
        instrument_redis()
    APP_INFO.labels("worker", settings.app_version).set(1)
    start_http_server(settings.worker_metrics_port)
    log.info("worker started", extra={"metrics_port": settings.worker_metrics_port})
    worker.run()
    log.info("worker stopped")


if __name__ == "__main__":
    main()
