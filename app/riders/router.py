"""Rider endpoints: location ingestion, list offers, accept offer."""

from __future__ import annotations

from fastapi import APIRouter, Depends
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.deps import CurrentUser, require_roles
from app.db.models import (
    DispatchJob,
    DispatchJobStatus,
    DispatchOffer,
    OfferStatus,
    Order,
    OrderEvent,
    OrderStatus,
    Restaurant,
    Rider,
    UserRole,
    utcnow,
)
from app.db.session import get_db
from app.errors import AppError
from app.riders.geo import record_rider_location
from app.riders.schemas import (
    AcceptOfferResponse,
    RiderLocationResponse,
    RiderLocationUpdate,
    RiderOfferItem,
    RiderOffersResponse,
)
from app.tracking.eta import compute_order_eta_seconds
from app.tracking.events import publish_order_event

router = APIRouter(prefix="/api/riders", tags=["riders"])


def _ensure_rider_access(user: CurrentUser, rider_id: str) -> None:
    if user.role == UserRole.ADMIN.value:
        return
    if user.role == UserRole.RIDER.value and user.rider_id == rider_id:
        return
    raise AppError("FORBIDDEN", "You can only act on your own rider account", 403)


@router.post("/{rider_id}/location", response_model=RiderLocationResponse)
async def update_rider_location(
    rider_id: str,
    payload: RiderLocationUpdate,
    user: CurrentUser = Depends(require_roles(UserRole.RIDER, UserRole.ADMIN)),
    db: AsyncSession = Depends(get_db),
) -> RiderLocationResponse:
    _ensure_rider_access(user, rider_id)
    rider = await db.get(Rider, rider_id)
    if rider is None:
        raise AppError("RIDER_NOT_FOUND", "Rider not found", 404)

    now = utcnow()
    # Write to Redis GEO + ZSET heartbeat first for low-latency dispatch reads
    await record_rider_location(rider.id, payload.lat, payload.lng, timestamp=payload.timestamp)

    # Persist latest snapshot in DB for GET /api/orders/:id & support tools
    rider.last_lat = payload.lat
    rider.last_lng = payload.lng
    rider.last_seen_at = now
    rider.is_online = True
    await db.commit()

    # Broadcast live location + recalculated ETA for all active orders assigned to this rider
    active_res = await db.execute(
        select(Order).where(
            Order.assigned_rider_id == rider.id,
            Order.status.in_([OrderStatus.READY.value, OrderStatus.PICKED_UP.value]),
        )
    )
    active_orders = list(active_res.scalars())
    for order in active_orders:
        restaurant = await db.get(Restaurant, order.restaurant_id)
        eta_seconds = None
        if restaurant is not None:
            eta_seconds = compute_order_eta_seconds(
                status=order.status,
                restaurant_lat=restaurant.lat,
                restaurant_lng=restaurant.lng,
                delivery_lat=order.delivery_lat,
                delivery_lng=order.delivery_lng,
                rider_lat=payload.lat,
                rider_lng=payload.lng,
            )
        await publish_order_event(
            order.id,
            "rider_location",
            {
                "order_id": order.id,
                "rider_id": rider.id,
                "lat": payload.lat,
                "lng": payload.lng,
                "status": order.status,
                "eta_seconds": eta_seconds,
            },
        )

    return RiderLocationResponse(
        rider_id=rider.id,
        lat=payload.lat,
        lng=payload.lng,
        is_online=True,
        last_seen_at=now,
        active_orders_updated=len(active_orders),
    )


@router.get("/{rider_id}/offers", response_model=RiderOffersResponse)
async def list_rider_offers(
    rider_id: str,
    user: CurrentUser = Depends(require_roles(UserRole.RIDER, UserRole.ADMIN)),
    db: AsyncSession = Depends(get_db),
) -> RiderOffersResponse:
    """Exact test hook: returns {"offers": [{"offer_id", "order_id"}]}."""
    _ensure_rider_access(user, rider_id)
    now = utcnow()
    res = await db.execute(
        select(DispatchOffer)
        .where(
            DispatchOffer.rider_id == rider_id,
            DispatchOffer.status == OfferStatus.PENDING.value,
            DispatchOffer.expires_at > now,
        )
        .order_by(DispatchOffer.created_at.asc())
    )
    offers = [
        RiderOfferItem(offer_id=offer.id, order_id=offer.order_id) for offer in res.scalars()
    ]
    return RiderOffersResponse(offers=offers)


