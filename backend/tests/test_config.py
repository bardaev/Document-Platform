from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.core.config import Settings


def test_defaults() -> None:
    settings = Settings()
    assert settings.environment == "dev"
    assert settings.log_level == "INFO"
    assert settings.otel_enabled is False
    assert settings.port == 8000


def test_invalid_log_level_rejected() -> None:
    with pytest.raises(ValidationError) as exc_info:
        Settings(log_level="BOGUS")
    assert "log_level" in str(exc_info.value)


def test_invalid_port_rejected() -> None:
    with pytest.raises(ValidationError) as exc_info:
        Settings(port=70000)
    assert "port" in str(exc_info.value)


def test_invalid_environment_rejected() -> None:
    with pytest.raises(ValidationError):
        Settings(environment="staging")


def test_invalid_otlp_endpoint_rejected() -> None:
    with pytest.raises(ValidationError) as exc_info:
        Settings(otel_exporter_otlp_endpoint="ftp://collector:4318")
    assert "otel_exporter_otlp_endpoint" in str(exc_info.value)


def test_log_level_normalized() -> None:
    assert Settings(log_level="debug").log_level == "DEBUG"
