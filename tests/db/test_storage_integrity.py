"""Integrity sweep FS <-> PostgreSQL on real PG17."""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime, timedelta

import psycopg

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
