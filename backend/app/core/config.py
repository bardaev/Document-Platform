"""Typed application settings.

Configuration is separated from secrets: non-secret runtime configuration comes
from DP_* environment variables; secrets are delivered as files (deploy/secrets)
and are never logged. Stage 1 has no database/auth settings yet — they arrive
with their subsystems (stages 2/5) and extend Settings here.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, field_validator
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
    version: str = "0.1.0"
    environment: Environment = "dev"
    log_level: str = "INFO"
    storage_root: Path = Path("/srv/document-platform")
    host: str = "0.0.0.0"
    port: int = Field(default=8000, ge=1, le=65535)
    otel_enabled: bool = False
    otel_service_name: str = "document-platform-api"
    otel_exporter_otlp_endpoint: str | None = None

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
