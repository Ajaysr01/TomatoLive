"""Simple Redis fixed-window rate limiter middleware."""

from __future__ import annotations

import logging
import time

from fastapi import Request
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.responses import Response

from app.config import get_settings
from app.db.redis import get_redis
from app.errors import error_response

logger = logging.getLogger(__name__)

# Never rate-limit docs, health, eval seeding, or payment webhook retries
EXEMPT_PATHS = {"/health", "/docs", "/openapi.json", "/redoc", "/api/eval/actors"}


class RateLimitMiddleware(BaseHTTPMiddleware):
    """Fixed-window per-minute counter backed by Redis INCR + EXPIRE."""

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        settings = get_settings()
        path = request.url.path

        if (
            not settings.rate_limit_enabled
            or path in EXEMPT_PATHS
            or path.startswith("/api/payments/webhook")
        ):
            return await call_next(request)

        # Higher budget for high-frequency rider location pings
        is_location_ping = path.endswith("/location") and request.method == "POST"
        limit = (
            settings.rate_limit_location_per_minute
            if is_location_ping
            else settings.rate_limit_default_per_minute
        )

        # Identify caller by client IP + path bucket (auth token prefix if present)
        client_ip = request.client.host if request.client else "unknown"
        auth = request.headers.get("authorization", "")
        caller = auth[-16:] if len(auth) >= 16 else client_ip
        bucket = "loc" if is_location_ping else "api"
        window = int(time.time() // 60)
        key = f"rl:{bucket}:{caller}:{window}"

        try:
            redis = get_redis()
            pipe = redis.pipeline(transaction=False)
            pipe.incr(key)
            pipe.expire(key, 65)
            count, _ = await pipe.execute()
            remaining = max(0, limit - int(count))

            if int(count) > limit:
                resp = error_response(
                    status_code=429,
                    code="RATE_LIMITED",
                    message=f"Rate limit exceeded ({limit} requests/minute). Please retry shortly.",
                    details={"limit": limit, "window_seconds": 60},
                )
                resp.headers["X-RateLimit-Limit"] = str(limit)
                resp.headers["X-RateLimit-Remaining"] = "0"
                resp.headers["Retry-After"] = str(60 - int(time.time() % 60))
                return resp

            response = await call_next(request)
            response.headers["X-RateLimit-Limit"] = str(limit)
            response.headers["X-RateLimit-Remaining"] = str(remaining)
            return response
        except Exception as exc:
            # Fail open if Redis hiccups so API availability is preserved
            logger.warning("Rate limiter skipped due to Redis error: %s", exc)
            return await call_next(request)
