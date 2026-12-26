"""Files read/download domain service (Stage 5.4.1, architecture §11/§14).

Owner-only scope: every query filters owner_id=principal.user_id; admin gets no
implicit cross-owner access (D-049-O1 files:read:any is not implemented).
Release gate is evaluated server-side from the persisted markers before any
storage access or conditional/Range handling.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import re
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

from sqlalchemy import and_, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.audit import recorder
from app.auth.service import Principal
from app.events import outbox
from app.files.models import File, Folder
from app.files.schemas import FileListResponse, FileMetadata, FileUpdateRequest
from app.storage import trash as trash_ops
from app.storage.errors import InvalidPath, ObjectNotFound, StorageGone
from app.storage.locking import lock_folder_tree
from app.storage.objects import ObjectStore
from app.storage.paths import sanitize_name
from app.storage.service import StorageManager

MAX_CURSOR_LEN = 512
ALLOWED_SORTS = {"name", "size", "created_at", "updated_at"}
ALLOWED_STATUSES = {"ready", "trashed", "quarantined"}
_PREVIEWABLE_FORMATS = {"pdf", "png", "jpeg", "gif", "tiff", "webp", "bmp", "text"}
_MIME_TO_FORMAT = {
    "application/pdf": "pdf",
    "image/png": "png",
    "image/jpeg": "jpeg",
    "image/gif": "gif",
    "image/tiff": "tiff",
    "image/webp": "webp",
    "image/bmp": "bmp",
    "text/plain": "text",
}
_RANGE_RE = re.compile(r"^[0-9]+$")


class FilesError(Exception):
    def __init__(
        self,
        status: int,
        code: str,
        message: str,
        *,
        details: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        retry_after: int | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.details = details
        self.headers = headers or {}
        self.retry_after = retry_after


def release_allowed(file: File) -> bool:
    return file.infected_at is None and file.scan_history_verified is True


def _preview_format(file: File) -> str | None:
    report = file.scan_report
    if isinstance(report, dict):
        raw = report.get("format_key")
        if isinstance(raw, str) and raw:
            return raw.lower()
    return _MIME_TO_FORMAT.get(str(file.mime_type).lower())


def file_metadata(file: File) -> FileMetadata:
    preview_available = (
        str(file.status) == "ready"
        and release_allowed(file)
        and _preview_format(file) in _PREVIEWABLE_FORMATS
    )
    return FileMetadata(
        id=file.id,
        name=file.name,
        size=int(file.size),
        sha256=str(file.sha256).strip(),
        mime_type=file.mime_type,
        status=str(file.status),
        scan_status=str(file.scan_status),
        folder_id=file.folder_id,
        created_at=file.created_at,
        origin_job_id=file.origin_job_id,
        preview_available=preview_available,
    )


def _parse_uuid(value: str, *, field: str) -> uuid.UUID:
    try:
        return uuid.UUID(value)
    except (ValueError, AttributeError, TypeError):
        raise FilesError(
            400, "validation_error", f"Invalid {field}", details={"field": field}
        ) from None


def _validate_owner_param(principal: Principal, owner_id: str | None) -> uuid.UUID:
    if owner_id is None:
        return principal.user_id
    target = _parse_uuid(owner_id, field="owner_id")
    # D-049-O1 (files:read:any) is proposed/open and not granted to anyone:
    # explicit own owner_id is allowed, any other owner (including admin) is 403.
    if target != principal.user_id:
        raise FilesError(403, "forbidden", "Cross-owner read is not permitted")
    return target


def _validate_status(status: str | None, principal: Principal) -> str:
    value = "ready" if status is None else status
    if value not in ALLOWED_STATUSES:
        raise FilesError(400, "validation_error", "Invalid status", details={"field": "status"})
    if value == "quarantined" and principal.role != "admin":
        raise FilesError(403, "forbidden", "Quarantine listing requires admin")
    return value


def _validate_limit(limit: int | str | None) -> int:
    if limit is None:
        return 50
    if isinstance(limit, str):
        if not limit.isascii() or not limit.isdigit():
            raise FilesError(400, "validation_error", "invalid limit", details={"field": "limit"})
        limit = int(limit)
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 200:
        raise FilesError(400, "validation_error", "invalid limit", details={"field": "limit"})
    return limit


def _validate_q(q: str | None) -> str | None:
    if q is None:
        return None
    cleaned = q.strip()
    if not 1 <= len(cleaned) <= 255:
        raise FilesError(400, "validation_error", "Invalid q", details={"field": "q"})
    return cleaned


def _validate_mime(mime: str | None) -> str | None:
    if mime is None:
        return None
    if not isinstance(mime, str) or not 1 <= len(mime) <= 255:
        raise FilesError(400, "validation_error", "Invalid mime", details={"field": "mime"})
    return mime


def _normalize_sort(sort: str | None) -> tuple[str, bool, str]:
    spec = sort if sort is not None else "-created_at"
    if not spec or spec == "-":
        raise FilesError(400, "validation_error", "Invalid sort", details={"field": "sort"})
    descending = spec.startswith("-")
    field = spec[1:] if descending else spec
    if field not in ALLOWED_SORTS:
        raise FilesError(400, "validation_error", "Invalid sort", details={"field": "sort"})
    return field, descending, ("-" if descending else "") + field


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _cursor_scope(
    owner_id: uuid.UUID,
    folder_key: str | None,
    status: str,
    mime: str | None,
    q: str | None,
) -> str:
    raw = json.dumps(
        {
            "owner": str(owner_id),
            "folder": folder_key,
            "status": status,
            "mime": mime,
            "q": q,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _cursor_value(field: str, file: File) -> Any:
    if field == "name":
        return file.name
    if field == "size":
        return int(file.size)
    if field == "created_at":
        return file.created_at.isoformat()
    return file.updated_at.isoformat()


def _encode_cursor(sort_spec: str, value: Any, file_id: uuid.UUID, scope: str) -> str:
    payload = {
        "v": 1,
        "sort": sort_spec,
        "value": value,
        "id": str(file_id),
        "scope": scope,
    }
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _decode_cursor(cursor: str, *, sort_spec: str, scope: str, field: str) -> tuple[Any, uuid.UUID]:
    if not isinstance(cursor, str) or not cursor or len(cursor) > MAX_CURSOR_LEN:
        raise FilesError(400, "validation_error", "Invalid cursor", details={"field": "cursor"})
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        raw = base64.b64decode(padded.encode("ascii"), altchars=b"-_", validate=True)
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("cursor is not an object")
        if data.get("v") != 1 or isinstance(data.get("v"), bool):
            raise ValueError("bad cursor version")
        if data.get("sort") != sort_spec or data.get("scope") != scope:
            raise ValueError("cursor scope/sort mismatch")
        cursor_id = uuid.UUID(str(data["id"]))
        raw_value = data["value"]
        if field == "name":
            if not isinstance(raw_value, str):
                raise ValueError("bad name cursor")
            value: Any = raw_value
        elif field == "size":
            if not isinstance(raw_value, int) or isinstance(raw_value, bool):
                raise ValueError("bad size cursor")
            value = raw_value
        else:
            parsed = datetime.fromisoformat(str(raw_value))
            if parsed.tzinfo is None:
                raise ValueError("naive cursor timestamp")
            value = parsed
    except (ValueError, KeyError, TypeError, binascii.Error, json.JSONDecodeError):
        raise FilesError(
            400, "validation_error", "Invalid cursor", details={"field": "cursor"}
        ) from None
    return value, cursor_id


def _resolve_folder_filter(
    session: Session,
    owner_id: uuid.UUID,
    folder_id: str | None,
    status: str,
) -> tuple[uuid.UUID | None, str | None]:
    if folder_id is None:
        return None, None
    if folder_id == "" or folder_id.lower() == "null":
        raise FilesError(
            400, "validation_error", "Invalid folder_id", details={"field": "folder_id"}
        )
    if folder_id == "root":
        return None, "root"
    folder_uuid = _parse_uuid(folder_id, field="folder_id")
    folder = session.get(Folder, folder_uuid)
    if folder is None or folder.owner_id != owner_id:
        raise FilesError(404, "not_found", "Folder not found")
    if status in ("ready", "quarantined") and folder.trashed_at is not None:
        raise FilesError(404, "not_found", "Folder not found")
    return folder_uuid, str(folder_uuid)


def list_files(
    session: Session,
    principal: Principal,
    *,
    folder_id: str | None = None,
    status: str | None = None,
    q: str | None = None,
    mime: str | None = None,
    sort: str | None = None,
    cursor: str | None = None,
    limit: int | str | None = None,
    owner_id: str | None = None,
) -> FileListResponse:
    owner = _validate_owner_param(principal, owner_id)
    status_value = _validate_status(status, principal)
    limit_value = _validate_limit(limit)
    q_value = _validate_q(q)
    mime_value = _validate_mime(mime)
    field, descending, sort_spec = _normalize_sort(sort)
    folder_uuid, folder_key = _resolve_folder_filter(session, owner, folder_id, status_value)
    scope = _cursor_scope(owner, folder_key, status_value, mime_value, q_value)

    stmt = select(File).where(File.owner_id == owner, File.status == status_value)
    if folder_id == "root":
        stmt = stmt.where(File.folder_id.is_(None))
    elif folder_uuid is not None:
        stmt = stmt.where(File.folder_id == folder_uuid)
    if q_value is not None:
        pattern = f"%{_escape_like(q_value)}%"
        stmt = stmt.where(File.name.ilike(pattern, escape="\\"))
    if mime_value is not None:
        stmt = stmt.where(File.mime_type == mime_value)

    if cursor is not None:
        value, cursor_id = _decode_cursor(cursor, sort_spec=sort_spec, scope=scope, field=field)
        column = {
            "name": File.name,
            "size": File.size,
            "created_at": File.created_at,
            "updated_at": File.updated_at,
        }[field]
        if descending:
            stmt = stmt.where(or_(column < value, and_(column == value, File.id < cursor_id)))
        else:
            stmt = stmt.where(or_(column > value, and_(column == value, File.id > cursor_id)))

    column = {
        "name": File.name,
        "size": File.size,
        "created_at": File.created_at,
        "updated_at": File.updated_at,
    }[field]
    if descending:
        stmt = stmt.order_by(column.desc(), File.id.desc())
    else:
        stmt = stmt.order_by(column.asc(), File.id.asc())
    stmt = stmt.limit(limit_value + 1)
    rows = list(session.execute(stmt).scalars().all())
    next_cursor: str | None = None
    if len(rows) > limit_value:
        rows = rows[:limit_value]
        last = rows[-1]
        next_cursor = _encode_cursor(sort_spec, _cursor_value(field, last), last.id, scope)
    return FileListResponse(
        items=[file_metadata(row) for row in rows],
        next_cursor=next_cursor,
    )


def get_file_metadata(session: Session, principal: Principal, file_id: str) -> FileMetadata:
    file_uuid = _parse_uuid(file_id, field="file_id")
    file = session.get(File, file_uuid)
    if file is None or file.owner_id != principal.user_id:
        raise FilesError(404, "not_found", "File not found")
    if file.status == "deleted":
        raise FilesError(410, "gone", "File is deleted")
    if file.status == "staged":
        raise FilesError(404, "not_found", "File not found")
    return file_metadata(file)


@dataclass(frozen=True)
class DownloadResolution:
    file_id: uuid.UUID
    name: str
    size: int
    sha256: str
    mime_type: str
    etag: str
    status_code: int
    start: int
    end_exclusive: int
    partial: bool
    not_modified: bool
    headers: dict[str, str]
    range_payload: dict[str, int] | None
    bytes_expected: int


def _content_disposition(name: str) -> str:
    fallback = "".join(ch if 32 <= ord(ch) < 127 and ch not in '"\\/' else "_" for ch in name)
    if not fallback:
        fallback = "download"
    encoded = quote(name, safe="")
    return f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{encoded}"


def _if_none_match(value: str | None, etag: str) -> bool:
    if value is None:
        return False
    for token in value.split(","):
        candidate = token.strip()
        if candidate == "*":
            return True
        if candidate.startswith("W/"):
            candidate = candidate[2:].strip()
        if candidate == etag:
            return True
    return False


def _parse_range(header: str, size: int) -> tuple[int, int]:
    raw = header.strip()
    if not raw.lower().startswith("bytes=") or "," in raw:
        raise _range_error(size)
    spec = raw[6:].strip()
    if "-" not in spec:
        raise _range_error(size)
    start_s, end_s = spec.split("-", 1)
    start_s = start_s.strip()
    end_s = end_s.strip()
    if not start_s and not end_s:
        raise _range_error(size)
    try:
        if not start_s:
            if not _RANGE_RE.fullmatch(end_s):
                raise ValueError
            suffix = int(end_s)
            if suffix <= 0 or size == 0:
                raise ValueError
            start = max(0, size - suffix)
            end = size - 1
        else:
            if not _RANGE_RE.fullmatch(start_s):
                raise ValueError
            start = int(start_s)
            if start >= size:
                raise ValueError
            if not end_s:
                end = size - 1
            else:
                if not _RANGE_RE.fullmatch(end_s):
                    raise ValueError
                end = int(end_s)
                if end < start:
                    raise ValueError
                end = min(end, size - 1)
    except ValueError:
        raise _range_error(size) from None
    return start, end


def _range_error(size: int) -> FilesError:
    return FilesError(
        416,
        "range_not_satisfiable",
        "Range not satisfiable",
        details={"size": size},
        headers={
            "Content-Range": f"bytes */{size}",
            "Accept-Ranges": "bytes",
        },
    )


def _download_headers(
    *,
    name: str,
    mime_type: str,
    etag: str,
    status_code: int,
    size: int,
    start: int,
    end_exclusive: int,
    partial: bool,
) -> dict[str, str]:
    headers = {
        "ETag": etag,
        "Accept-Ranges": "bytes",
        "Content-Type": mime_type or "application/octet-stream",
        "Content-Disposition": _content_disposition(name),
        "X-Content-Type-Options": "nosniff",
    }
    if status_code == 304:
        return headers
    if partial:
        headers["Content-Range"] = f"bytes {start}-{end_exclusive - 1}/{size}"
    headers["Content-Length"] = str(end_exclusive - start)
    return headers


def prepare_download(
    session: Session,
    storage: StorageManager,
    principal: Principal,
    file_id: str,
    *,
    method: str,
    range_header: str | None,
    if_range: str | None,
    if_none_match: str | None,
) -> DownloadResolution:
    file_uuid = _parse_uuid(file_id, field="file_id")
    file = session.get(File, file_uuid)
    if file is None or file.owner_id != principal.user_id:
        raise FilesError(404, "not_found", "File not found")

    status = str(file.status)
    if status == "deleted":
        raise FilesError(410, "gone", "File is deleted")
    if status in ("trashed", "staged"):
        raise FilesError(409, "conflict", "File is not available for download")
    if status == "quarantined":
        raise FilesError(403, "scan_blocked", "File is quarantined")
    if status != "ready":
        raise FilesError(409, "conflict", "File is not available for download")

    # Release gate BEFORE object/Range/conditional/audit/limiter access.
    if file.infected_at is not None or file.scan_history_verified is not True:
        reason = "ever_infected" if file.infected_at is not None else "legacy_unverified"
        raise FilesError(
            409,
            "release_blocked",
            "File is release-blocked",
            details={"reason": reason},
        )

    sha = str(file.sha256).strip()
    if file.object_id is None or not storage.store.exists(sha):
        raise FilesError(410, "gone", "File object is not available")
    size = int(file.size)
    etag = f'"{sha}"'
    mime_type = file.mime_type
    name = file.name

    if _if_none_match(if_none_match, etag):
        headers = _download_headers(
            name=name,
            mime_type=mime_type,
            etag=etag,
            status_code=304,
            size=size,
            start=0,
            end_exclusive=0,
            partial=False,
        )
        return DownloadResolution(
            file_id=file.id,
            name=name,
            size=size,
            sha256=sha,
            mime_type=mime_type,
            etag=etag,
            status_code=304,
            start=0,
            end_exclusive=0,
            partial=False,
            not_modified=True,
            headers=headers,
            range_payload=None,
            bytes_expected=0,
        )

    if method == "HEAD":
        # HEAD ignores Range/If-Range, returns full representation headers.
        headers = _download_headers(
            name=name,
            mime_type=mime_type,
            etag=etag,
            status_code=200,
            size=size,
            start=0,
            end_exclusive=size,
            partial=False,
        )
        return DownloadResolution(
            file_id=file.id,
            name=name,
            size=size,
            sha256=sha,
            mime_type=mime_type,
            etag=etag,
            status_code=200,
            start=0,
            end_exclusive=size,
            partial=False,
            not_modified=False,
            headers=headers,
            range_payload=None,
            bytes_expected=size,
        )

    partial = False
    start = 0
    end_exclusive = size
    range_payload: dict[str, int] | None = None
    honor_range = range_header is not None and not (
        if_range is not None and if_range.strip() != etag
    )
    if honor_range and range_header is not None:
        start, end = _parse_range(range_header, size)
        end_exclusive = end + 1
        partial = True
        range_payload = {"start": start, "end": end}

    status_code = 206 if partial else 200
    headers = _download_headers(
        name=name,
        mime_type=mime_type,
        etag=etag,
        status_code=status_code,
        size=size,
        start=start,
        end_exclusive=end_exclusive,
        partial=partial,
    )
    return DownloadResolution(
        file_id=file.id,
        name=name,
        size=size,
        sha256=sha,
        mime_type=mime_type,
        etag=etag,
        status_code=status_code,
        start=start,
        end_exclusive=end_exclusive,
        partial=partial,
        not_modified=False,
        headers=headers,
        range_payload=range_payload,
        bytes_expected=end_exclusive - start,
    )


def _load_owned_folder_columns(
    session: Session, file_uuid: uuid.UUID, owner_id: uuid.UUID
) -> tuple[uuid.UUID, uuid.UUID | None] | None:
    row = session.execute(
        select(File.id, File.folder_id).where(File.id == file_uuid, File.owner_id == owner_id)
    ).one_or_none()
    if row is None:
        return None
    return row[0], row[1]


def _lock_owned_file(session: Session, file_uuid: uuid.UUID, owner_id: uuid.UUID) -> File:
    file = session.execute(
        select(File).where(File.id == file_uuid, File.owner_id == owner_id).with_for_update()
    ).scalar_one_or_none()
    if file is None:
        raise FilesError(404, "not_found", "File not found")
    return file


def _lock_folders_ordered(session: Session, folder_ids: set[uuid.UUID]) -> dict[uuid.UUID, Folder]:
    if not folder_ids:
        return {}
    rows = (
        session.execute(
            select(Folder)
            .where(Folder.id.in_(sorted(folder_ids, key=str)))
            .order_by(Folder.id)
            .with_for_update()
        )
        .scalars()
        .all()
    )
    return {folder.id: folder for folder in rows}


def _is_active_folder(folder: Folder | None) -> bool:
    return (
        folder is not None
        and folder.trashed_at is None
        and getattr(folder, "deleted_at", None) is None
    )


def patch_owned_file(
    session: Session,
    principal: Principal,
    file_id: str,
    payload: FileUpdateRequest,
    *,
    request_id: uuid.UUID | None = None,
    ip: str | None = None,
    user_agent: str | None = None,
) -> FileMetadata:
    file_uuid = _parse_uuid(file_id, field="file_id")
    name_provided = "name" in payload.model_fields_set
    folder_provided = "folder_id" in payload.model_fields_set
    if not name_provided and not folder_provided:
        raise FilesError(400, "validation_error", "No fields to update", details={"field": "body"})
    sanitized_name: str | None = None
    if name_provided:
        if payload.name is None:
            raise FilesError(400, "validation_error", "Invalid name", details={"field": "name"})
        try:
            sanitized_name = sanitize_name(payload.name)
        except InvalidPath:
            raise FilesError(
                400, "validation_error", "Invalid name", details={"field": "name"}
            ) from None

    lock_folder_tree(session, principal.user_id)
    loaded = _load_owned_folder_columns(session, file_uuid, principal.user_id)
    if loaded is None:
        raise FilesError(404, "not_found", "File not found")
    _file_id, source_folder_id = loaded
    target_folder_id = payload.folder_id if folder_provided else source_folder_id
    folder_ids = {
        fid
        for fid in (
            source_folder_id,
            target_folder_id if folder_provided else None,
        )
        if fid is not None
    }
    locked_folders = _lock_folders_ordered(session, folder_ids)
    if folder_provided and target_folder_id is not None:
        target_folder = locked_folders.get(target_folder_id)
        if (
            target_folder is None
            or target_folder.owner_id != principal.user_id
            or not _is_active_folder(target_folder)
        ):
            raise FilesError(404, "not_found", "Folder not found")

    file = _lock_owned_file(session, file_uuid, principal.user_id)
    if file.status == "deleted":
        raise FilesError(410, "gone", "File is deleted")
    if file.status != "ready":
        raise FilesError(409, "conflict", "File is not in ready status")
    if file.folder_id != source_folder_id:
        raise FilesError(409, "conflict", "File folder changed concurrently")

    target_name = sanitized_name if name_provided and sanitized_name is not None else file.name
    rename_changed = name_provided and target_name != file.name
    move_changed = folder_provided and target_folder_id != file.folder_id
    if not rename_changed and not move_changed:
        return file_metadata(file)

    if trash_ops.ready_name_conflict(
        session,
        owner_id=file.owner_id,
        folder_id=target_folder_id,
        name=target_name,
        exclude_file_id=file.id,
    ):
        raise FilesError(409, "name_conflict", "File name already exists in target folder")

    now = datetime.now(UTC)
    if rename_changed:
        file.name = target_name
    if move_changed:
        file.folder_id = target_folder_id
    file.updated_at = now
    try:
        session.flush()
    except IntegrityError as exc:
        if "ux_files_ready_name" in str(exc) or "ux_files_ready_name" in str(
            getattr(exc, "orig", "")
        ):
            raise FilesError(
                409, "name_conflict", "File name already exists in target folder"
            ) from None
        raise

    if rename_changed:
        outbox.emit(
            session,
            type="file.updated",
            aggregate_type="file",
            aggregate_id=file.id,
            user_id=file.owner_id,
            payload={"changed_fields": ["name"], "name": file.name},
        )
        recorder.record(
            session,
            actor_type="user",
            actor_id=principal.user_id,
            action="file.rename",
            target_type="file",
            target_id=file.id,
            payload={"changed_fields": ["name"], "name": file.name},
            request_id=request_id,
            ip=ip,
            user_agent=user_agent,
        )
    if move_changed:
        folder_value = str(file.folder_id) if file.folder_id is not None else None
        outbox.emit(
            session,
            type="file.moved",
            aggregate_type="file",
            aggregate_id=file.id,
            user_id=file.owner_id,
            payload={"changed_fields": ["folder_id"], "folder_id": folder_value},
        )
        recorder.record(
            session,
            actor_type="user",
            actor_id=principal.user_id,
            action="file.move",
            target_type="file",
            target_id=file.id,
            payload={"changed_fields": ["folder_id"], "folder_id": folder_value},
            request_id=request_id,
            ip=ip,
            user_agent=user_agent,
        )
    return file_metadata(file)


def trash_owned_file(
    session: Session,
    principal: Principal,
    file_id: str,
    *,
    request_id: uuid.UUID | None = None,
    ip: str | None = None,
    user_agent: str | None = None,
) -> FileMetadata:
    file_uuid = _parse_uuid(file_id, field="file_id")
    lock_folder_tree(session, principal.user_id)
    file = _lock_owned_file(session, file_uuid, principal.user_id)
    if file.status == "deleted":
        raise FilesError(410, "gone", "File is deleted")
    if file.status == "trashed":
        return file_metadata(file)
    if file.status != "ready":
        raise FilesError(409, "conflict", "File is not in ready status")
    now = datetime.now(UTC)
    trash_ops.apply_file_trashed(
        session,
        file,
        actor_id=principal.user_id,
        now=now,
        request_id=request_id,
        ip=ip,
        user_agent=user_agent,
    )
    session.flush()
    return file_metadata(file)


def restore_block_reason(file: File) -> str | None:
    if file.infected_at is not None:
        return "ever_infected"
    if file.scan_history_verified is not True:
        return "legacy_unverified"
    return None


def validate_restore_parent(parent: Folder | None, *, owner_id: uuid.UUID | None = None) -> None:
    if parent is None:
        raise FilesError(410, "gone", "Parent folder is gone")
    if owner_id is not None and parent.owner_id != owner_id:
        raise FilesError(404, "not_found", "Parent folder not found")
    if getattr(parent, "deleted_at", None) is not None:
        raise FilesError(410, "gone", "Parent folder is gone")
    if parent.trashed_at is not None:
        raise FilesError(
            409,
            "conflict",
            "Parent folder is trashed",
            details={"reason": "parent_trashed"},
        )


def restore_owned_file(
    session: Session,
    principal: Principal,
    file_id: str,
    store: ObjectStore,
    *,
    request_id: uuid.UUID | None = None,
    ip: str | None = None,
    user_agent: str | None = None,
) -> FileMetadata:
    file_uuid = _parse_uuid(file_id, field="file_id")
    lock_folder_tree(session, principal.user_id)
    loaded = _load_owned_folder_columns(session, file_uuid, principal.user_id)
    if loaded is None:
        raise FilesError(404, "not_found", "File not found")
    _file_id, folder_id = loaded
    parent: Folder | None = None
    if folder_id is not None:
        parent = session.execute(
            select(Folder).where(Folder.id == folder_id).with_for_update()
        ).scalar_one_or_none()
    file = _lock_owned_file(session, file_uuid, principal.user_id)
    if file.status == "deleted":
        raise FilesError(410, "gone", "File is deleted")
    if file.status == "ready":
        return file_metadata(file)
    if file.status != "trashed":
        raise FilesError(409, "conflict", "File is not in trash")
    if file.folder_id != folder_id:
        raise FilesError(409, "conflict", "File folder changed concurrently")

    reason = restore_block_reason(file)
    if reason is not None:
        raise FilesError(
            409,
            "release_blocked",
            "File is release-blocked",
            details={"reason": reason},
        )
    if folder_id is not None:
        validate_restore_parent(parent, owner_id=principal.user_id)
    try:
        trash_ops.require_restore_object(session, file, store)
    except StorageGone:
        raise FilesError(410, "gone", "File object is not available") from None
    if trash_ops.ready_name_conflict(
        session,
        owner_id=file.owner_id,
        folder_id=file.folder_id,
        name=file.name,
        exclude_file_id=file.id,
    ):
        raise FilesError(409, "name_conflict", "File name already exists in target folder")

    now = datetime.now(UTC)
    trash_ops.apply_file_restored(
        session,
        file,
        actor_id=principal.user_id,
        now=now,
        request_id=request_id,
        ip=ip,
        user_agent=user_agent,
    )
    try:
        session.flush()
    except IntegrityError as exc:
        if "ux_files_ready_name" in str(exc) or "ux_files_ready_name" in str(
            getattr(exc, "orig", "")
        ):
            raise FilesError(
                409, "name_conflict", "File name already exists in target folder"
            ) from None
        raise
    return file_metadata(file)


def purge_owned_file(
    session: Session,
    principal: Principal,
    file_id: str,
    *,
    request_id: uuid.UUID | None = None,
    ip: str | None = None,
    user_agent: str | None = None,
) -> None:
    file_uuid = _parse_uuid(file_id, field="file_id")
    lock_folder_tree(session, principal.user_id)
    file = _lock_owned_file(session, file_uuid, principal.user_id)
    if file.status == "deleted":
        return
    if file.status != "trashed":
        raise FilesError(409, "conflict", "File is not in trash")
    now = datetime.now(UTC)
    try:
        trash_ops.apply_file_purged(
            session,
            file,
            actor_id=principal.user_id,
            basis="explicit",
            now=now,
            request_id=request_id,
            ip=ip,
            user_agent=user_agent,
        )
    except ObjectNotFound:
        raise FilesError(410, "gone", "File object is not available") from None
    session.flush()
