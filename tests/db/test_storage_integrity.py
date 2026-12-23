"""Integrity sweep FS <-> PostgreSQL on real PG17."""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime, timedelta

import psycopg
import pytest

from app.storage.hashing import stream_sha256_file

from .test_storage_promote import _png_bytes, _stage


def test_sweep_ok_sets_verified_at(
    sm: object, rw: psycopg.Connection, user_id: str, clamav_mode: object
) -> None:
    from app.storage.service import StorageManager

    manager: StorageManager = sm  # type: ignore[assignment]
    with manager.session_factory() as session:
        result = manager.promote(
            session,
            source=_stage(manager, _png_bytes()),
            owner_id=uuid.UUID(user_id),
            name="ok.png",
        )
    report = manager.integrity_sweep()
    assert report.checked == 1 and report.ok == 1
    assert not report.sha_mismatches and not report.missing_files
    verified = rw.execute(
        "SELECT verified_at FROM objects WHERE id = %s", (str(result.object_id),)
    ).fetchone()[0]
    assert verified is not None


def test_sweep_detects_corruption_and_missing(
    sm: object, rw: psycopg.Connection, user_id: str, clamav_mode: object
) -> None:
    from app.storage.service import StorageManager

    manager: StorageManager = sm  # type: ignore[assignment]
    with manager.session_factory() as session:
        corrupt = manager.promote(
            session,
            source=_stage(manager, _png_bytes(4, 4)),
            owner_id=uuid.UUID(user_id),
            name="c.png",
        )
        missing = manager.promote(
            session,
            source=_stage(manager, _png_bytes(5, 5)),
            owner_id=uuid.UUID(user_id),
            name="m.png",
        )
    path = manager.store.object_path(corrupt.sha256)
    path.chmod(0o644)
    path.write_bytes(b"tampered payload!!")
    path.chmod(0o444)
    manager.store.remove(missing.sha256)
    report = manager.integrity_sweep()
    assert corrupt.sha256 in report.sha_mismatches
    assert missing.sha256 in report.missing_files
    row = rw.execute(
        "SELECT verified_at FROM objects WHERE id = %s", (str(corrupt.object_id),)
    ).fetchone()[0]
    assert row is None  # verified_at only after success


def test_sweep_orphans_conservative_then_safe_fix(
    sm: object, rw: psycopg.Connection, clamav_mode: object
) -> None:
    from app.storage.service import StorageManager

    manager: StorageManager = sm  # type: ignore[assignment]
    payload = _png_bytes(2, 2)
    sha, size = stream_sha256_file(_stage(manager, payload))
    manager.store.seal_from(_stage(manager, payload), sha, size)  # no DB row
    report = manager.integrity_sweep()
    assert sha in report.orphan_files
    assert report.orphans_removed == 0  # fresh orphan kept
    old = (datetime.now(UTC) - timedelta(days=8)).timestamp()
    os.utime(manager.store.object_path(sha), (old, old))
    report = manager.integrity_sweep(fix_safe_orphans=True)
    assert report.orphans_removed == 1
    assert not manager.store.exists(sha)


def test_sweep_sample_never_deletes_db_objects(
    sm: object, rw: psycopg.Connection, user_id: str, clamav_mode: object
) -> None:
    """Audit regression: sample limits verification ONLY, never orphan detection."""
    from app.storage.service import StorageManager

    manager: StorageManager = sm  # type: ignore[assignment]
    old = (datetime.now(UTC) - timedelta(days=8)).timestamp()
    db_shas: list[str] = []
    for i in range(3):
        payload = _png_bytes(3 + i, 3 + i)
        sha, size = stream_sha256_file(_stage(manager, payload))
        manager.store.seal_from(_stage(manager, payload), sha, size)
        rw.execute(
            "INSERT INTO objects (sha256, size, storage_path, ref_count) VALUES (%s, %s, %s, 0)",
            (sha, size, f"objects/{sha[:2]}/{sha[2:4]}/{sha}"),
        )
        rw.execute(
            "UPDATE objects SET created_at = now() - interval '8 days' WHERE sha256 = %s", (sha,)
        )
        os.utime(manager.store.object_path(sha), (old, old))
        db_shas.append(sha)
    # A TRUE orphan: physical file, no DB row, older than grace.
    orphan_payload = _png_bytes(20, 20)
    orphan_sha, orphan_size = stream_sha256_file(_stage(manager, orphan_payload))
    manager.store.seal_from(_stage(manager, orphan_payload), orphan_sha, orphan_size)
    os.utime(manager.store.object_path(orphan_sha), (old, old))

    report = manager.integrity_sweep(sample=1, fix_safe_orphans=True)
    assert report.checked == 1  # sample limited the verification pass
    assert not set(db_shas) & set(report.orphan_files)  # absent from sample != orphan
    assert report.orphans_removed == 1  # the true orphan was cleaned
    assert not manager.store.exists(orphan_sha)
    for sha in db_shas:
        assert manager.store.exists(sha)  # every DB-backed object survived

    report_full = manager.integrity_sweep(sample=None, fix_safe_orphans=True)
    assert report_full.checked == 3
    assert report_full.orphans_removed == 0
    assert not report_full.orphan_files
    for sha in db_shas:
        assert manager.store.exists(sha)
    assert rw.execute("SELECT count(*) FROM objects").fetchone()[0] == 3


def test_sweep_orphan_recheck_skips_row_committed_mid_sweep(
    sm: object, rw: psycopg.Connection, clamav_mode: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A row committed while the sweep walks must prevent orphan removal."""
    from app.storage.service import StorageManager

    manager: StorageManager = sm  # type: ignore[assignment]
    payload = _png_bytes(21, 21)
    sha, size = stream_sha256_file(_stage(manager, payload))
    manager.store.seal_from(_stage(manager, payload), sha, size)
    old = (datetime.now(UTC) - timedelta(days=8)).timestamp()
    os.utime(manager.store.object_path(sha), (old, old))

    real_walk = manager.store.walk_object_files

    def walk_with_late_commit() -> object:
        for path in real_walk():
            if path.name == sha:
                rw.execute(
                    "INSERT INTO objects (sha256, size, storage_path, ref_count) "
                    "VALUES (%s, %s, %s, 1)",
                    (sha, size, f"objects/{sha[:2]}/{sha[2:4]}/{sha}"),
                )
            yield path

    monkeypatch.setattr(manager.store, "walk_object_files", walk_with_late_commit)
    report = manager.integrity_sweep(fix_safe_orphans=True)
    assert report.orphans_removed == 0
    assert manager.store.exists(sha)


def test_sweep_refcount_drift_and_bad_path(
    sm: object, rw: psycopg.Connection, user_id: str, clamav_mode: object
) -> None:
    from app.storage.service import StorageManager

    manager: StorageManager = sm  # type: ignore[assignment]
    with manager.session_factory() as session:
        result = manager.promote(
            session,
            source=_stage(manager, _png_bytes(6, 6)),
            owner_id=uuid.UUID(user_id),
            name="d.png",
        )
    rw.execute("UPDATE objects SET ref_count = 5 WHERE id = %s", (str(result.object_id),))
    report = manager.integrity_sweep()
    assert any(
        str(result.object_id)[:12] in d or result.sha256[:12] in d for d in report.refcount_drift
    )
    rw.execute(
        "UPDATE objects SET storage_path = 'wrong/path' WHERE id = %s", (str(result.object_id),)
    )
    report = manager.integrity_sweep()
    assert result.sha256 in report.bad_paths
