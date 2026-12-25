"""Redis Pub/Sub helpers for real-time order tracking events."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from typing import Any

from app.db.redis import get_redis

logger = logging.getLogger(__name__)


def order_channel(order_id: str) -> str:
    return f"order:{order_id}:events"


async def publish_order_event(order_id: str, event_type: str, data: dict[str, Any]) -> None:
    payload = {
        "event": event_type,
        "timestamp": datetime.now(UTC).isoformat(),
        "data": data,
    }
    try:
        redis = get_redis()
        await redis.publish(order_channel(order_id), json.dumps(payload))
    except Exception as exc:
        logger.warning("Failed to publish tracking event for order %s: %s", order_id, exc)
