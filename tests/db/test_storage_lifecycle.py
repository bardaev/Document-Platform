"""Trash / restore / purge / retention on real PostgreSQL 17."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import psycopg
import pytest

from app.storage.errors import StorageConflict, StorageGone

from .test_storage_promote import _png_bytes, _stage


def _ready_file(sm: object, user_id: str, *, size: int = 8) -> tuple[uuid.UUID, uuid.UUID, str]:
    from app.storage.service import StorageManager

    manager: StorageManager = sm  # type: ignore[assignment]
    with manager.session_factory() as session:
        result = manager.promote(
            session,
            source=_stage(manager, _png_bytes(size, size)),
            owner_id=uuid.UUID(user_id),
            name=f"lc-{uuid.uuid4()}.png",
        )
    return result.file_id, result.object_id, result.sha256


def test_trash_restore_purge_refcount_and_events(
    sm: object, rw: psycopg.Connection, user_id: str, clamav_mode: object
) -> None:
    from app.storage.service import StorageManager

    manager: StorageManager = sm  # type: ignore[assignment]
    file_id, object_id, sha = _ready_file(manager, user_id)
    manager.trash(file_id)
    row = rw.execute(
        "SELECT status, trashed_at FROM files WHERE id = %s", (str(file_id),)
    ).fetchone()
    assert row is not None and row[0] == "trashed" and row[1] is not None
    assert (
        rw.execute("SELECT ref_count FROM objects WHERE id = %s", (str(object_id),)).fetchone()[0]
        == 1
    )
    assert manager.store.exists(sha)  # shared object never moved to trash
    manager.restore(file_id)
    assert (
        rw.execute("SELECT status FROM files WHERE id = %s", (str(file_id),)).fetchone()[0]
        == "ready"
    )
    manager.trash(file_id)
    manager.purge(file_id)
    row = rw.execute(
        "SELECT status, deleted_at FROM files WHERE id = %s", (str(file_id),)
    ).fetchone()
    assert row is not None and row[0] == "deleted" and row[1] is not None
    assert (
        rw.execute("SELECT ref_count FROM objects WHERE id = %s", (str(object_id),)).fetchone()[0]
        == 0
    )
    assert manager.store.exists(sha)  # physical removal is GC's job, not purge
    manager.purge(file_id)  # idempotent
    assert (
        rw.execute("SELECT ref_count FROM objects WHERE id = %s", (str(object_id),)).fetchone()[0]
        == 0
    )
    actions = [r[0] for r in rw.execute("SELECT action FROM audit_log ORDER BY id").fetchall()]
    assert "file.trash" in actions and "file.restore" in actions and "file.purge" in actions
    types = [r[0] for r in rw.execute("SELECT type FROM events ORDER BY seq").fetchall()]
    assert "file.trashed" in types and "file.restored" in types and "file.purged" in types


def test_purge_non_trashed_rejected(sm: object, user_id: str, clamav_mode: object) -> None:
    from app.storage.service import StorageManager

    manager: StorageManager = sm  # type: ignore[assignment]
    file_id, _, _ = _ready_file(manager, user_id)
    with pytest.raises(StorageConflict):
        manager.purge(file_id)


def test_restore_after_gc_gone(
    sm: object, rw: psycopg.Connection, user_id: str, clamav_mode: object
) -> None:
    from app.storage.service import StorageManager

    manager: StorageManager = sm  # type: ignore[assignment]
    file_id, object_id, sha = _ready_file(manager, user_id)
    manager.trash(file_id)
    manager.purge(file_id)
    rw.execute(
        "UPDATE objects SET created_at = now() - interval '30 days' WHERE id = %s",
        (str(object_id),),
    )
    manager.gc()
    assert not manager.store.exists(sha)
    rw.execute(
        "UPDATE files SET status = 'trashed', deleted_at = NULL WHERE id = %s", (str(file_id),)
    )
    with pytest.raises(StorageGone):
        manager.restore(file_id)


def test_retention_purge_expired_only(
    sm: object, rw: psycopg.Connection, user_id: str, clamav_mode: object
) -> None:
    from app.storage.service import StorageManager

    manager: StorageManager = sm  # type: ignore[assignment]
    old_id, old_obj, _ = _ready_file(manager, user_id, size=4)
    fresh_id, fresh_obj, _ = _ready_file(manager, user_id, size=8)
    manager.trash(old_id)
    manager.trash(fresh_id)
    rw.execute(
        "UPDATE files SET trashed_at = %s WHERE id = %s",
        (datetime.now(UTC) - timedelta(days=31), str(old_id)),
    )
    purged = manager.purge_expired_trash()
    assert old_id in purged and fresh_id not in purged
    assert (
        rw.execute("SELECT status FROM files WHERE id = %s", (str(fresh_id),)).fetchone()[0]
        == "trashed"
    )
    assert (
        rw.execute("SELECT ref_count FROM objects WHERE id = %s", (str(old_obj),)).fetchone()[0]
        == 0
    )
    assert (
        rw.execute("SELECT ref_count FROM objects WHERE id = %s", (str(fresh_obj),)).fetchone()[0]
        == 1
    )


def test_decref_below_zero_rejected(
    sm: object, rw: psycopg.Connection, user_id: str, clamav_mode: object
) -> None:
    from app.storage import refs
    from app.storage.service import StorageManager

    manager: StorageManager = sm  # type: ignore[assignment]
    _, object_id, _ = _ready_file(manager, user_id)
    with manager.session_factory() as session:
        refs.decref(session, object_id)
        session.commit()
    with manager.session_factory() as session:
        with pytest.raises(StorageConflict):
            refs.decref(session, object_id)
        session.rollback()
    assert (
        rw.execute("SELECT ref_count FROM objects WHERE id = %s", (str(object_id),)).fetchone()[0]
        == 0
    )
