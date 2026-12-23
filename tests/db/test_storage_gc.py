"""GC grace period, live-reference protection, lock races on real PG17."""

from __future__ import annotations

import uuid

import psycopg

from app.storage.hashing import stream_sha256_file

from .test_storage_promote import _png_bytes, _stage


def test_gc_respects_grace_period(
    sm: object, rw: psycopg.Connection, user_id: str, clamav_mode: object
) -> None:
    from app.storage.service import StorageManager

    manager: StorageManager = sm  # type: ignore[assignment]
    payload = _png_bytes(3, 3)
    sha, size = stream_sha256_file(_stage(manager, payload))
    manager.store.seal_from(_stage(manager, payload), sha, size)
    rw.execute(
        "INSERT INTO objects (sha256, size, storage_path, ref_count) VALUES (%s, %s, %s, 0)",
        (sha, size, f"objects/{sha[:2]}/{sha[2:4]}/{sha}"),
    )
    report = manager.gc()
    assert report.objects_removed == 0  # younger than 7 days
    assert manager.store.exists(sha)
    rw.execute(
        "UPDATE objects SET created_at = now() - interval '8 days' WHERE sha256 = %s", (sha,)
    )
    report = manager.gc()
    assert report.objects_removed == 1
    assert report.bytes_reclaimed == size
    assert not manager.store.exists(sha)
    assert rw.execute("SELECT count(*) FROM objects WHERE sha256 = %s", (sha,)).fetchone()[0] == 0


def test_gc_never_removes_live_object(
    sm: object, rw: psycopg.Connection, user_id: str, clamav_mode: object
) -> None:
    from app.storage.service import StorageManager

    manager: StorageManager = sm  # type: ignore[assignment]
    with manager.session_factory() as session:
        result = manager.promote(
            session,
            source=_stage(manager, _png_bytes(5, 5)),
            owner_id=uuid.UUID(user_id),
            name="live.png",
        )
    rw.execute(
        "UPDATE objects SET created_at = now() - interval '30 days' WHERE id = %s",
        (str(result.object_id),),
    )
    report = manager.gc()
    assert report.objects_removed == 0
    assert manager.store.exists(result.sha256)


def test_gc_skips_locked_row_and_detects_drift(
    sm: object, rw: psycopg.Connection, user_id: str, clamav_mode: object
) -> None:
    from app.storage import refs
    from app.storage.service import StorageManager

    manager: StorageManager = sm  # type: ignore[assignment]
    with manager.session_factory() as session:
        result = manager.promote(
            session,
            source=_stage(manager, _png_bytes(7, 7)),
            owner_id=uuid.UUID(user_id),
            name="lock.png",
        )
    rw.execute(
        "UPDATE objects SET created_at = now() - interval '30 days', ref_count = 0 WHERE id = %s",
        (str(result.object_id),),
    )
    holder = manager.session_factory()
    try:
        refs.lock_object(holder, result.object_id)  # holds FOR UPDATE, uncommitted
        report = manager.gc()
        assert report.objects_removed == 0  # SKIP LOCKED avoided the held row
        assert manager.store.exists(result.sha256)
        holder.rollback()
    finally:
        holder.close()
    report = manager.gc()
    assert report.skipped_live == 1  # live file reference found under lock
    assert any("refcount_drift" in e for e in report.errors)
    assert manager.store.exists(result.sha256)


def test_gc_marks_job_links(
    sm: object, rw: psycopg.Connection, user_id: str, clamav_mode: object
) -> None:
    from app.storage.service import StorageManager

    manager: StorageManager = sm  # type: ignore[assignment]
    with manager.session_factory() as session:
        result = manager.promote(
            session,
            source=_stage(manager, _png_bytes(9, 9)),
            owner_id=uuid.UUID(user_id),
            name="job.png",
        )
    job_id = rw.execute(
        "INSERT INTO jobs (owner_id, type, family) VALUES (%s, 'convert', 'image') RETURNING id",
        (user_id,),
    ).fetchone()[0]
    rw.execute(
        "INSERT INTO job_inputs (job_id, file_id) VALUES (%s, %s)", (job_id, str(result.file_id))
    )
    rw.execute("UPDATE files SET status = 'deleted' WHERE id = %s", (str(result.file_id),))
    rw.execute(
        "UPDATE objects SET created_at = now() - interval '30 days', ref_count = 0 WHERE id = %s",
        (str(result.object_id),),
    )
    report = manager.gc()
    assert report.objects_removed == 0  # job_inputs link keeps object alive
    assert manager.store.exists(result.sha256)
