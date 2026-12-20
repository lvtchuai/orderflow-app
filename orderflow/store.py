"""Redis key layout shared by the API and the worker."""

from datetime import UTC, datetime

QUEUE_KEY = "orders:queue"


def order_key(order_id: str) -> str:
    return f"order:{order_id}"


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")
