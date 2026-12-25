"""Tests for M2 (state machine + idempotency) and M6 (signed payment webhooks)."""

from __future__ import annotations

import json
import time

import pytest
from httpx import AsyncClient

from app.payments.webhook import compute_webhook_signature


async def _seed_order(client: AsyncClient) -> tuple[dict, dict, dict]:
    actors = (
        await client.post(
            "/api/eval/actors",
            json={
                "riders": 1,
                "restaurants": 1,
                "customers": 1,
                "near": {"lat": 12.9716, "lng": 77.5946},
                "rider_capacity": 2,
            },
        )
    ).json()
    cust = actors["customers"][0]
    rest = actors["restaurants"][0]

    res = await client.post(
        "/api/orders",
        headers={
            "Authorization": f"Bearer {cust['token']}",
            "Idempotency-Key": "idem-order-1",
        },
        json={
            "restaurant_id": rest["id"],
            "items": [{"name": "Margherita Pizza", "qty": 2, "price": 12.50}],
        },
    )
    assert res.status_code == 201
    return res.json(), actors, {"cust": cust, "rest": rest}


@pytest.mark.asyncio
async def test_idempotent_order_creation(client: AsyncClient) -> None:
    order, _, roles = await _seed_order(client)
    assert order["status"] == "PLACED"
    assert order["total"] == 25.0

    # Same key + same payload returns original order (200)
    dup = await client.post(
        "/api/orders",
        headers={
            "Authorization": f"Bearer {roles['cust']['token']}",
            "Idempotency-Key": "idem-order-1",
        },
        json={
            "restaurant_id": roles["rest"]["id"],
            "items": [{"name": "Margherita Pizza", "qty": 2, "price": 12.50}],
        },
    )
    assert dup.status_code == 200
    assert dup.json()["id"] == order["id"]

    # Same key + different payload returns 409
    conflict = await client.post(
        "/api/orders",
        headers={
            "Authorization": f"Bearer {roles['cust']['token']}",
            "Idempotency-Key": "idem-order-1",
        },
        json={
            "restaurant_id": roles["rest"]["id"],
            "items": [{"name": "Other Pizza", "qty": 1, "price": 99.0}],
        },
    )
    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "IDEMPOTENCY_CONFLICT"


@pytest.mark.asyncio
async def test_payment_webhook_verification_and_state_gate(client: AsyncClient) -> None:
    order, _, roles = await _seed_order(client)
    rest_headers = {"Authorization": f"Bearer {roles['rest']['token']}"}

    # Cannot accept order before payment succeeds
    premature = await client.post(
        f"/api/orders/{order['id']}/status",
        headers=rest_headers,
        json={"status": "ACCEPTED"},
    )
    assert premature.status_code == 409
    assert premature.json()["error"]["code"] == "PAYMENT_REQUIRED"

    # Cannot jump directly from PLACED to READY
    illegal = await client.post(
        f"/api/orders/{order['id']}/status",
        headers=rest_headers,
        json={"status": "READY"},
    )
    assert illegal.status_code == 409
    assert illegal.json()["error"]["code"] == "INVALID_TRANSITION"

    payload = {
        "id": "evt_pay_001",
        "type": "payment.succeeded",
        "data": {"order_id": order["id"], "amount": 25.0},
    }
    raw_body = json.dumps(payload).encode("utf-8")
    now = int(time.time())

    # 1. Forged signature rejected
    forged = await client.post(
        "/api/payments/webhook",
        content=raw_body,
        headers={
            "Content-Type": "application/json",
            "X-Signature": f"t={now},v1=deadbeef",
        },
    )
    assert forged.status_code == 401
    assert forged.json()["error"]["code"] == "INVALID_SIGNATURE"

    # 2. Replayed (stale) signature rejected
    stale_ts = now - 600
    stale_sig = compute_webhook_signature("whsec_aiopen_r2_test", stale_ts, raw_body)
    replayed = await client.post(
        "/api/payments/webhook",
        content=raw_body,
        headers={
            "Content-Type": "application/json",
            "X-Signature": f"t={stale_ts},v1={stale_sig}",
        },
    )
    assert replayed.status_code == 401
    assert replayed.json()["error"]["code"] == "SIGNATURE_EXPIRED"

    # 3. Valid signature accepted & transitions order PLACED -> ACCEPTED
    valid_sig = compute_webhook_signature("whsec_aiopen_r2_test", now, raw_body)
    ok = await client.post(
        "/api/payments/webhook",
        content=raw_body,
        headers={
            "Content-Type": "application/json",
            "X-Signature": f"t={now},v1={valid_sig}",
        },
    )
    assert ok.status_code == 200
    assert ok.json()["status"] == "processed"
    assert ok.json()["order_status"] == "ACCEPTED"

    # 4. Duplicate event ID is idempotent
    dup = await client.post(
        "/api/payments/webhook",
        content=raw_body,
        headers={
            "Content-Type": "application/json",
            "X-Signature": f"t={now},v1={valid_sig}",
        },
    )
    assert dup.status_code == 200
    assert dup.json()["status"] == "duplicate"

    # 5. Restaurant can now move ACCEPTED -> READY
    ready = await client.post(
        f"/api/orders/{order['id']}/status",
        headers=rest_headers,
        json={"status": "READY"},
    )
    assert ready.status_code == 200
    assert ready.json()["status"] == "READY"
