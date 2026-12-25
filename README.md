# Tomato Live — Order Dispatch & Live Tracking Backend

A production-ready FastAPI backend for high-concurrency food order dispatch, rider location tracking with live ETA, HMAC-signed payment webhooks, and tool-grounded Gemini AI support.

> See [ARCHITECTURE.md](./ARCHITECTURE.md) for a deep dive into **how the system works** and **why key engineering decisions were made**.

---

## Features Implemented

| Requirement | Implementation |
|---|---|
| **M1** Auth & roles | JWT (`customer`, `restaurant`, `rider`, `admin`), `bcrypt` password hashing, Pydantic validation, single consistent error envelope |
| **M2** State machine & idempotency | Strict `PLACED → ACCEPTED → READY → PICKED_UP → DELIVERED` + `CANCELLED` rules, payment gate, `Idempotency-Key` with payload hash check |
| **M3** Rider locations | Pipelined Redis `GEOADD` + `ZSET` heartbeat, `GEOSEARCH` nearest-rider queries, 60s silent-rider offline sweeper |
| **M4** Async dispatch & races | Redis Streams queue + PostgreSQL transactional outbox, expanding-radius search, 30s offer TTL & auto-retry, canonical `FOR UPDATE` locking + partial unique indexes + capacity `CHECK` constraint |
| **M5** Live tracking & ETA | SSE stream (`GET /api/orders/:id/track`) backed by Redis Pub/Sub with live Haversine phase-aware ETA |
| **M6** Payment webhook | Raw-body HMAC-SHA256 verification (`X-Signature: t=...,v1=...`), 300s replay window, idempotent `payment_events` table, secret `whsec_aiopen_r2_test` |
| **M7** AI Support | Google Gemini free tier (`google-genai`) with forced read-only tool calling (`mode="ANY"` on turn 1), strict RBAC scoping (users only query their own orders), deterministic delay classifier + `/api/ops/delays` |
| **G1** Integration tests | `pytest` suite covering auth, errors, idempotency, webhooks, 60s offline detection, dispatch races, offer expiry, batching, RBAC AI support, and rate limiting |
| **G2** Load simulator | `scripts/simulate.py` simulating 100 moving riders and 200–300 orders |
| **Bonus** Rate limiting | Redis fixed-window per-minute middleware (`429 RATE_LIMITED` + `X-RateLimit-*` headers) |
| **Bonus** 2-order batching | Route-compatible batching (`active_order_count < capacity`, max 2 orders/route within detour radius) |

---

## Quick Start (Docker Compose)

```bash
cp .env.example .env
# Optional: set GEMINI_API_KEY in .env for live Gemini responses
docker compose up --build
```

Services started:
- **API**: `http://localhost:8000`
- **OpenAPI Docs**: `http://localhost:8000/docs`
- **Health Check**: `http://localhost:8000/health`
- **PostgreSQL 16**: `localhost:5432`
- **Redis 7**: `localhost:6379`
- **Async Dispatch Worker**: runs as a dedicated container (`python -m app.dispatch.worker`)

---

## Local Development & Tests

```bash
python3.11 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"

pytest -v
ruff check app tests scripts
```

The test suite runs quickly out of the box using in-memory async SQLite (`StaticPool`) and `fakeredis` — no external services required for unit/integration tests.

To run the load simulator against a live server:

```bash
python scripts/simulate.py --base-url http://localhost:8000 --riders 100 --orders 200 --duration 60
```

---

## API Contract & Test Hooks

### Authentication & Authorization (Important)

Tomato Live uses **stateless JWT Bearer tokens** with 4 roles: `customer`, `restaurant`, `rider`, and `admin`.

#### 1. How to get a token
- **For testing / evaluation:** Call `POST /api/eval/actors` — it returns `riders`, `restaurants`, and `customers`, each with its own `id` and `token`.
- **For regular registration:** Call `POST /api/auth/register` (with `role`: `"customer"`, `"restaurant"`, `"rider"`, or `"admin"`) or `POST /api/auth/login` — copy `access_token` from the response.

#### 2. How to authorize in Swagger UI (`/docs`)
1. Click the green **Authorize** button at the top right of `/docs`.
2. Paste **only the raw JWT token** (do **not** type `Bearer ` and do **not** include quotes).
3. Click **Authorize → Close**. Swagger automatically attaches `Authorization: Bearer <token>` to every protected request.

#### 3. How to authorize via `curl` / automated tests
Send the standard Bearer header:
```bash
curl -H "Authorization: Bearer <your-token>" https://<host>/api/orders/<order-id>
```
*(For browser `EventSource` clients connecting to `GET /api/orders/:id/track`, `?token=<your-token>` is also supported as a fallback.)*

#### 4. Role permissions summary
| Role | Allowed actions |
|---|---|
| `customer` | Create orders (`POST /api/orders`), view/track/ask support for **own** orders, cancel **own** `PLACED`/`ACCEPTED` orders |
| `restaurant` | View/track/ask support for **own** restaurant's orders, move `ACCEPTED → READY` (or cancel before pickup) |
| `rider` | Update **own** location, list/accept **own** offers, mark assigned orders `PICKED_UP → DELIVERED`, view/track/ask support for **assigned** orders |
| `admin` | Access all orders, delay analytics (`GET /api/ops/delays`), and support queries |

