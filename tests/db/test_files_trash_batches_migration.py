"""Migration 0005: trash_batches, per-file provenance backfill and downgrade."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import psycopg
from alembic import command
from alembic.config import Config

ALEMBIC_CFG = Config("/app/alembic.ini")

FILE_HISTORY_COLUMNS = (
    "id, owner_id, folder_id, object_id, name, size, sha256, mime_type, declared_ext, "
    "status, scan_status, scan_report, source, infected_at, scan_history_verified, "
    "origin_job_id, created_at, updated_at, trashed_at, deleted_at"
)


def _schema_state(conn: psycopg.Connection) -> dict[str, object]:
    table = conn.execute("SELECT to_regclass('public.trash_batches')").fetchone()[0]
    columns = {
        r[0]
        for r in conn.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = 'public' AND table_name = 'files' "
            "AND column_name = 'trash_batch_id'"
        ).fetchall()
    }
    return {"table": table, "files_trash_batch_id": bool(columns)}


def _file_snapshot(conn: psycopg.Connection) -> list[tuple[object, ...]]:
    return conn.execute(f"SELECT {FILE_HISTORY_COLUMNS} FROM files ORDER BY id").fetchall()


def test_migration_0005_empty_db_schema_and_downgrade(migrator: psycopg.Connection) -> None:
    command.downgrade(ALEMBIC_CFG, "0004")
    try:
        assert _schema_state(migrator) == {"table": None, "files_trash_batch_id": False}
        command.upgrade(ALEMBIC_CFG, "head")
        assert migrator.execute("SELECT version_num FROM alembic_version").fetchone()[0] == "0005"
        assert _schema_state(migrator)["table"] == "trash_batches"
        assert _schema_state(migrator)["files_trash_batch_id"] is True

        columns = {
            r[0]: (r[1], r[2], r[3])
            for r in migrator.execute(
                "SELECT column_name, data_type, is_nullable, column_default "
                "FROM information_schema.columns "
                "WHERE table_schema = 'public' AND table_name = 'trash_batches'"
            ).fetchall()
        }
        assert set(columns) == {
            "id",
            "owner_id",
            "root_type",
            "root_id",
            "actor_id",
            "created_at",
        }
        assert columns["owner_id"][1] == "NO"
        assert columns["root_type"][1] == "NO"
        assert columns["root_id"][1] == "NO"
        assert columns["actor_id"][1] == "YES"
        assert columns["created_at"][2] is not None

        checks = {
            r[0]
            for r in migrator.execute(
                "SELECT conname FROM pg_constraint "
                "WHERE conname IN ("
                "'ck_trash_batches_root_type', 'ck_files_trashed_requires_batch', "
                "'ck_files_trash_batch_status', 'fk_files_trash_batch_id_trash_batches')"
            ).fetchall()
        }
        assert checks == {
            "ck_trash_batches_root_type",
            "ck_files_trashed_requires_batch",
            "ck_files_trash_batch_status",
            "fk_files_trash_batch_id_trash_batches",
        }
        fks = {
            r[0]: (r[1], r[2])
            for r in migrator.execute(
                "SELECT conname, confdeltype, confrelid::regclass::text "
                "FROM pg_constraint WHERE conname IN ("
                "'fk_files_trash_batch_id_trash_batches', "
                "'fk_trash_batches_owner_id_users', 'fk_trash_batches_actor_id_users')"
            ).fetchall()
        }
        assert fks == {
            "fk_files_trash_batch_id_trash_batches": ("r", "trash_batches"),
            "fk_trash_batches_owner_id_users": ("r", "users"),
            "fk_trash_batches_actor_id_users": ("r", "users"),
        }

        indexes = {
            r[0]: r[1]
            for r in migrator.execute(
                "SELECT indexname, indexdef FROM pg_indexes WHERE schemaname = 'public' "
                "AND indexname IN ('ix_trash_batches_owner_created', 'ix_files_trash_batch')"
            ).fetchall()
        }
        assert "ix_trash_batches_owner_created" in indexes
        assert "created_at DESC" in indexes["ix_trash_batches_owner_created"]
        assert "ix_files_trash_batch" in indexes
        assert "WHERE (trash_batch_id IS NOT NULL)" in indexes["ix_files_trash_batch"]

        grants = {
            "rw_select": migrator.execute(
                "SELECT has_table_privilege('app_rw', 'trash_batches', 'SELECT')"
            ).fetchone()[0],
            "rw_insert": migrator.execute(
                "SELECT has_table_privilege('app_rw', 'trash_batches', 'INSERT')"
            ).fetchone()[0],
            "rw_update": migrator.execute(
                "SELECT has_table_privilege('app_rw', 'trash_batches', 'UPDATE')"
            ).fetchone()[0],
            "rw_delete": migrator.execute(
                "SELECT has_table_privilege('app_rw', 'trash_batches', 'DELETE')"
            ).fetchone()[0],
            "ro_select": migrator.execute(
                "SELECT has_table_privilege('app_ro', 'trash_batches', 'SELECT')"
            ).fetchone()[0],
            "backup_select": migrator.execute(
                "SELECT has_table_privilege('backup', 'trash_batches', 'SELECT')"
            ).fetchone()[0],
        }
        assert all(grants.values())

        command.downgrade(ALEMBIC_CFG, "0004")
        assert _schema_state(migrator) == {"table": None, "files_trash_batch_id": False}
    finally:
        command.upgrade(ALEMBIC_CFG, "head")


def test_migration_0005_legacy_backfill_and_downgrade_preserves_files(
    rw: psycopg.Connection, user_id: str
) -> None:
    command.downgrade(ALEMBIC_CFG, "0004")
    try:
        other_id = str(
            rw.execute(
                "INSERT INTO users (username, password_hash) VALUES ('legacy-other', 'x') "
                "RETURNING id"
            ).fetchone()[0]
        )
        trashed_at = datetime(2026, 3, 1, 1, 2, 3, tzinfo=UTC)
        infected_at = datetime(2026, 2, 3, 4, 5, 6, tzinfo=UTC)
        rows = [
            (
                "11111111-1111-1111-1111-111111111111",
                user_id,
                "legacy-ready.pdf",
                "ready",
                "clean",
                True,
                None,
                None,
                None,
            ),
            (
                "22222222-2222-2222-2222-222222222222",
                user_id,
                "legacy-trashed.pdf",
                "trashed",
                "clean",
                False,
                None,
                trashed_at,
                None,
            ),
            (
                "33333333-3333-3333-3333-333333333333",
                user_id,
                "legacy-trashed-infected.pdf",
                "trashed",
                "infected",
                False,
                infected_at,
                None,
                None,
            ),
            (
                "44444444-4444-4444-4444-444444444444",
                other_id,
                "legacy-other-trashed.pdf",
                "trashed",
                "suspicious",
                False,
                None,
                trashed_at,
                None,
            ),
            (
                "55555555-5555-5555-5555-555555555555",
                user_id,
                "legacy-deleted.pdf",
                "deleted",
                "clean",
                False,
                None,
                trashed_at,
                datetime(2026, 4, 1, 0, 0, 0, tzinfo=UTC),
            ),
            (
                "66666666-6666-6666-6666-666666666666",
                user_id,
                "legacy-quarantined.pdf",
                "quarantined",
                "clean",
                False,
                None,
                None,
                None,
            ),
        ]
        for row_id, owner, name, status, scan_status, verified, infected, trashed, deleted in rows:
            rw.execute(
                "INSERT INTO files (id, owner_id, name, size, sha256, mime_type, status, "
                "scan_status, infected_at, scan_history_verified, created_at, updated_at, "
                "trashed_at, deleted_at) VALUES (%s, %s, %s, 10, %s, 'application/pdf', %s, "
                "%s, %s, %s, '2026-01-01T00:00:00+00:00', '2026-01-02T00:00:00+00:00', "
                "%s, %s)",
                (
                    row_id,
                    owner,
                    name,
                    uuid.uuid4().hex + uuid.uuid4().hex,
                    status,
                    scan_status,
                    infected,
                    verified,
                    trashed,
                    deleted,
                ),
            )
        before = _file_snapshot(rw)
        before_started = datetime.now(UTC)

        command.upgrade(ALEMBIC_CFG, "head")

        assert rw.execute("SELECT version_num FROM alembic_version").fetchone()[0] == "0005"
        assert _file_snapshot(rw) == before
        batches = {
            str(r[0]): (str(r[1]), str(r[2]), r[3], r[4], r[5])
            for r in rw.execute(
                "SELECT id, owner_id, root_id, root_type, actor_id, created_at FROM trash_batches"
            ).fetchall()
        }
        linked = {
            str(r[0]): (str(r[1]) if r[1] is not None else None)
            for r in rw.execute("SELECT id, trash_batch_id FROM files").fetchall()
        }
        trashed_ids = set(
            linked[id]
            for id in (
                "22222222-2222-2222-2222-222222222222",
                "33333333-3333-3333-3333-333333333333",
                "44444444-4444-4444-4444-444444444444",
            )
        )
        assert len(batches) == 3
        assert len(trashed_ids) == 3 and None not in trashed_ids
        for file_id, batch_id in linked.items():
            if file_id in {
                "22222222-2222-2222-2222-222222222222",
                "33333333-3333-3333-3333-333333333333",
                "44444444-4444-4444-4444-444444444444",
            }:
                assert batch_id is not None
                assert batch_id in batches
            else:
                assert batch_id is None
        for batch_id in trashed_ids:
            assert batch_id is not None
            owner, root_id, root_type, actor_id, created_at = batches[batch_id]
            assert root_type == "file"
            assert root_id in {
                "22222222-2222-2222-2222-222222222222",
                "33333333-3333-3333-3333-333333333333",
                "44444444-4444-4444-4444-444444444444",
            }
            assert actor_id is None
            if root_id == "22222222-2222-2222-2222-222222222222":
                assert owner == user_id and created_at == trashed_at
            elif root_id == "44444444-4444-4444-4444-444444444444":
                assert owner == other_id and created_at == trashed_at
            else:
                assert owner == user_id
                assert created_at is not None
                assert abs((created_at - before_started).total_seconds()) < 60

        rows_after = {
            str(r[0]): (r[1], r[2])
            for r in rw.execute(
                "SELECT id, infected_at, scan_history_verified FROM files"
            ).fetchall()
        }
        assert rows_after["22222222-2222-2222-2222-222222222222"] == (None, False)
        assert rows_after["33333333-3333-3333-3333-333333333333"] == (infected_at, False)
        assert rows_after["11111111-1111-1111-1111-111111111111"] == (None, True)

        command.downgrade(ALEMBIC_CFG, "0004")
        assert _schema_state(rw) == {"table": None, "files_trash_batch_id": False}
        assert _file_snapshot(rw) == before
    finally:
        command.upgrade(ALEMBIC_CFG, "head")
