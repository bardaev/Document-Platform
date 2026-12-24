"""Upload lifecycle driven by tusd hooks (stage 4, D-004/D-005/D-044).

Flow: pre-create (auth + admission + upload_sessions row, UUID returned to
tusd as the upload id) -> post-receive (throttled monotonic offset) ->
pre-finish (SYNCHRONOUS critical handoff: streaming SHA256 + promote into
quarantine + files row + file.scan outbox in one transaction; an error here
fails the client's final PATCH — no false success) -> post-finish (async
idempotent confirmation) / post-terminate (cancel).

The tusd data file stays in staging/uploads until cleanup so HEAD/termination
keep working after finish; promote consumes a same-filesystem handoff
hardlink, never the tusd original. All session mutations lock the session row
and re-check status, serializing hooks against cleanup and each other.
"""

from __future__ import annotations

import fcntl
import json
import logging
import os
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.audit import recorder
from app.auth.service import Principal
from app.core.request_context import get_request_id
from app.core.settings_repo import get_setting
from app.files.models import File, Folder, UploadSession
from app.storage.errors import StorageError
from app.storage.paths import sanitize_name
from app.storage.service import StorageManager
from app.uploads.schemas import (
    TusFileInfoChanges,
    TusHookRequest,
    TusHookResponse,
    TusHTTPResponse,
    UploadStatusResponse,
)

logger = logging.getLogger(__name__)

_ALLOWED_METADATA = ("filename", "folder_id", "filetype")


class UploadNotFound(Exception):
    """Session missing or not owned by the principal (never leak existence)."""


def _error_body(
    status: int, code: str, message: str, details: dict[str, Any] | None = None
) -> TusHTTPResponse:
    body = {
        "error": {
            "code": code,
            "message": message,
            "details": details,
            "request_id": get_request_id(),
        }
    }
    return TusHTTPResponse(
        StatusCode=status,
        Header={"Content-Type": "application/json"},
        Body=json.dumps(body, ensure_ascii=False),
    )


def _reject(
    status: int, code: str, message: str, details: dict[str, Any] | None = None
) -> TusHookResponse:
    return TusHookResponse(
        RejectUpload=True, HTTPResponse=_error_body(status, code, message, details)
    )


def _fail(status: int, code: str, message: str) -> TusHookResponse:
    return TusHookResponse(HTTPResponse=_error_body(status, code, message))


def _session_id(raw: str) -> uuid.UUID | None:
    try:
        return uuid.UUID(raw)
    except (ValueError, AttributeError, TypeError):
        return None


def _lock_user_quota(session: Session, user_id: uuid.UUID) -> None:
    """Serialize quota accounting per user across transactions.

    Transaction-scoped advisory lock (released on commit/rollback/disconnect):
    concurrent pre-create calls for the same user cannot both observe the same
    used-bytes snapshot and over-admit; concurrent finishes of the same user
    cannot both pass the final quota check. Distinct users stay parallel.
    Lock order: upload flock -> session row -> quota advisory -> storage SHA
    advisory (promote) -> object row -> objects flock.
    """
    session.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
        {"key": f"upload-quota:{user_id}"},
    )


