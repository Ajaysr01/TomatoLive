"""Core dispatch engine: expanding-radius search, 2-order batching, offer expiry."""

from __future__ import annotations

import logging
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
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
    utcnow,
)
from app.dispatch.queue import enqueue_dispatch_job
from app.riders.geo import find_nearby_online_riders
from app.tracking.eta import haversine_km
from app.tracking.events import publish_order_event

logger = logging.getLogger(__name__)


async def _is_batch_compatible(
    db: AsyncSession,
    rider: Rider,
    new_order: Order,
    new_restaurant: Restaurant,
    detour_max_km: float,
) -> tuple[bool, str | None]:
    """Check whether adding `new_order` fits on the rider's current active route."""
    res = await db.execute(
        select(Order).where(
            Order.assigned_rider_id == rider.id,
            Order.status.in_([OrderStatus.READY.value, OrderStatus.PICKED_UP.value]),
        )
    )
    active_orders = list(res.scalars())
    if not active_orders:
        return False, None

    # Only batch at most 2 orders on one route
    if len(active_orders) >= 2:
        return False, None

    existing = active_orders[0]
    existing_rest = await db.get(Restaurant, existing.restaurant_id)
    if existing_rest is None:
        return False, None

    pickup_detour_km = haversine_km(
        existing_rest.lat,
        existing_rest.lng,
        new_restaurant.lat,
        new_restaurant.lng,
    )
    dropoff_detour_km = haversine_km(
        existing.delivery_lat,
        existing.delivery_lng,
        new_order.delivery_lat,
        new_order.delivery_lng,
    )

    if pickup_detour_km <= detour_max_km and dropoff_detour_km <= detour_max_km * 1.5:
        return True, existing.id
    return False, None


async def dispatch_order(db: AsyncSession, order_id: str) -> DispatchOffer | None:
    """Create the next dispatch offer for a READY, unassigned order."""
    settings = get_settings()

    order = await db.get(Order, order_id)
    if order is None:
        return None
    if order.status != OrderStatus.READY.value or order.assigned_rider_id is not None:
        job_res = await db.execute(select(DispatchJob).where(DispatchJob.order_id == order_id))
        job = job_res.scalar_one_or_none()
        if job:
            job.status = DispatchJobStatus.DONE.value
            await db.commit()
        return None

    now = utcnow()
    # Skip if an active PENDING offer already exists for this order
    active_res = await db.execute(
        select(DispatchOffer).where(
            DispatchOffer.order_id == order.id,
            DispatchOffer.status == OfferStatus.PENDING.value,
            DispatchOffer.expires_at > now,
        )
    )
    if active_res.scalar_one_or_none() is not None:
        return None

    restaurant = await db.get(Restaurant, order.restaurant_id)
    if restaurant is None:
        return None

    # Exclude riders who already received an offer for this order
    prev_res = await db.execute(
        select(DispatchOffer.rider_id).where(DispatchOffer.order_id == order.id)
    )
    excluded_riders = {str(rid) for rid in prev_res.scalars()}
    offer_round = len(excluded_riders) + 1

    # Expanding-radius search via Redis GEO (online within 60s)
    chosen: tuple[Rider, float, float, bool, str | None] | None = None
    for radius_km in settings.dispatch_radii_list:
        nearby = await find_nearby_online_riders(restaurant.lat, restaurant.lng, radius_km)
        candidates = [(rid, dist) for rid, dist in nearby if rid not in excluded_riders]
        if not candidates:
            continue

        candidate_ids = [rid for rid, _ in candidates]
        riders_res = await db.execute(select(Rider).where(Rider.id.in_(candidate_ids)))
        rider_map = {r.id: r for r in riders_res.scalars()}

        best_score = float("inf")
        for rid, dist_km in candidates:
            rider = rider_map.get(rid)
            if rider is None or rider.active_order_count >= rider.capacity:
                continue

            is_batched = False
            batched_with_id: str | None = None
            score = dist_km

            if rider.active_order_count > 0:
                if not settings.enable_batching:
                    continue
                compatible, other_id = await _is_batch_compatible(
                    db=db,
                    rider=rider,
                    new_order=order,
                    new_restaurant=restaurant,
                    detour_max_km=settings.batch_detour_max_km,
                )
                if not compatible:
                    continue
                is_batched = True
                batched_with_id = other_id
                # Slight preference for idle riders when distances are very close
                score = dist_km + 0.3

            if score < best_score:
                best_score = score
                chosen = (rider, dist_km, radius_km, is_batched, batched_with_id)

        if chosen is not None:
            break

    if chosen is None:
        # No eligible rider right now; schedule retry via DB outbox
        job_res = await db.execute(select(DispatchJob).where(DispatchJob.order_id == order.id))
        job = job_res.scalar_one_or_none()
        if job is not None:
            job.attempts += 1
            job.status = DispatchJobStatus.QUEUED.value
            job.next_attempt_at = now + timedelta(seconds=3)
            await db.commit()
        return None

    rider, dist_km, radius_km, is_batched, batched_with_id = chosen
    offer = DispatchOffer(
        order_id=order.id,
        rider_id=rider.id,
        status=OfferStatus.PENDING.value,
        offer_round=offer_round,
        search_radius_km=radius_km,
        is_batched=is_batched,
        distance_km=round(dist_km, 3),
        expires_at=now + timedelta(seconds=settings.offer_ttl_seconds),
    )
    db.add(offer)
    db.add(
        OrderEvent(
            order_id=order.id,
            event_type="OFFER_CREATED",
            from_status=order.status,
            to_status=order.status,
            actor_id=None,
            details={
                "rider_id": rider.id,
                "offer_round": offer_round,
                "distance_km": round(dist_km, 3),
                "radius_km": radius_km,
                "is_batched": is_batched,
                "batched_with_order_id": batched_with_id,
                "expires_at": offer.expires_at.isoformat(),
            },
        )
    )

    try:
        await db.commit()
    except IntegrityError:
        # Another worker created an offer for this order concurrently — safe no-op
        await db.rollback()
        return None

    await db.refresh(offer)
    await publish_order_event(
        order.id,
        "offer_created",
        {
            "order_id": order.id,
            "offer_id": offer.id,
            "rider_id": rider.id,
            "expires_at": offer.expires_at.isoformat(),
            "is_batched": is_batched,
        },
    )
    return offer


