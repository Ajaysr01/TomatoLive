"""AI support and ops delay classification routes."""

from __future__ import annotations

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.deps import CurrentUser, get_current_user, require_roles
from app.db.models import Order, OrderStatus, UserRole
from app.db.session import get_db
from app.errors import AppError
from app.orders.service import can_access_order
from app.support.agent import answer_support_question
from app.support.tools import classify_delay_reason

router = APIRouter(tags=["support"])


class SupportAskRequest(BaseModel):
    order_id: str = Field(min_length=1, max_length=64)
    question: str = Field(min_length=1, max_length=1000)


class SupportAskResponse(BaseModel):
    order_id: str
    answer: str
    delay_reason: str | None = None
    is_delayed: bool = False
    tools_used: list[str]
    model: str


class OpsDelayItem(BaseModel):
    order_id: str
    status: str
    reason_code: str
    is_delayed: bool
    explanation: str


class OpsDelaysResponse(BaseModel):
    total_active_orders: int
    delayed_count: int
    by_reason: dict[str, int]
    orders: list[OpsDelayItem]


@router.post("/api/support/ask", response_model=SupportAskResponse)
async def support_ask(
    payload: SupportAskRequest,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> SupportAskResponse:
    """Answer order questions via Gemini tool-calling, strictly scoped to actor's own orders."""
    order = await db.get(Order, payload.order_id)
    if order is None:
        raise AppError("ORDER_NOT_FOUND", "Order not found", 404)

    # Strict RBAC: customer, restaurant, and rider can ONLY query their own orders.
    if not can_access_order(user, order):
        raise AppError(
            "FORBIDDEN",
            "You can only ask support questions about your own orders",
            403,
        )

    result = await answer_support_question(
        db=db,
        order_id=order.id,
        question=payload.question,
    )
    return SupportAskResponse(**result)


@router.get("/api/ops/delays", response_model=OpsDelaysResponse)
async def ops_delays(
    _admin: CurrentUser = Depends(require_roles(UserRole.ADMIN)),
    db: AsyncSession = Depends(get_db),
) -> OpsDelaysResponse:
    """Ops dashboard endpoint classifying delay reasons across all active orders."""
    active_statuses = [
        OrderStatus.PLACED.value,
        OrderStatus.ACCEPTED.value,
        OrderStatus.READY.value,
        OrderStatus.PICKED_UP.value,
    ]
    res = await db.execute(select(Order).where(Order.status.in_(active_statuses)))
    active_orders = list(res.scalars())

    items: list[OpsDelayItem] = []
    by_reason: dict[str, int] = {}
    delayed_count = 0

    for order in active_orders:
        info = await classify_delay_reason(db, order.id)
        code = str(info.get("reason_code", "UNKNOWN"))
        is_delayed = bool(info.get("is_delayed", False))
        by_reason[code] = by_reason.get(code, 0) + 1
        if is_delayed:
            delayed_count += 1
        items.append(
            OpsDelayItem(
                order_id=order.id,
                status=order.status,
                reason_code=code,
                is_delayed=is_delayed,
                explanation=str(info.get("explanation", "")),
            )
        )

    return OpsDelaysResponse(
        total_active_orders=len(active_orders),
        delayed_count=delayed_count,
        by_reason=by_reason,
        orders=items,
    )
