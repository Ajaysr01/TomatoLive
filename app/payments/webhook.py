"""HMAC-SHA256 signature verification and replay protection for payment webhooks."""

from __future__ import annotations

import hashlib
import hmac
import time

from app.errors import AppError


def parse_signature_header(header_value: str | None) -> tuple[int, str]:
    if not header_value:
        raise AppError("MISSING_SIGNATURE", "Missing X-Signature header", 401)

    parts: dict[str, str] = {}
    for item in header_value.split(","):
        if "=" not in item:
            continue
        k, v = item.split("=", 1)
        parts[k.strip()] = v.strip()

    ts_raw = parts.get("t")
    sig = parts.get("v1")
    if not ts_raw or not sig:
        raise AppError(
            "INVALID_SIGNATURE_FORMAT",
            "X-Signature must contain 't=<unix_seconds>,v1=<hex_hmac>'",
            401,
        )
    try:
        timestamp = int(ts_raw)
    except ValueError as exc:
        raise AppError(
            "INVALID_SIGNATURE_TIMESTAMP",
            "Signature timestamp 't' must be an integer unix timestamp",
            401,
        ) from exc

    return timestamp, sig.lower()


def compute_webhook_signature(secret: str, timestamp: int, raw_body: bytes) -> str:
    signed_payload = f"{timestamp}.".encode() + raw_body
    return hmac.new(secret.encode("utf-8"), signed_payload, hashlib.sha256).hexdigest()


def verify_webhook_signature(
    *,
    header_value: str | None,
    raw_body: bytes,
    secret: str,
    tolerance_seconds: int = 300,
    now_ts: float | None = None,
) -> int:
    timestamp, provided_sig = parse_signature_header(header_value)
    current = now_ts if now_ts is not None else time.time()
    if abs(current - timestamp) > tolerance_seconds:
        raise AppError(
            "SIGNATURE_EXPIRED",
            "Webhook signature timestamp is outside the allowed replay window",
            401,
            details={"tolerance_seconds": tolerance_seconds},
        )

    expected_sig = compute_webhook_signature(secret, timestamp, raw_body)
    if not hmac.compare_digest(expected_sig, provided_sig):
        raise AppError("INVALID_SIGNATURE", "Webhook HMAC signature verification failed", 401)
    return timestamp
