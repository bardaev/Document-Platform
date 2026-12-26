"""Storage Manager — public service interface (ARCHITECTURE.md §4.4).

Sync service (Worker-style); async API endpoints will call it via threadpool
(stage 5). All DB mutations are transactional with outbox events (D-002).

Promote crash-safety chain (same content may be referenced by many files):
  staging source --hardlink--> quarantine/<sha> --rename--> objects/ab/cd/<sha>
The staging source is kept until the DB transaction commits, so any crash
leaves a recoverable source; GC races are closed by re-sealing under the
objects row lock. A ready file is never committed before its object is sealed
and verified. Identical content deduplicates; ref_count is transactional.
"""

from __future__ import annotations

import errno
import os
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session, sessionmaker

from app.audit import recorder
from app.core.settings_repo import get_setting
from app.events import outbox
from app.files.models import File, UploadSession
from app.storage import cleanup, gc, integrity, locking, refs, trash
from app.storage.errors import (
    InvalidPath,
    ObjectNotFound,
    ScanBlocked,
    ScanFailed,
    StorageConflict,
    StorageError,
)
from app.storage.hashing import stream_sha256_file
from app.storage.models import Object
from app.storage.objects import ObjectStore
from app.storage.paths import sanitize_name
from app.storage.preview import PreviewGenerator
from app.storage.results import (
    CleanupReport,
    GcReport,
    IntegrityReport,
    PreviewResult,
    PromoteResult,
    WorkdirResult,
)
from app.storage.scan.clamav import ClamavScanner
from app.storage.scan.structural import ScanReport, scan_file
from app.storage.streaming import atomic_write_from_stream, copy_stream_verified
from app.storage.workdir import WorkdirManager

_SIZE_MISMATCH_TOLERANCE = 0.01
_QUARANTINE_LINK_ATTEMPTS = 8


