"""Evaluation test hook: POST /api/eval/actors (enabled via ENABLE_EVAL_HOOKS)."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.jwt import create_access_token, hash_password
from app.db.models import Restaurant, Rider, User, UserRole, utcnow
from app.db.session import get_db
from app.riders.geo import record_rider_location

router = APIRouter(prefix="/api/eval", tags=["eval"])


class NearLocation(BaseModel):
    lat: float = Field(ge=-85.0, le=85.0, examples=[12.9716])
    lng: float = Field(ge=-180.0, le=180.0, examples=[77.5946])


class EvalActorsRequest(BaseModel):
    riders: int = Field(default=0, ge=0, le=500, examples=[10])
    restaurants: int = Field(default=0, ge=0, le=200, examples=[3])
    customers: int = Field(default=0, ge=0, le=500, examples=[5])
    near: NearLocation
    rider_capacity: int = Field(default=2, ge=1, le=10, examples=[2])


class EvalRider(BaseModel):
    id: str
    token: str
    capacity: int


class EvalActor(BaseModel):
    id: str
    token: str


class EvalActorsResponse(BaseModel):
    riders: list[EvalRider]
    restaurants: list[EvalActor]
    customers: list[EvalActor]


@router.post("/actors", response_model=EvalActorsResponse, status_code=status.HTTP_201_CREATED)
async def create_eval_actors(
    payload: EvalActorsRequest,
    db: AsyncSession = Depends(get_db),
) -> EvalActorsResponse:
    batch_tag = uuid.uuid4().hex[:8]
    # Use a single pre-hashed dummy password per batch so creating 100+ riders stays fast.
    pw_hash = hash_password(f"eval-{batch_tag}")
    now = utcnow()

    riders_out: list[EvalRider] = []
    restaurants_out: list[EvalActor] = []
    customers_out: list[EvalActor] = []

    rider_geo_seeds: list[tuple[str, float, float]] = []

    for i in range(payload.riders):
        user = User(
            email=f"rider-{batch_tag}-{i}@eval.tomato.local",
            password_hash=pw_hash,
            role=UserRole.RIDER.value,
            name=f"Eval Rider {i}",
        )
        db.add(user)
        await db.flush()

        # Small deterministic offset near the target coordinate, clamped to Redis GEO bounds
        lat = max(-85.0, min(85.0, payload.near.lat + ((i % 10) - 5) * 0.0008))
        lng = max(-179.99, min(179.99, payload.near.lng + (((i // 10) % 10) - 5) * 0.0008))
        rider = Rider(
            user_id=user.id,
            capacity=payload.rider_capacity,
            active_order_count=0,
            is_online=True,
            last_lat=lat,
            last_lng=lng,
            last_seen_at=now,
        )
        db.add(rider)
        await db.flush()
        rider_geo_seeds.append((rider.id, lat, lng))

        token = create_access_token(
            user_id=user.id,
            role=UserRole.RIDER.value,
            rider_id=rider.id,
        )
        riders_out.append(EvalRider(id=rider.id, token=token, capacity=rider.capacity))

    for i in range(payload.restaurants):
        user = User(
            email=f"restaurant-{batch_tag}-{i}@eval.tomato.local",
            password_hash=pw_hash,
            role=UserRole.RESTAURANT.value,
            name=f"Eval Restaurant {i}",
        )
        db.add(user)
        await db.flush()

        lat = payload.near.lat + ((i % 5) - 2) * 0.001
        lng = payload.near.lng + (((i // 5) % 5) - 2) * 0.001
        restaurant = Restaurant(
            owner_id=user.id,
            name=f"Eval Restaurant {i}",
            lat=lat,
            lng=lng,
        )
        db.add(restaurant)
        await db.flush()

        token = create_access_token(
            user_id=user.id,
            role=UserRole.RESTAURANT.value,
            restaurant_id=restaurant.id,
        )
        restaurants_out.append(EvalActor(id=restaurant.id, token=token))

    for i in range(payload.customers):
        user = User(
            email=f"customer-{batch_tag}-{i}@eval.tomato.local",
            password_hash=pw_hash,
            role=UserRole.CUSTOMER.value,
            name=f"Eval Customer {i}",
        )
        db.add(user)
        await db.flush()

        token = create_access_token(user_id=user.id, role=UserRole.CUSTOMER.value)
        customers_out.append(EvalActor(id=user.id, token=token))

    await db.commit()

    # Seed rider locations in Redis GEO + heartbeat ZSET so immediate dispatch works
    for rider_id, lat, lng in rider_geo_seeds:
        await record_rider_location(rider_id, lat, lng)

    return EvalActorsResponse(
        riders=riders_out,
        restaurants=restaurants_out,
        customers=customers_out,
    )
