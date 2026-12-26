"""Migration checks on real PostgreSQL 17 (clean DB + deterministic dataset)."""

from __future__ import annotations

import psycopg
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory

from .conftest import DOMAIN_TABLES

ALEMBIC_CFG = Config("/app/alembic.ini")

EXPECTED_ENUMS = {
    "user_role",
    "file_status",
    "scan_status",
    "job_status",
    "job_type",
    "job_family",
    "quality_profile",
    "quality_verdict",
    "plugin_status",
    "backup_kind",
    "backup_status",
}

PARTIAL_INDEXES = {
    "ix_files_folder",
    "ix_files_trashed",
    "ix_files_trash_batch",
    "ix_folders_trash_batch",
    "ix_folders_owner_trashed",
    "ix_folders_owner_parent_trashed",
    "ix_upload_sessions_folder_active",
    "ux_folders_active_name",
    "ux_files_ready_name",
    "ix_jobs_lease",
    "ix_jobs_retry",
    "ix_jobs_dispatch",
    "ix_jobs_parent",
    "ix_events_outbox",
    "ix_notifications_unread",
    "ix_refresh_user_active",
    "ix_objects_zero_refs",
}


def test_single_head() -> None:
    script = ScriptDirectory.from_config(ALEMBIC_CFG)
    heads = script.get_heads()
    assert heads == ["0006"]
    revisions = list(script.walk_revisions())
    assert len(revisions) == 6  # 0001 -> ... -> 0005 -> 0006
    by_rev = {rev.revision: rev for rev in revisions}
    assert by_rev["0006"].down_revision == "0005"
    assert by_rev["0005"].down_revision == "0004"
    assert by_rev["0004"].down_revision == "0003"
    assert by_rev["0003"].down_revision == "0002"
    assert by_rev["0002"].down_revision == "0001"
    assert by_rev["0001"].down_revision is None


def test_current_revision_in_db(migrator: psycopg.Connection) -> None:
    row = migrator.execute("SELECT version_num FROM alembic_version").fetchone()
    assert row is not None
    assert row[0] == "0006"


def test_all_tables_and_enums_created(migrator: psycopg.Connection) -> None:
    tables = {
        r[0]
        for r in migrator.execute(
            "SELECT tablename FROM pg_tables WHERE schemaname = 'public'"
        ).fetchall()
    }
    assert set(DOMAIN_TABLES) <= tables
    assert "alembic_version" in tables
    enums = {
        r[0]
        for r in migrator.execute(
            "SELECT t.typname FROM pg_type t JOIN pg_namespace n ON n.oid = t.typnamespace "
            "WHERE n.nspname = 'public' AND t.typtype = 'e'"
        ).fetchall()
    }
    assert enums == EXPECTED_ENUMS


def test_partial_and_unique_indexes_in_db(migrator: psycopg.Connection) -> None:
    rows = migrator.execute(
        "SELECT indexname, indexdef FROM pg_indexes WHERE schemaname = 'public'"
    ).fetchall()
    by_name = {name: definition for name, definition in rows}
    for name in PARTIAL_INDEXES:
        assert name in by_name, name
        assert "WHERE" in by_name[name], name
    assert "UNIQUE" in by_name["ux_files_ready_name"]
    nulls = migrator.execute(
        "SELECT i.indnullsnotdistinct FROM pg_index i "
        "JOIN pg_class c ON c.oid = i.indexrelid WHERE c.relname = 'ux_files_ready_name'"
    ).fetchone()
    assert nulls is not None and nulls[0] is True


def test_folders_active_unique_index_nulls_not_distinct_in_db(
    migrator: psycopg.Connection,
) -> None:
    row = migrator.execute(
        "SELECT i.indnullsnotdistinct, pg_get_indexdef(i.indexrelid) "
        "FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
        "WHERE c.relname = 'ux_folders_active_name'"
    ).fetchone()
    assert row is not None and row[0] is True
    assert "WHERE" in row[1] and "trashed_at IS NULL" in row[1] and "deleted_at IS NULL" in row[1]
    old = migrator.execute(
        "SELECT 1 FROM pg_constraint WHERE conname = 'uq_folders_owner_parent_name'"
    ).fetchone()
    assert old is None


