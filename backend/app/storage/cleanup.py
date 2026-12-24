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
from app.storage.upload_lock import upload_lock
from app.storage.workdir import WorkdirManager

_TERMINAL = {"succeeded", "failed", "cancelled"}


def cleanup_staging(
    session: Session,
    storage_root: Path,
    *,
    expiration_hours: int = 24,
    now: datetime | None = None,
) -> CleanupReport:
    report = CleanupReport()
    current = now or datetime.now(UTC)
    cutoff = current - timedelta(hours=expiration_hours)
    uploads_dir = storage_root / "staging" / "uploads"

    # Expired active sessions -> expired; stale finished/cancelled sessions ->
    # drop their staging remnants. Per upload the SAME flock as
    # UploadService.finish() is taken BEFORE the session row lock (global lock
    # order: upload flock -> upload_sessions row lock); status and expires_at
    # are re-checked under BOTH locks, never trusting the unlocked snapshot.
    # promote's intermediate commit sets status=finished while its synchronous
    # scan still uses the handoff file, so a finished session is cleaned only
    # after finish (or recovery) released the flock — its staging is never
    # deleted mid-promote. terminate()/post-receive take only the row lock and
    # never need the flock: waiting on either cannot deadlock with them.
    handled: set[UUID] = set()
    while True:
        stmt = select(UploadSession.id).where(
            UploadSession.expires_at < current,
            UploadSession.status.in_(("active", "finished", "cancelled")),
        )
        if handled:
            stmt = stmt.where(UploadSession.id.not_in(handled))
        candidate = session.execute(stmt.order_by(UploadSession.id).limit(1)).first()
        if candidate is None:
            break
        sid = candidate[0]
        handled.add(sid)
        session.rollback()  # end the unlocked peek transaction
        with upload_lock(storage_root, sid):
            sess = session.execute(
                select(UploadSession)
                .where(UploadSession.id == sid)
                .with_for_update(skip_locked=True)
            ).scalar_one_or_none()
            if sess is None:
                session.rollback()  # row briefly held by terminate/post-receive
                continue
            # Re-check under both locks: the snapshot taken before the flock
            # may be stale (status can have changed while we waited).
            if sess.expires_at >= current or sess.status not in (
                "active",
                "finished",
                "cancelled",
            ):
                session.rollback()
                continue
            was_active = sess.status == "active"
            for suffix in ("", ".info", ".handoff"):
                target = uploads_dir / f"{sess.id}{suffix}"
                if target.is_file() and not target.is_symlink():
                    target.unlink()
                    report.removed += 1
                    if not was_active:
                        report.details.append(f"session_staging_removed:{sess.id}")
            if was_active:
                sess.status = "expired"
                report.details.append(f"session_expired:{sess.id}")
            session.commit()

    if uploads_dir.is_dir():
        known_ids = {str(row[0]) for row in session.execute(select(UploadSession.id)).all()}
        known_names = (
            known_ids | {f"{i}.info" for i in known_ids} | {f"{i}.handoff" for i in known_ids}
        )
        for entry in sorted(uploads_dir.iterdir()):
            if not entry.is_file() or entry.is_symlink():
                continue
            if entry.name in known_names:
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
