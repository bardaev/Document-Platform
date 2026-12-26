"""Migration 0006: folder schema, partial unique, indexes, trigger/backfill/downgrade."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import psycopg
import pytest
from alembic import command
from alembic.config import Config

ALEMBIC_CFG = Config("/app/alembic.ini")
FOLDER_COLUMNS = "id, owner_id, parent_id, name, created_at, updated_at, trashed_at"


def _folder_columns(conn: psycopg.Connection) -> set[str]:
    return {
        r[0]
        for r in conn.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = 'public' AND table_name = 'folders'"
        ).fetchall()
    }


def _folder_snapshot(conn: psycopg.Connection) -> list[tuple[object, ...]]:
    return conn.execute(f"SELECT {FOLDER_COLUMNS} FROM folders ORDER BY id").fetchall()


def _has_constraint(conn: psycopg.Connection, name: str) -> bool:
    return (
        conn.execute("SELECT 1 FROM pg_constraint WHERE conname = %s", (name,)).fetchone()
        is not None
    )


def _trigger_exists(conn: psycopg.Connection) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM pg_trigger WHERE tgrelid = 'folders'::regclass "
            "AND tgname = 'folders_no_cycle' AND NOT tgisinternal"
        ).fetchone()
        is not None
    )


def test_migration_0006_empty_db_schema_trigger_and_downgrade(
    migrator: psycopg.Connection,
) -> None:
    command.downgrade(ALEMBIC_CFG, "0005")
    try:
        assert "trash_batch_id" not in _folder_columns(migrator)
        assert "deleted_at" not in _folder_columns(migrator)
        assert _has_constraint(migrator, "uq_folders_owner_parent_name")
        assert not _has_constraint(migrator, "ck_folders_deleted_requires_trashed")
        assert not _has_constraint(migrator, "ck_folders_trashed_requires_batch")
        assert not _trigger_exists(migrator)

        command.upgrade(ALEMBIC_CFG, "head")
        assert migrator.execute("SELECT version_num FROM alembic_version").fetchone()[0] == "0006"
        assert {"trash_batch_id", "deleted_at"} <= _folder_columns(migrator)
        assert _has_constraint(migrator, "ck_folders_deleted_requires_trashed")
        assert _has_constraint(migrator, "ck_folders_trashed_requires_batch")
        assert not _has_constraint(migrator, "uq_folders_owner_parent_name")

        fk = migrator.execute(
            "SELECT confdeltype, confrelid::regclass::text FROM pg_constraint "
            "WHERE conname = 'fk_folders_trash_batch_id_trash_batches'"
        ).fetchone()
        assert fk == ("r", "trash_batches")

        ux = migrator.execute(
            "SELECT i.indnullsnotdistinct, pg_get_indexdef(i.indexrelid) "
            "FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
            "WHERE c.relname = 'ux_folders_active_name'"
        ).fetchone()
        assert ux is not None and ux[0] is True
        assert "WHERE" in ux[1] and "trashed_at IS NULL" in ux[1] and "deleted_at IS NULL" in ux[1]

        indexes = {
            r[0]: r[1]
            for r in migrator.execute(
                "SELECT indexname, indexdef FROM pg_indexes WHERE schemaname = 'public'"
            ).fetchall()
        }
        for name in (
            "ix_files_owner_folder_status_created",
            "ix_folders_trash_batch",
            "ix_folders_owner_trashed",
            "ix_folders_owner_parent_trashed",
            "ix_upload_sessions_folder_active",
        ):
            assert name in indexes, name
        assert "WHERE" in indexes["ix_folders_trash_batch"]
        assert "deleted_at IS NULL" in indexes["ix_folders_owner_trashed"]
        assert "deleted_at IS NULL" in indexes["ix_folders_owner_parent_trashed"]
        assert "status = 'active'" in indexes["ix_upload_sessions_folder_active"]
        assert _trigger_exists(migrator)
        assert (
            migrator.execute("SELECT 1 FROM pg_proc WHERE proname = 'folders_no_cycle'").fetchone()
            is not None
        )

        command.downgrade(ALEMBIC_CFG, "0005")
        assert "trash_batch_id" not in _folder_columns(migrator)
        assert "deleted_at" not in _folder_columns(migrator)
        assert _has_constraint(migrator, "uq_folders_owner_parent_name")
        assert not _trigger_exists(migrator)
    finally:
        command.upgrade(ALEMBIC_CFG, "head")


def test_migration_0006_legacy_trashed_folders_backfill_and_repeatable_downgrade(
    rw: psycopg.Connection,
) -> None:
    command.downgrade(ALEMBIC_CFG, "0005")
    try:
        user_id = str(
            rw.execute(
                "INSERT INTO users (username, password_hash) VALUES ('m6-legacy', 'x') RETURNING id"
            ).fetchone()[0]
        )
        file_batch = str(uuid.uuid4())
        rw.execute(
            "INSERT INTO trash_batches (id, owner_id, root_type, root_id, actor_id, created_at) "
            "VALUES (%s, %s, 'file', %s, NULL, now())",
            (file_batch, user_id, str(uuid.uuid4())),
        )
        active_root = str(uuid.uuid4())
        trashed_root = str(uuid.uuid4())
        trashed_child = str(uuid.uuid4())
        active_child = str(uuid.uuid4())
        ts_root = datetime(2026, 2, 1, 10, 0, tzinfo=UTC)
        ts_child = datetime(2026, 2, 2, 11, 0, tzinfo=UTC)
        rows = [
            (active_root, None, "active-root", None),
            (trashed_root, None, "trashed-root", ts_root),
            (trashed_child, active_root, "trashed-child", ts_child),
            (active_child, active_root, "active-child", None),
        ]
        for fid, parent, name, trashed in rows:
            rw.execute(
                "INSERT INTO folders (id, owner_id, parent_id, name, trashed_at) "
                "VALUES (%s, %s, %s, %s, %s)",
                (fid, user_id, parent, name, trashed),
            )
        before_folders = _folder_snapshot(rw)
        before_file_batch = rw.execute(
            "SELECT id, owner_id, root_type, root_id, actor_id, created_at "
            "FROM trash_batches WHERE id = %s",
            (file_batch,),
        ).fetchone()

        command.upgrade(ALEMBIC_CFG, "head")
        assert rw.execute("SELECT version_num FROM alembic_version").fetchone()[0] == "0006"
        assert _folder_snapshot(rw) == before_folders
        assert (
            rw.execute(
                "SELECT id, owner_id, root_type, root_id, actor_id, created_at "
                "FROM trash_batches WHERE id = %s",
                (file_batch,),
            ).fetchone()
            == before_file_batch
        )

        folder_batches = {
            str(r[0]): (str(r[1]), r[2], str(r[3]), r[4], r[5])
            for r in rw.execute(
                "SELECT id, owner_id, root_type, root_id, actor_id, created_at "
                "FROM trash_batches WHERE root_type = 'folder'"
            ).fetchall()
        }
        assert len(folder_batches) == 2
        linked = {
            str(r[0]): (str(r[1]) if r[1] is not None else None, r[2])
            for r in rw.execute("SELECT id, trash_batch_id, deleted_at FROM folders").fetchall()
        }
        for fid in (active_root, active_child):
            assert linked[fid] == (None, None)
        for fid, expected_ts in ((trashed_root, ts_root), (trashed_child, ts_child)):
            batch_id, deleted_at = linked[fid]
            assert batch_id is not None and deleted_at is None
            owner, root_type, root_id, actor_id, created_at = folder_batches[batch_id]
            assert owner == user_id and root_type == "folder" and root_id == fid
            assert actor_id is None and created_at == expected_ts

        original_links = {fid: linked[fid][0] for fid in (trashed_root, trashed_child)}
        command.downgrade(ALEMBIC_CFG, "0005")
        assert "trash_batch_id" not in _folder_columns(rw)
        assert "deleted_at" not in _folder_columns(rw)
        assert _has_constraint(rw, "uq_folders_owner_parent_name")
        assert _folder_snapshot(rw) == before_folders
        assert (
            rw.execute("SELECT count(*) FROM trash_batches WHERE root_type = 'folder'").fetchone()[
                0
            ]
            == 2
        )

        # Re-upgrade reuses existing folder batches instead of duplicating them.
        command.upgrade(ALEMBIC_CFG, "head")
        assert (
            rw.execute("SELECT count(*) FROM trash_batches WHERE root_type = 'folder'").fetchone()[
                0
            ]
            == 2
        )
        new_links = {
            str(r[0]): str(r[1])
            for r in rw.execute(
                "SELECT id, trash_batch_id FROM folders WHERE trash_batch_id IS NOT NULL"
            ).fetchall()
        }
        assert new_links == original_links
    finally:
        command.upgrade(ALEMBIC_CFG, "head")


def test_migration_0006_downgrade_aborts_on_duplicate_folder_names(
    rw: psycopg.Connection,
) -> None:
    command.downgrade(ALEMBIC_CFG, "0005")
    command.upgrade(ALEMBIC_CFG, "head")
    try:
        user_id = str(
            rw.execute(
                "INSERT INTO users (username, password_hash) VALUES ('m6-dup', 'x') RETURNING id"
            ).fetchone()[0]
        )
        now = datetime.now(UTC)
        for _ in range(2):
            fid = str(uuid.uuid4())
            batch = str(uuid.uuid4())
            rw.execute(
                "INSERT INTO trash_batches (id, owner_id, root_type, root_id, actor_id, "
                "created_at) VALUES (%s, %s, 'folder', %s, NULL, %s)",
                (batch, user_id, fid, now),
            )
            rw.execute(
                "INSERT INTO folders (id, owner_id, name, trashed_at, trash_batch_id) "
                "VALUES (%s, %s, 'same-trashed-name', %s, %s)",
                (fid, user_id, now, batch),
            )
        with pytest.raises(RuntimeError):
            command.downgrade(ALEMBIC_CFG, "0005")
        assert rw.execute("SELECT version_num FROM alembic_version").fetchone()[0] == "0006"
        assert (
            rw.execute("SELECT 1 FROM pg_class WHERE relname = 'ux_folders_active_name'").fetchone()
            is not None
        )
    finally:
        command.upgrade(ALEMBIC_CFG, "head")


def test_migration_0006_aborts_on_preexisting_folder_cycle(rw: psycopg.Connection) -> None:
    command.downgrade(ALEMBIC_CFG, "0005")
    a = str(uuid.uuid4())
    b = str(uuid.uuid4())
    try:
        user_id = str(
            rw.execute(
                "INSERT INTO users (username, password_hash) VALUES ('m6-cycle', 'x') RETURNING id"
            ).fetchone()[0]
        )
        rw.execute(
            "INSERT INTO folders (id, owner_id, name) VALUES (%s, %s, 'a'), (%s, %s, 'b')",
            (a, user_id, b, user_id),
        )
        rw.execute("UPDATE folders SET parent_id = %s WHERE id = %s", (b, a))
        rw.execute("UPDATE folders SET parent_id = %s WHERE id = %s", (a, b))
        with pytest.raises(RuntimeError):
            command.upgrade(ALEMBIC_CFG, "head")
        assert rw.execute("SELECT version_num FROM alembic_version").fetchone()[0] == "0005"
        assert "trash_batch_id" not in _folder_columns(rw)
        assert not _trigger_exists(rw)
    finally:
        rw.execute("UPDATE folders SET parent_id = NULL WHERE id IN (%s, %s)", (a, b))
        command.upgrade(ALEMBIC_CFG, "head")
