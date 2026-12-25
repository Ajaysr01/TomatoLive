"""Tests for M3 (geo + 60s offline), M4 (dispatch races + expiry + capacity), and batching."""

from __future__ import annotations

import asyncio
import json
import time
from datetime import timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy import update

from app.db.models import DispatchOffer, utcnow
from app.dispatch.engine import dispatch_order, expire_stale_offers
from app.payments.webhook import compute_webhook_signature
from app.riders.geo import find_nearby_online_riders, record_rider_location, sweep_offline_riders


async def _create_ready_order(
    client: AsyncClient,
    customer_token: str,
    restaurant_id: str,
    restaurant_token: str,
    idem_key: str,
    delivery_lat: float = 12.9800,
    delivery_lng: float = 77.6000,
) -> dict:
    order = (
        await client.post(
            "/api/orders",
            headers={
                "Authorization": f"Bearer {customer_token}",
                "Idempotency-Key": idem_key,
            },
            json={
                "restaurant_id": restaurant_id,
                "total": 20.0,
                "delivery_lat": delivery_lat,
                "delivery_lng": delivery_lng,
            },
        )
    ).json()
    raw = json.dumps(
        {
            "id": f"evt-{idem_key}",
            "type": "payment.succeeded",
            "data": {"order_id": order["id"], "amount": 20.0},
        }
    ).encode()
    ts = int(time.time())
    sig = compute_webhook_signature("whsec_aiopen_r2_test", ts, raw)
    pay = await client.post(
        "/api/payments/webhook",
        content=raw,
        headers={"Content-Type": "application/json", "X-Signature": f"t={ts},v1={sig}"},
    )
    assert pay.status_code == 200
    ready = await client.post(
        f"/api/orders/{order['id']}/status",
        headers={"Authorization": f"Bearer {restaurant_token}"},
        json={"status": "READY"},
    )
    assert ready.status_code == 200
    return ready.json()


@pytest.mark.asyncio
async def test_rider_offline_after_60_seconds(test_env: dict) -> None:
    client: AsyncClient = test_env["client"]
    actors = (
        await client.post(
            "/api/eval/actors",
            json={
                "riders": 2,
                "restaurants": 0,
                "customers": 0,
                "near": {"lat": 12.9716, "lng": 77.5946},
                "rider_capacity": 2,
            },
        )
    ).json()
    online_rider = actors["riders"][0]
    stale_rider = actors["riders"][1]

    now = time.time()
    await record_rider_location(online_rider["id"], 12.9716, 77.5946, timestamp=now)
    await record_rider_location(stale_rider["id"], 12.9716, 77.5946, timestamp=now - 65)

    nearby = await find_nearby_online_riders(12.9716, 77.5946, 5.0, now_ts=now)
    nearby_ids = [rid for rid, _ in nearby]
    assert online_rider["id"] in nearby_ids
    assert stale_rider["id"] not in nearby_ids

    async with test_env["session_factory"]() as db:
        removed = await sweep_offline_riders(db, now_ts=now)
    assert stale_rider["id"] in removed
    assert online_rider["id"] not in removed


