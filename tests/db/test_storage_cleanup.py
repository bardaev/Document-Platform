"""Staging/work cleanup rules on real PG17 (jobs table is the source of truth)."""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime, timedelta

import psycopg


def test_expired_session_staging_removed(
    sm: object, rw: psycopg.Connection, user_id: str, clamav_mode: object
) -> None:
    from app.storage.service import StorageManager

    manager: StorageManager = sm  # type: ignore[assignment]
    session_id = uuid.uuid4()
    staging_file = manager.staging_uploads / str(session_id)
    staging_file.write_bytes(b"expired upload")
    rw.execute(
        "INSERT INTO upload_sessions (id, user_id, file_name, status, expires_at) "
        "VALUES (%s, %s, 'e.bin', 'active', now() - interval '1 hour')",
        (str(session_id), user_id),
    )
    report = manager.cleanup_staging()
    assert report.removed >= 1
    assert not staging_file.exists()
    assert (
        rw.execute(
            "SELECT status FROM upload_sessions WHERE id = %s", (str(session_id),)
        ).fetchone()[0]
        == "expired"
    )


def test_orphan_staging_age_rule(sm: object, clamav_mode: object) -> None:
    from app.storage.service import StorageManager

    manager: StorageManager = sm  # type: ignore[assignment]
    old = manager.staging_uploads / str(uuid.uuid4())
    fresh = manager.staging_uploads / str(uuid.uuid4())
    old.write_bytes(b"old orphan")
    fresh.write_bytes(b"fresh orphan")
    past = (datetime.now(UTC) - timedelta(hours=25)).timestamp()
    os.utime(old, (past, past))
    report = manager.cleanup_staging()
    assert not old.exists()
    assert fresh.exists()
    assert report.skipped >= 1


def test_workdir_cleanup_by_job_status(
    sm: object, rw: psycopg.Connection, user_id: str, clamav_mode: object
) -> None:
    from app.storage.service import StorageManager

    manager: StorageManager = sm  # type: ignore[assignment]
    terminal_old = str(uuid.uuid4())
    active = str(uuid.uuid4())
    unknown = str(uuid.uuid4())
    for job_id in (terminal_old, active, unknown):
        manager.allocate_workdir(job_id)
    rw.execute(
        "INSERT INTO jobs (id, owner_id, type, family, status, finished_at) "
        "VALUES (%s, %s, 'convert', 'office', 'succeeded', now() - interval '25 hours')",
        (terminal_old, user_id),
    )
    rw.execute(
        "INSERT INTO jobs (id, owner_id, type, family, status) "
        "VALUES (%s, %s, 'convert', 'office', 'processing')",
        (active, user_id),
    )
    report = manager.cleanup_work_orphans()
    assert report.removed == 1
    assert not (manager.root / "work" / terminal_old).exists()
    assert (manager.root / "work" / active).exists()
    assert (manager.root / "work" / unknown).exists()  # unknown status: never delete
