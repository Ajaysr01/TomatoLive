"""Registration and login routes."""

from __future__ import annotations

from fastapi import APIRouter, Depends, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.jwt import create_access_token, hash_password, verify_password
from app.config import get_settings
from app.db.models import Restaurant, Rider, User, UserRole
from app.db.session import get_db
from app.errors import AppError

router = APIRouter(prefix="/api/auth", tags=["auth"])


class RegisterRequest(BaseModel):
    email: str = Field(min_length=3, max_length=255)
    password: str = Field(min_length=6, max_length=128)
    role: UserRole
    name: str = Field(default="", max_length=120)
    # Optional fields for restaurant / rider registration
    lat: float | None = Field(default=None, ge=-85.0, le=85.0, examples=[12.9716])
    lng: float | None = Field(default=None, ge=-180.0, le=180.0, examples=[77.5946])
    capacity: int = Field(default=2, ge=1, le=10, examples=[2])


class LoginRequest(BaseModel):
    email: str = Field(min_length=3, max_length=255)
    password: str = Field(min_length=1, max_length=128)


class AuthResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    user_id: str
    role: str
    rider_id: str | None = None
    restaurant_id: str | None = None


@router.post("/register", response_model=AuthResponse, status_code=status.HTTP_201_CREATED)
async def register(payload: RegisterRequest, db: AsyncSession = Depends(get_db)) -> AuthResponse:
    email = payload.email.strip().lower()
    existing = await db.execute(select(User).where(User.email == email))
    if existing.scalar_one_or_none() is not None:
        raise AppError("EMAIL_EXISTS", "An account with this email already exists", 409)

    user = User(
        email=email,
        password_hash=hash_password(payload.password),
        role=payload.role.value,
        name=payload.name.strip() or email.split("@")[0],
    )
    db.add(user)
    await db.flush()

    settings = get_settings()
    rider_id: str | None = None
    restaurant_id: str | None = None

    if payload.role == UserRole.RIDER:
        rider = Rider(user_id=user.id, capacity=payload.capacity)
        db.add(rider)
        await db.flush()
        rider_id = rider.id
    elif payload.role == UserRole.RESTAURANT:
        restaurant = Restaurant(
            owner_id=user.id,
            name=user.name or "Tomato Restaurant",
            lat=payload.lat if payload.lat is not None else settings.default_lat,
            lng=payload.lng if payload.lng is not None else settings.default_lng,
        )
        db.add(restaurant)
        await db.flush()
        restaurant_id = restaurant.id

    await db.commit()

    token = create_access_token(
        user_id=user.id,
        role=user.role,
        rider_id=rider_id,
        restaurant_id=restaurant_id,
    )
    return AuthResponse(
        access_token=token,
        user_id=user.id,
        role=user.role,
        rider_id=rider_id,
        restaurant_id=restaurant_id,
    )


@router.post("/login", response_model=AuthResponse)
async def login(payload: LoginRequest, db: AsyncSession = Depends(get_db)) -> AuthResponse:
    email = payload.email.strip().lower()
    result = await db.execute(select(User).where(User.email == email))
    user = result.scalar_one_or_none()
    if user is None or not verify_password(payload.password, user.password_hash):
        raise AppError("INVALID_CREDENTIALS", "Invalid email or password", 401)

    rider_id: str | None = None
    restaurant_id: str | None = None

    if user.role == UserRole.RIDER.value:
        rider_res = await db.execute(select(Rider.id).where(Rider.user_id == user.id))
        rider_id = rider_res.scalar_one_or_none()
    elif user.role == UserRole.RESTAURANT.value:
        rest_res = await db.execute(select(Restaurant.id).where(Restaurant.owner_id == user.id))
        restaurant_id = rest_res.scalar_one_or_none()

    token = create_access_token(
        user_id=user.id,
        role=user.role,
        rider_id=rider_id,
        restaurant_id=restaurant_id,
    )
    return AuthResponse(
        access_token=token,
        user_id=user.id,
        role=user.role,
        rider_id=rider_id,
        restaurant_id=restaurant_id,
    )
