"""Tests for auth, RBAC, eval actors hook, validation, and consistent error envelope."""

from __future__ import annotations

import pytest
from httpx import AsyncClient


@pytest.mark.asyncio
async def test_health_and_openapi(client: AsyncClient) -> None:
    root = await client.get("/")
    assert root.status_code == 200
    assert root.json()["links"]["docs"] == "/docs"

    res = await client.get("/health")
    assert res.status_code == 200
    body = res.json()
    assert body["status"] == "ok"
    assert body["database"] == "ok"
    assert body["redis"] == "ok"

    docs = await client.get("/docs")
    assert docs.status_code == 200

    spec = await client.get("/openapi.json")
    assert spec.status_code == 200
    paths = spec.json()["paths"]
    for required in [
        "/api/orders",
        "/api/orders/{order_id}",
        "/api/orders/{order_id}/status",
        "/api/orders/{order_id}/track",
        "/api/riders/{rider_id}/location",
        "/api/riders/{rider_id}/offers",
        "/api/riders/{rider_id}/offers/{offer_id}/accept",
        "/api/payments/webhook",
        "/api/support/ask",
        "/api/eval/actors",
    ]:
        assert required in paths, f"Missing path in OpenAPI: {required}"


@pytest.mark.asyncio
async def test_eval_actors_exact_contract(client: AsyncClient) -> None:
    res = await client.post(
        "/api/eval/actors",
        json={
            "riders": 3,
            "restaurants": 2,
            "customers": 2,
            "near": {"lat": 12.9716, "lng": 77.5946},
            "rider_capacity": 2,
        },
    )
    assert res.status_code == 201
    data = res.json()
    assert len(data["riders"]) == 3
    assert len(data["restaurants"]) == 2
    assert len(data["customers"]) == 2
    for r in data["riders"]:
        assert {"id", "token", "capacity"} <= set(r.keys())
        assert r["capacity"] == 2
    for rest in data["restaurants"]:
        assert {"id", "token"} <= set(rest.keys())
    for cust in data["customers"]:
        assert {"id", "token"} <= set(cust.keys())


@pytest.mark.asyncio
async def test_consistent_error_format_for_auth_and_validation(client: AsyncClient) -> None:
    # Missing auth header
    res = await client.post("/api/orders", json={})
    assert res.status_code == 401
    err = res.json()["error"]
    assert err["code"] == "UNAUTHORIZED"
    assert "message" in err and "details" in err

    # Register & login
    reg = await client.post(
        "/api/auth/register",
        json={"email": "alice@example.com", "password": "password123", "role": "customer"},
    )
    assert reg.status_code == 201
    token = reg.json()["access_token"]

    # Validation error (invalid total)
    bad = await client.post(
        "/api/orders",
        headers={"Authorization": f"Bearer {token}", "Idempotency-Key": "k1"},
        json={"restaurant_id": "r1", "total": -5},
    )
    assert bad.status_code == 422
    assert bad.json()["error"]["code"] == "VALIDATION_ERROR"
