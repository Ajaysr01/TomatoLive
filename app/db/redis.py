"""Async Redis client lifecycle helpers."""

from __future__ import annotations

import redis.asyncio as aioredis

from app.config import get_settings

_redis_client: aioredis.Redis | None = None


def init_redis(redis_url: str | None = None) -> aioredis.Redis:
    global _redis_client
    url = redis_url or get_settings().redis_url
    _redis_client = aioredis.from_url(url, encoding="utf-8", decode_responses=True)
    return _redis_client


def set_redis_client(client: aioredis.Redis | None) -> None:
    """Allow tests to inject a fakeredis or custom client."""
    global _redis_client
    _redis_client = client


def get_redis() -> aioredis.Redis:
    if _redis_client is None:
        return init_redis()
    return _redis_client


async def close_redis() -> None:
    global _redis_client
    if _redis_client is not None:
        await _redis_client.aclose()
    _redis_client = None
