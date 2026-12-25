# Architecture & Engineering Decisions — Tomato Live

This document explains **how Tomato Live works under the hood** and **why each technical choice was made**, so you (or any reviewer) can understand and maintain the system easily.

---

## 1. High-Level System Architecture

```mermaid
flowchart LR
    Client["Customers / Restaurants / Riders"] --> API["FastAPI API + Rate Limiter"]
    Pay["Payment Webhook"] --> API
    Support["POST /api/support/ask"] --> Gemini["Google Gemini (Forced Tool Calling)"]
    API --> Gemini

    API -->|"Orders, Locks, Offers, Outbox"| PG[("PostgreSQL 16")]
    API -->|"GEO, ZSET Heartbeats, Pub/Sub, Streams"| Redis[("Redis 7")]

    Worker["Async Dispatch Worker\n+ Expiry Sweeper\n+ Offline Rider Sweeper"] -->|"Consume jobs"| Redis
    Worker -->|"GEOSEARCH nearby"| Redis
    Worker -->|"Create/expire offers"| PG
    Worker -->|"Publish events"| Redis

    Redis -->|"Pub/Sub fan-out"| SSE["SSE Tracking Endpoint"]
    SSE --> Client
```

### Single Codebase, Two Runtime Modes
- **Multi-process (Docker Compose / Scale):** `api` sets `RUN_EMBEDDED_WORKER=false`, and a separate `worker` container runs `python -m app.dispatch.worker`.
- **Single-container (Free Cloud Deploy):** `RUN_EMBEDDED_WORKER=true` starts the exact same async worker tasks inside FastAPI's `lifespan` context — saving you a second paid container while keeping dispatch strictly asynchronous (never executed inside HTTP request handlers).

---

## 2. Key Engineering Decisions (and Why)

### Why PostgreSQL + Redis (and NOT Kafka / Celery / RabbitMQ)?
- **Scale reality:** 50,000 orders/day is ~0.6 orders/sec average (~5–15/sec burst), and the evaluator peak is 300 orders / 2 min (2.5 orders/sec) + 20 location pings/sec.
- **PostgreSQL 16** gives us ACID transactions, row-level locking (`SELECT ... FOR UPDATE`), partial unique indexes, and `CHECK` constraints — everything needed to guarantee **zero double assignment** mathematically.
- **Redis 7** gives us four primitives in one lightweight service:
  1. `GEOADD` / `GEOSEARCH` for O(log N) nearby-rider radius queries.
  2. `ZSET` (`riders:seen`) for exact 60-second offline detection without keyspace-notification configuration quirks.
  3. **Streams** (`XADD` / `XREADGROUP`) for fast async dispatch queuing.
  4. **Pub/Sub** for real-time SSE fan-out across workers.
- Avoiding Celery/RabbitMQ/Kafka cuts operational complexity drastically while exceeding the required throughput by orders of magnitude.

### Why SSE Instead of WebSockets?
- Order tracking is **unidirectional** (server → customer).
- SSE runs over plain HTTP (`text/event-stream`), passes cleanly through Render/Nginx/Cloudflare proxies, and supports native reconnection.
- On connect, the server immediately sends a `snapshot` event (current state + ETA) before streaming Redis Pub/Sub events, so clients never miss state changes that occurred right before subscribing.
- A `: keepalive` comment every 15 seconds prevents proxies from closing idle connections.

### Why `bcrypt` Directly Instead of `passlib`?
- `passlib` relies on deprecated stdlib modules and has known incompatibilities with newer `bcrypt` releases on Python 3.11/3.12. Using `bcrypt` directly is 4 lines of code and rock solid.

### Why Fixed-Window Redis Rate Limiting?
- Algorithm: per-minute key `rl:{bucket}:{caller}:{unix_minute}` updated in a single Redis pipeline (`INCR` + `EXPIRE 65`).
- Two buckets: standard API (`120 req/min`) and rider location pings (`600 req/min`), since riders ping every 5s.
- Exempts `/health`, `/docs`, `/api/eval/actors`, and `/api/payments/webhook` so health probes, evaluator seeding, and webhook retries are never falsely blocked.
- Fails open on Redis error to protect core availability.

---

## 3. How Concurrency Safety Works (Zero Double Assignment)

We use **defense in depth** across three layers so that even under heavy parallel load, no order can ever go to two riders and no rider can ever exceed `capacity`:

1. **Canonical Lock Ordering** (prevents deadlocks):
   Every offer acceptance transaction locks rows in the exact same order:
   1. `orders` row `FOR UPDATE`
   2. `riders` row `FOR UPDATE`
   3. `dispatch_offers` row `FOR UPDATE`
2. **Database-Level Invariants** (cannot be bypassed by bugs or parallel workers):
   - Partial unique index `uq_one_accepted_offer_per_order`: `UNIQUE (order_id) WHERE status = 'ACCEPTED'`
   - Partial unique index `uq_one_pending_offer_per_order`: `UNIQUE (order_id) WHERE status = 'PENDING'`
   - Unique constraint `uq_offer_order_rider`: prevents re-offering the same order to a rider who already missed/rejected it
   - Check constraint `ck_rider_capacity_bounds`: `active_order_count >= 0 AND active_order_count <= capacity`
