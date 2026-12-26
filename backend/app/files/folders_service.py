"""Folders CRUD/tree/cycle service (Stage 5.4.3, architecture §8/§12).

Every transaction takes the per-owner F advisory lock before reading or
changing the folder tree. Folder mutations lock the relevant folders ordered
by id (FOR UPDATE) before the recursive cycle check, so concurrent API moves
serialize and cannot form a cycle or deadlock. The DB trigger is defense in
depth for direct SQL writers.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import and_, func, or_, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.audit import recorder
from app.auth.service import Principal
from app.events import outbox
from app.files.folders_schemas import (
    FolderCounts,
    FolderCountsDirect,
    FolderCreateRequest,
    FolderDetail,
    FolderListResponse,
    FolderSummary,
    FolderTreeNode,
    FolderTreeResponse,
    FolderUpdateRequest,
)
from app.files.models import File, Folder
from app.files.service import (
    FilesError,
    _decode_cursor,
    _encode_cursor,
    _escape_like,
    _lock_folders_ordered,
    _parse_uuid,
    _validate_limit,
    _validate_owner_param,
    _validate_q,
)
from app.storage.errors import InvalidPath
from app.storage.locking import lock_folder_tree
from app.storage.paths import sanitize_name

_FOLDER_STATUSES = {"active", "trashed"}
_FOLDER_SORTS = {"name", "created_at", "updated_at"}

# Compatibility tree=1 snapshot limits (API_SPECIFICATION.md §4.4): root depth
# is 1. Both bounds are inclusive; exceeding either is 413 tree_too_large and
# is checked with SQL aggregates before loading rows into memory.
MAX_TREE_NODES = 1000
MAX_TREE_DEPTH = 32


def _sanitize_folder_name(name: str) -> str:
    try:
        return sanitize_name(name)
    except InvalidPath:
        raise FilesError(
            400, "validation_error", "Invalid name", details={"field": "name"}
        ) from None


def _validate_folder_status(status: str | None) -> str:
    value = "active" if status is None else status
    if value not in _FOLDER_STATUSES:
        raise FilesError(400, "validation_error", "Invalid status", details={"field": "status"})
    return value


def _normalize_folder_sort(sort: str | None) -> tuple[str, bool, str]:
    spec = sort if sort is not None else "name"
    if not spec or spec == "-":
        raise FilesError(400, "validation_error", "Invalid sort", details={"field": "sort"})
    descending = spec.startswith("-")
    field = spec[1:] if descending else spec
    if field not in _FOLDER_SORTS:
        raise FilesError(400, "validation_error", "Invalid sort", details={"field": "sort"})
    return field, descending, ("-" if descending else "") + field


def _folder_cursor_scope(owner_id: uuid.UUID, parent_key: str, status: str, q: str | None) -> str:
    raw = json.dumps(
        {
            "owner": str(owner_id),
            "parent": parent_key,
            "status": status,
            "q": q,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _folder_cursor_value(field: str, folder: Folder) -> Any:
    if field == "name":
        return folder.name
    if field == "created_at":
        return folder.created_at.isoformat()
    return folder.updated_at.isoformat()


def _folder_summary(folder: Folder) -> FolderSummary:
    return FolderSummary(
        id=folder.id,
        owner_id=folder.owner_id,
        parent_id=folder.parent_id,
        name=folder.name,
        created_at=folder.created_at,
        updated_at=folder.updated_at,
        trashed_at=folder.trashed_at,
    )


def _count_scalar(session: Session, stmt: Any) -> int:
    return int(session.execute(stmt).scalar_one())


def _folder_detail(session: Session, folder: Folder) -> FolderDetail:
    active_files = _count_scalar(
        session,
        select(func.count())
        .select_from(File)
        .where(
            File.owner_id == folder.owner_id,
            File.folder_id == folder.id,
            File.status == "ready",
        ),
    )
    active_folders = _count_scalar(
        session,
        select(func.count())
        .select_from(Folder)
        .where(
            Folder.owner_id == folder.owner_id,
            Folder.parent_id == folder.id,
            Folder.trashed_at.is_(None),
            Folder.deleted_at.is_(None),
        ),
    )
    trash_files = _count_scalar(
        session,
        select(func.count())
        .select_from(File)
        .where(
            File.owner_id == folder.owner_id,
            File.folder_id == folder.id,
            File.status == "trashed",
        ),
    )
    trash_folders = _count_scalar(
        session,
        select(func.count())
        .select_from(Folder)
        .where(
            Folder.owner_id == folder.owner_id,
            Folder.parent_id == folder.id,
            Folder.trashed_at.is_not(None),
            Folder.deleted_at.is_(None),
        ),
    )
    return FolderDetail(
        **_folder_summary(folder).model_dump(),
        counts=FolderCounts(
            active=FolderCountsDirect(files_direct=active_files, folders_direct=active_folders),
            trash=FolderCountsDirect(files_direct=trash_files, folders_direct=trash_folders),
        ),
    )


def _is_active(folder: Folder | None) -> bool:
    return folder is not None and folder.trashed_at is None and folder.deleted_at is None


def _folder_name_conflict(
    session: Session,
    *,
    owner_id: uuid.UUID,
    parent_id: uuid.UUID | None,
    name: str,
    exclude_id: uuid.UUID | None = None,
) -> bool:
    stmt = select(Folder.id).where(
        Folder.owner_id == owner_id,
        Folder.name == name,
        Folder.trashed_at.is_(None),
        Folder.deleted_at.is_(None),
    )
    if parent_id is None:
        stmt = stmt.where(Folder.parent_id.is_(None))
    else:
        stmt = stmt.where(Folder.parent_id == parent_id)
    if exclude_id is not None:
        stmt = stmt.where(Folder.id != exclude_id)
    return session.execute(stmt.limit(1)).scalar_one_or_none() is not None


def _resolve_parent_filter(
    session: Session,
    owner_id: uuid.UUID,
    parent_id: str | None,
    status: str,
) -> tuple[str, uuid.UUID | None, str]:
    """Return (mode, parent_uuid, cursor_parent_key)."""
    if parent_id is None:
        if status == "active":
            return "root", None, "root"
        return "all", None, "all"
    if parent_id == "" or parent_id.lower() == "null":
        raise FilesError(
            400, "validation_error", "Invalid parent_id", details={"field": "parent_id"}
        )
    if parent_id == "root":
        return "root", None, "root"
    folder_uuid = _parse_uuid(parent_id, field="parent_id")
    folder = session.get(Folder, folder_uuid)
    if folder is None or folder.owner_id != owner_id or folder.deleted_at is not None:
        raise FilesError(404, "not_found", "Folder not found")
    if status == "active" and folder.trashed_at is not None:
        raise FilesError(404, "not_found", "Folder not found")
    return "folder", folder_uuid, str(folder_uuid)


def _build_tree(folders: list[Folder], sort_field: str, descending: bool) -> list[FolderTreeNode]:
    ordered = sorted(
        folders,
        key=lambda f: (getattr(f, sort_field), f.id),
        reverse=descending,
    )
    nodes: dict[uuid.UUID, FolderTreeNode] = {}
    for folder in ordered:
        summary = _folder_summary(folder)
        nodes[folder.id] = FolderTreeNode(**summary.model_dump(), children=[])
    roots: list[FolderTreeNode] = []
    for folder in ordered:
        node = nodes[folder.id]
        if folder.parent_id is None:
            roots.append(node)
        elif folder.parent_id in nodes:
            nodes[folder.parent_id].children.append(node)
    return roots


def _tree_too_large() -> FilesError:
    return FilesError(
        413,
        "tree_too_large",
        (
            "Folder tree exceeds the maximum allowed size "
            f"({MAX_TREE_NODES} nodes, depth {MAX_TREE_DEPTH})"
        ),
        details={"max_nodes": MAX_TREE_NODES, "max_depth": MAX_TREE_DEPTH},
    )


def _enforce_tree_limits(session: Session, owner_id: uuid.UUID) -> None:
    node_count = int(
        session.execute(
            select(func.count())
            .select_from(Folder)
            .where(
                Folder.owner_id == owner_id,
                Folder.trashed_at.is_(None),
                Folder.deleted_at.is_(None),
            )
        ).scalar_one()
    )
    if node_count > MAX_TREE_NODES:
        raise _tree_too_large()
    max_depth = int(
        session.execute(
            text(
                """
                WITH RECURSIVE tree(id, depth) AS (
                    SELECT id, 1 FROM folders
                    WHERE owner_id = :owner
                      AND parent_id IS NULL
                      AND trashed_at IS NULL
                      AND deleted_at IS NULL
                    UNION ALL
                    SELECT f.id, t.depth + 1
                    FROM folders f
                    JOIN tree t ON f.parent_id = t.id
                    WHERE f.owner_id = :owner
                      AND f.trashed_at IS NULL
                      AND f.deleted_at IS NULL
                      AND t.depth <= :max_depth
                )
                SELECT COALESCE(max(depth), 0) FROM tree
                """
            ),
            {"owner": owner_id, "max_depth": MAX_TREE_DEPTH},
        ).scalar_one()
    )
    if max_depth > MAX_TREE_DEPTH:
        raise _tree_too_large()


def list_folders(
    session: Session,
    principal: Principal,
    *,
    parent_id: str | None = None,
    status: str | None = None,
    q: str | None = None,
    sort: str | None = None,
    cursor: str | None = None,
    limit: str | None = None,
    tree: str | None = None,
    owner_id: str | None = None,
) -> FolderListResponse | FolderTreeResponse:
    owner = _validate_owner_param(principal, owner_id)
    if tree is not None and tree != "1":
        raise FilesError(400, "validation_error", "Invalid tree", details={"field": "tree"})
    status_value = _validate_folder_status(status)
    if tree == "1":
        if parent_id is not None:
            raise FilesError(
                400,
                "validation_error",
                "tree=1 cannot be combined with parent_id",
                details={"field": "parent_id"},
            )
        if status_value == "trashed":
            raise FilesError(
                400,
                "validation_error",
                "tree=1 cannot be combined with status=trashed",
                details={"field": "status"},
            )
        if q is not None:
            raise FilesError(
                400,
                "validation_error",
                "tree=1 cannot be combined with q",
                details={"field": "q"},
            )
        if cursor is not None or limit is not None:
            raise FilesError(
                400,
                "validation_error",
                "tree=1 cannot be combined with cursor/limit",
                details={"field": "cursor" if cursor is not None else "limit"},
            )
        field, descending, _ = _normalize_folder_sort(sort)
        lock_folder_tree(session, owner)
        _enforce_tree_limits(session, owner)
        column = {
            "name": Folder.name,
            "created_at": Folder.created_at,
            "updated_at": Folder.updated_at,
        }[field]
        order = column.desc() if descending else column.asc()
        id_order = Folder.id.desc() if descending else Folder.id.asc()
        folders = list(
            session.execute(
                select(Folder)
                .where(
                    Folder.owner_id == owner,
                    Folder.trashed_at.is_(None),
                    Folder.deleted_at.is_(None),
                )
                .order_by(order, id_order)
            )
            .scalars()
            .all()
        )
        return FolderTreeResponse(items=_build_tree(folders, field, descending))

    q_value = _validate_q(q)
    field, descending, sort_spec = _normalize_folder_sort(sort)
    limit_value = _validate_limit(limit)
    lock_folder_tree(session, owner)
    mode, parent_uuid, parent_key = _resolve_parent_filter(session, owner, parent_id, status_value)

    stmt = select(Folder).where(Folder.owner_id == owner)
    if status_value == "active":
        stmt = stmt.where(Folder.trashed_at.is_(None), Folder.deleted_at.is_(None))
    else:
        stmt = stmt.where(Folder.trashed_at.is_not(None), Folder.deleted_at.is_(None))
    if mode == "root":
        stmt = stmt.where(Folder.parent_id.is_(None))
    elif mode == "folder" and parent_uuid is not None:
        stmt = stmt.where(Folder.parent_id == parent_uuid)
    if q_value is not None:
        pattern = f"%{_escape_like(q_value)}%"
        stmt = stmt.where(Folder.name.ilike(pattern, escape="\\"))

    scope = _folder_cursor_scope(owner, parent_key, status_value, q_value)
    column = {
        "name": Folder.name,
        "created_at": Folder.created_at,
        "updated_at": Folder.updated_at,
    }[field]
    if cursor is not None:
        value, cursor_id = _decode_cursor(cursor, sort_spec=sort_spec, scope=scope, field=field)
        if descending:
            stmt = stmt.where(or_(column < value, and_(column == value, Folder.id < cursor_id)))
        else:
            stmt = stmt.where(or_(column > value, and_(column == value, Folder.id > cursor_id)))
    if descending:
        stmt = stmt.order_by(column.desc(), Folder.id.desc())
    else:
        stmt = stmt.order_by(column.asc(), Folder.id.asc())
    stmt = stmt.limit(limit_value + 1)
    rows = list(session.execute(stmt).scalars().all())
    next_cursor: str | None = None
    if len(rows) > limit_value:
        rows = rows[:limit_value]
        last = rows[-1]
        next_cursor = _encode_cursor(sort_spec, _folder_cursor_value(field, last), last.id, scope)
    return FolderListResponse(
        items=[_folder_summary(row) for row in rows],
        next_cursor=next_cursor,
    )


def get_folder_detail(session: Session, principal: Principal, folder_id: str) -> FolderDetail:
    folder_uuid = _parse_uuid(folder_id, field="folder_id")
    lock_folder_tree(session, principal.user_id)
    folder = session.get(Folder, folder_uuid)
    if folder is None or folder.owner_id != principal.user_id:
        raise FilesError(404, "not_found", "Folder not found")
    if folder.deleted_at is not None:
        raise FilesError(410, "gone", "Folder is deleted")
    return _folder_detail(session, folder)


def create_folder(
    session: Session,
    principal: Principal,
    payload: FolderCreateRequest,
    *,
    request_id: uuid.UUID | None = None,
    ip: str | None = None,
    user_agent: str | None = None,
) -> FolderDetail:
    name = _sanitize_folder_name(payload.name)
    parent_id = payload.parent_id
    lock_folder_tree(session, principal.user_id)
    if parent_id is not None:
        parent = session.execute(
            select(Folder)
            .where(
                Folder.id == parent_id,
                Folder.owner_id == principal.user_id,
                Folder.trashed_at.is_(None),
                Folder.deleted_at.is_(None),
            )
            .with_for_update(read=True)
        ).scalar_one_or_none()
        if parent is None:
            raise FilesError(404, "not_found", "Folder not found")
    if _folder_name_conflict(
        session,
        owner_id=principal.user_id,
        parent_id=parent_id,
        name=name,
    ):
        raise FilesError(409, "name_conflict", "Folder name already exists in parent")

    now = datetime.now(UTC)
    folder = Folder(
        owner_id=principal.user_id,
        parent_id=parent_id,
        name=name,
        created_at=now,
        updated_at=now,
        trashed_at=None,
        trash_batch_id=None,
        deleted_at=None,
    )
    session.add(folder)
    try:
        session.flush()
    except IntegrityError as exc:
        if "ux_folders_active_name" in str(exc) or "ux_folders_active_name" in str(
            getattr(exc, "orig", "")
        ):
            raise FilesError(409, "name_conflict", "Folder name already exists in parent") from None
        raise

    parent_value = str(folder.parent_id) if folder.parent_id is not None else None
    outbox.emit(
        session,
        type="folder.created",
        aggregate_type="folder",
        aggregate_id=folder.id,
        user_id=principal.user_id,
        payload={
            "owner_id": str(folder.owner_id),
            "parent_id": parent_value,
            "name": folder.name,
        },
    )
    recorder.record(
        session,
        actor_type="user",
        actor_id=principal.user_id,
        action="folder.create",
        target_type="folder",
        target_id=folder.id,
        payload={"name": folder.name, "parent_id": parent_value},
        request_id=request_id,
        ip=ip,
        user_agent=user_agent,
    )
    return _folder_detail(session, folder)


def patch_folder(
    session: Session,
    principal: Principal,
    folder_id: str,
    payload: FolderUpdateRequest,
    *,
    request_id: uuid.UUID | None = None,
    ip: str | None = None,
    user_agent: str | None = None,
) -> FolderDetail:
    folder_uuid = _parse_uuid(folder_id, field="folder_id")
    name_provided = "name" in payload.model_fields_set
    parent_provided = "parent_id" in payload.model_fields_set
    if not name_provided and not parent_provided:
        raise FilesError(400, "validation_error", "No fields to update", details={"field": "body"})
    sanitized_name: str | None = None
    if name_provided:
        if payload.name is None:
            raise FilesError(400, "validation_error", "Invalid name", details={"field": "name"})
        sanitized_name = _sanitize_folder_name(payload.name)

    lock_folder_tree(session, principal.user_id)
    current = session.execute(
        select(Folder.id, Folder.parent_id).where(
            Folder.id == folder_uuid, Folder.owner_id == principal.user_id
        )
    ).one_or_none()
    if current is None:
        raise FilesError(404, "not_found", "Folder not found")
    current_parent_id: uuid.UUID | None = current[1]
    target_parent_id = payload.parent_id if parent_provided else current_parent_id

    subtree_ids = list(
        session.execute(
            text(
                """
                WITH RECURSIVE tree AS (
                    SELECT id FROM folders
                    WHERE id = :root AND owner_id = :owner
                    UNION ALL
                    SELECT f.id FROM folders f
                    JOIN tree t ON f.parent_id = t.id
                    WHERE f.owner_id = :owner
                )
                SELECT id FROM tree
                """
            ),
            {"root": folder_uuid, "owner": principal.user_id},
        )
        .scalars()
        .all()
    )
    lock_ids = {fid for fid in subtree_ids if isinstance(fid, uuid.UUID)}
    if current_parent_id is not None:
        lock_ids.add(current_parent_id)
    if target_parent_id is not None:
        lock_ids.add(target_parent_id)
    locked = _lock_folders_ordered(session, lock_ids)
    folder = locked.get(folder_uuid)
    if folder is None or folder.owner_id != principal.user_id:
        raise FilesError(404, "not_found", "Folder not found")
    if folder.deleted_at is not None:
        raise FilesError(410, "gone", "Folder is deleted")
    if folder.trashed_at is not None:
        raise FilesError(409, "conflict", "Folder is not active")
    if folder.parent_id != current_parent_id:
        raise FilesError(409, "conflict", "Folder parent changed concurrently")

    if parent_provided and target_parent_id is not None:
        target = locked.get(target_parent_id)
        if target is None or not _is_active(target) or target.owner_id != principal.user_id:
            raise FilesError(404, "not_found", "Folder not found")

    target_name = sanitized_name if sanitized_name is not None else folder.name
    rename_changed = name_provided and target_name != folder.name
    move_changed = parent_provided and target_parent_id != folder.parent_id
    if not rename_changed and not move_changed:
        return _folder_detail(session, folder)

    if move_changed and target_parent_id is not None:
        if target_parent_id == folder.id:
            raise FilesError(
                409,
                "conflict",
                "Folder move would create a cycle",
                details={"reason": "cycle"},
            )
        cycle = session.execute(
            text(
                """
                WITH RECURSIVE ancestors AS (
                    SELECT id, parent_id FROM folders
                    WHERE id = :target AND owner_id = :owner
                    UNION ALL
                    SELECT f.id, f.parent_id FROM folders f
                    JOIN ancestors a ON f.id = a.parent_id
                    WHERE f.owner_id = :owner
                )
                SELECT 1 FROM ancestors WHERE id = :folder LIMIT 1
                """
            ),
            {"target": target_parent_id, "owner": principal.user_id, "folder": folder.id},
        ).first()
        if cycle is not None:
            raise FilesError(
                409,
                "conflict",
                "Folder move would create a cycle",
                details={"reason": "cycle"},
            )

    if (rename_changed or move_changed) and _folder_name_conflict(
        session,
        owner_id=folder.owner_id,
        parent_id=target_parent_id,
        name=target_name,
        exclude_id=folder.id,
    ):
        raise FilesError(409, "name_conflict", "Folder name already exists in parent")

    now = datetime.now(UTC)
    if rename_changed:
        folder.name = target_name
    if move_changed:
        folder.parent_id = target_parent_id
    folder.updated_at = now
    try:
        session.flush()
    except IntegrityError as exc:
        if "ux_folders_active_name" in str(exc) or "ux_folders_active_name" in str(
            getattr(exc, "orig", "")
        ):
            raise FilesError(409, "name_conflict", "Folder name already exists in parent") from None
        raise

    if rename_changed:
        outbox.emit(
            session,
            type="folder.updated",
            aggregate_type="folder",
            aggregate_id=folder.id,
            user_id=folder.owner_id,
            payload={"changed_fields": ["name"], "name": folder.name},
        )
        recorder.record(
            session,
            actor_type="user",
            actor_id=principal.user_id,
            action="folder.rename",
            target_type="folder",
            target_id=folder.id,
            payload={"changed_fields": ["name"], "name": folder.name},
            request_id=request_id,
            ip=ip,
            user_agent=user_agent,
        )
    if move_changed:
        parent_value = str(folder.parent_id) if folder.parent_id is not None else None
        outbox.emit(
            session,
            type="folder.moved",
            aggregate_type="folder",
            aggregate_id=folder.id,
            user_id=folder.owner_id,
            payload={"changed_fields": ["parent_id"], "parent_id": parent_value},
        )
        recorder.record(
            session,
            actor_type="user",
            actor_id=principal.user_id,
            action="folder.move",
            target_type="folder",
            target_id=folder.id,
            payload={"changed_fields": ["parent_id"], "parent_id": parent_value},
            request_id=request_id,
            ip=ip,
            user_agent=user_agent,
        )
    return _folder_detail(session, folder)
