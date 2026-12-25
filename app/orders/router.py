"""Order HTTP endpoints."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Header, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.deps import CurrentUser, get_current_user, require_roles
from app.db.models import Order, UserRole
from app.db.session import get_db
from app.errors import AppError
from app.orders.schemas import CreateOrderRequest, OrderResponse, UpdateOrderStatusRequest
from app.orders.service import (
    can_access_order,
    create_order_idempotent,
    serialize_order,
    transition_order_status,
)

router = APIRouter(prefix="/api/orders", tags=["orders"])


@router.post("", response_model=OrderResponse, status_code=status.HTTP_201_CREATED)
async def create_order(
    payload: CreateOrderRequest,
    response: Response,
    idempotency_key: str | None = Header(
        default=None,
        alias="Idempotency-Key",
        description="Client-generated unique string (e.g. a UUID) to prevent duplicate orders.",
        examples=["order-001"],
    ),
    user: CurrentUser = Depends(require_roles(UserRole.CUSTOMER)),
    db: AsyncSession = Depends(get_db),
) -> OrderResponse:
    if not idempotency_key or not idempotency_key.strip():
        raise AppError(
            "MISSING_IDEMPOTENCY_KEY",
            "Idempotency-Key header is required to create an order",
            400,
        )
    order_resp, created = await create_order_idempotent(
        db=db,
        user=user,
        payload=payload,
        idempotency_key=idempotency_key.strip(),
    )
    if not created:
        response.status_code = status.HTTP_200_OK
    return order_resp


@router.get("/{order_id}", response_model=OrderResponse)
async def get_order(
    order_id: str,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> OrderResponse:
    order = await db.get(Order, order_id)
    if order is None:
        raise AppError("ORDER_NOT_FOUND", "Order not found", 404)
    if not can_access_order(user, order):
        raise AppError("FORBIDDEN", "You do not have access to this order", 403)
    return await serialize_order(db, order)


@router.post("/{order_id}/status", response_model=OrderResponse)
async def update_order_status(
    order_id: str,
    payload: UpdateOrderStatusRequest,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> OrderResponse:
    return await transition_order_status(
        db=db,
        order_id=order_id,
        target_status=payload.status,
        actor=user,
        reason=payload.reason,
    )
