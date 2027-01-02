"""Configuration, read once from environment variables.

Invalid values stop the process at startup: a pod that crashes on boot is
easier to notice than one that silently runs with the wrong settings.
"""

import os
from dataclasses import dataclass
from functools import lru_cache


@dataclass(frozen=True)
class Settings:
    redis_url: str
    app_version: str
    # Which release this pod belongs to. In Kubernetes the chart sets it to
    # the Rollout's pod template hash, which differs between the old and the
    # new version even when both run the same image. Empty elsewhere.
    app_revision: str
    log_level: str
    # Fault injection for the API, used to simulate a bad release.
    error_rate: float
    latency_ms: int
    # Simulated work per order in the worker.
    worker_process_ms: int
    # How long an order stays readable after it is created.
    order_ttl_seconds: int
    worker_metrics_port: int


def _number(name: str, default: float, low: float, high: float) -> float:
    raw = os.getenv(name, str(default))
    try:
        value = float(raw)
    except ValueError:
        raise ValueError(f"{name} must be a number, got {raw!r}") from None
    if not low <= value <= high:
        raise ValueError(f"{name} must be between {low} and {high}, got {value}")
    return value


@lru_cache
def get_settings() -> Settings:
    return Settings(
        redis_url=os.getenv("REDIS_URL", "redis://localhost:6379/0"),
        app_version=os.getenv("APP_VERSION", "dev"),
        app_revision=os.getenv("APP_REVISION", ""),
        log_level=os.getenv("LOG_LEVEL", "INFO").upper(),
        error_rate=_number("ERROR_RATE", 0, 0, 1),
        latency_ms=int(_number("LATENCY_MS", 0, 0, 60_000)),
        worker_process_ms=int(_number("WORKER_PROCESS_MS", 200, 0, 60_000)),
        order_ttl_seconds=int(_number("ORDER_TTL_SECONDS", 86_400, 60, 2_592_000)),
        worker_metrics_port=int(_number("WORKER_METRICS_PORT", 9100, 1, 65_535)),
    )