> **Notes:**
> - `Idempotency-Key` on `POST /api/orders` is **client-generated** — pass any unique string (e.g., a UUID like `order-001`). Replaying the same key with the same body returns the original order (`200`); reusing it with a different body returns `409 IDEMPOTENCY_CONFLICT`.
> - Coordinates use Redis GEO (Web Mercator projection), so valid latitude is **`[-85.0, 85.0]`** and longitude is **`[-180.0, 180.0]`** (e.g., `lat: 12.9716, lng: 77.5946`).

### Standard Error Format
Every 4xx/5xx error returns:
```json
{
  "error": {
    "code": "INVALID_TRANSITION",
    "message": "Cannot transition order from PLACED to READY",
    "details": {}
  }
}
```

### Required Endpoints
| Method & Path | Auth | Notes |
|---|---|---|
| `POST /api/auth/register` | Public | Register `customer`, `restaurant`, `rider`, or `admin` |
| `POST /api/auth/login` | Public | Obtain JWT access token |
| `POST /api/orders` | `customer` | Requires `Idempotency-Key` header. Returns `{id, status, total, ...}` |
| `GET /api/orders/:id` | Owner / restaurant / assigned rider / `admin` | Returns `{id, status, total, eta_seconds, rider_location, ...}` |
| `POST /api/orders/:id/status` | Role-checked per transition | Enforces state machine; `READY` enqueues async dispatch |
| `POST /api/riders/:id/location` | `rider` (self) / `admin` | Updates Redis GEO + ZSET heartbeat and broadcasts SSE ETA update |
| `GET /api/riders/:id/offers` | `rider` (self) / `admin` | Returns `{"offers": [{"offer_id", "order_id"}]}` |
| `POST /api/riders/:id/offers/:offerId/accept` | `rider` (self) / `admin` | Atomic offer acceptance under lock + capacity checks |
| `GET /api/orders/:id/track` | Owner / restaurant / assigned rider / `admin` | SSE stream (`snapshot`, `status_changed`, `rider_assigned`, `rider_location`, `offer_created`) |
| `POST /api/payments/webhook` | `X-Signature` HMAC | Verifies `t=<unix>,v1=<hex HMAC-SHA256(secret, "<t>.<raw_body>")>` |
| `POST /api/support/ask` | Owner / restaurant / assigned rider / `admin` | Gemini tool-calling support scoped strictly to authorized orders |
| `GET /api/ops/delays` | `admin` | Aggregated delay classification across active orders |
| `POST /api/eval/actors` | Enabled via `ENABLE_EVAL_HOOKS=true` | Seeds riders, restaurants, customers with tokens and initial coordinates |

### Realtime Tracking (SSE)
Connect to `GET /api/orders/{order_id}/track` with either:
- Header: `Authorization: Bearer <token>` (recommended), or
- Query parameter: `?token=<token>` (fallback for browser `EventSource`).

Events emitted (`text/event-stream`):
- `snapshot`: initial order status, rider location, and ETA sent immediately upon connect
- `status_changed`: order lifecycle transitions
- `offer_created`: new dispatch offer sent to a rider
- `rider_assigned`: rider accepted the order (includes `is_batched` and `batched_with_order_id`)
- `rider_location`: live `{lat, lng, eta_seconds}` updates on every rider ping
- `: keepalive`: SSE comment sent every 15s to prevent proxy idle timeouts

---

## Deploying to Get a Live Link (Free Tier)

This repo includes a ready-to-use [`render.yaml`](./render.yaml) Blueprint:

1. Push this repository to **GitHub**.
2. Create a free account on **Render** (`https://render.com`) → **New** → **Blueprint** → connect your GitHub repo.
3. Render automatically provisions:
   - `tomato-live-api` (Docker web service with `RUN_EMBEDDED_WORKER=true` so the async worker runs inside the same free web service)
   - `tomato-live-db` (free PostgreSQL)
   - `tomato-live-redis` (free Redis — no per-command quota like Upstash, ideal for 5s rider pings!)
4. Set `GEMINI_API_KEY` (from Google AI Studio free tier) in Render's environment variables.
5. Verify your live URL:
   - `https://<your-service>.onrender.com/health`
   - `https://<your-service>.onrender.com/docs`

> **Tip:** Free Render web services sleep after 15 minutes of inactivity. Before submitting or running the evaluator, ping `/health` once to warm it up. For zero cold starts with a small budget, **Railway** or **Fly.io** work with the exact same `Dockerfile`.

---

## Key Environment Variables

| Variable | Default | Purpose |
|---|---|---|
| `DATABASE_URL` | `postgresql+asyncpg://...` | PostgreSQL connection string (`postgres://` auto-normalized) |
| `REDIS_URL` | `redis://localhost:6379/0` | Redis connection string |
| `JWT_SECRET` | dev secret | Signing key for JWT access tokens |
| `ENABLE_EVAL_HOOKS` | `true` | Mounts `POST /api/eval/actors` when `true` |
| `PAYMENT_WEBHOOK_SECRET` | `whsec_aiopen_r2_test` | HMAC secret for payment webhooks |
| `RUN_EMBEDDED_WORKER` | `true` | Runs dispatch worker loops inside FastAPI lifespan (set `false` in multi-container Compose) |
| `GEMINI_API_KEY` | empty | Google Gemini API key (free tier). If empty, falls back to direct read-only tool summary |
| `GEMINI_MODEL` | `gemini-2.5-flash` | Gemini model for support tool calling |
| `ENABLE_BATCHING` | `true` | Enables 2-order route-compatible batching |
| `RATE_LIMIT_ENABLED` | `true` | Enables Redis fixed-window rate limiter |
