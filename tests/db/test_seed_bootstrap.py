"""Settings seed and bootstrap-admin CLI against real PostgreSQL."""

from __future__ import annotations

from pathlib import Path

import psycopg

from app.cli import cmd_bootstrap_admin, cmd_seed_settings
from app.core.passwords import verify_password


def test_seed_idempotent_and_preserves_admin_changes(rw: psycopg.Connection) -> None:
    assert cmd_seed_settings() == 0
    count_first = rw.execute("SELECT count(*) FROM settings").fetchone()[0]
    assert count_first > 50
    rw.execute("UPDATE settings SET value = '\"conservative\"'::jsonb WHERE key = 'resources.mode'")
    assert cmd_seed_settings() == 0
    count_second = rw.execute("SELECT count(*) FROM settings").fetchone()[0]
    assert count_second == count_first
    row = rw.execute("SELECT value FROM settings WHERE key = 'resources.mode'").fetchone()
    assert row is not None and row[0] == "conservative"
    row = rw.execute("SELECT value FROM settings WHERE key = 'security.clamav.mode'").fetchone()
    assert row is not None and row[0] == "required"


def test_seed_contains_no_secrets(rw: psycopg.Connection) -> None:
    cmd_seed_settings()
    rows = rw.execute("SELECT key, value::text FROM settings").fetchall()
    for key, value in rows:
        assert "password" not in key.lower()
        assert "password" not in value.lower()
        assert "secret" not in value.lower()


def test_bootstrap_admin_creates_verifies_idempotent(
    rw: psycopg.Connection, tmp_path: Path
) -> None:
    secret = tmp_path / "admin_password"
    secret.write_text("bootstrap-secret-pw")
    assert cmd_bootstrap_admin("firstadmin", str(secret)) == 0
    row = rw.execute(
        "SELECT role, password_hash, is_active FROM users WHERE username = 'firstadmin'"
    ).fetchone()
    assert row is not None
    assert row[0] == "admin"
    assert row[2] is True
    assert row[1].startswith("$argon2id$v=19$m=65536,t=3,p=4$")
    assert verify_password(row[1], "bootstrap-secret-pw")
    first_hash = row[1]
    assert cmd_bootstrap_admin("firstadmin", str(secret)) == 0
    again = rw.execute("SELECT password_hash FROM users WHERE username = 'firstadmin'").fetchone()
    assert again is not None and again[0] == first_hash
    assert rw.execute("SELECT count(*) FROM users WHERE username = 'firstadmin'").fetchone()[0] == 1


def test_bootstrap_admin_conflict_with_existing_user_role(
    rw: psycopg.Connection, tmp_path: Path
) -> None:
    secret = tmp_path / "admin_password"
    secret.write_text("bootstrap-secret-pw")
    rw.execute(
        "INSERT INTO users (username, password_hash, role) "
        "VALUES ('plainuser', '$argon2id$v=19$m=65536,t=3,p=4$c2FsdA$originalhash', 'user')"
    )
    before = rw.execute(
        "SELECT role, password_hash FROM users WHERE username = 'plainuser'"
    ).fetchone()
    assert cmd_bootstrap_admin("plainuser", str(secret)) == 1
    after = rw.execute(
        "SELECT role, password_hash FROM users WHERE username = 'plainuser'"
    ).fetchone()
    assert after == before
    assert after is not None
    assert after[0] == "user"
    assert rw.execute("SELECT count(*) FROM users").fetchone()[0] == 1


def test_bootstrap_admin_invalid_username(rw: psycopg.Connection, tmp_path: Path) -> None:
    secret = tmp_path / "pw"
    secret.write_text("whatever")
    assert cmd_bootstrap_admin("no spaces allowed", str(secret)) == 1
    assert rw.execute("SELECT count(*) FROM users").fetchone()[0] == 0


def test_bootstrap_admin_missing_password_source(rw: psycopg.Connection) -> None:
    assert cmd_bootstrap_admin("nopassadmin", None) == 1
    assert rw.execute("SELECT count(*) FROM users").fetchone()[0] == 0