def test_events_column_privileges_in_db(migrator: psycopg.Connection) -> None:
    checks = {
        "INSERT": migrator.execute(
            "SELECT has_table_privilege('app_rw', 'events', 'INSERT')"
        ).fetchone()[0],
        "SELECT": migrator.execute(
            "SELECT has_table_privilege('app_rw', 'events', 'SELECT')"
        ).fetchone()[0],
        "UPDATE_table": migrator.execute(
            "SELECT has_table_privilege('app_rw', 'events', 'UPDATE')"
        ).fetchone()[0],
        "DELETE": migrator.execute(
            "SELECT has_table_privilege('app_rw', 'events', 'DELETE')"
        ).fetchone()[0],
        "UPDATE_published_at": migrator.execute(
            "SELECT has_column_privilege('app_rw', 'events', 'published_at', 'UPDATE')"
        ).fetchone()[0],
        "UPDATE_type": migrator.execute(
            "SELECT has_column_privilege('app_rw', 'events', 'type', 'UPDATE')"
        ).fetchone()[0],
        "UPDATE_payload": migrator.execute(
            "SELECT has_column_privilege('app_rw', 'events', 'payload', 'UPDATE')"
        ).fetchone()[0],
    }
    assert checks == {
        "INSERT": True,
        "SELECT": True,
        "UPDATE_table": False,
        "DELETE": False,
        "UPDATE_published_at": True,
        "UPDATE_type": False,
        "UPDATE_payload": False,
    }


def test_cyclic_and_deferrable_fks_in_db(migrator: psycopg.Connection) -> None:
    rows = migrator.execute(
        "SELECT conname, condeferrable, condeferred FROM pg_constraint "
        "WHERE conname IN ('fk_files_origin_job_id', 'fk_plugins_active_version_id')"
    ).fetchall()
    by_name = {name: (deferrable, deferred) for name, deferrable, deferred in rows}
    assert by_name["fk_files_origin_job_id"] == (False, False)
    assert by_name["fk_plugins_active_version_id"] == (True, True)


def test_repeated_upgrade_is_noop(rw: psycopg.Connection) -> None:
    command.upgrade(ALEMBIC_CFG, "head")
    row = rw.execute("SELECT version_num FROM alembic_version").fetchone()
    assert row is not None and row[0] == "0006"


def test_upgrade_preserves_existing_data(rw: psycopg.Connection) -> None:
    # Deterministic dataset simulating pre-existing state. Limitation (honest):
    # no N-1 production schema exists yet at stage 2, so this verifies that
    # re-running upgrade against a populated DB preserves data and state.
    rw.execute(
        "INSERT INTO users (id, username, password_hash, role) VALUES "
        "('11111111-1111-1111-1111-111111111111', 'datauser', 'x', 'user')"
    )
    rw.execute(
        "INSERT INTO objects (id, sha256, size, storage_path, ref_count) VALUES "
        "('22222222-2222-2222-2222-222222222222', repeat('a', 64), 10, 'objects/aa', 1)"
    )
    rw.execute(
        "INSERT INTO jobs (id, owner_id, type, family, idempotency_key) VALUES "
        "('33333333-3333-3333-3333-333333333333', "
        "'11111111-1111-1111-1111-111111111111', 'convert', 'office', 'key-1')"
    )
    command.upgrade(ALEMBIC_CFG, "head")
    assert rw.execute("SELECT count(*) FROM users").fetchone()[0] == 1
    assert rw.execute("SELECT count(*) FROM objects").fetchone()[0] == 1
    assert rw.execute("SELECT count(*) FROM jobs").fetchone()[0] == 1
    row = rw.execute(
        "SELECT idempotency_key FROM jobs WHERE id = '33333333-3333-3333-3333-333333333333'"
    ).fetchone()
    assert row is not None and row[0] == "key-1"
