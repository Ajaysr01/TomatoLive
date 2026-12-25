"""Realtime SSE tracking endpoint: GET /api/orders/:id/track."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.deps import CurrentUser, get_current_user_sse
from app.db.models import Order
from app.db.redis import get_redis
from app.db.session import get_db
from app.errors import AppError
from app.orders.service import can_access_order, serialize_order
from app.tracking.events import order_channel

router = APIRouter(prefix="/api/orders", tags=["tracking"])

SSE_KEEPALIVE_SECONDS = 15.0


def _format_sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data)}\n\n"


@router.get("/{order_id}/track")
async def track_order(
    order_id: str,
    request: Request,
    user: CurrentUser = Depends(get_current_user_sse),
    db: AsyncSession = Depends(get_db),
) -> StreamingResponse:
    order = await db.get(Order, order_id)
    if order is None:
        raise AppError("ORDER_NOT_FOUND", "Order not found", 404)
    if not can_access_order(user, order):
        raise AppError("FORBIDDEN", "You do not have access to track this order", 403)

    snapshot = await serialize_order(db, order)

    async def event_stream() -> AsyncIterator[str]:
        # 1. Immediately emit current state snapshot
        yield _format_sse(
            "snapshot",
            {
                "order_id": snapshot.id,
                "status": snapshot.status,
                "payment_status": snapshot.payment_status,
                "assigned_rider_id": snapshot.assigned_rider_id,
                "eta_seconds": snapshot.eta_seconds,
                "rider_location": (
                    snapshot.rider_location.model_dump(mode="json")
                    if snapshot.rider_location
                    else None
                ),
                "timestamp": datetime.now(UTC).isoformat(),
            },
        )

        # 2. Stream live events via Redis Pub/Sub
        redis = get_redis()
        pubsub = redis.pubsub()
        channel = order_channel(order_id)
        await pubsub.subscribe(channel)
        try:
            loop = asyncio.get_running_loop()
            last_keepalive = loop.time()
            while True:
                if await request.is_disconnected():
                    break
                message = await pubsub.get_message(ignore_subscribe_messages=True, timeout=1.0)
                if message and message.get("type") == "message":
                    raw_data = message.get("data")
                    if isinstance(raw_data, str):
                        try:
                            parsed = json.loads(raw_data)
                            ev_type = parsed.get("event", "update")
                            ev_data = parsed.get("data", parsed)
                            if "timestamp" in parsed and isinstance(ev_data, dict):
                                ev_data = {**ev_data, "timestamp": parsed["timestamp"]}
                            yield _format_sse(ev_type, ev_data)
                        except json.JSONDecodeError:
                            yield _format_sse("message", {"raw": raw_data})
                    last_keepalive = loop.time()
                else:
                    now = loop.time()
                    if (now - last_keepalive) >= SSE_KEEPALIVE_SECONDS:
                        yield ": keepalive\n\n"
                        last_keepalive = now
                    await asyncio.sleep(0.05)
        finally:
            await pubsub.unsubscribe(channel)
            await pubsub.aclose()

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
