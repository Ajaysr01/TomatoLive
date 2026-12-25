"""FastAPI dependencies for authentication and RBAC."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from fastapi import Depends, Header, Query

from app.auth.jwt import decode_access_token
from app.db.models import UserRole
from app.errors import AppError


@dataclass(frozen=True)
class CurrentUser:
    user_id: str
    role: str
    rider_id: str | None = None
    restaurant_id: str | None = None


def _extract_bearer_token(authorization: str | None) -> str:
    if not authorization:
        raise AppError("UNAUTHORIZED", "Missing Authorization header", 401)
    parts = authorization.split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1].strip():
        raise AppError("UNAUTHORIZED", "Authorization header must be 'Bearer <token>'", 401)
    return parts[1].strip()


async def get_current_user(
    authorization: str | None = Header(default=None, alias="Authorization"),
) -> CurrentUser:
    token = _extract_bearer_token(authorization)
    payload = decode_access_token(token)
    return CurrentUser(
        user_id=str(payload["sub"]),
        role=str(payload["role"]),
        rider_id=str(payload["rider_id"]) if payload.get("rider_id") else None,
        restaurant_id=str(payload["restaurant_id"]) if payload.get("restaurant_id") else None,
    )


async def get_current_user_sse(
    authorization: str | None = Header(default=None, alias="Authorization"),
    token: str | None = Query(default=None),
) -> CurrentUser:
    """Support Bearer header (primary) or ?token= fallback for browser EventSource."""
    raw_token = _extract_bearer_token(authorization) if authorization else token
    if not raw_token:
        raise AppError("UNAUTHORIZED", "Missing authentication token", 401)
    payload = decode_access_token(raw_token)
    return CurrentUser(
        user_id=str(payload["sub"]),
        role=str(payload["role"]),
        rider_id=str(payload["rider_id"]) if payload.get("rider_id") else None,
        restaurant_id=str(payload["restaurant_id"]) if payload.get("restaurant_id") else None,
    )


def require_roles(*allowed_roles: UserRole | str) -> Callable:
    allowed = {str(r) for r in allowed_roles}

    async def _dependency(user: CurrentUser = Depends(get_current_user)) -> CurrentUser:
        if user.role not in allowed:
            raise AppError(
                "FORBIDDEN",
                f"Role '{user.role}' is not permitted for this action",
                403,
            )
        return user

    return _dependency