async def expire_stale_offers(db: AsyncSession) -> list[str]:
    """Expire PENDING offers past expires_at and re-enqueue their orders."""
    now = utcnow()
    res = await db.execute(
        select(DispatchOffer).where(
            DispatchOffer.status == OfferStatus.PENDING.value,
            DispatchOffer.expires_at <= now,
        )
    )
    expired = list(res.scalars())
    if not expired:
        return []

    order_ids: list[str] = []
    for offer in expired:
        offer.status = OfferStatus.EXPIRED.value
        offer.responded_at = now
        order_ids.append(offer.order_id)
        db.add(
            OrderEvent(
                order_id=offer.order_id,
                event_type="OFFER_EXPIRED",
                from_status=OrderStatus.READY.value,
                to_status=OrderStatus.READY.value,
                actor_id=None,
                details={"offer_id": offer.id, "rider_id": offer.rider_id},
            )
        )

    await db.commit()

    unique_order_ids = list(dict.fromkeys(order_ids))
    for oid in unique_order_ids:
        await enqueue_dispatch_job(oid, reason="offer_expired")
    return unique_order_ids


async def recover_queued_jobs(db: AsyncSession, limit: int = 50) -> int:
    """Poll DB outbox for READY orders waiting for dispatch (survives Redis restarts)."""
    now = utcnow()
    res = await db.execute(
        select(DispatchJob)
        .where(
            DispatchJob.status == DispatchJobStatus.QUEUED.value,
            DispatchJob.next_attempt_at <= now,
        )
        .order_by(DispatchJob.next_attempt_at.asc())
        .limit(limit)
    )
    jobs = list(res.scalars())
    processed = 0
    for job in jobs:
        await dispatch_order(db, job.order_id)
        processed += 1
    return processed
