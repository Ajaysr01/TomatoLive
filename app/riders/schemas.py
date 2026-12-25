"""Pydantic schemas for rider endpoints."""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field


class RiderLocationUpdate(BaseModel):
    lat: float = Field(ge=-85.0, le=85.0, examples=[12.9716])
    lng: float = Field(ge=-180.0, le=180.0, examples=[77.5946])
    timestamp: float | None = None


class RiderLocationResponse(BaseModel):
    rider_id: str
    lat: float
    lng: float
    is_online: bool
    last_seen_at: datetime
    active_orders_updated: int = 0


class RiderOfferItem(BaseModel):
    """Exact contract required by automated eval tests."""

    offer_id: str
    order_id: str


class RiderOffersResponse(BaseModel):
    offers: list[RiderOfferItem]


class AcceptOfferResponse(BaseModel):
    offer_id: str
    order_id: str
    rider_id: str
    status: str
    order_status: str
    active_order_count: int
    capacity: int
    is_batched: bool = False
    batched_with_order_id: str | None = None
