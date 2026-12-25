"""Payment webhook route: POST /api/payments/webhook."""

from __future__ import annotations

import json
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

from fastapi import APIRouter, Depends, Header, Request
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db.models import Order, OrderEvent, OrderStatus, PaymentEvent, PaymentStatus, utcnow
from app.db.session import get_db
from app.errors import AppError
from app.payments.webhook import verify_webhook_signature
from app.tracking.events import publish_order_event

router = APIRouter(prefix="/api/payments", tags=["payments"])


class PaymentWebhookData(BaseModel):
    order_id: str = Field(min_length=1, max_length=64)
    amount: float | int | str


class PaymentWebhookPayload(BaseModel):
    id: str = Field(min_length=1, max_length=128)
    type: str = Field(min_length=1, max_length=64)
    data: PaymentWebhookData


class WebhookAckResponse(BaseModel):
    status: str
    event_id: str
    order_id: str | None = None
    order_status: str | None = None


def _to_money(val: float | int | str) -> Decimal:
    try:
        return Decimal(str(val)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError) as exc:
        raise AppError("INVALID_AMOUNT", f"Invalid payment amount: {val}", 422) from exc


@router.post("/webhook", response_model=WebhookAckResponse)
async def payment_webhook(
    request: Request,
    x_signature: str | None = Header(default=None, alias="X-Signature"),
    db: AsyncSession = Depends(get_db),
) -> WebhookAckResponse:
    settings = get_settings()
    raw_body = await request.body()

    # 1. Verify HMAC-SHA256 signature & replay window before parsing payload
    verify_webhook_signature(
        header_value=x_signature,
        raw_body=raw_body,
        secret=settings.payment_webhook_secret,
        tolerance_seconds=settings.payment_webhook_tolerance_seconds,
    )

    # 2. Parse & validate webhook body
    try:
        raw_json: dict[str, Any] = json.loads(raw_body.decode("utf-8"))
        event = PaymentWebhookPayload.model_validate(raw_json)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AppError("INVALID_JSON", "Webhook body must be valid JSON", 400) from exc
    except ValidationError as exc:
        raise AppError(
            "VALIDATION_ERROR",
            "Invalid webhook payload",
            422,
            details={"errors": exc.errors()},
        ) from exc

    # 3. Idempotency check on event.id
    existing = await db.get(PaymentEvent, event.id)
    if existing is not None:
        return WebhookAckResponse(
            status="duplicate",
            event_id=event.id,
            order_id=existing.order_id,
        )

    amount = _to_money(event.data.amount)

    # Lock order row to serialize concurrent webhooks for the same order
    order_res = await db.execute(
        select(Order).where(Order.id == event.data.order_id).with_for_update()
    )
    order = order_res.scalar_one_or_none()
    if order is None:
        raise AppError("ORDER_NOT_FOUND", "Order referenced by webhook not found", 404)

    event_row = PaymentEvent(
        event_id=event.id,
        order_id=order.id,
        event_type=event.type,
        amount=amount,
        payload=raw_json,
    )
    db.add(event_row)

    now = utcnow()
    should_publish = False

    if event.type == "payment.succeeded":
        expected = _to_money(order.total)
        if amount != expected:
            await db.rollback()
            raise AppError(
                "AMOUNT_MISMATCH",
                f"Payment amount {amount} does not match order total {expected}",
                409,
            )
        order.payment_status = PaymentStatus.SUCCEEDED.value
        if order.status == OrderStatus.PLACED.value:
            order.status = OrderStatus.ACCEPTED.value
            order.accepted_at = now
            should_publish = True
            db.add(
                OrderEvent(
                    order_id=order.id,
                    event_type="ORDER_ACCEPTED",
                    from_status=OrderStatus.PLACED.value,
                    to_status=OrderStatus.ACCEPTED.value,
                    actor_id=None,
                    details={"payment_event_id": event.id, "amount": float(amount)},
                )
            )
        else:
            db.add(
                OrderEvent(
                    order_id=order.id,
                    event_type="PAYMENT_SUCCEEDED",
                    from_status=order.status,
                    to_status=order.status,
                    actor_id=None,
                    details={"payment_event_id": event.id, "amount": float(amount)},
                )
            )
    elif event.type == "payment.failed":
        if order.payment_status != PaymentStatus.SUCCEEDED.value:
            order.payment_status = PaymentStatus.FAILED.value
        db.add(
            OrderEvent(
                order_id=order.id,
                event_type="PAYMENT_FAILED",
                from_status=order.status,
                to_status=order.status,
                actor_id=None,
                details={"payment_event_id": event.id, "amount": float(amount)},
            )
        )

    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        return WebhookAckResponse(status="duplicate", event_id=event.id, order_id=order.id)

    if should_publish:
        await publish_order_event(
            order.id,
            "status_changed",
            {
                "order_id": order.id,
                "from_status": OrderStatus.PLACED.value,
                "status": order.status,
                "payment_status": order.payment_status,
            },
        )

    return WebhookAckResponse(
        status="processed",
        event_id=event.id,
        order_id=order.id,
        order_status=order.status,
    )
