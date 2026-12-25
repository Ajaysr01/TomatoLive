"""Tests for M7 AI support RBAC scoping, grounded tool outputs, and rate limiting."""

from __future__ import annotations

import pytest
from httpx import AsyncClient

from app.config import get_settings


@pytest.mark.asyncio
async def test_support_rbac_scoping_and_grounded_answer(client: AsyncClient) -> None:
    actors = (
        await client.post(
            "/api/eval/actors",
            json={
                "riders": 1,
                "restaurants": 2,
                "customers": 2,
                "near": {"lat": 12.9716, "lng": 77.5946},
                "rider_capacity": 2,
            },
        )
    ).json()
    cust1, cust2 = actors["customers"]
    rest1, rest2 = actors["restaurants"]
    rider1 = actors["riders"][0]

    order = (
        await client.post(
            "/api/orders",
            headers={
                "Authorization": f"Bearer {cust1['token']}",
                "Idempotency-Key": "sup-1",
            },
            json={"restaurant_id": rest1["id"], "total": 15.0},
        )
    ).json()

    # Owner customer can ask
    ok = await client.post(
        "/api/support/ask",
        headers={"Authorization": f"Bearer {cust1['token']}"},
        json={"order_id": order["id"], "question": "Where is my order?"},
    )
    assert ok.status_code == 200
    body = ok.json()
    assert "PLACED" in body["answer"]
    assert body["delay_reason"] == "PAYMENT_PENDING"
    assert len(body["tools_used"]) >= 1

    # Owner restaurant can ask
    rest_ok = await client.post(
        "/api/support/ask",
        headers={"Authorization": f"Bearer {rest1['token']}"},
        json={"order_id": order["id"], "question": "Why is it late?"},
    )
    assert rest_ok.status_code == 200

    # Unrelated customer, unrelated restaurant, and unassigned rider MUST get 403
    for token in [cust2["token"], rest2["token"], rider1["token"]]:
        denied = await client.post(
            "/api/support/ask",
            headers={"Authorization": f"Bearer {token}"},
            json={"order_id": order["id"], "question": "Where is this order?"},
        )
        assert denied.status_code == 403
        assert denied.json()["error"]["code"] == "FORBIDDEN"


@pytest.mark.asyncio
async def test_rate_limit_middleware_enforced(test_env: dict) -> None:
    client: AsyncClient = test_env["client"]
    settings = get_settings()
    settings.rate_limit_default_per_minute = 3

    statuses = []
    for _ in range(5):
        res = await client.get("/api/orders/nonexistent-id")
        statuses.append(res.status_code)

    assert 429 in statuses
