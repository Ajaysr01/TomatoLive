"""Application configuration driven by environment variables."""

from __future__ import annotations

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # Core
    environment: str = "development"
    database_url: str = "postgresql+asyncpg://tomato:tomato@localhost:5432/tomato_live"
    redis_url: str = "redis://localhost:6379/0"

    # Auth
    jwt_secret: str = "dev-insecure-secret-change-in-production"
    jwt_algorithm: str = "HS256"
    jwt_expire_minutes: int = 1440

    # Evaluation hooks & payments
    enable_eval_hooks: bool = True
    payment_webhook_secret: str = "whsec_aiopen_r2_test"
    payment_webhook_tolerance_seconds: int = 300

    # Dispatch & tracking
    run_embedded_worker: bool = True
    offer_ttl_seconds: int = 30
    rider_offline_seconds: int = 60
    dispatch_radii_km: str = "3,5,10,20"
    avg_rider_speed_kmh: float = 25.0
    prep_buffer_seconds: int = 180
    pickup_buffer_seconds: int = 120
    enable_batching: bool = True
    batch_detour_max_km: float = 1.5
    worker_poll_interval_seconds: float = 1.0
    offline_sweep_interval_seconds: float = 10.0

    # Rate limiting (fixed-window per minute)
    rate_limit_enabled: bool = True
    rate_limit_default_per_minute: int = 120
    rate_limit_location_per_minute: int = 600

    # AI Support (Google Gemini free tier)
    gemini_api_key: str = ""
    gemini_model: str = "gemini-2.5-flash"

    # Default coordinates when orders omit restaurant/delivery coordinates
    default_lat: float = 12.9716
    default_lng: float = 77.5946

    @property
    def normalized_database_url(self) -> str:
        """Convert postgres:// or postgresql:// URLs to asyncpg driver format."""
        url = self.database_url
        if url.startswith("postgres://"):
            return url.replace("postgres://", "postgresql+asyncpg://", 1)
        if url.startswith("postgresql://") and "+asyncpg" not in url:
            return url.replace("postgresql://", "postgresql+asyncpg://", 1)
        return url

    @property
    def dispatch_radii_list(self) -> list[float]:
        return [float(part.strip()) for part in self.dispatch_radii_km.split(",") if part.strip()]


@lru_cache
def get_settings() -> Settings:
    return Settings()
