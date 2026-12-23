"""Cleanup of expired staging uploads and orphaned workdirs (STORAGE.md §3/§5/§7).

Workdirs are removed ONLY for jobs in a terminal DB status older than 24h;
unknown or active jobs are never touched (no invented queue — the jobs table
is the source of truth). Staging files without a session are removed only
when older than the expiration window (proven orphan basis).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.audit import recorder
from app.events import outbox
from app.files.models import UploadSession
from app.jobs.models import Job
from app.storage.results import CleanupReport
from app.storage.workdir import WorkdirManager

_TERMINAL = {"succeeded", "failed", "cancelled"}


def cleanup_staging(
    session: Session,
    staging_root: Path,
    *,
    expiration_hours: int = 24,
    now: datetime | None = None,
) -> CleanupReport:
    report = CleanupReport()
    current = now or datetime.now(UTC)
    cutoff = current - timedelta(hours=expiration_hours)
    uploads_dir = staging_root / "uploads"

    expired = (
        session.execute(
            select(UploadSession).where(
                UploadSession.status == "active", UploadSession.expires_at < current
            )
        )
        .scalars()
        .all()
    )
    for sess in expired:
        target = uploads_dir / str(sess.id)
        if target.is_file() and not target.is_symlink():
            target.unlink()
            report.removed += 1
        sess.status = "expired"
        report.details.append(f"session_expired:{sess.id}")
    session.commit()

    if uploads_dir.is_dir():
        known_ids = {str(row[0]) for row in session.execute(select(UploadSession.id)).all()}
        for entry in sorted(uploads_dir.iterdir()):
            if not entry.is_file() or entry.is_symlink():
                continue
            if entry.name in known_ids:
                continue
            mtime = datetime.fromtimestamp(entry.stat().st_mtime, tz=UTC)
            if mtime < cutoff:
                entry.unlink()
                report.removed += 1
                report.details.append(f"orphan_staging:{entry.name}")
            else:
                report.skipped += 1
    if report.removed:
        outbox.emit(
            session,
            type="system.maintenance",
            aggregate_type="system",
            payload={"action": "cleanup.staging", "removed": report.removed},
        )
        recorder.record(
            session,
            actor_type="system",
            action="cleanup.staging",
            payload={"removed": report.removed},
        )
        session.commit()
    return report


def cleanup_work_orphans(
    session: Session,
    workdirs: WorkdirManager,
    *,
    max_age_hours: int = 24,
    now: datetime | None = None,
) -> CleanupReport:
    report = CleanupReport()
    current = now or datetime.now(UTC)
    cutoff = current - timedelta(hours=max_age_hours)
    for job_dir in workdirs.iter_job_dirs():
        job_id = job_dir.name
        try:
            job_uuid = UUID(job_id)
        except ValueError:
            report.skipped += 1
            report.details.append(f"invalid_job_dir:{job_id}")
            continue
        job = session.execute(select(Job).where(Job.id == job_uuid)).scalar_one_or_none()
        if job is None:
            report.skipped += 1
            report.details.append(f"unknown_job:{job_id}")
            continue
        if job.status not in _TERMINAL:
            report.skipped += 1
            continue
        finished = job.finished_at or job.updated_at
        if finished is None or finished > cutoff:
            report.skipped += 1
            continue
        workdirs.cleanup(job_id)
        report.removed += 1
        report.details.append(f"workdir_removed:{job_id}")
    if report.removed:
        outbox.emit(
            session,
            type="system.maintenance",
            aggregate_type="system",
            payload={"action": "cleanup.work", "removed": report.removed},
        )
        recorder.record(
            session,
            actor_type="system",
            action="cleanup.work",
            payload={"removed": report.removed},
        )
        session.commit()
    return report
