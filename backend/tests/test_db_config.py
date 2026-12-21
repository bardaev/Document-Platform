from __future__ import annotations

from pathlib import Path

import pytest

from app.core.config import Settings
from app.core.db import (
    create_async_engine_from_settings,
    create_sync_engine_from_settings,
    database_url,
)
from app.core.secrets import SecretError, read_secret_file


@pytest.fixture
def db_settings(tmp_path: Path) -> Settings:
    rw = tmp_path / "rw_password"
    rw.write_text("rw-secret-value\n")
    migrator = tmp_path / "migrator_password"
    migrator.write_text("migrator-secret-value\n")
    return Settings(
        environment="test",
        db_host="postgres",
        db_port=5432,
        db_name="document_platform",
        db_user="app_rw",
        db_password_file=rw,
        db_migrator_user="app_migrator",
        db_migrator_password_file=migrator,
    )


def test_runtime_url_uses_psycopg_and_rw_role(db_settings: Settings) -> None:
    url = database_url(db_settings)
    assert url.startswith("postgresql+psycopg://app_rw:")
    assert "@postgres:5432/document_platform" in url
    assert "rw-secret-value" in url  # value present in URL (never logged)


def test_migrator_url_uses_migrator_role(db_settings: Settings) -> None:
    url = database_url(db_settings, migrator=True)
    assert url.startswith("postgresql+psycopg://app_migrator:")
    assert "migrator-secret-value" in url


def test_missing_password_file_config_raises_clear_error(tmp_path: Path) -> None:
    settings = Settings(environment="test", db_password_file=None)
    with pytest.raises(SecretError, match="DP_DB_PASSWORD_FILE"):
        database_url(settings)


def test_missing_secret_file_raises_without_value(tmp_path: Path) -> None:
    settings = Settings(environment="test", db_password_file=tmp_path / "absent")
    with pytest.raises(SecretError) as exc_info:
        database_url(settings)
    assert "absent" in str(exc_info.value)


def test_empty_secret_file_rejected(tmp_path: Path) -> None:
    empty = tmp_path / "empty"
    empty.write_text("   \n")
    with pytest.raises(SecretError, match="empty"):
        read_secret_file(empty)


def test_secret_value_never_in_settings_repr(db_settings: Settings) -> None:
    representation = repr(db_settings)
    assert "rw-secret-value" not in representation
    assert "migrator-secret-value" not in representation


def test_bootstrap_password_secretstr_masked(tmp_path: Path) -> None:
    settings = Settings(environment="test", bootstrap_admin_password="top-secret")
    assert "top-secret" not in repr(settings)
    assert settings.bootstrap_admin_password is not None
    assert settings.bootstrap_admin_password.get_secret_value() == "top-secret"


def test_async_engine_created_with_psycopg(db_settings: Settings) -> None:
    engine = create_async_engine_from_settings(db_settings)
    try:
        assert engine.dialect.name == "postgresql"
        assert engine.dialect.driver == "psycopg"
        assert engine.pool.size() == db_settings.db_pool_size
    finally:
        engine.sync_engine.dispose()


def test_sync_engine_created_with_psycopg(db_settings: Settings) -> None:
    engine = create_sync_engine_from_settings(db_settings, migrator=True)
    try:
        assert engine.dialect.name == "postgresql"
        assert engine.dialect.driver == "psycopg"
        assert "app_migrator" in str(engine.url)
    finally:
        engine.dispose()


def test_invalid_db_port_rejected() -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        Settings(db_port=70000)
