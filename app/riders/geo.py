"""Redis GEO rider location store and 60-second heartbeat offline detection."""

from __future__ import annotations

import time
from typing import Any

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db.models import Rider
from app.db.redis import get_redis
from app.errors import AppError

RIDERS_GEO_KEY = "riders:geo"
RIDERS_SEEN_KEY = "riders:seen"
# Redis GEOADD uses Web Mercator projection; valid lat is [-85.05112878, 85.05112878]
MAX_REDIS_LAT = 85.05112878


def _validate_geo_coords(lat: float, lng: float) -> None:
    if not (-MAX_REDIS_LAT <= lat <= MAX_REDIS_LAT) or not (-180.0 <= lng <= 180.0):
        raise AppError(
            "INVALID_COORDINATES",
            f"Latitude must be within [{-MAX_REDIS_LAT}, {MAX_REDIS_LAT}] and "
            "longitude within [-180, 180]",
            422,
        )


async def record_rider_location(
    rider_id: str,
    lat: float,
    lng: float,
    *,
    timestamp: float | None = None,
) -> float:
    """Write rider coordinates (Redis GEO) and heartbeat (ZSET) in one pipeline."""
    _validate_geo_coords(lat, lng)
    ts = timestamp if timestamp is not None else time.time()
    redis = get_redis()
    pipe = redis.pipeline(transaction=False)
    # Redis GEO order is (longitude, latitude, member)
    pipe.geoadd(RIDERS_GEO_KEY, (lng, lat, rider_id))
    pipe.zadd(RIDERS_SEEN_KEY, {rider_id: ts})
    await pipe.execute()
    return ts


async def is_rider_online(rider_id: str, *, now_ts: float | None = None) -> bool:
    settings = get_settings()
    now = now_ts if now_ts is not None else time.time()
    redis = get_redis()
    score = await redis.zscore(RIDERS_SEEN_KEY, rider_id)
    if score is None:
        return False
    return (now - float(score)) <= settings.rider_offline_seconds


async def find_nearby_online_riders(
    lat: float,
    lng: float,
    radius_km: float,
    *,
    now_ts: float | None = None,
) -> list[tuple[str, float]]:
    """Return [(rider_id, distance_km), ...] sorted nearest-first, online within TTL."""
    settings = get_settings()
    now = now_ts if now_ts is not None else time.time()
    cutoff = now - settings.rider_offline_seconds

    redis = get_redis()
    raw: list[Any] = await redis.geosearch(
        RIDERS_GEO_KEY,
        longitude=lng,
        latitude=lat,
        radius=radius_km,
        unit="km",
        sort="ASC",
        withdist=True,
    )
    if not raw:
        return []

    rider_ids = [str(item[0]) for item in raw]
    # Fetch heartbeat scores in one pipeline
    pipe = redis.pipeline(transaction=False)
    for rid in rider_ids:
        pipe.zscore(RIDERS_SEEN_KEY, rid)
    scores = await pipe.execute()

    online: list[tuple[str, float]] = []
    for item, score in zip(raw, scores, strict=False):
        rid = str(item[0])
        dist = float(item[1])
        if score is not None and float(score) >= cutoff:
            online.append((rid, dist))
    return online


async def sweep_offline_riders(
    db: AsyncSession,
    *,
    now_ts: float | None = None,
) -> list[str]:
    """Remove riders silent for more than RIDER_OFFLINE_SECONDS from GEO and mark offline in DB."""
    settings = get_settings()
    now = now_ts if now_ts is not None else time.time()
    cutoff = now - settings.rider_offline_seconds

    redis = get_redis()
    stale_ids: list[str] = await redis.zrangebyscore(RIDERS_SEEN_KEY, "-inf", cutoff)
    if not stale_ids:
        return []

    pipe = redis.pipeline(transaction=False)
    pipe.zrem(RIDERS_SEEN_KEY, *stale_ids)
    pipe.zrem(RIDERS_GEO_KEY, *stale_ids)
    await pipe.execute()

    await db.execute(
        update(Rider).where(Rider.id.in_(stale_ids)).values(is_online=False)
    )
    await db.commit()
    return stale_ids
