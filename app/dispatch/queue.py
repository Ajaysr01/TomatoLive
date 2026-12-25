"""Redis Streams dispatch queue producer and consumer group helpers."""

from __future__ import annotations

import logging
from typing import Any

from redis.exceptions import ResponseError

from app.db.redis import get_redis

logger = logging.getLogger(__name__)

DISPATCH_STREAM = "dispatch:orders"
DISPATCH_GROUP = "dispatch-workers"


async def ensure_dispatch_group() -> None:
    redis = get_redis()
    try:
        await redis.xgroup_create(DISPATCH_STREAM, DISPATCH_GROUP, id="0", mkstream=True)
    except ResponseError as exc:
        if "BUSYGROUP" not in str(exc):
            raise


async def enqueue_dispatch_job(order_id: str, reason: str = "order_ready") -> None:
    """Push order_id onto the async dispatch stream (never runs dispatch inline)."""
    try:
        redis = get_redis()
        await redis.xadd(
            DISPATCH_STREAM,
            {"order_id": order_id, "reason": reason},
            maxlen=50_000,
            approximate=True,
        )
    except Exception as exc:
        # DB outbox row (dispatch_jobs) guarantees recovery even if Redis is briefly unavailable
        logger.warning("Failed to push order %s to dispatch stream: %s", order_id, exc)


async def read_dispatch_messages(
    consumer_name: str,
    *,
    count: int = 20,
    block_ms: int = 1000,
) -> list[tuple[str, dict[str, Any]]]:
    redis = get_redis()
    await ensure_dispatch_group()
    entries = await redis.xreadgroup(
        groupname=DISPATCH_GROUP,
        consumername=consumer_name,
        streams={DISPATCH_STREAM: ">"},
        count=count,
        block=block_ms,
    )
    results: list[tuple[str, dict[str, Any]]] = []
    for _stream_name, messages in entries:
        for message_id, fields in messages:
            results.append((str(message_id), dict(fields)))
    return results


async def ack_dispatch_message(message_id: str) -> None:
    redis = get_redis()
    await redis.xack(DISPATCH_STREAM, DISPATCH_GROUP, message_id)
