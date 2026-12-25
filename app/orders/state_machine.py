"""Order state machine and role-based transition rules."""

from __future__ import annotations

from app.db.models import OrderStatus, UserRole
from app.errors import AppError

ALLOWED_TRANSITIONS: dict[OrderStatus, set[OrderStatus]] = {
    OrderStatus.PLACED: {OrderStatus.ACCEPTED, OrderStatus.CANCELLED},
    OrderStatus.ACCEPTED: {OrderStatus.READY, OrderStatus.CANCELLED},
    OrderStatus.READY: {OrderStatus.PICKED_UP, OrderStatus.CANCELLED},
    OrderStatus.PICKED_UP: {OrderStatus.DELIVERED},
    OrderStatus.DELIVERED: set(),
    OrderStatus.CANCELLED: set(),
}

TRANSITION_ROLES: dict[tuple[OrderStatus, OrderStatus], set[str]] = {
    (OrderStatus.PLACED, OrderStatus.ACCEPTED): {UserRole.RESTAURANT, UserRole.ADMIN},
    (OrderStatus.PLACED, OrderStatus.CANCELLED): {
        UserRole.CUSTOMER,
        UserRole.RESTAURANT,
        UserRole.ADMIN,
    },
    (OrderStatus.ACCEPTED, OrderStatus.READY): {UserRole.RESTAURANT, UserRole.ADMIN},
    (OrderStatus.ACCEPTED, OrderStatus.CANCELLED): {
        UserRole.CUSTOMER,
        UserRole.RESTAURANT,
        UserRole.ADMIN,
    },
    (OrderStatus.READY, OrderStatus.PICKED_UP): {UserRole.RIDER, UserRole.ADMIN},
    (OrderStatus.READY, OrderStatus.CANCELLED): {UserRole.RESTAURANT, UserRole.ADMIN},
    (OrderStatus.PICKED_UP, OrderStatus.DELIVERED): {UserRole.RIDER, UserRole.ADMIN},
}


def validate_transition(
    current: str,
    target: OrderStatus,
    actor_role: str,
) -> OrderStatus:
    current_status = OrderStatus(current)
    allowed_targets = ALLOWED_TRANSITIONS.get(current_status, set())
    if target not in allowed_targets:
        raise AppError(
            "INVALID_TRANSITION",
            f"Cannot transition order from {current_status.value} to {target.value}",
            409,
            details={
                "from_status": current_status.value,
                "to_status": target.value,
                "allowed_next": sorted(s.value for s in allowed_targets),
            },
        )
    allowed_roles = TRANSITION_ROLES.get((current_status, target), set())
    if actor_role not in allowed_roles:
        raise AppError(
            "FORBIDDEN",
            f"Role '{actor_role}' cannot transition order from "
            f"{current_status.value} to {target.value}",
            403,
        )
    return current_status
