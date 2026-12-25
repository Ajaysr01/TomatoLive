"""Tomato Live FastAPI application entrypoint."""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from sqlalchemy import text

from app.auth.router import router as auth_router
from app.config import get_settings
from app.db.redis import close_redis, get_redis, init_redis
from app.db.session import close_db, get_engine, init_db
from app.dispatch.worker import start_background_tasks
from app.errors import register_exception_handlers
from app.eval.router import router as eval_router
from app.middleware.rate_limit import RateLimitMiddleware
from app.orders.router import router as orders_router
from app.payments.router import router as payments_router
from app.riders.router import router as riders_router
from app.support.router import router as support_router
from app.tracking.router import router as tracking_router

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    settings = get_settings()
    init_db()
    init_redis()

    stop_event = asyncio.Event()
    bg_tasks: list[asyncio.Task] = []
    if settings.run_embedded_worker:
        logger.info("Starting embedded async dispatch worker tasks")
        bg_tasks = start_background_tasks(stop_event)

    try:
        yield
    finally:
        if bg_tasks:
            stop_event.set()
            for task in bg_tasks:
                task.cancel()
            await asyncio.gather(*bg_tasks, return_exceptions=True)
        await close_redis()
        await close_db()


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(
        title="Tomato Live API",
        description="Real-time order dispatch and live tracking backend.",
        version="0.1.0",
        docs_url="/docs",
        redoc_url="/redoc",
        openapi_url="/openapi.json",
        lifespan=lifespan,
    )

    register_exception_handlers(app)
    app.add_middleware(RateLimitMiddleware)

    @app.get("/", tags=["system"])
    async def root() -> dict:
        return {
            "service": "Tomato Live API",
            "version": "0.1.0",
            "description": "Order dispatch and live tracking backend.",
            "links": {
                "docs": "/docs",
                "redoc": "/redoc",
                "openapi": "/openapi.json",
                "health": "/health",
            },
            "endpoints": {
                "eval_actors": "POST /api/eval/actors",
                "register": "POST /api/auth/register",
                "login": "POST /api/auth/login",
                "create_order": "POST /api/orders (requires Authorization + Idempotency-Key)",
                "get_order": "GET /api/orders/{order_id}",
                "update_status": "POST /api/orders/{order_id}/status",
                "track_sse": "GET /api/orders/{order_id}/track",
                "rider_location": "POST /api/riders/{rider_id}/location",
                "rider_offers": "GET /api/riders/{rider_id}/offers",
                "accept_offer": "POST /api/riders/{rider_id}/offers/{offer_id}/accept",
                "payment_webhook": "POST /api/payments/webhook",
                "ai_support": "POST /api/support/ask",
                "ops_delays": "GET /api/ops/delays (admin)",
            },
            "auth_tip": (
                "Open /docs, call POST /api/eval/actors (or /api/auth/login), then click the "
                "green 'Authorize' button and paste the raw JWT token (without 'Bearer ')."
            ),
        }

    @app.get("/health", tags=["system"])
    async def health() -> dict[str, str]:
        db_status = "ok"
        redis_status = "ok"
        try:
            async with get_engine().connect() as conn:
                await conn.execute(text("SELECT 1"))
        except Exception:
            db_status = "error"
        try:
            await get_redis().ping()
        except Exception:
            redis_status = "error"
        overall = "ok" if db_status == "ok" and redis_status == "ok" else "degraded"
        return {"status": overall, "database": db_status, "redis": redis_status}

    app.include_router(auth_router)
    app.include_router(orders_router)
    app.include_router(riders_router)
    app.include_router(tracking_router)
    app.include_router(payments_router)
    app.include_router(support_router)

    if settings.enable_eval_hooks:
        app.include_router(eval_router)

    return app


app = create_app()
