"""Trash / restore / purge / retention on real PostgreSQL 17."""

from __future__ import annotations

import threading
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
    audit_payload = rw.execute(
        "SELECT payload FROM audit_log WHERE action = 'file.purge' ORDER BY id DESC LIMIT 1"
    ).fetchone()[0]
    assert audit_payload["basis"] == "retention"
    event = rw.execute(
        "SELECT aggregate_id, payload FROM events WHERE type = 'file.purged' "
        "ORDER BY seq DESC LIMIT 1"
    ).fetchone()
    assert str(event[0]) == str(old_id)
    assert event[1]["trash_batch_id"] is not None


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


def test_retention_purge_skips_file_restored_before_lock(
    sm: object,
    rw: psycopg.Connection,
    user_id: str,
    clamav_mode: object,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.storage import trash as trash_module
    from app.storage.service import StorageManager

    manager: StorageManager = sm  # type: ignore[assignment]
    file_id, object_id, _ = _ready_file(manager, user_id, size=4)
    manager.trash(file_id)
    old_ts = datetime.now(UTC) - timedelta(days=31)
    rw.execute("UPDATE files SET trashed_at = %s WHERE id = %s", (old_ts, str(file_id)))

    entered = threading.Event()
    proceed = threading.Event()
    original_lock = trash_module.lock_folder_tree

    def paused_lock(session: object, owner_id: uuid.UUID) -> None:
        if threading.current_thread().name == "retention-purge":
            entered.set()
            assert proceed.wait(10)
        original_lock(session, owner_id)  # type: ignore[arg-type]

    monkeypatch.setattr(trash_module, "lock_folder_tree", paused_lock)
    result_box: list[object] = []
    error_box: list[BaseException] = []

    def run_purge() -> None:
        try:
            result_box.append(manager.purge_expired_trash())
        except BaseException as exc:
            error_box.append(exc)

    worker = threading.Thread(target=run_purge, name="retention-purge")
    worker.start()
    try:
        assert entered.wait(10), "retention purge did not reach the owner lock"
        # Restore completes while the purge candidate was already selected but
        # before retention purge acquires the folder-tree / file locks.
        manager.restore(file_id)
        events_after_restore = rw.execute("SELECT count(*) FROM events").fetchone()[0]
        audit_after_restore = rw.execute("SELECT count(*) FROM audit_log").fetchone()[0]
    finally:
        proceed.set()
        worker.join(10)
    assert not worker.is_alive()
    assert not error_box
    assert result_box == [[]]
    assert rw.execute(
        "SELECT status, trashed_at, trash_batch_id FROM files WHERE id = %s", (str(file_id),)
    ).fetchone() == ("ready", None, None)
    assert (
        rw.execute("SELECT ref_count FROM objects WHERE id = %s", (str(object_id),)).fetchone()[0]
        == 1
    )
    assert rw.execute("SELECT count(*) FROM events").fetchone()[0] == events_after_restore
    assert rw.execute("SELECT count(*) FROM audit_log").fetchone()[0] == audit_after_restore
    assert rw.execute("SELECT count(*) FROM events WHERE type = 'file.purged'").fetchone()[0] == 0
    assert (
        rw.execute("SELECT count(*) FROM audit_log WHERE action = 'file.purge'").fetchone()[0] == 0
    )


def test_retention_purge_ref_count_zero_fails_and_rolls_back(
    sm: object, rw: psycopg.Connection, user_id: str, clamav_mode: object
) -> None:
    from app.storage.errors import StorageConflict
    from app.storage.service import StorageManager

    manager: StorageManager = sm  # type: ignore[assignment]
    normal_id, normal_obj, _ = _ready_file(manager, user_id, size=4)
    bad_id, bad_obj, _ = _ready_file(manager, user_id, size=8)
    manager.trash(normal_id)
    manager.trash(bad_id)
    old_ts = datetime.now(UTC) - timedelta(days=31)
    rw.execute(
        "UPDATE files SET trashed_at = %s WHERE id IN (%s, %s)",
        (old_ts, str(normal_id), str(bad_id)),
    )
    rw.execute("UPDATE objects SET ref_count = 0 WHERE id = %s", (str(bad_obj),))

    before_rows = rw.execute(
        "SELECT id, status, trashed_at, trash_batch_id, deleted_at FROM files "
        "WHERE id IN (%s, %s) ORDER BY id",
        (str(normal_id), str(bad_id)),
    ).fetchall()
    events_before = rw.execute("SELECT count(*) FROM events").fetchone()[0]
    audit_before = rw.execute("SELECT count(*) FROM audit_log").fetchone()[0]

    with pytest.raises(StorageConflict):
        manager.purge_expired_trash()

    after_rows = rw.execute(
        "SELECT id, status, trashed_at, trash_batch_id, deleted_at FROM files "
        "WHERE id IN (%s, %s) ORDER BY id",
        (str(normal_id), str(bad_id)),
    ).fetchall()
    assert after_rows == before_rows
    assert {row[1] for row in after_rows} == {"trashed"}
    assert (
        rw.execute("SELECT ref_count FROM objects WHERE id = %s", (str(normal_obj),)).fetchone()[0]
        == 1
    )
    assert (
        rw.execute("SELECT ref_count FROM objects WHERE id = %s", (str(bad_obj),)).fetchone()[0]
        == 0
    )
    assert rw.execute("SELECT count(*) FROM events").fetchone()[0] == events_before
    assert rw.execute("SELECT count(*) FROM audit_log").fetchone()[0] == audit_before
    assert rw.execute("SELECT count(*) FROM events WHERE type = 'file.purged'").fetchone()[0] == 0
    assert (
        rw.execute("SELECT count(*) FROM audit_log WHERE action = 'file.purge'").fetchone()[0] == 0
    )
