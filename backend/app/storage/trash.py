"""Logical trash / restore / purge (STORAGE.md §6, Stage 5.4.2).

The shared deduplicated object is NEVER moved to trash: other files may use
it. Trash is logical (files.status/trashed_at/trash_batch_id/deleted_at); purge
decrements ref_count transactionally; physical removal happens only in GC after
grace. Every real mutation emits an outbox event and an audit row in the same
caller-owned transaction. Helpers never open a session or commit implicitly.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.audit import recorder
from app.events import outbox
from app.files.models import File, Folder, TrashBatch
from app.storage import refs
from app.storage.errors import ObjectNotFound, StorageConflict, StorageGone
from app.storage.locking import lock_folder_tree
from app.storage.models import Object
from app.storage.objects import ObjectStore


def create_trash_batch(
    session: Session,
    *,
    owner_id: uuid.UUID,
    root_type: str,
    root_id: uuid.UUID,
    actor_id: uuid.UUID | None,
    created_at: datetime,
) -> TrashBatch:
    batch = TrashBatch(
        owner_id=owner_id,
        root_type=root_type,
        root_id=root_id,
        actor_id=actor_id,
        created_at=created_at,
    )
    session.add(batch)
    # Make the server-generated batch id available before assigning the FK.
    session.flush()
    return batch


def ready_name_conflict(
    session: Session,
    *,
    owner_id: uuid.UUID,
    folder_id: uuid.UUID | None,
    name: str,
    exclude_file_id: uuid.UUID | None = None,
) -> bool:
    stmt = select(File.id).where(
        File.owner_id == owner_id,
        File.status == "ready",
        File.name == name,
    )
    if folder_id is None:
        stmt = stmt.where(File.folder_id.is_(None))
    else:
        stmt = stmt.where(File.folder_id == folder_id)
    if exclude_file_id is not None:
        stmt = stmt.where(File.id != exclude_file_id)
    return session.execute(stmt.limit(1)).scalar_one_or_none() is not None


def require_restore_object(session: Session, file: File, store: ObjectStore) -> None:
    if file.object_id is None:
        raise StorageGone(f"object gone for file {file.id}")
    obj = session.get(Object, file.object_id)
    if obj is None or not store.exists(obj.sha256):
        raise StorageGone(f"object gone for file {file.id}")


def apply_file_trashed(
    session: Session,
    file: File,
    *,
    actor_id: uuid.UUID | None,
    now: datetime | None = None,
    request_id: uuid.UUID | None = None,
    ip: str | None = None,
    user_agent: str | None = None,
) -> TrashBatch:
    """Apply ready -> trashed on a caller-locked file row."""
    timestamp = now or datetime.now(UTC)
    batch = create_trash_batch(
        session,
        owner_id=file.owner_id,
        root_type="file",
        root_id=file.id,
        actor_id=actor_id,
        created_at=timestamp,
    )
    file.status = "trashed"
    file.trashed_at = timestamp
    file.trash_batch_id = batch.id
    file.updated_at = timestamp
    outbox.emit(
        session,
        type="file.trashed",
        aggregate_type="file",
        aggregate_id=file.id,
        user_id=file.owner_id,
        payload={
            "name": file.name,
            "folder_id": str(file.folder_id) if file.folder_id is not None else None,
            "trash_batch_id": str(batch.id),
            "root_id": str(file.id),
        },
    )
    recorder.record(
        session,
        actor_type="user" if actor_id else "system",
        actor_id=actor_id,
        action="file.trash",
        target_type="file",
        target_id=file.id,
        payload={
            "name": file.name,
            "folder_id": str(file.folder_id) if file.folder_id is not None else None,
            "trash_batch_id": str(batch.id),
        },
        request_id=request_id,
        ip=ip,
        user_agent=user_agent,
    )
    return batch


def apply_file_restored(
    session: Session,
    file: File,
    *,
    actor_id: uuid.UUID | None,
    now: datetime | None = None,
    request_id: uuid.UUID | None = None,
    ip: str | None = None,
    user_agent: str | None = None,
) -> None:
    """Apply trashed -> ready on a caller-locked, validated file row."""
    timestamp = now or datetime.now(UTC)
    previous_batch = file.trash_batch_id
    file.status = "ready"
    file.trashed_at = None
    file.trash_batch_id = None
    file.updated_at = timestamp
    payload: dict[str, str | None] = {
        "folder_id": str(file.folder_id) if file.folder_id is not None else None,
    }
    if previous_batch is not None:
        payload["trash_batch_id"] = str(previous_batch)
    outbox.emit(
        session,
        type="file.restored",
        aggregate_type="file",
        aggregate_id=file.id,
        user_id=file.owner_id,
        payload=payload,
    )
    audit_payload: dict[str, object] = {
        "name": file.name,
        "folder_id": str(file.folder_id) if file.folder_id is not None else None,
    }
    if previous_batch is not None:
        audit_payload["trash_batch_id"] = str(previous_batch)
    recorder.record(
        session,
        actor_type="user" if actor_id else "system",
        actor_id=actor_id,
        action="file.restore",
        target_type="file",
        target_id=file.id,
        payload=audit_payload,
        request_id=request_id,
        ip=ip,
        user_agent=user_agent,
    )


def apply_file_purged(
    session: Session,
    file: File,
    *,
    actor_id: uuid.UUID | None,
    basis: str = "explicit",
    now: datetime | None = None,
    request_id: uuid.UUID | None = None,
    ip: str | None = None,
    user_agent: str | None = None,
) -> None:
    """Apply trashed -> deleted on a caller-locked file row.

    Permanent release markers (infected_at/scan_history_verified) and history
    fields are intentionally preserved; only the live object reference is
    severed after decrementing ref_count exactly once.
    """
    timestamp = now or datetime.now(UTC)
    if file.object_id is not None:
        refs.decref(session, file.object_id)
    file.object_id = None
    file.status = "deleted"
    file.deleted_at = timestamp
    file.updated_at = timestamp
    batch_id = file.trash_batch_id
    outbox.emit(
        session,
        type="file.purged",
        aggregate_type="file",
        aggregate_id=file.id,
        user_id=file.owner_id,
        payload={
            "name": file.name,
            "trash_batch_id": str(batch_id) if batch_id is not None else None,
            "root_id": str(file.id),
        },
    )
    recorder.record(
        session,
        actor_type="user" if actor_id else "system",
        actor_id=actor_id,
        action="file.purge",
        target_type="file",
        target_id=file.id,
        payload={
            "basis": basis,
            "name": file.name,
            "folder_id": str(file.folder_id) if file.folder_id is not None else None,
            "trash_batch_id": str(batch_id) if batch_id is not None else None,
        },
        request_id=request_id,
        ip=ip,
        user_agent=user_agent,
    )


def _owner_of(session: Session, file_id: uuid.UUID) -> uuid.UUID:
    owner_id = session.execute(select(File.owner_id).where(File.id == file_id)).scalar_one_or_none()
    if owner_id is None:
        raise ObjectNotFound(f"file row missing: {file_id}")
    return owner_id


def _lock_file(session: Session, file_id: uuid.UUID) -> File:
    file = session.execute(
        select(File).where(File.id == file_id).with_for_update()
    ).scalar_one_or_none()
    if file is None:
        raise ObjectNotFound(f"file row missing: {file_id}")
    return file


def _ensure_restore_allowed(file: File) -> None:
    if file.infected_at is not None or file.scan_history_verified is not True:
        raise StorageConflict("file is release-blocked")


def _validate_parent_folder(parent: Folder | None, *, owner_id: uuid.UUID) -> None:
    if parent is None:
        raise StorageGone("parent folder gone")
    if parent.owner_id != owner_id:
        raise StorageConflict("parent folder owner mismatch")
    if getattr(parent, "deleted_at", None) is not None:
        raise StorageGone("parent folder gone")
    if parent.trashed_at is not None:
        raise StorageConflict("parent folder is trashed")


def trash_file(session: Session, file_id: uuid.UUID, *, actor_id: uuid.UUID | None = None) -> File:
    owner_id = _owner_of(session, file_id)
    lock_folder_tree(session, owner_id)
    file = _lock_file(session, file_id)
    if file.status == "trashed":
        return file
    if file.status != "ready":
        raise StorageConflict(f"only ready files can be trashed (status={file.status})")
    apply_file_trashed(session, file, actor_id=actor_id)
    return file


def restore_file(
    session: Session, file_id: uuid.UUID, store: ObjectStore, *, actor_id: uuid.UUID | None = None
) -> File:
    owner_and_folder = session.execute(
        select(File.owner_id, File.folder_id).where(File.id == file_id)
    ).one_or_none()
    if owner_and_folder is None:
        raise ObjectNotFound(f"file row missing: {file_id}")
    owner_id, folder_id = owner_and_folder
    lock_folder_tree(session, owner_id)
    parent: Folder | None = None
    if folder_id is not None:
        parent = session.execute(
            select(Folder).where(Folder.id == folder_id).with_for_update()
        ).scalar_one_or_none()
    file = _lock_file(session, file_id)
    if file.status == "ready":
        return file
    if file.status != "trashed":
        raise StorageConflict(f"only trashed files can be restored (status={file.status})")
    _ensure_restore_allowed(file)
    if folder_id is not None:
        _validate_parent_folder(parent, owner_id=file.owner_id)
    require_restore_object(session, file, store)
    if ready_name_conflict(
        session,
        owner_id=file.owner_id,
        folder_id=file.folder_id,
        name=file.name,
        exclude_file_id=file.id,
    ):
        raise StorageConflict("name conflict")
    apply_file_restored(session, file, actor_id=actor_id)
    return file


def purge_file(
    session: Session,
    file_id: uuid.UUID,
    *,
    actor_id: uuid.UUID | None = None,
    basis: str = "explicit",
) -> File:
    """Idempotent purge: trashed -> deleted, ref_count-- (never below zero)."""
    owner_id = _owner_of(session, file_id)
    lock_folder_tree(session, owner_id)
    file = _lock_file(session, file_id)
    if file.status == "deleted":
        return file
    if file.status != "trashed":
        raise StorageConflict(f"only trashed files can be purged (status={file.status})")
    apply_file_purged(session, file, actor_id=actor_id, basis=basis)
    return file


def purge_expired_trash(
    session: Session, *, retention_days: int = 30, now: datetime | None = None
) -> list[uuid.UUID]:
    """Retention purge (agreed policy basis): trashed older than retention_days.

    Re-check the current status under the same locks used by explicit purge so
    a concurrent restore/purge is skipped; ref_count invariants are never
    swallowed.
    """
    cutoff = (now or datetime.now(UTC)) - timedelta(days=retention_days)
    expired = session.execute(
        select(File.id, File.owner_id).where(File.status == "trashed", File.trashed_at < cutoff)
    ).all()
    purged: list[uuid.UUID] = []
    for file_id, owner_id in expired:
        lock_folder_tree(session, owner_id)
        file = _lock_file(session, file_id)
        if file.status != "trashed":
            continue
        apply_file_purged(session, file, actor_id=None, basis="retention")
        purged.append(file_id)
    return purged