@router.post("/{rider_id}/offers/{offer_id}/accept", response_model=AcceptOfferResponse)
async def accept_offer(
    rider_id: str,
    offer_id: str,
    user: CurrentUser = Depends(require_roles(UserRole.RIDER, UserRole.ADMIN)),
    db: AsyncSession = Depends(get_db),
) -> AcceptOfferResponse:
    """Atomically accept a dispatch offer under strict lock ordering.

    Lock order across the entire codebase:
    1. orders row FOR UPDATE
    2. riders row FOR UPDATE
    3. dispatch_offers row FOR UPDATE
    """
    _ensure_rider_access(user, rider_id)

    # Fetch offer_id -> order_id unlocked first so we can lock in canonical order
    meta_res = await db.execute(
        select(DispatchOffer.order_id, DispatchOffer.rider_id).where(
            DispatchOffer.id == offer_id
        )
    )
    meta = meta_res.one_or_none()
    if meta is None:
        raise AppError("OFFER_NOT_FOUND", "Offer not found", 404)
    order_id, offer_rider_id = meta
    if offer_rider_id != rider_id:
        raise AppError("FORBIDDEN", "This offer does not belong to the specified rider", 403)

    # 1. Lock Order
    order_res = await db.execute(select(Order).where(Order.id == order_id).with_for_update())
    order = order_res.scalar_one_or_none()
    if order is None:
        raise AppError("ORDER_NOT_FOUND", "Order not found", 404)

    # 2. Lock Rider
    rider_res = await db.execute(select(Rider).where(Rider.id == rider_id).with_for_update())
    rider = rider_res.scalar_one_or_none()
    if rider is None:
        raise AppError("RIDER_NOT_FOUND", "Rider not found", 404)

    # 3. Lock Offer
    offer_res = await db.execute(
        select(DispatchOffer).where(DispatchOffer.id == offer_id).with_for_update()
    )
    offer = offer_res.scalar_one_or_none()
    if offer is None:
        raise AppError("OFFER_NOT_FOUND", "Offer not found", 404)

    now = utcnow()
    if offer.status != OfferStatus.PENDING.value:
        raise AppError(
            "OFFER_NOT_PENDING",
            f"Offer is no longer pending (current status: {offer.status})",
            409,
        )
    expires_at = offer.expires_at
    if expires_at.tzinfo is None:
        from datetime import UTC

        expires_at = expires_at.replace(tzinfo=UTC)
    if expires_at <= now:
        offer.status = OfferStatus.EXPIRED.value
        offer.responded_at = now
        await db.commit()
        raise AppError("OFFER_EXPIRED", "Offer has expired", 409)

    if order.status != OrderStatus.READY.value:
        raise AppError(
            "ORDER_NOT_DISPATCHABLE",
            f"Order cannot be accepted in status {order.status}",
            409,
        )

    if order.assigned_rider_id is not None:
        raise AppError(
            "ORDER_ALREADY_ASSIGNED",
            "Order has already been assigned to another rider",
            409,
        )

    if rider.active_order_count >= rider.capacity:
        raise AppError(
            "CAPACITY_EXCEEDED",
            f"Rider is already at maximum capacity ({rider.capacity})",
            409,
        )

    # Check if this is a batched assignment (2nd order on same rider's active route)
    batched_with_order_id: str | None = None
    if rider.active_order_count >= 1:
        active_other_res = await db.execute(
            select(Order.id).where(
                Order.assigned_rider_id == rider.id,
                Order.status.in_([OrderStatus.READY.value, OrderStatus.PICKED_UP.value]),
                Order.id != order.id,
            )
        )
        other_id = active_other_res.scalars().first()
        if other_id is not None:
            batched_with_order_id = other_id

    prev_active_count = rider.active_order_count

    # Commit assignment atomically using compare-and-swap conditional UPDATEs
    # (enforces zero double assignment & capacity even on engines without FOR UPDATE)
    offer_upd = await db.execute(
        update(DispatchOffer)
        .where(
            DispatchOffer.id == offer.id,
            DispatchOffer.status == OfferStatus.PENDING.value,
        )
        .values(
            status=OfferStatus.ACCEPTED.value,
            responded_at=now,
            is_batched=batched_with_order_id is not None,
        )
    )
    if offer_upd.rowcount != 1:
        await db.rollback()
        raise AppError("OFFER_NOT_PENDING", "Offer has already been claimed", 409)

    order_upd = await db.execute(
        update(Order)
        .where(
            Order.id == order.id,
            Order.status == OrderStatus.READY.value,
            Order.assigned_rider_id.is_(None),
        )
        .values(
            assigned_rider_id=rider.id,
            assigned_at=now,
            batched_with_order_id=batched_with_order_id,
        )
    )
    if order_upd.rowcount != 1:
        await db.rollback()
        raise AppError(
            "ORDER_ALREADY_ASSIGNED",
            "Order has already been assigned to another rider",
            409,
        )

    rider_upd = await db.execute(
        update(Rider)
        .where(
            Rider.id == rider.id,
            Rider.active_order_count < Rider.capacity,
        )
        .values(active_order_count=Rider.active_order_count + 1)
    )
    if rider_upd.rowcount != 1:
        await db.rollback()
        raise AppError(
            "CAPACITY_EXCEEDED",
            f"Rider is already at maximum capacity ({rider.capacity})",
            409,
        )

    is_batched = batched_with_order_id is not None
    new_active_count = prev_active_count + 1
    order_status_val = order.status

    # Cancel any other pending offers for this order (defense in depth)
    other_offers_res = await db.execute(
        select(DispatchOffer).where(
            DispatchOffer.order_id == order.id,
            DispatchOffer.status == OfferStatus.PENDING.value,
            DispatchOffer.id != offer.id,
        )
    )
    for other in other_offers_res.scalars():
        other.status = OfferStatus.CANCELLED.value
        other.responded_at = now

    # Mark dispatch job done
    job_res = await db.execute(select(DispatchJob).where(DispatchJob.order_id == order.id))
    job = job_res.scalar_one_or_none()
    if job is not None:
        job.status = DispatchJobStatus.DONE.value

    db.add(
        OrderEvent(
            order_id=order.id,
            event_type="RIDER_ASSIGNED",
            from_status=order_status_val,
            to_status=order_status_val,
            actor_id=user.user_id,
            details={
                "rider_id": rider.id,
                "offer_id": offer.id,
                "is_batched": is_batched,
                "batched_with_order_id": batched_with_order_id,
            },
        )
    )

    await db.commit()

    restaurant = await db.get(Restaurant, order.restaurant_id)
    eta_seconds = None
    if restaurant is not None:
        eta_seconds = compute_order_eta_seconds(
            status=order_status_val,
            restaurant_lat=restaurant.lat,
            restaurant_lng=restaurant.lng,
            delivery_lat=order.delivery_lat,
            delivery_lng=order.delivery_lng,
            rider_lat=rider.last_lat,
            rider_lng=rider.last_lng,
        )

    await publish_order_event(
        order.id,
        "rider_assigned",
        {
            "order_id": order.id,
            "rider_id": rider.id,
            "status": order_status_val,
            "is_batched": is_batched,
            "batched_with_order_id": batched_with_order_id,
            "eta_seconds": eta_seconds,
        },
    )

    return AcceptOfferResponse(
        offer_id=offer.id,
        order_id=order.id,
        rider_id=rider.id,
        status=OfferStatus.ACCEPTED.value,
        order_status=order_status_val,
        active_order_count=new_active_count,
        capacity=rider.capacity,
        is_batched=is_batched,
        batched_with_order_id=batched_with_order_id,
    )
