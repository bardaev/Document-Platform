"""Role privileges verified by connecting AS each role (DATABASE.md §4)."""

from __future__ import annotations

import psycopg
import pytest
from psycopg import errors


def test_no_runtime_role_is_superuser(ro: psycopg.Connection) -> None:
    rows = ro.execute(
        "SELECT rolname, rolsuper, rolcreatedb, rolcreaterole FROM pg_roles "
        "WHERE rolname IN ('app_rw', 'app_migrator', 'app_ro', 'backup')"
    ).fetchall()
    assert len(rows) == 4
    for name, superuser, createdb, createrole in rows:
        assert superuser is False, name
        assert createdb is False, name
        assert createrole is False, name


def test_app_rw_domain_operations(rw: psycopg.Connection, user_id: str) -> None:
    rw.execute(
        "INSERT INTO files (owner_id, name, size, sha256, mime_type) "
        "VALUES (%s, 'rw.pdf', 1, %s, 'application/pdf')",
        (user_id, "3" * 64),
    )
    rw.execute("UPDATE files SET name = 'rw2.pdf' WHERE owner_id = %s", (user_id,))
    assert rw.execute("SELECT count(*) FROM files").fetchone()[0] == 1
    rw.execute("DELETE FROM files WHERE owner_id = %s", (user_id,))
    rw.execute(
        "INSERT INTO events (type, aggregate_type, payload) "
        "VALUES ('job.status_changed', 'job', '{}'::jsonb)"
    )
    assert rw.execute("SELECT count(*) FROM events").fetchone()[0] == 1


def test_app_rw_audit_log_append_only(rw: psycopg.Connection) -> None:
    rw.execute(
        "INSERT INTO audit_log (actor_type, action, payload) "
        "VALUES ('system', 'test.action', '{}'::jsonb)"
    )
    with pytest.raises(errors.InsufficientPrivilege):
        rw.execute("UPDATE audit_log SET action = 'tampered'")
    with pytest.raises(errors.InsufficientPrivilege):
        rw.execute("DELETE FROM audit_log")
    assert rw.execute("SELECT count(*) FROM audit_log").fetchone()[0] == 1


def test_app_rw_no_ddl(rw: psycopg.Connection) -> None:
    with pytest.raises(errors.InsufficientPrivilege):
        rw.execute("CREATE TABLE rw_should_not_exist (id int)")
    with pytest.raises(errors.InsufficientPrivilege):
        rw.execute("DROP TABLE users")


def test_app_migrator_ddl(migrator: psycopg.Connection) -> None:
    migrator.execute("CREATE TABLE tmp_migrator_check (id int)")
    migrator.execute("DROP TABLE tmp_migrator_check")


def test_default_privileges_for_future_tables(
    migrator: psycopg.Connection, rw: psycopg.Connection, ro: psycopg.Connection
) -> None:
    migrator.execute("CREATE TABLE tmp_default_priv_check (id int)")
    try:
        rw.execute("INSERT INTO tmp_default_priv_check VALUES (1)")
        assert rw.execute("SELECT count(*) FROM tmp_default_priv_check").fetchone()[0] == 1
        assert ro.execute("SELECT count(*) FROM tmp_default_priv_check").fetchone()[0] == 1
        with pytest.raises(errors.InsufficientPrivilege):
            ro.execute("INSERT INTO tmp_default_priv_check VALUES (2)")
    finally:
        migrator.execute("DROP TABLE tmp_default_priv_check")


def test_app_ro_read_only(ro: psycopg.Connection, user_id: str) -> None:
    assert ro.execute("SELECT count(*) FROM users").fetchone()[0] >= 1
    with pytest.raises(errors.InsufficientPrivilege):
        ro.execute("INSERT INTO users (username, password_hash) VALUES ('ro-write', 'x')")
    with pytest.raises(errors.InsufficientPrivilege):
        ro.execute("UPDATE users SET username = 'changed'")
    with pytest.raises(errors.InsufficientPrivilege):
        ro.execute("DELETE FROM users")
    with pytest.raises(errors.InsufficientPrivilege):
        ro.execute("CREATE TABLE ro_should_not_exist (id int)")


def test_backup_minimal_rights(backup: psycopg.Connection, rw: psycopg.Connection) -> None:
    assert backup.execute("SELECT count(*) FROM users").fetchone()[0] >= 0
    rw.execute("INSERT INTO events (type, aggregate_type) VALUES ('system.test', 'system')")
    seq_row = rw.execute("SELECT pg_get_serial_sequence('events', 'seq')").fetchone()
    assert seq_row is not None
    seq_name = seq_row[0]
    assert backup.execute(f"SELECT last_value FROM {seq_name}").fetchone()[0] >= 1
    with pytest.raises(errors.InsufficientPrivilege):
        backup.execute("INSERT INTO users (username, password_hash) VALUES ('backup-write', 'x')")
    with pytest.raises(errors.InsufficientPrivilege):
        backup.execute("UPDATE users SET username = 'changed'")
    with pytest.raises(errors.InsufficientPrivilege):
        backup.execute("DELETE FROM users")
    with pytest.raises(errors.InsufficientPrivilege):
        backup.execute(f"SELECT nextval('{seq_name}')")
    with pytest.raises(errors.InsufficientPrivilege):
        backup.execute("CREATE TABLE backup_should_not_exist (id int)")
