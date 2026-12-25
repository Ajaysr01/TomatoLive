"""Order service layer: idempotent creation, transitions, RBAC checks."""

from __future__ import annotations

import hashlib
import json
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.deps import CurrentUser
from app.db.models import (
    DispatchJob,
    DispatchJobStatus,
    DispatchOffer,
    OfferStatus,
    Order,
    OrderEvent,
    OrderStatus,
    PaymentStatus,
    Restaurant,
    Rider,
    UserRole,
    utcnow,
)
from app.dispatch.queue import enqueue_dispatch_job
from app.errors import AppError
from app.orders.schemas import CreateOrderRequest, OrderResponse, RiderLocationSummary
from app.orders.state_machine import validate_transition
from app.tracking.eta import compute_order_eta_seconds
from app.tracking.events import publish_order_event


def _quantize_money(value: Decimal | float | str) -> Decimal:
    return Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def compute_request_hash(payload: CreateOrderRequest, total: Decimal) -> str:
    canonical = {
        "restaurant_id": payload.restaurant_id,
        "items": [item.model_dump() for item in payload.items],
        "total": str(total),
        "delivery_lat": payload.delivery_lat,
        "delivery_lng": payload.delivery_lng,
    }
    encoded = json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def can_access_order(user: CurrentUser, order: Order) -> bool:
    if user.role == UserRole.ADMIN.value:
        return True
    if user.role == UserRole.CUSTOMER.value:
        return order.customer_id == user.user_id
    if user.role == UserRole.RESTAURANT.value:
        return user.restaurant_id == order.restaurant_id
    if user.role == UserRole.RIDER.value:
        return user.rider_id is not None and order.assigned_rider_id == user.rider_id
    return False


async def serialize_order(db: AsyncSession, order: Order) -> OrderResponse:
    restaurant = await db.get(Restaurant, order.restaurant_id)
    rider: Rider | None = None
    rider_summary: RiderLocationSummary | None = None
    if order.assigned_rider_id:
        rider = await db.get(Rider, order.assigned_rider_id)
        if rider and rider.last_lat is not None and rider.last_lng is not None:
            rider_summary = RiderLocationSummary(
                lat=rider.last_lat,
                lng=rider.last_lng,
                last_seen_at=rider.last_seen_at,
                is_online=rider.is_online,
            )

    eta_seconds: int | None = None
    if restaurant is not None:
        eta_seconds = compute_order_eta_seconds(
            status=order.status,
            restaurant_lat=restaurant.lat,
            restaurant_lng=restaurant.lng,
            delivery_lat=order.delivery_lat,
            delivery_lng=order.delivery_lng,
            rider_lat=rider.last_lat if rider else None,
            rider_lng=rider.last_lng if rider else None,
        )

    return OrderResponse(
        id=order.id,
        customer_id=order.customer_id,
        restaurant_id=order.restaurant_id,
        assigned_rider_id=order.assigned_rider_id,
        status=order.status,
        payment_status=order.payment_status,
        total=float(order.total),
        items=order.items,
        delivery_lat=order.delivery_lat,
        delivery_lng=order.delivery_lng,
        eta_seconds=eta_seconds,
        rider_location=rider_summary,
        batched_with_order_id=order.batched_with_order_id,
        placed_at=order.placed_at,
        accepted_at=order.accepted_at,
        ready_at=order.ready_at,
        assigned_at=order.assigned_at,
        picked_up_at=order.picked_up_at,
        delivered_at=order.delivered_at,
        cancelled_at=order.cancelled_at,
        cancel_reason=order.cancel_reason,
    )


async def create_order_idempotent(
    db: AsyncSession,
    user: CurrentUser,
    payload: CreateOrderRequest,
    idempotency_key: str,
) -> tuple[OrderResponse, bool]:
    """Create an order idempotently. Returns (order_response, created)."""
    restaurant = await db.get(Restaurant, payload.restaurant_id)
    if restaurant is None:
        raise AppError("RESTAURANT_NOT_FOUND", "Restaurant not found", 404)

    items_total = sum((Decimal(str(i.price)) * i.qty for i in payload.items), Decimal("0.00"))
    if payload.total is not None:
        total = _quantize_money(payload.total)
    elif items_total > 0:
        total = _quantize_money(items_total)
    else:
        raise AppError(
            "INVALID_ORDER_TOTAL",
            "Provide a positive 'total' or items with positive prices",
            422,
        )

    req_hash = compute_request_hash(payload, total)

    existing_res = await db.execute(
        select(Order).where(
            Order.customer_id == user.user_id,
            Order.idempotency_key == idempotency_key,
        )
    )
    existing = existing_res.scalar_one_or_none()
    if existing is not None:
        if existing.request_hash != req_hash:
            raise AppError(
                "IDEMPOTENCY_CONFLICT",
                "Idempotency-Key was already used with a different order payload",
                409,
            )
        return await serialize_order(db, existing), False

    delivery_lat = (
        payload.delivery_lat if payload.delivery_lat is not None else restaurant.lat + 0.015
    )
    delivery_lng = (
        payload.delivery_lng if payload.delivery_lng is not None else restaurant.lng + 0.015
    )

    order = Order(
        customer_id=user.user_id,
        restaurant_id=restaurant.id,
        status=OrderStatus.PLACED.value,
        payment_status=PaymentStatus.PENDING.value,
        total=total,
        items=[item.model_dump() for item in payload.items],
        delivery_lat=delivery_lat,
        delivery_lng=delivery_lng,
        idempotency_key=idempotency_key,
        request_hash=req_hash,
    )
    db.add(order)
    await db.flush()
    db.add(
        OrderEvent(
            order_id=order.id,
            event_type="ORDER_PLACED",
            from_status=None,
            to_status=OrderStatus.PLACED.value,
            actor_id=user.user_id,
            details={"total": float(total), "idempotency_key": idempotency_key},
        )
    )

    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        retry_res = await db.execute(
            select(Order).where(
                Order.customer_id == user.user_id,
                Order.idempotency_key == idempotency_key,
            )
        )
        existing = retry_res.scalar_one_or_none()
        if existing is None:
            raise
        if existing.request_hash != req_hash:
            raise AppError(
                "IDEMPOTENCY_CONFLICT",
                "Idempotency-Key was already used with a different order payload",
                409,
            ) from None
        return await serialize_order(db, existing), False

    await db.refresh(order)
    resp = await serialize_order(db, order)
    await publish_order_event(
        order.id,
        "status_changed",
        {
            "order_id": order.id,
            "status": order.status,
            "payment_status": order.payment_status,
            "eta_seconds": resp.eta_seconds,
        },
    )
    return resp, True