class UploadService:
    def __init__(self, storage: StorageManager, *, max_size: int) -> None:
        self.storage = storage
        self.max_size = max_size

    @contextmanager
    def _upload_lock(self, upload_id: uuid.UUID) -> Iterator[None]:
        """Cross-process serialization of finish() for one upload session.

        Held across promote's intermediate commit (a transaction-scoped lock
        would be released there), so a concurrent repeat pre-finish WAITS for
        the first synchronous scan/attach to finish instead of confirming
        early. flock is released automatically on process crash. Lock order:
        upload flock -> session row -> quota advisory -> storage SHA advisory
        -> object row -> objects flock (no path takes them in reverse).
        """
        lock_dir = self.storage.root / "metadata" / "locks"
        lock_dir.mkdir(parents=True, exist_ok=True)
        fd = os.open(lock_dir / f"upload-{upload_id}.lock", os.O_CREAT | os.O_RDWR, 0o640)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    # ---------- admission ----------

    def _quota_used_bytes(
        self, session: Session, user_id: uuid.UUID, *, exclude_upload_id: uuid.UUID | None = None
    ) -> int:
        files = session.execute(
            select(func.coalesce(func.sum(File.size), 0)).where(
                File.owner_id == user_id, File.status != "deleted"
            )
        ).scalar_one()
        active_stmt = select(func.coalesce(func.sum(UploadSession.declared_size), 0)).where(
            UploadSession.user_id == user_id, UploadSession.status == "active"
        )
        if exclude_upload_id is not None:
            active_stmt = active_stmt.where(UploadSession.id != exclude_upload_id)
        active = session.execute(active_stmt).scalar_one()
        return int(files) + int(active)

    def _clamav_available(self, session: Session) -> bool:
        mode = str(get_setting(session, "security.clamav.mode", "required"))
        if mode not in ("on", "required"):
            return True
        scanner = self.storage.clamav_scanner
        ping = getattr(scanner, "ping", None)
        return bool(scanner is not None and callable(ping) and ping())

    def pre_create(
        self, session: Session, req: TusHookRequest, principal: Principal
    ) -> TusHookResponse:
        meta = req.Event.Upload.MetaData
        try:
            filename = sanitize_name(meta.get("filename") or "upload")
        except StorageError:
            return _reject(400, "validation_error", "Invalid upload filename")
        folder_id: uuid.UUID | None = None
        if meta.get("folder_id"):
            folder_id = _session_id(meta["folder_id"])
            if folder_id is None:
                return _reject(400, "validation_error", "Invalid folder_id")
            folder = session.get(Folder, folder_id)
            if (
                folder is None
                or folder.owner_id != principal.user_id
                or folder.trashed_at is not None
            ):
                return _reject(403, "forbidden", "Folder is not available")
        filetype = meta.get("filetype") or None

        # creation-defer-length: the size is unknown until the client declares
        # it on a later PATCH; tusd then reports Size=0 + SizeIsDeferred.
        declared = None if req.Event.Upload.SizeIsDeferred else req.Event.Upload.Size
        if declared is not None and declared < 0:
            return _reject(400, "validation_error", "Invalid upload size")
        if declared is not None and declared > self.max_size:
            return _reject(
                413,
                "payload_too_large",
                "Upload exceeds the maximum allowed size",
                {"max_size_bytes": self.max_size},
            )
        quota = get_setting(session, "quota.user_bytes", None)
        if quota is not None:
            # Atomic admission: the per-user advisory lock serializes concurrent
            # pre-create(s) until this transaction commits the session row, so
            # two requests can never both admit against the same snapshot.
            _lock_user_quota(session, principal.user_id)
            if declared is not None:
                used = self._quota_used_bytes(session, principal.user_id)
                if used + declared > int(quota):
                    session.rollback()
                    return _reject(
                        429,
                        "quota_exceeded",
                        "User storage quota exceeded",
                        {"quota_bytes": int(quota), "used_bytes": used},
                    )
            # creation-defer-length: no reservation is possible yet; the
            # finish hook enforces the quota on the actual size under the same
            # per-user lock (fail-closed, the session never publishes over quota).
        disk_ok, free, required = self.storage.disk_admission()
        if not disk_ok:
            return _reject(
                503,
                "admission_rejected",
                "Insufficient free disk space",
                {"disk_free_bytes": free, "required_bytes": required},
            )
        if not self._clamav_available(session):
            return _reject(
                503, "admission_rejected", "Antivirus scanner is unavailable (fail-closed)"
            )

        ttl_hours = int(get_setting(session, "retention.upload_sessions_hours", 24))
        us = UploadSession(
            id=uuid.uuid4(),
            user_id=principal.user_id,
            file_name=filename,
            declared_size=declared,
            folder_id=folder_id,
            status="active",
            expires_at=datetime.now(UTC) + timedelta(hours=ttl_hours),
        )
        session.add(us)
        recorder.record(
            session,
            actor_type="user",
            actor_id=principal.user_id,
            action="upload.session_created",
            target_type="upload_session",
            target_id=us.id,
            payload={"declared_size": declared, "file_name": filename},
        )
        session.commit()
        normalized = {"filename": filename}
        if folder_id is not None:
            normalized["folder_id"] = str(folder_id)
        if filetype:
            normalized["filetype"] = filetype
        logger.info("upload session created", extra={"upload_id": str(us.id)})
        return TusHookResponse(
            ChangeFileInfo=TusFileInfoChanges(ID=str(us.id), MetaData=normalized)
        )

    # ---------- progress ----------

    def post_receive(self, session: Session, req: TusHookRequest) -> TusHookResponse:
        upload_id = _session_id(req.Event.Upload.ID)
        if upload_id is None:
            return TusHookResponse()
        us = session.execute(
            select(UploadSession).where(UploadSession.id == upload_id).with_for_update()
        ).scalar_one_or_none()
        # Never reactivate a finished/cancelled/expired session; repeated
        # hooks only move the offset forward (tusd throttles via
        # -progress-hooks-interval).
        if us is not None and us.status == "active":
            offset = req.Event.Upload.Offset
            if offset > us.offset:
                us.offset = offset
                session.commit()
        return TusHookResponse()

    # ---------- finish (pre-finish synchronous, post-finish idempotent) ----------

    def finish(self, session: Session, req: TusHookRequest) -> TusHookResponse:
        upload_id = _session_id(req.Event.Upload.ID)
        if upload_id is None:
            return _fail(404, "not_found", "Upload session not found")
        # Serialized per upload across processes: a concurrent repeat finish
        # waits for the first synchronous scan to complete (see _upload_lock).
        with self._upload_lock(upload_id):
            return self._finish_locked(session, upload_id, req)

    def _finish_terminal_or_recover(self, session: Session, us: UploadSession) -> TusHookResponse:
        """Idempotent redelivery: confirm only a TERMINAL file state.

        promote commits the quarantined file row + file.scan before scanning
        (crash-recovery invariant), so a concurrent/retried finish can observe
        us.status=finished with the scan still pending. Confirming success then
        would be a false confirmation: recover the pending file first.
        """
        file = session.get(File, us.file_id) if us.file_id is not None else None
        if file is None:
            return _fail(409, "conflict", "Upload session has no associated file")
        terminal = file.status == "ready" or (
            file.scan_report is not None and file.scan_status != "pending"
        )
        if terminal:
            return TusHookResponse()
        try:
            self.storage.recover_pending_promote(session, file.id)
        except Exception:  # noqa: BLE001 — fail closed: never report success
            session.rollback()
            logger.warning(
                "upload recovery failed", extra={"upload_id": str(us.id), "file_id": str(file.id)}
            )
            return _fail(503, "unavailable", "Upload processing did not complete; retry later")
        session.commit()
        # The interrupted attempt left its handoff link behind; the object is
        # now sealed, so the leftover is safe to drop (cleanup covers the rest).
        (self.storage.staging_uploads / f"{us.id}.handoff").unlink(missing_ok=True)
        return TusHookResponse()

    def _finish_locked(
        self, session: Session, upload_id: uuid.UUID, req: TusHookRequest
    ) -> TusHookResponse:
        us = session.execute(
            select(UploadSession).where(UploadSession.id == upload_id).with_for_update()
        ).scalar_one_or_none()
        if us is None:
            return _fail(404, "not_found", "Upload session not found")
        if us.status == "finished" and us.file_id is not None:
            return self._finish_terminal_or_recover(session, us)
        if us.status != "active":
            return _fail(409, "conflict", "Upload session is not active")

        data_path = self.storage.staging_uploads / str(us.id)
        if not data_path.is_file() or data_path.is_symlink():
            return _fail(409, "conflict", "Upload data is missing")
        actual_size = data_path.stat().st_size
        # creation-defer-length: the final declared size arrives with the
        # finishing request; adopt it before the declared/actual comparison.
        if us.declared_size is None and req.Event.Upload.Size:
            us.declared_size = req.Event.Upload.Size
        if us.declared_size is not None and actual_size != us.declared_size:
            return _fail(409, "conflict", "Uploaded size does not match the declared size")
        if actual_size > self.max_size:
            return _fail(413, "payload_too_large", "Upload exceeds the maximum allowed size")
        # The quota is enforced on the ACTUAL size under the per-user lock:
        # covers deferred-length uploads (no reservation at pre-create) and
        # concurrent finishes of the same user. This session's own reservation
        # is excluded — it is being converted into the file being admitted.
        quota = get_setting(session, "quota.user_bytes", None)
        if quota is not None:
            _lock_user_quota(session, us.user_id)
            used = self._quota_used_bytes(session, us.user_id, exclude_upload_id=us.id)
            if used + actual_size > int(quota):
                session.rollback()
                return _fail(429, "quota_exceeded", "User storage quota exceeded")
        # post-receive is throttled (progress-hooks-interval): fast uploads may
        # never emit it, so the finish hook records the final offset itself.
        us.offset = actual_size

        handoff = self.storage.staging_uploads / f"{us.id}.handoff"
        try:
            handoff.unlink(missing_ok=True)  # leftover of a crashed attempt
            os.link(data_path, handoff)
            self.storage.promote(
                session,
                source=handoff,
                owner_id=us.user_id,
                name=us.file_name,
                folder_id=us.folder_id,
                declared_size=us.declared_size,
                upload_session_id=us.id,
                declared_ext=req.Event.Upload.MetaData.get("filetype"),
                actor_id=us.user_id,
            )
        except IntegrityError:
            session.rollback()
            handoff.unlink(missing_ok=True)
            return _fail(409, "name_conflict", "A file with this name already exists")
        except FileNotFoundError:
            # Data vanished mid-handoff (concurrent terminate/cleanup won).
            session.rollback()
            handoff.unlink(missing_ok=True)
            return _fail(409, "conflict", "Upload data is missing")
        except StorageError as exc:
            session.rollback()
            handoff.unlink(missing_ok=True)
            logger.warning("upload handoff failed", extra={"upload_id": str(us.id)})
            return _fail(409, "conflict", str(exc))
        session.commit()
        recorder.record(
            session,
            actor_type="user",
            actor_id=us.user_id,
            action="upload.finished",
            target_type="upload_session",
            target_id=us.id,
            payload={"file_id": str(us.file_id), "sha256": us.sha256},
        )
        session.commit()
        return TusHookResponse()

    # ---------- termination ----------

    def terminate(self, session: Session, req: TusHookRequest) -> TusHookResponse:
        upload_id = _session_id(req.Event.Upload.ID)
        if upload_id is None:
            return TusHookResponse()
        us = session.execute(
            select(UploadSession).where(UploadSession.id == upload_id).with_for_update()
        ).scalar_one_or_none()
        if us is None:
            return TusHookResponse()
        if us.status == "active":
            us.status = "cancelled"
            recorder.record(
                session,
                actor_type="user",
                actor_id=us.user_id,
                action="upload.cancelled",
                target_type="upload_session",
                target_id=us.id,
            )
            session.commit()
        # Finished sessions keep their published files untouched; tusd has
        # already removed its data/.info files before this hook fires.
        # The .handoff link is owned by finish/promote (it may be scanned
        # right now) — leftover handoffs are cleaned by finish retry/cleanup.
        for suffix in ("", ".info"):
            path = self.storage.staging_uploads / f"{us.id}{suffix}"
            if path.is_file() and not path.is_symlink():
                path.unlink(missing_ok=True)
        return TusHookResponse()

    # ---------- client status ----------

    def status(
        self, session: Session, principal: Principal, upload_id: uuid.UUID
    ) -> UploadStatusResponse:
        us = session.get(UploadSession, upload_id)
        if us is None or (principal.role != "admin" and us.user_id != principal.user_id):
            raise UploadNotFound("Upload session not found")
        scan_status: str | None = None
        if us.file_id is not None:
            file = session.get(File, us.file_id)
            if file is not None:
                scan_status = file.scan_status
        return UploadStatusResponse(
            id=us.id,
            status=us.status,
            offset=us.offset,
            declared_size=us.declared_size,
            file_id=us.file_id,
            scan_status=scan_status,
            sha256=us.sha256,
            created_at=us.created_at,
            expires_at=us.expires_at,
            finished_at=us.finished_at,
        )
