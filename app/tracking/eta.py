"""Haversine distance and phase-aware ETA calculation."""

from __future__ import annotations

import math

from app.config import get_settings
from app.db.models import OrderStatus

EARTH_RADIUS_KM = 6371.0


def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    d_phi = math.radians(lat2 - lat1)
    d_lambda = math.radians(lng2 - lng1)
    a = (
        math.sin(d_phi / 2.0) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(d_lambda / 2.0) ** 2
    )
    c = 2.0 * math.atan2(math.sqrt(a), math.sqrt(1.0 - a))
    return EARTH_RADIUS_KM * c


def travel_seconds(distance_km: float, speed_kmh: float | None = None) -> int:
    speed = speed_kmh if speed_kmh is not None else get_settings().avg_rider_speed_kmh
    if speed <= 0:
        speed = 25.0
    return max(0, int(round((distance_km / speed) * 3600.0)))


def compute_order_eta_seconds(
    *,
    status: str,
    restaurant_lat: float,
    restaurant_lng: float,
    delivery_lat: float,
    delivery_lng: float,
    rider_lat: float | None = None,
    rider_lng: float | None = None,
) -> int | None:
    """Compute realistic ETA in seconds based on order lifecycle stage."""
    settings = get_settings()
    if status == OrderStatus.CANCELLED.value:
        return None
    if status == OrderStatus.DELIVERED.value:
        return 0

    rest_to_cust_km = haversine_km(restaurant_lat, restaurant_lng, delivery_lat, delivery_lng)

    if status == OrderStatus.PICKED_UP.value:
        if rider_lat is not None and rider_lng is not None:
            remaining_km = haversine_km(rider_lat, rider_lng, delivery_lat, delivery_lng)
            return max(30, travel_seconds(remaining_km))
        return max(30, travel_seconds(rest_to_cust_km))

    if rider_lat is not None and rider_lng is not None and status == OrderStatus.READY.value:
        rider_to_rest_km = haversine_km(rider_lat, rider_lng, restaurant_lat, restaurant_lng)
        return max(
            60,
            travel_seconds(rider_to_rest_km + rest_to_cust_km) + settings.pickup_buffer_seconds,
        )

    if status == OrderStatus.READY.value:
        return max(
            60,
            travel_seconds(rest_to_cust_km) + settings.pickup_buffer_seconds + 180,
        )

    # PLACED or ACCEPTED: include prep buffer
    return max(
        120,
        travel_seconds(rest_to_cust_km)
        + settings.prep_buffer_seconds
        + settings.pickup_buffer_seconds,
    )