async def transition_order_status(
    db: AsyncSession,
    order_id: str,
    target_status: OrderStatus,
    actor: CurrentUser,
    reason: str | None = None,
) -> OrderResponse:
    """Atomically transition an order's state with lock ordering and side effects."""
    stmt = select(Order).where(Order.id == order_id).with_for_update()
    res = await db.execute(stmt)
    order = res.scalar_one_or_none()
    if order is None:
        raise AppError("ORDER_NOT_FOUND", "Order not found", 404)

    # Actor ownership checks
    if not can_access_order(actor, order):
        raise AppError("FORBIDDEN", "You do not have access to this order", 403)

    current_status = validate_transition(order.status, target_status, actor.role)

    # Payment gate: an order cannot be ACCEPTED until payment succeeds
    if target_status == OrderStatus.ACCEPTED and order.payment_status != PaymentStatus.SUCCEEDED:
        raise AppError(
            "PAYMENT_REQUIRED",
            "Order cannot be accepted before payment succeeds",
            409,
        )

    # If rider is marking PICKED_UP / DELIVERED, verify they are the assigned rider
    if actor.role == UserRole.RIDER.value and target_status in {
        OrderStatus.PICKED_UP,
        OrderStatus.DELIVERED,
    }:
        if not actor.rider_id or order.assigned_rider_id != actor.rider_id:
            raise AppError(
                "FORBIDDEN",
                "Only the assigned rider can update pickup or delivery status",
                403,
            )

    now = utcnow()
    order.status = target_status.value
    should_enqueue_dispatch = False

    if target_status == OrderStatus.ACCEPTED:
        order.accepted_at = now
    elif target_status == OrderStatus.READY:
        order.ready_at = now
        should_enqueue_dispatch = True
        job_res = await db.execute(select(DispatchJob).where(DispatchJob.order_id == order.id))
        job = job_res.scalar_one_or_none()
        if job is None:
            db.add(
                DispatchJob(
                    order_id=order.id,
                    status=DispatchJobStatus.QUEUED.value,
                    next_attempt_at=now,
                )
            )
        else:
            job.status = DispatchJobStatus.QUEUED.value
            job.next_attempt_at = now
    elif target_status == OrderStatus.PICKED_UP:
        order.picked_up_at = now
    elif target_status == OrderStatus.DELIVERED:
        order.delivered_at = now
        if order.assigned_rider_id:
            rider_res = await db.execute(
                select(Rider).where(Rider.id == order.assigned_rider_id).with_for_update()
            )
            rider = rider_res.scalar_one_or_none()
            if rider and rider.active_order_count > 0:
                rider.active_order_count -= 1
    elif target_status == OrderStatus.CANCELLED:
        order.cancelled_at = now
        order.cancel_reason = reason
        # Cancel any pending offers for this order
        offers_res = await db.execute(
            select(DispatchOffer).where(
                DispatchOffer.order_id == order.id,
                DispatchOffer.status == OfferStatus.PENDING.value,
            )
        )
        for offer in offers_res.scalars():
            offer.status = OfferStatus.CANCELLED.value
            offer.responded_at = now
        # Release rider capacity if already assigned
        if order.assigned_rider_id:
            rider_res = await db.execute(
                select(Rider).where(Rider.id == order.assigned_rider_id).with_for_update()
            )
            rider = rider_res.scalar_one_or_none()
            if rider and rider.active_order_count > 0:
                rider.active_order_count -= 1
        # Mark dispatch job done
        job_res = await db.execute(select(DispatchJob).where(DispatchJob.order_id == order.id))
        job = job_res.scalar_one_or_none()
        if job:
            job.status = DispatchJobStatus.DONE.value

    db.add(
        OrderEvent(
            order_id=order.id,
            event_type=f"ORDER_{target_status.value}",
            from_status=current_status.value,
            to_status=target_status.value,
            actor_id=actor.user_id,
            details={"reason": reason} if reason else {},
        )
    )

    await db.commit()
    await db.refresh(order)

    # Enqueue dispatch strictly outside the DB transaction / HTTP hot path
    if should_enqueue_dispatch:
        await enqueue_dispatch_job(order.id)

    resp = await serialize_order(db, order)
    await publish_order_event(
        order.id,
        "status_changed",
        {
            "order_id": order.id,
            "from_status": current_status.value,
            "status": order.status,
            "assigned_rider_id": order.assigned_rider_id,
            "eta_seconds": resp.eta_seconds,
        },
    )
    return resp
