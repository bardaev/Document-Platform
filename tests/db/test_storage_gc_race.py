"""Deterministic GC/promote interleaving on the SAME SHA (audit regression).

Events/barriers control the exact ordering: GC must hold the objects row lock
while unlinking (pre-commit), and a concurrent promote of the same SHA must
block on that lock and re-seal afterwards — a ready File can never end up
without its physical object. Crash-after-unlink recovery is covered too.
"""

from __future__ import annotations

import threading
import uuid

import psycopg
import pytest

from app.storage.hashing import stream_sha256_file

from .test_storage_promote import _png_bytes, _stage


def _aged_zero_ref_object(sm: object, rw: psycopg.Connection, payload: bytes) -> tuple[str, int]:
    from app.storage.service import StorageManager

    manager: StorageManager = sm  # type: ignore[assignment]
    sha, size = stream_sha256_file(_stage(manager, payload))
    manager.store.seal_from(_stage(manager, payload), sha, size)
    rw.execute(
        "INSERT INTO objects (sha256, size, storage_path, ref_count) VALUES (%s, %s, %s, 0)",
        (sha, size, f"objects/{sha[:2]}/{sha[2:4]}/{sha}"),
    )
    rw.execute(
        "UPDATE objects SET created_at = now() - interval '8 days' WHERE sha256 = %s", (sha,)
    )
    return sha, size


