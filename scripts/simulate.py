#!/usr/bin/env python3
"""G2 Load Simulator: 100 moving riders + 200-300 orders against a running Tomato Live API.

Usage:
    python scripts/simulate.py --base-url http://localhost:8000 --riders 100 --orders 200
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import hmac
import json
import random
import time
import uuid

import httpx


def sign_webhook(secret: str, ts: int, raw_body: bytes) -> str:
    payload = f"{ts}.".encode() + raw_body
    sig = hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()
    return f"t={ts},v1={sig}"


async def run_simulation(
    base_url: str,
    num_riders: int,
    num_orders: int,
    duration_seconds: float,
    webhook_secret: str,
) -> None:
    base_lat, base_lng = 12.9716, 77.5946
    async with httpx.AsyncClient(base_url=base_url, timeout=15.0) as client:
        print(f"Seeding {num_riders} riders, 10 restaurants, 25 customers...")
        seed_resp = await client.post(
            "/api/eval/actors",
            json={
                "riders": num_riders,
                "restaurants": 10,
                "customers": 25,
                "near": {"lat": base_lat, "lng": base_lng},
                "rider_capacity": 2,
            },
        )
        seed_resp.raise_for_status()
        actors = seed_resp.json()
        riders = actors["riders"]
        restaurants = actors["restaurants"]
        customers = actors["customers"]

        rider_positions = {
            r["id"]: [
                base_lat + random.uniform(-0.02, 0.02),
                base_lng + random.uniform(-0.02, 0.02),
            ]
            for r in riders
        }
        rider_active_orders: dict[str, int] = {r["id"]: 0 for r in riders}
        order_assigned_riders: dict[str, list[str]] = {}
        dispatch_latencies_ms: list[float] = []
        stop_event = asyncio.Event()
        errors = 0

        async def rider_loop(rider: dict) -> None:
            nonlocal errors
            rid = rider["id"]
            headers = {"Authorization": f"Bearer {rider['token']}"}
            while not stop_event.is_set():
                pos = rider_positions[rid]
                pos[0] += random.uniform(-0.0005, 0.0005)
                pos[1] += random.uniform(-0.0005, 0.0005)
                try:
                    await client.post(
                        f"/api/riders/{rid}/location",
                        headers=headers,
                        json={"lat": pos[0], "lng": pos[1]},
                    )
                    offers_resp = await client.get(f"/api/riders/{rid}/offers", headers=headers)
                    if offers_resp.status_code == 200:
                        for offer in offers_resp.json().get("offers", []):
                            acc = await client.post(
                                f"/api/riders/{rid}/offers/{offer['offer_id']}/accept",
                                headers=headers,
                            )
                            if acc.status_code == 200:
                                oid = offer["order_id"]
                                order_assigned_riders.setdefault(oid, []).append(rid)
                                rider_active_orders[rid] = acc.json()["active_order_count"]
                                # Simulate quick pickup -> delivery
                                await client.post(
                                    f"/api/orders/{oid}/status",
                                    headers=headers,
                                    json={"status": "PICKED_UP"},
                                )
                                await asyncio.sleep(random.uniform(0.2, 0.8))
                                await client.post(
                                    f"/api/orders/{oid}/status",
                                    headers=headers,
                                    json={"status": "DELIVERED"},
                                )
                except Exception:
                    errors += 1
                await asyncio.sleep(random.uniform(1.0, 5.0))

        async def place_order(idx: int) -> None:
            nonlocal errors
            cust = random.choice(customers)
            rest = random.choice(restaurants)
            idem_key = f"sim-{uuid.uuid4()}"
            total = round(random.uniform(10.0, 45.0), 2)
            try:
                t0 = time.perf_counter()
                create = await client.post(
                    "/api/orders",
                    headers={
                        "Authorization": f"Bearer {cust['token']}",
                        "Idempotency-Key": idem_key,
                    },
                    json={
                        "restaurant_id": rest["id"],
                        "total": total,
                        "delivery_lat": base_lat + random.uniform(-0.015, 0.015),
                        "delivery_lng": base_lng + random.uniform(-0.015, 0.015),
                    },
                )
                create.raise_for_status()
                order_id = create.json()["id"]

                # Sign & deliver payment webhook
                raw = json.dumps(
                    {
                        "id": f"evt-sim-{idx}-{uuid.uuid4().hex[:8]}",
                        "type": "payment.succeeded",
                        "data": {"order_id": order_id, "amount": total},
                    }
                ).encode()
                ts = int(time.time())
                sig = sign_webhook(webhook_secret, ts, raw)
                pay = await client.post(
                    "/api/payments/webhook",
                    content=raw,
                    headers={
                        "Content-Type": "application/json",
                        "X-Signature": sig,
                    },
                )
                pay.raise_for_status()

                # Mark READY -> triggers async dispatch worker
                ready = await client.post(
                    f"/api/orders/{order_id}/status",
                    headers={"Authorization": f"Bearer {rest['token']}"},
                    json={"status": "READY"},
                )
                ready.raise_for_status()
                dispatch_latencies_ms.append((time.perf_counter() - t0) * 1000.0)
            except Exception:
                errors += 1

        rider_tasks = [asyncio.create_task(rider_loop(r)) for r in riders]

        interval = duration_seconds / max(1, num_orders)
        order_tasks: list[asyncio.Task] = []
        print(f"Dispatching {num_orders} orders over {duration_seconds:.1f}s...")
        for i in range(num_orders):
            order_tasks.append(asyncio.create_task(place_order(i)))
            await asyncio.sleep(interval)

        await asyncio.gather(*order_tasks)
        print("Waiting 10s for remaining offers to be accepted and delivered...")
        await asyncio.sleep(10.0)

        stop_event.set()
        for t in rider_tasks:
            t.cancel()
        await asyncio.gather(*rider_tasks, return_exceptions=True)

        double_assigned = [oid for oid, rids in order_assigned_riders.items() if len(rids) > 1]
        over_capacity = [rid for rid, cnt in rider_active_orders.items() if cnt > 2]
        dispatch_latencies_ms.sort()
        p50 = (
            dispatch_latencies_ms[len(dispatch_latencies_ms) // 2]
            if dispatch_latencies_ms
            else 0.0
        )
        p95 = (
            dispatch_latencies_ms[int(len(dispatch_latencies_ms) * 0.95)]
            if dispatch_latencies_ms
            else 0.0
        )

        print("\n=== SIMULATION SUMMARY ===")
        print(f"Orders placed:       {num_orders}")
        print(f"Orders assigned:     {len(order_assigned_riders)}")
        print(f"Double assignments:  {len(double_assigned)}")
        print(f"Capacity violations: {len(over_capacity)}")
        print(f"Errors:              {errors}")
        print(f"Order->READY p50/p95: {p50:.1f} ms / {p95:.1f} ms")


def main() -> None:
    parser = argparse.ArgumentParser(description="Tomato Live load simulator")
    parser.add_argument("--base-url", default="http://localhost:8000")
    parser.add_argument("--riders", type=int, default=100)
    parser.add_argument("--orders", type=int, default=200)
    parser.add_argument("--duration", type=float, default=60.0)
    parser.add_argument("--webhook-secret", default="whsec_aiopen_r2_test")
    args = parser.parse_args()
    asyncio.run(
        run_simulation(
            base_url=args.base_url,
            num_riders=args.riders,
            num_orders=args.orders,
            duration_seconds=args.duration,
            webhook_secret=args.webhook_secret,
        )
    )


if __name__ == "__main__":
    main()
