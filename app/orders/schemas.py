"""Pydantic schemas for orders."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field

from app.db.models import OrderStatus


class OrderItem(BaseModel):
    name: str = Field(min_length=1, max_length=160)
    qty: int = Field(default=1, ge=1, le=100)
    price: float = Field(ge=0)


class CreateOrderRequest(BaseModel):
    restaurant_id: str = Field(min_length=1, max_length=64)
    items: list[OrderItem] = Field(default_factory=list)
    total: float | None = Field(default=None, gt=0, examples=[250.0])
    delivery_lat: float | None = Field(default=None, ge=-85.0, le=85.0, examples=[12.9816])
    delivery_lng: float | None = Field(default=None, ge=-180.0, le=180.0, examples=[77.6046])


class UpdateOrderStatusRequest(BaseModel):
    status: OrderStatus
    reason: str | None = Field(default=None, max_length=500)


class RiderLocationSummary(BaseModel):
    lat: float
    lng: float
    last_seen_at: datetime | None = None
    is_online: bool = False


class OrderResponse(BaseModel):
    id: str
    customer_id: str
    restaurant_id: str
    assigned_rider_id: str | None = None
    status: str
    payment_status: str
    total: float
    items: list[dict[str, Any]]
    delivery_lat: float
    delivery_lng: float
    eta_seconds: int | None = None
    rider_location: RiderLocationSummary | None = None
    batched_with_order_id: str | None = None
    placed_at: datetime
    accepted_at: datetime | None = None
    ready_at: datetime | None = None
    assigned_at: datetime | None = None
    picked_up_at: datetime | None = None
    delivered_at: datetime | None = None
    cancelled_at: datetime | None = None
    cancel_reason: str | None = None