def test_gc_unlink_under_lock_blocks_promote_then_reseal(
    sm: object,
    rw: psycopg.Connection,
    user_id: str,
    clamav_mode: object,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.storage.service import StorageManager

    manager: StorageManager = sm  # type: ignore[assignment]
    payload = _png_bytes(11, 11)
    sha, size = _aged_zero_ref_object(manager, rw, payload)

    gc_at_unlink = threading.Event()
    release_gc = threading.Event()
    real_remove = manager.store.remove

    def gated_remove(target_sha: str) -> bool:
        if target_sha == sha:
            gc_at_unlink.set()
            if not release_gc.wait(timeout=30):
                raise RuntimeError("release_gc never set (test barrier timeout)")
        return real_remove(target_sha)

    monkeypatch.setattr(manager.store, "remove", gated_remove)

    gc_reports: list[object] = []
    gc_errors: list[Exception] = []

    def gc_worker() -> None:
        try:
            gc_reports.append(manager.gc())
        except Exception as exc:  # noqa: BLE001
            gc_errors.append(exc)

    t_gc = threading.Thread(target=gc_worker)
    t_gc.start()
    assert gc_at_unlink.wait(timeout=30), "GC never reached the unlink step"

    # GC holds the row lock at the unlink point: promote of the same SHA must
    # NOT reach ready before GC finishes.
    promote_results: list[object] = []
    promote_errors: list[Exception] = []

    def promote_worker() -> None:
        try:
            with manager.session_factory() as session:
                result = manager.promote(
                    session,
                    source=_stage(manager, payload),
                    owner_id=uuid.UUID(user_id),
                    name="race.png",
                )
            promote_results.append(result)
        except Exception as exc:  # noqa: BLE001
            promote_errors.append(exc)

    t_pr = threading.Thread(target=promote_worker)
    t_pr.start()
    t_pr.join(timeout=2)
    assert t_pr.is_alive(), (
        f"promote completed while GC held the objects row lock: "
        f"errors={promote_errors} results={promote_results}"
    )
    ready = rw.execute(
        "SELECT count(*) FROM files WHERE sha256 = %s AND status = 'ready'", (sha,)
    ).fetchone()[0]
    assert ready == 0

    release_gc.set()
    t_gc.join(timeout=30)
    t_pr.join(timeout=30)
    assert not t_gc.is_alive() and not t_pr.is_alive(), "worker threads hung"
    assert not gc_errors, gc_errors
    assert not promote_errors, promote_errors
    assert gc_reports[0].objects_removed == 1  # type: ignore[attr-defined]

    # The ready file MUST have its physical object, with correct ref_count.
    result = promote_results[0]
    assert manager.store.exists(sha)
    assert manager.store.verify(sha, size) == (sha, size)
    rows = rw.execute("SELECT count(*) FROM objects WHERE sha256 = %s", (sha,)).fetchone()[0]
    assert rows == 1
    ref_count = rw.execute("SELECT ref_count FROM objects WHERE sha256 = %s", (sha,)).fetchone()[0]
    assert ref_count == 1
    file_row = rw.execute(
        "SELECT status, object_id FROM files WHERE id = %s",
        (str(result.file_id),),  # type: ignore[attr-defined]
    ).fetchone()
    assert file_row[0] == "ready" and file_row[1] is not None


def test_gc_skips_row_locked_by_promote_upsert(
    sm: object,
    rw: psycopg.Connection,
    user_id: str,
    clamav_mode: object,
) -> None:
    """The lock-or-insert upsert really locks the row: GC must skip it."""
    from sqlalchemy.dialects.postgresql import insert as pg_insert

    from app.storage.models import Object
    from app.storage.paths import object_relpath
    from app.storage.service import StorageManager

    manager: StorageManager = sm  # type: ignore[assignment]
    payload = _png_bytes(12, 12)
    sha, size = _aged_zero_ref_object(manager, rw, payload)

    holder = manager.session_factory()
    try:
        # Same statement promote uses in _attach_object; left uncommitted it
        # holds the row lock exactly like an in-flight promote would.
        holder.execute(
            pg_insert(Object)
            .values(sha256=sha, size=size, storage_path=object_relpath(sha), ref_count=0)
            .on_conflict_do_update(index_elements=["sha256"], set_={"sha256": sha})
        )
        report = manager.gc()
        assert report.objects_removed == 0  # SKIP LOCKED avoided the held row
        assert manager.store.exists(sha)
    finally:
        holder.rollback()
        holder.close()
    assert rw.execute("SELECT count(*) FROM objects WHERE sha256 = %s", (sha,)).fetchone()[0] == 1


def test_gc_crash_after_unlink_before_commit_is_recoverable(
    sm: object,
    rw: psycopg.Connection,
    user_id: str,
    clamav_mode: object,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.storage.service import StorageManager

    manager: StorageManager = sm  # type: ignore[assignment]
    payload = _png_bytes(13, 13)
    sha, size = _aged_zero_ref_object(manager, rw, payload)

    real_remove = manager.store.remove

    def crashing_remove(target_sha: str) -> bool:
        if target_sha == sha:
            real_remove(target_sha)
            raise RuntimeError("simulated crash after unlink, before commit")
        return real_remove(target_sha)

    monkeypatch.setattr(manager.store, "remove", crashing_remove)
    report = manager.gc()
    assert report.objects_removed == 0
    assert any("fs_remove_failed" in e for e in report.errors)
    # Rollback kept the row (ref_count=0 — no ready file can reference it).
    assert rw.execute("SELECT count(*) FROM objects WHERE sha256 = %s", (sha,)).fetchone()[0] == 1
    assert not manager.store.exists(sha)
    assert (
        rw.execute(
            "SELECT count(*) FROM files WHERE sha256 = %s AND status = 'ready'", (sha,)
        ).fetchone()[0]
        == 0
    )

    # Next GC pass completes the removal (file already gone -> remove=False).
    monkeypatch.setattr(manager.store, "remove", real_remove)
    report2 = manager.gc()
    assert report2.objects_removed == 1
    assert rw.execute("SELECT count(*) FROM objects WHERE sha256 = %s", (sha,)).fetchone()[0] == 0

    # A fresh promote of the same SHA creates a complete, verified object.
    with manager.session_factory() as session:
        result = manager.promote(
            session,
            source=_stage(manager, payload),
            owner_id=uuid.UUID(user_id),
            name="recover.png",
        )
    assert manager.store.exists(sha)
    assert manager.store.verify(sha, size) == (sha, size)
    assert rw.execute("SELECT ref_count FROM objects WHERE sha256 = %s", (sha,)).fetchone()[0] == 1
    assert (
        rw.execute("SELECT status FROM files WHERE id = %s", (str(result.file_id),)).fetchone()[0]
        == "ready"
    )
