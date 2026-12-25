"""Shared pytest fixtures using async SQLite and fakeredis."""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

# Set deterministic test env vars BEFORE importing app modules
os.environ["ENVIRONMENT"] = "test"
os.environ["DATABASE_URL"] = "sqlite+aiosqlite:///:memory:"
os.environ["REDIS_URL"] = "redis://localhost:6379/15"
os.environ["JWT_SECRET"] = "test-jwt-secret-key-at-least-32-bytes"
os.environ["PAYMENT_WEBHOOK_SECRET"] = "whsec_aiopen_r2_test"
os.environ["ENABLE_EVAL_HOOKS"] = "true"
os.environ["RUN_EMBEDDED_WORKER"] = "false"
os.environ["RATE_LIMIT_ENABLED"] = "true"
os.environ["RATE_LIMIT_DEFAULT_PER_MINUTE"] = "120"
os.environ["RATE_LIMIT_LOCATION_PER_MINUTE"] = "600"
os.environ["GEMINI_API_KEY"] = ""

import fakeredis.aioredis
import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from app.config import get_settings
from app.db.models import Base
from app.db.redis import set_redis_client
from app.db.session import close_db, get_engine, get_session_factory
from app.main import create_app


@pytest_asyncio.fixture
async def test_env(tmp_path) -> AsyncIterator[dict]:
    get_settings.cache_clear()
    settings = get_settings()

    # File-backed temp SQLite so concurrent requests get independent connections
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

    import app.db.session as db_session

    db_file = tmp_path / "test_tomato.db"
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{db_file}",
        connect_args={"check_same_thread": False, "timeout": 30},
    )
    db_session._engine = engine
    db_session._session_factory = async_sessionmaker(
        engine, class_=AsyncSession, expire_on_commit=False
    )

    async with engine.begin() as conn:
        await conn.exec_driver_sql("PRAGMA journal_mode=WAL")
        await conn.run_sync(Base.metadata.create_all)

    fake_redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    set_redis_client(fake_redis)

    app = create_app()
    # Disable lifespan startup overwriting our injected engine/fakeredis
    app.router.lifespan_context = _noop_lifespan

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        yield {
            "client": client,
            "app": app,
            "redis": fake_redis,
            "session_factory": get_session_factory(),
            "settings": settings,
            "engine": get_engine(),
        }

    await fake_redis.aclose()
    set_redis_client(None)
    await close_db()
    get_settings.cache_clear()


@asynccontextmanager
async def _noop_lifespan(_app):
    yield


@pytest_asyncio.fixture
async def client(test_env: dict) -> AsyncClient:
    return test_env["client"]


@pytest.fixture
def make_auth_header():
    def _make(token: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {token}"}

    return _make