3. **Transactional Outbox (`dispatch_jobs`)**:
   - When an order transitions to `READY`, a `dispatch_jobs` row is written in the **same DB transaction** before pushing to the Redis Stream.
   - If Redis restarts or drops a message, the worker's recovery loop picks up the queued outbox row automatically.

### Offer Lifecycle
1. Order transitions `ACCEPTED → READY` → HTTP returns immediately after enqueueing `order_id`.
2. Worker consumes `order_id`, searches expanding radii (`3 → 5 → 10 → 20 km`) via Redis `GEOSEARCH`.
3. Skips offline riders (heartbeat older than 60s), full-capacity riders, and riders already offered this order.
4. Inserts a `PENDING` offer with `expires_at = now + 30s` and publishes `offer_created`.
5. Every 1 second, the expiry sweeper expires stale offers and re-enqueues `order_id` for the next nearest rider.
6. On `accept`, capacity is incremented atomically and any other pending offers are cancelled. On `DELIVERED` or `CANCELLED`, capacity is decremented atomically.

---

## 4. How 2-Order Route Batching Works

- When a rider has `active_order_count == 1` and `capacity >= 2` (with `ENABLE_BATCHING=true`), the dispatch engine checks if the new `READY` order fits on the same route:
  - Pickup distance between the two restaurants `<= BATCH_DETOUR_MAX_KM` (default `1.5 km`)
  - Dropoff distance between the two customers `<= 1.5 × BATCH_DETOUR_MAX_KM` (default `2.25 km`)
- A rider already carrying 2 active orders is never batched further.
- Idle riders receive a slight score advantage (`+0.3 km` penalty on batched candidates) so batching activates when it genuinely saves travel rather than starving free riders.
- On acceptance, `order.batched_with_order_id` and `offer.is_batched = true` are persisted and emitted over SSE.

---

## 5. How Rider Location & 60s Offline Detection Works

Each `POST /api/riders/:id/location` executes a single Redis pipeline:
- `GEOADD riders:geo <lng> <lat> <rider_id>` (note Redis expects **longitude before latitude**)
- `ZADD riders:seen <unix_timestamp> <rider_id>`

During dispatch:
- `GEOSEARCH riders:geo ... ASC WITHDIST` fetches candidates ordered nearest-first.
- A pipelined `ZSCORE riders:seen` check filters out any rider silent for more than 60 seconds immediately — even before the sweeper runs.

Every 10 seconds, `sweep_offline_riders`:
- Finds stale IDs via `ZRANGEBYSCORE riders:seen -inf (now - 60)`.
- Removes them from both `riders:seen` and `riders:geo`.
- Marks `riders.is_online = false` in PostgreSQL.

---

## 6. How Payment Webhook Security Works

1. Read exact raw bytes via `await request.body()` **before** JSON parsing (re-serializing JSON breaks HMAC checks if key order/whitespace differs).
2. Parse `X-Signature: t=<unix_seconds>,v1=<hex_hmac>`.
3. Reject stale/future timestamps where `|now - t| > 300s` (prevents replay attacks).
4. Compute `HMAC-SHA256(PAYMENT_WEBHOOK_SECRET, f"{t}.{raw_body}")` and verify with `hmac.compare_digest` (prevents timing attacks).
5. Insert `event.id` into `payment_events` (`event_id PK`). Duplicates immediately return `200 {"status": "duplicate"}`.
6. Verify `amount == order.total` using exact `Decimal` quantization.
7. Only then mark `payment_status = SUCCEEDED` and transition `PLACED → ACCEPTED`.

---

## 7. How Grounded AI Support (Gemini) Works

- **Authorization BEFORE AI:** `POST /api/support/ask` runs `can_access_order(user, order)` first. Customers, restaurants, and riders receive `403 FORBIDDEN` for any order they do not own/fulfill; only `admin` can query any order.
- **Server-Bound Tool Scope:** The tool declarations exposed to Gemini take **no `order_id` argument**. The server binds the already-authorized `order_id` directly inside `_execute_tool`, making it structurally impossible for prompt injection to leak another user's order.
- **Forced Tool Calling:** On turn 1, we set Gemini's `FunctionCallingConfig(mode="ANY")`. Gemini **cannot** respond from memory on its own — it is forced to call at least one real read-only tool (`get_order_details`, `get_live_tracking`, `get_dispatch_history`, or `classify_delay_reason`) before synthesizing an answer.
- **Deterministic Fallback:** If `GEMINI_API_KEY` is missing or the API is temporarily unreachable, the endpoint executes the exact same read-only tools and returns a structured, factual summary — never inventing a status.

---

## 8. Trade-offs & Future Improvements

- **ETA accuracy:** Currently uses Haversine distance with a configurable city speed (`25 km/h`) and lifecycle buffers. This guarantees zero external API failures/rate limits during evaluation. In production, swap in OSRM or Google Routes API with Haversine fallback.
- **SQLite vs PostgreSQL in tests:** Local unit tests run on async SQLite + `fakeredis` for speed. Row-level `FOR UPDATE` locking is enforced in full by PostgreSQL in Docker Compose and production deployments.
- **Surge-aware dispatch:** Not included in this build to keep complexity minimal; can be added cleanly in `app/dispatch/engine.py` using live `searching_orders / online_free_riders` counts from Redis.
