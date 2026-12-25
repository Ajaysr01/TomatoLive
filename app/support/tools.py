"""Read-only order/tracking/dispatch tools and deterministic delay reason classifier."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db.models import (
    DispatchOffer,
    OfferStatus,
    Order,
    OrderStatus,
    PaymentStatus,
    Restaurant,
    Rider,
    utcnow,
)
from app.tracking.eta import compute_order_eta_seconds, haversine_km


def _as_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt


def _elapsed_seconds(start: datetime | None, end: datetime | None = None) -> int | None:
    s = _as_utc(start)
    if s is None:
        return None
    e = _as_utc(end) or utcnow()
    return max(0, int((e - s).total_seconds()))


async def get_order_details(db: AsyncSession, order_id: str) -> dict[str, Any]:
    order = await db.get(Order, order_id)
    if order is None:
        return {"error": "Order not found"}
    return {
        "order_id": order.id,
        "status": order.status,
        "payment_status": order.payment_status,
        "total": float(order.total),
        "assigned_rider_id": order.assigned_rider_id,
        "batched_with_order_id": order.batched_with_order_id,
        "items": order.items,
        "placed_at": _as_utc(order.placed_at).isoformat() if order.placed_at else None,
        "accepted_at": _as_utc(order.accepted_at).isoformat() if order.accepted_at else None,
        "ready_at": _as_utc(order.ready_at).isoformat() if order.ready_at else None,
        "assigned_at": _as_utc(order.assigned_at).isoformat() if order.assigned_at else None,
        "picked_up_at": _as_utc(order.picked_up_at).isoformat() if order.picked_up_at else None,
        "delivered_at": _as_utc(order.delivered_at).isoformat() if order.delivered_at else None,
        "cancelled_at": _as_utc(order.cancelled_at).isoformat() if order.cancelled_at else None,
        "cancel_reason": order.cancel_reason,
    }


async def get_live_tracking(db: AsyncSession, order_id: str) -> dict[str, Any]:
    order = await db.get(Order, order_id)
    if order is None:
        return {"error": "Order not found"}
    restaurant = await db.get(Restaurant, order.restaurant_id)
    rider = await db.get(Rider, order.assigned_rider_id) if order.assigned_rider_id else None

    eta_seconds = None
    distance_to_delivery_km = None
    rider_last_ping_age_seconds = None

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

    if rider is not None:
        rider_last_ping_age_seconds = _elapsed_seconds(rider.last_seen_at)
        if rider.last_lat is not None and rider.last_lng is not None:
            distance_to_delivery_km = round(
                haversine_km(
                    rider.last_lat,
                    rider.last_lng,
                    order.delivery_lat,
                    order.delivery_lng,
                ),
                2,
            )

    return {
        "order_id": order.id,
        "status": order.status,
        "eta_seconds": eta_seconds,
        "eta_minutes": round(eta_seconds / 60.0, 1) if eta_seconds is not None else None,
        "rider_assigned": rider is not None,
        "rider_id": rider.id if rider else None,
        "rider_is_online": rider.is_online if rider else False,
        "rider_lat": rider.last_lat if rider else None,
        "rider_lng": rider.last_lng if rider else None,
        "rider_last_ping_age_seconds": rider_last_ping_age_seconds,
        "distance_to_delivery_km": distance_to_delivery_km,
    }


async def get_dispatch_history(db: AsyncSession, order_id: str) -> dict[str, Any]:
    order = await db.get(Order, order_id)
    if order is None:
        return {"error": "Order not found"}

    offers_res = await db.execute(
        select(DispatchOffer)
        .where(DispatchOffer.order_id == order_id)
        .order_by(DispatchOffer.created_at.asc())
    )
    offers = list(offers_res.scalars())
    expired_count = sum(1 for o in offers if o.status == OfferStatus.EXPIRED.value)
    rejected_count = sum(1 for o in offers if o.status == OfferStatus.REJECTED.value)
    pending_count = sum(1 for o in offers if o.status == OfferStatus.PENDING.value)
    max_radius = max((o.search_radius_km for o in offers), default=None)

    return {
        "order_id": order.id,
        "total_offers": len(offers),
        "pending_offers": pending_count,
        "expired_offers": expired_count,
        "rejected_offers": rejected_count,
        "max_search_radius_km": max_radius,
        "wait_since_ready_seconds": _elapsed_seconds(order.ready_at, order.assigned_at),
        "offers": [
            {
                "offer_id": o.id,
                "rider_id": o.rider_id,
                "status": o.status,
                "round": o.offer_round,
                "distance_km": o.distance_km,
                "radius_km": o.search_radius_km,
                "is_batched": o.is_batched,
            }
            for o in offers
        ],
    }


async def classify_delay_reason(db: AsyncSession, order_id: str) -> dict[str, Any]:
    """Deterministic delay classification backed strictly by DB timestamps & dispatch logs."""
    settings = get_settings()
    order = await db.get(Order, order_id)
    if order is None:
        return {"error": "Order not found"}

    if order.status == OrderStatus.CANCELLED.value:
        return {
            "order_id": order.id,
            "reason_code": "ORDER_CANCELLED",
            "is_delayed": False,
            "explanation": order.cancel_reason or "Order was cancelled.",
        }

    if order.status == OrderStatus.DELIVERED.value:
        total_secs = _elapsed_seconds(order.placed_at, order.delivered_at)
        return {
            "order_id": order.id,
            "reason_code": "DELIVERED",
            "is_delayed": bool(total_secs and total_secs > 2700),
            "explanation": f"Order was delivered in {round((total_secs or 0) / 60.0, 1)} minutes.",
        }

    if order.status == OrderStatus.PLACED.value and order.payment_status != PaymentStatus.SUCCEEDED:
        wait_s = _elapsed_seconds(order.placed_at) or 0
        return {
            "order_id": order.id,
            "reason_code": "PAYMENT_PENDING",
            "is_delayed": wait_s > 120,
            "explanation": (
                f"Order is waiting for payment confirmation ({wait_s}s since placed)."
            ),
        }

    if order.status == OrderStatus.ACCEPTED.value:
        prep_s = _elapsed_seconds(order.accepted_at) or 0
        if prep_s > 900:
            return {
                "order_id": order.id,
                "reason_code": "PREP_DELAY",
                "is_delayed": True,
                "explanation": (
                    f"Restaurant preparation has taken {round(prep_s / 60.0, 1)} minutes."
                ),
            }
        return {
            "order_id": order.id,
            "reason_code": "ON_TIME",
            "is_delayed": False,
            "explanation": (
                f"Restaurant is preparing the order ({round(prep_s / 60.0, 1)} minutes elapsed)."
            ),
        }

    if order.status == OrderStatus.READY.value and order.assigned_rider_id is None:
        dispatch = await get_dispatch_history(db, order_id)
        wait_s = _elapsed_seconds(order.ready_at) or 0
        if dispatch["expired_offers"] > 0 or dispatch["rejected_offers"] > 0:
            return {
                "order_id": order.id,
                "reason_code": "OFFER_EXPIRED_RETRY",
                "is_delayed": wait_s > 60,
                "explanation": (
                    f"{dispatch['expired_offers']} offer(s) expired and "
                    f"{dispatch['rejected_offers']} were rejected; retrying next nearest rider "
                    f"({wait_s}s since ready)."
                ),
            }
        if dispatch["total_offers"] == 0:
            return {
                "order_id": order.id,
                "reason_code": "NO_RIDER_AVAILABLE",
                "is_delayed": wait_s > 30,
                "explanation": (
                    f"No eligible online rider has accepted yet ({wait_s}s waiting since ready)."
                ),
            }
        return {
            "order_id": order.id,
            "reason_code": "DISPATCH_OFFER_PENDING",
            "is_delayed": wait_s > 45,
            "explanation": (
                f"Waiting for rider response on offer round {dispatch['total_offers']} "
                f"({wait_s}s since ready)."
            ),
        }

    # Rider assigned (READY or PICKED_UP)
    rider = await db.get(Rider, order.assigned_rider_id) if order.assigned_rider_id else None
    if rider is not None:
        ping_age = _elapsed_seconds(rider.last_seen_at)
        if not rider.is_online or (
            ping_age is not None and ping_age > settings.rider_offline_seconds
        ):
            return {
                "order_id": order.id,
                "reason_code": "RIDER_OFFLINE",
                "is_delayed": True,
                "explanation": (
                    f"Assigned rider appears offline (last ping {ping_age}s ago)."
                    if ping_age is not None
                    else "Assigned rider has not sent a recent location ping."
                ),
            }

    if order.status == OrderStatus.PICKED_UP.value:
        transit_s = _elapsed_seconds(order.picked_up_at) or 0
        if transit_s > 1200:
            return {
                "order_id": order.id,
                "reason_code": "TRAFFIC_OR_DISTANCE_DELAY",
                "is_delayed": True,
                "explanation": (
                    f"Rider has been in transit for {round(transit_s / 60.0, 1)} minutes."
                ),
            }
        return {
            "order_id": order.id,
            "reason_code": "ON_TIME",
            "is_delayed": False,
            "explanation": (
                f"Order is on the way ({round(transit_s / 60.0, 1)} minutes since pickup)."
            ),
        }

    pickup_wait_s = _elapsed_seconds(order.assigned_at) or 0
    return {
        "order_id": order.id,
        "reason_code": "RIDER_EN_ROUTE_TO_PICKUP" if pickup_wait_s > 300 else "ON_TIME",
        "is_delayed": pickup_wait_s > 300,
        "explanation": (
            f"Rider is assigned and heading to the restaurant "
            f"({round(pickup_wait_s / 60.0, 1)} minutes since assignment)."
        ),
    }