@pytest.mark.asyncio
async def test_dispatch_offer_expiry_moves_to_next_rider(test_env: dict) -> None:
    client: AsyncClient = test_env["client"]
    actors = (
        await client.post(
            "/api/eval/actors",
            json={
                "riders": 2,
                "restaurants": 1,
                "customers": 1,
                "near": {"lat": 12.9716, "lng": 77.5946},
                "rider_capacity": 2,
            },
        )
    ).json()
    rest = actors["restaurants"][0]
    cust = actors["customers"][0]
    order = await _create_ready_order(client, cust["token"], rest["id"], rest["token"], "exp-1")

    async with test_env["session_factory"]() as db:
        offer1 = await dispatch_order(db, order["id"])
    assert offer1 is not None

    first_rider = next(r for r in actors["riders"] if r["id"] == offer1.rider_id)
    # Check exact GET /api/riders/:id/offers contract
    offers_resp = await client.get(
        f"/api/riders/{first_rider['id']}/offers",
        headers={"Authorization": f"Bearer {first_rider['token']}"},
    )
    assert offers_resp.status_code == 200
    assert offers_resp.json() == {
        "offers": [{"offer_id": offer1.id, "order_id": order["id"]}]
    }

    # Force offer1 past expiry
    async with test_env["session_factory"]() as db:
        await db.execute(
            update(DispatchOffer)
            .where(DispatchOffer.id == offer1.id)
            .values(expires_at=utcnow() - timedelta(seconds=1))
        )
        await db.commit()
        expired_orders = await expire_stale_offers(db)
    assert order["id"] in expired_orders

    # Next dispatch round must offer to the OTHER rider
    async with test_env["session_factory"]() as db:
        offer2 = await dispatch_order(db, order["id"])
    assert offer2 is not None
    assert offer2.rider_id != offer1.rider_id


@pytest.mark.asyncio
async def test_parallel_accept_race_zero_double_assignment(test_env: dict) -> None:
    client: AsyncClient = test_env["client"]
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
    rider = actors["riders"][0]
    rest = actors["restaurants"][0]
    cust = actors["customers"][0]
    order = await _create_ready_order(client, cust["token"], rest["id"], rest["token"], "race-1")

    async with test_env["session_factory"]() as db:
        offer = await dispatch_order(db, order["id"])
    assert offer is not None

    # Fire 10 concurrent accepts on the exact same offer
    async def _try_accept():
        return await client.post(
            f"/api/riders/{rider['id']}/offers/{offer.id}/accept",
            headers={"Authorization": f"Bearer {rider['token']}"},
        )

    responses = await asyncio.gather(*[_try_accept() for _ in range(10)])
    statuses = [r.status_code for r in responses]
    assert statuses.count(200) == 1
    assert statuses.count(409) == 9


@pytest.mark.asyncio
async def test_two_order_batching_and_capacity_limit(test_env: dict) -> None:
    client: AsyncClient = test_env["client"]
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
    rider = actors["riders"][0]
    rest = actors["restaurants"][0]
    cust = actors["customers"][0]
    rider_headers = {"Authorization": f"Bearer {rider['token']}"}

    # Two nearby deliveries from same restaurant -> should batch on the single rider
    o1 = await _create_ready_order(
        client, cust["token"], rest["id"], rest["token"], "b1", 12.9750, 77.5980
    )
    o2 = await _create_ready_order(
        client, cust["token"], rest["id"], rest["token"], "b2", 12.9760, 77.5990
    )
    o3 = await _create_ready_order(
        client, cust["token"], rest["id"], rest["token"], "b3", 12.9765, 77.5995
    )

    async with test_env["session_factory"]() as db:
        off1 = await dispatch_order(db, o1["id"])
    assert off1 is not None
    acc1 = await client.post(
        f"/api/riders/{rider['id']}/offers/{off1.id}/accept", headers=rider_headers
    )
    assert acc1.status_code == 200
    assert acc1.json()["active_order_count"] == 1
    assert acc1.json()["is_batched"] is False

    # Second nearby order should be offered as a batched order
    async with test_env["session_factory"]() as db:
        off2 = await dispatch_order(db, o2["id"])
    assert off2 is not None
    assert off2.is_batched is True
    acc2 = await client.post(
        f"/api/riders/{rider['id']}/offers/{off2.id}/accept", headers=rider_headers
    )
    assert acc2.status_code == 200
    assert acc2.json()["active_order_count"] == 2
    assert acc2.json()["is_batched"] is True
    assert acc2.json()["batched_with_order_id"] == o1["id"]

    # Third order MUST NOT be offered because rider is at capacity 2
    async with test_env["session_factory"]() as db:
        off3 = await dispatch_order(db, o3["id"])
    assert off3 is None
