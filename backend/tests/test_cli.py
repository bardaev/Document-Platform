from __future__ import annotations

from pathlib import Path

import pytest

from app.cli import _resolve_bootstrap_password, cmd_bootstrap_admin, main
from app.core.config import Settings
from app.core.secrets import SecretError


def test_invalid_username_rejected_before_db(tmp_path: Path) -> None:
    assert cmd_bootstrap_admin("ab", None) == 1
    assert cmd_bootstrap_admin("bad name!", None) == 1
    assert cmd_bootstrap_admin("x" * 65, None) == 1
    assert cmd_bootstrap_admin(None, None) == 1


def test_password_from_file(tmp_path: Path) -> None:
    secret = tmp_path / "admin_pw"
    secret.write_text("file-secret\n")
    settings = Settings(environment="test")
    assert _resolve_bootstrap_password(settings, str(secret)) == "file-secret"


def test_password_from_settings_file(tmp_path: Path) -> None:
    secret = tmp_path / "admin_pw"
    secret.write_text("settings-file-secret")
    settings = Settings(environment="test", bootstrap_admin_password_file=secret)
    assert _resolve_bootstrap_password(settings, None) == "settings-file-secret"


def test_password_from_secretstr_env() -> None:
    settings = Settings(environment="test", bootstrap_admin_password="env-secret")
    assert _resolve_bootstrap_password(settings, None) == "env-secret"


def test_no_password_source_clear_error() -> None:
    settings = Settings(environment="test")
    with pytest.raises(SecretError, match="no password source"):
        _resolve_bootstrap_password(settings, None)


def test_cli_requires_command() -> None:
    with pytest.raises(SystemExit):
        main([])


def test_cli_check_storage_missing_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DP_STORAGE_ROOT", str(tmp_path / "absent"))
    from app.core.config import get_settings

    get_settings.cache_clear()
    try:
        assert main(["check-storage"]) == 1
    finally:
        get_settings.cache_clear()