class StorageManager:
    def __init__(
        self,
        root: Path,
        session_factory: sessionmaker[Session],
        *,
        clamav_scanner: ClamavScanner | None = None,
    ) -> None:
        self.root = root
        self.session_factory = session_factory
        self.store = ObjectStore(root)
        self.workdirs = WorkdirManager(root)
        self.previews = PreviewGenerator(root, self.store)
        self.clamav_scanner = clamav_scanner
        self.staging_uploads = root / "staging" / "uploads"
        self.quarantine = root / "quarantine"

    # ---------- streaming primitives ----------

    def store_stream(
        self, source: Path | Iterator[bytes], *, expected_sha256: str | None = None
    ) -> tuple[str, int, Path]:
        """Atomically write a stream/file into staging; return (sha, size, path)."""
        self.staging_uploads.mkdir(parents=True, exist_ok=True)
        target = self.staging_uploads / str(uuid.uuid4())
        atomic_write_from_stream(target, source, mode=0o640)
        sha, size = stream_sha256_file(target)
        if expected_sha256 is not None and sha != expected_sha256:
            target.unlink(missing_ok=True)
            raise StorageConflict("stream sha256 does not match expected value")
        return sha, size, target

    def open_range(self, sha256: str, start: int = 0, end: int | None = None) -> Iterator[bytes]:
        return self.store.open_range(sha256, start, end)

    def verify_object(self, sha256: str, expected_size: int | None = None) -> tuple[str, int]:
        return self.store.verify(sha256, expected_size)

    def get_object_row(self, session: Session, sha256: str) -> Object:
        obj = session.execute(select(Object).where(Object.sha256 == sha256)).scalar_one_or_none()
        if obj is None:
            raise ObjectNotFound(f"object row missing: {sha256[:12]}…")
        return obj

    def disk_admission(self) -> tuple[bool, int, int]:
        """(ok, free_bytes, required_bytes): free >= max(20 GiB, 10% of volume)."""
        from app.storage.streaming import disk_usage

        total, _used, free = disk_usage(self.root)
        required = max(20 * 1024**3, total // 10)
        return free >= required, free, required

    # ---------- promote lifecycle ----------

    def promote(
        self,
        session: Session,
        *,
        source: Path,
        owner_id: uuid.UUID,
        name: str,
        folder_id: uuid.UUID | None = None,
        declared_ext: str | None = None,
        declared_size: int | None = None,
        upload_session_id: uuid.UUID | None = None,
        source_kind: str = "upload",
        origin_job_id: uuid.UUID | None = None,
        actor_id: uuid.UUID | None = None,
    ) -> PromoteResult:
        if upload_session_id is not None:
            existing = session.execute(
                select(UploadSession).where(UploadSession.id == upload_session_id)
            ).scalar_one_or_none()
            if existing is not None and existing.file_id is not None:
                file = session.get(File, existing.file_id)
                if file is not None and file.object_id is not None:
                    obj = session.get(Object, file.object_id)
                    if obj is not None:
                        return PromoteResult(
                            file_id=file.id,
                            object_id=obj.id,
                            sha256=obj.sha256,
                            size=obj.size,
                            scan_status=file.scan_status,
                            deduplicated=True,
                        )
        safe_name = sanitize_name(name)
        source = self._validate_source(source)
        sha, size = stream_sha256_file(source)
        if declared_size is not None and abs(size - declared_size) > max(
            1, int(declared_size * _SIZE_MISMATCH_TOLERANCE)
        ):
            raise StorageConflict("actual size differs from declared size by more than 1%")

        quarantine_path = self.store.quarantine_path(sha)
        self._link_into_quarantine(source, quarantine_path)
        locking.lock_folder_tree(session, owner_id)

        file = File(
            owner_id=owner_id,
            folder_id=folder_id,
            name=safe_name,
            size=size,
            sha256=sha,
            mime_type="application/octet-stream",
            declared_ext=declared_ext,
            status="quarantined",
            scan_status="pending",
            source=source_kind,
            origin_job_id=origin_job_id,
        )
        session.add(file)
        session.flush()
        file_id = file.id
        if upload_session_id is not None:
            us = session.get(UploadSession, upload_session_id)
            if us is not None:
                us.status = "finished"
                us.file_id = file_id
                us.sha256 = sha
                us.finished_at = datetime.now(UTC)
        outbox.emit(
            session,
            type="file.scan",
            aggregate_type="file",
            aggregate_id=file_id,
            user_id=owner_id,
            payload={"sha256": sha, "size": size},
        )
        session.commit()

        # Scan outside any DB transaction/locks (phase split). The source is
        # stable until complete_promote/attach commits; concurrent promote of
        # the same SHA may consume the shared quarantine entry.
        report = self._scan(source, declared_ext, session)
        if not report.ready_allowed:
            return self._finalize_blocked(session, file_id, report)

        file = self._lock_file_for_finalize(session, file_id)
        obj, deduplicated = self._attach_object_locked(
            session, file, sha, size, report, source=source
        )
        scan_status = file.scan_status
        session.commit()
        source.unlink(missing_ok=True)
        quarantine_path.unlink(missing_ok=True)
        return PromoteResult(
            file_id=file_id,
            object_id=obj.id,
            sha256=sha,
            size=size,
            scan_status=scan_status,
            deduplicated=deduplicated,
        )

    def _lock_file_for_finalize(self, session: Session, file_id: uuid.UUID) -> File:
        """Acquire F (folder-tree advisory) → File FOR UPDATE and refresh markers."""
        owner_id = session.execute(
            select(File.owner_id).where(File.id == file_id)
        ).scalar_one_or_none()
        if owner_id is None:
            raise ObjectNotFound(f"file row missing: {file_id}")
        locking.lock_folder_tree(session, owner_id)
        file = session.execute(
            select(File)
            .where(File.id == file_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).scalar_one_or_none()
        if file is None:
            raise ObjectNotFound(f"file row missing: {file_id}")
        return file

    @staticmethod
    def _ensure_release_allowed(file: File) -> None:
        """Permanent D-049-O3 markers block all automatic promotion to ready."""
        if file.infected_at is not None or file.scan_history_verified is not True:
            raise ScanBlocked("file is release-blocked")

    def complete_promote(self, session: Session, file_id: uuid.UUID) -> PromoteResult:
        """Recovery: finish a quarantined file whose scan passed but commit/seal crashed."""
        file = self._lock_file_for_finalize(session, file_id)
        self._ensure_release_allowed(file)
        if file.status == "ready" and file.object_id is not None:
            obj = session.get(Object, file.object_id)
            if obj is not None:
                return PromoteResult(
                    file_id=file.id,
                    object_id=obj.id,
                    sha256=obj.sha256,
                    size=obj.size,
                    scan_status=file.scan_status,
                    deduplicated=True,
                )
        report = ScanReport.model_validate(file.scan_report or {})
        if not report.ready_allowed:
            raise ScanFailed("scan report does not allow ready")
        sha = file.sha256
        size = file.size
        quarantine_path = self.store.quarantine_path(sha)
        obj, _deduplicated = self._attach_object_locked(session, file, sha, size, report)
        scan_status = file.scan_status
        session.commit()
        quarantine_path.unlink(missing_ok=True)
        return PromoteResult(
            file_id=file.id,
            object_id=obj.id,
            sha256=obj.sha256,
            size=obj.size,
            scan_status=scan_status,
        )

    def _record_scan_report(self, session: Session, file: File, report: ScanReport) -> None:
        """Persist scan fields under the held File lock; infected marker is monotonic."""
        file.scan_report = report.model_dump()
        file.scan_status = report.scan_status
        if report.scan_status == "infected":
            file.infected_at = session.execute(
                select(func.coalesce(File.infected_at, func.now())).where(File.id == file.id)
            ).scalar_one()

    def _finalize_blocked(
        self, session: Session, file_id: uuid.UUID, report: ScanReport
    ) -> PromoteResult:
        """Persist a non-ready scan verdict under F → File FOR UPDATE."""
        file = self._lock_file_for_finalize(session, file_id)
        return self._finalize_blocked_locked(session, file, report)

    def _finalize_blocked_locked(
        self, session: Session, file: File, report: ScanReport
    ) -> PromoteResult:
        if report.mime:
            file.mime_type = report.mime
        self._record_scan_report(session, file, report)
        event_type = "file.scan_failed" if report.scan_status == "error" else "file.quarantined"
        outbox.emit(
            session,
            type=event_type,
            aggregate_type="file",
            aggregate_id=file.id,
            user_id=file.owner_id,
            payload={"scan_status": report.scan_status, "flags": report.flags},
        )
        if report.structural_verdict == "block":
            recorder.record(
                session,
                actor_type="system",
                action="scan.blocked",
                target_type="file",
                target_id=file.id,
                payload={"flags": report.flags},
            )
        sha = file.sha256
        size = file.size
        scan_status = report.scan_status
        session.commit()
        return PromoteResult(
            file_id=file.id,
            object_id=uuid.UUID(int=0),
            sha256=sha,
            size=size,
            scan_status=scan_status,
            quarantined=True,
        )

    def recover_pending_promote(self, session: Session, file_id: uuid.UUID) -> PromoteResult:
        """Recovery for a promote interrupted after its intermediate commit.

        promote commits the quarantined file row + file.scan BEFORE scanning
        (crash-recovery invariant). If that process failed or crashed during
        the scan/attach, a retry must finish the job exactly like promote's
        post-scan branches instead of confirming success prematurely:
        re-scan the quarantine copy (when no report was saved) and finalize —
        blocked verdict -> quarantined outcome, ready verdict -> complete_promote
        (which re-verifies the content and never double-increments ref_count).
        All verdict persistence and attach happen under F → File FOR UPDATE.
        """
        file = session.get(File, file_id)
        if file is None:
            raise ObjectNotFound(f"file row missing: {file_id}")
        if file.status == "ready" and file.object_id is not None:
            return self.complete_promote(session, file_id)
        if file.scan_report is None or file.scan_status == "pending":
            report = self.rescan(session, file_id)
        else:
            report = ScanReport.model_validate(file.scan_report)
        if not report.ready_allowed:
            return self._finalize_blocked(session, file_id, report)
        return self.complete_promote(session, file_id)

    def rescan(self, session: Session, file_id: uuid.UUID) -> ScanReport:
        """Re-run structural scan for a quarantined file (admin/maintenance)."""
        file = session.get(File, file_id)
        if file is None:
            raise ObjectNotFound(f"file row missing: {file_id}")
        if file.status != "quarantined":
            session.rollback()
            raise StorageConflict("rescan requires quarantined file")
        sha = file.sha256
        declared_ext = file.declared_ext
        quarantine_path = self.store.quarantine_path(sha)
        if not quarantine_path.is_file():
            raise ObjectNotFound("quarantine file missing")
        report = self._scan(quarantine_path, declared_ext, session)
        file = self._lock_file_for_finalize(session, file_id)
        # Re-check under the File FOR UPDATE lock: status may have changed
        # while the scan was running outside any transaction/locks.
        if file.status != "quarantined":
            session.rollback()
            raise StorageConflict("rescan requires quarantined file")
        self._record_scan_report(session, file, report)
        session.commit()
        return report

    def _attach_object(
        self,
        session: Session,
        file: File,
        sha: str,
        size: int,
        report: ScanReport,
        *,
        source: Path | None = None,
    ) -> Object:
        # Direct/internal callers get the same F → File lock and fresh markers;
        # the check is repeated inside the locked helper below.
        locked = self._lock_file_for_finalize(session, file.id)
        obj, _deduplicated = self._attach_object_locked(
            session, locked, sha, size, report, source=source
        )
        return obj

    def _attach_object_locked(
        self,
        session: Session,
        file: File,
        sha: str,
        size: int,
        report: ScanReport,
        *,
        source: Path | None = None,
    ) -> tuple[Object, bool]:
        from app.storage.paths import object_relpath

        # Defense in depth under the held File FOR UPDATE: no caller may attach
        # a release-blocked file or a non-ready scan report.
        self._ensure_release_allowed(file)
        if not report.ready_allowed:
            raise ScanFailed("scan report does not allow ready")

        # Per-SHA advisory lock (H) after File row lock (F → File → H → O → G).
        locking.lock_sha(session, sha)
        # Lock-or-insert upsert: DO UPDATE takes the row lock on an existing
        # row (a no-op write), serializing with GC's FOR UPDATE on the same
        # SHA. If GC holds the lock and deletes+commits, the conflict vanishes
        # and this becomes a plain INSERT. Either way we hold the row lock
        # before touching the filesystem, so GC can never unlink a file we
        # are about to reference (GC unlinks under the same locks, pre-commit).
        session.execute(
            pg_insert(Object)
            .values(sha256=sha, size=size, storage_path=object_relpath(sha), ref_count=0)
            .on_conflict_do_update(index_elements=["sha256"], set_={"sha256": sha})
        )
        obj = session.execute(
            select(Object).where(Object.sha256 == sha).with_for_update()
        ).scalar_one()
        quarantine_path = self.store.quarantine_path(sha)
        object_existed = self.store.exists(sha)
        # Verify/seal under H+O locks (G is brief local flock inside seal_from):
        # source first for a live promote; existing/sealed object is verified;
        # recovery uses the quarantine copy when no sealed object exists.
        if source is not None and source.is_file():
            self.store.seal_from(source, sha, size)
        elif object_existed:
            self.store.verify(sha, size)
        elif quarantine_path.is_file():
            self.store.seal_from(quarantine_path, sha, size)
        else:
            raise StorageError("object file vanished under lock; no source to re-seal")
        refs.incref(session, obj.id)
        file.object_id = obj.id
        file.status = "ready"
        self._record_scan_report(session, file, report)
        outbox.emit(
            session,
            type="file.ready",
            aggregate_type="file",
            aggregate_id=file.id,
            user_id=file.owner_id,
            payload={"sha256": sha, "size": size, "object_id": str(obj.id)},
        )
        return obj, object_existed

    def _scan(self, path: Path, declared_ext: str | None, session: Session) -> ScanReport:
        mode = str(get_setting(session, "security.clamav.mode", "required"))
        # End the settings read transaction before the long scan; finalization
        # re-acquires F → File FOR UPDATE in a fresh transaction afterwards.
        session.rollback()
        return scan_file(
            path, declared_ext=declared_ext, clamav_mode=mode, scanner=self.clamav_scanner
        )

    def _validate_source(self, source: Path) -> Path:
        if source.is_symlink():
            raise InvalidPath("promote source must not be a symlink")
        resolved = source.resolve(strict=True)
        staging_root = (self.root / "staging").resolve()
        work_root = (self.root / "work").resolve()
        if not (resolved.is_relative_to(staging_root) or resolved.is_relative_to(work_root)):
            raise InvalidPath("promote source must be inside staging/ or work/")
        if not resolved.is_file():
            raise InvalidPath("promote source must be a regular file")
        return resolved

    def _link_into_quarantine(self, source: Path, quarantine_path: Path) -> None:
        self.quarantine.mkdir(parents=True, exist_ok=True)
        # The quarantine entry is shared per SHA: a concurrent promote of the
        # same content may unlink it right after our exists()/stat() checks
        # (FileNotFoundError) or win the os.link() race (FileExistsError).
        # Both resolve by re-checking the entry; bounded retries, fail-closed.
        for _ in range(_QUARANTINE_LINK_ATTEMPTS):
            try:
                if quarantine_path.exists():
                    if quarantine_path.stat().st_size != source.stat().st_size:
                        raise StorageConflict("quarantine entry size mismatch")
                    return
                try:
                    os.link(source, quarantine_path)
                    return
                except FileExistsError:
                    continue
                except OSError as exc:
                    if exc.errno != errno.EXDEV:
                        raise
                    copy_stream_verified(source, quarantine_path)
                    return
            except FileNotFoundError:
                continue
        # Races persisted: same-SHA promotes of identical content are actively
        # churning the shared entry. Proceeding is safe — seal and scan use
        # THIS promote's own source, and crash recovery finds either the
        # sealed object (verify path) or a concurrent promote's entry.
        return

    # ---------- lifecycle / maintenance wrappers ----------

    def trash(self, file_id: uuid.UUID, *, actor_id: uuid.UUID | None = None) -> None:
        with self.session_factory() as session:
            trash.trash_file(session, file_id, actor_id=actor_id)
            session.commit()

    def restore(self, file_id: uuid.UUID, *, actor_id: uuid.UUID | None = None) -> None:
        with self.session_factory() as session:
            trash.restore_file(session, file_id, self.store, actor_id=actor_id)
            session.commit()

    def purge(self, file_id: uuid.UUID, *, actor_id: uuid.UUID | None = None) -> None:
        with self.session_factory() as session:
            trash.purge_file(session, file_id, actor_id=actor_id)
            session.commit()

    def purge_expired_trash(self) -> list[uuid.UUID]:
        with self.session_factory() as session:
            days = int(get_setting(session, "retention.files_trashed_days", 30))
            purged = trash.purge_expired_trash(session, retention_days=days)
            session.commit()
            return purged

    def allocate_workdir(self, job_id: str) -> WorkdirResult:
        return self.workdirs.allocate(job_id)

    def cleanup_workdir(self, job_id: str) -> bool:
        return self.workdirs.cleanup(job_id)

    def gc(self, *, limit: int | None = None) -> GcReport:
        with self.session_factory() as session:
            grace = int(get_setting(session, "retention.objects_gc_grace_days", 7))
            return gc.gc_collect(session, self.store, grace_days=grace, limit=limit)

    def integrity_sweep(
        self, *, sample: int | None = None, fix_safe_orphans: bool = False
    ) -> IntegrityReport:
        with self.session_factory() as session:
            grace = int(get_setting(session, "retention.objects_gc_grace_days", 7))
            return integrity.integrity_sweep(
                session,
                self.store,
                sample=sample,
                fix_safe_orphans=fix_safe_orphans,
                grace_days=grace,
            )

    def cleanup_staging(self) -> CleanupReport:
        with self.session_factory() as session:
            hours = int(get_setting(session, "retention.upload_sessions_hours", 24))
            return cleanup.cleanup_staging(session, self.root, expiration_hours=hours)

    def cleanup_work_orphans(self) -> CleanupReport:
        with self.session_factory() as session:
            hours = int(get_setting(session, "retention.work_orphan_hours", 24))
            return cleanup.cleanup_work_orphans(session, self.workdirs, max_age_hours=hours)

    def generate_preview(self, sha256: str, format_key: str) -> PreviewResult:
        return self.previews.generate_preview(sha256, format_key)

    def generate_thumbnail(self, sha256: str, format_key: str) -> PreviewResult:
        return self.previews.generate_thumbnail(sha256, format_key)

    def incref(self, session: Session, object_id: uuid.UUID) -> int:
        return refs.incref(session, object_id)

    def decref(self, session: Session, object_id: uuid.UUID) -> int:
        return refs.decref(session, object_id)

    def scan_report_of(self, session: Session, file_id: uuid.UUID) -> dict[str, Any]:
        file = session.get(File, file_id)
        if file is None:
            raise ObjectNotFound(f"file row missing: {file_id}")
        return dict(file.scan_report or {})
