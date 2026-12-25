"""Typed application settings.

Configuration is separated from secrets: non-secret runtime configuration comes
from DP_* environment variables; secrets are delivered as files (deploy/secrets)
and are never logged. Settings stores secret FILE PATHS only, never values.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

Environment = Literal["dev", "test", "prod"]

_LOG_LEVELS = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="DP_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = "Document Platform"
    version: str = "0.5.3"
    environment: Environment = "dev"
    log_level: str = "INFO"
    storage_root: Path = Path("/srv/document-platform")
    host: str = "0.0.0.0"
    port: int = Field(default=8000, ge=1, le=65535)
    otel_enabled: bool = False
    otel_service_name: str = "document-platform-api"
    otel_exporter_otlp_endpoint: str | None = None

    # PostgreSQL (stage 2). Runtime connects as app_rw; migrations as app_migrator.
    # Passwords are read from secret files at engine creation, never stored here.
    db_host: str = "postgres"
    db_port: int = Field(default=5432, ge=1, le=65535)
    db_name: str = "document_platform"
    db_user: str = "app_rw"
    db_password_file: Path | None = None
    db_migrator_user: str = "app_migrator"
    db_migrator_password_file: Path | None = None
    db_pool_size: int = Field(default=5, ge=1, le=100)
    db_max_overflow: int = Field(default=5, ge=0, le=100)
    db_pool_timeout_s: int = Field(default=30, ge=1, le=300)
    db_echo: bool = False

    # Bootstrap-admin CLI (stage 2): username + password via secret file,
    # environment (SecretStr, masked in repr) or interactive prompt.
    bootstrap_admin_username: str | None = None
    bootstrap_admin_password_file: Path | None = None
    bootstrap_admin_password: SecretStr | None = None

    # ClamAV (stage 3 client; clamd container arrives with the production
    # security contour, stage 20f). Unset host => scanner unavailable; in
    # required/on modes this is fail-closed (files stay quarantined).
    clamav_host: str | None = None
    clamav_port: int = Field(default=3310, ge=1, le=65535)

    # Stage 4 (tus uploads, D-044). Secrets are FILE PATHS only (values are
    # read at startup, never logged). Unset files => uploads fail closed.
    jwt_secret_file: Path | None = None
    internal_hook_token_file: Path | None = None
    upload_max_size: int = Field(default=5368709120, ge=1)  # 5 GiB
    upload_hook_timeout_s: int = Field(default=120, ge=1, le=3600)

    # Stage 5.1 auth core (D-045). JWT keyring: current key signs, optional
    # previous key verifies only (rotation grace, SECURITY.md §5).
    jwt_kid: str = Field(default="v1", pattern=r"^[A-Za-z0-9_-]{1,32}$")
    jwt_previous_kid: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{1,32}$")
    jwt_previous_secret_file: Path | None = None
    auth_access_ttl_minutes: int = Field(default=15, ge=1, le=60)
    auth_refresh_ttl_days: int = Field(default=30, ge=1, le=180)
    auth_ws_ticket_ttl_s: int = Field(default=30, ge=1, le=300)
    # Refresh cookie: Secure by default; dev/test may disable for plain HTTP.
    cookie_secure: bool = True

    # Stage 5.1 WS-ticket store: Redis (existing compose service, D-045).
    # Used ONLY for one-time WS/SSE tickets; fail-closed 503 when unavailable.
    redis_host: str = "redis"
    redis_port: int = Field(default=6379, ge=1, le=65535)
    redis_password_file: Path | None = None
    redis_timeout_s: float = Field(default=2.0, gt=0, le=30)

    @field_validator("jwt_previous_kid", "jwt_previous_secret_file", mode="before")
    @classmethod
    def _empty_to_none(cls, value: object) -> object:
        # Compose passes an empty DP_JWT_PREVIOUS_KID when rotation is inactive.
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("log_level")
    @classmethod
    def _validate_log_level(cls, value: str) -> str:
        normalized = value.upper()
        if normalized not in _LOG_LEVELS:
            raise ValueError(f"log_level must be one of {sorted(_LOG_LEVELS)}, got {value!r}")
        return normalized

    @field_validator("otel_exporter_otlp_endpoint")
    @classmethod
    def _validate_otlp_endpoint(cls, value: str | None) -> str | None:
        if value is not None and not value.startswith(("http://", "https://")):
            raise ValueError("otel_exporter_otlp_endpoint must be an http(s) URL")
        return value


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
