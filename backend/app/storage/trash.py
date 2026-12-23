"""Logical trash / restore / purge (STORAGE.md §6).

The shared deduplicated object is NEVER moved to trash: other files may use
it. Trash is logical (files.status/trashed_at/deleted_at); purge decrements
ref_count transactionally; physical removal happens only in GC after grace.
Every mutation emits an outbox event and an audit row in the same transaction.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.audit import recorder
from app.events import outbox
from app.files.models import File
from app.storage import refs
from app.storage.errors import ObjectNotFound, StorageConflict, StorageGone
from app.storage.models import Object
from app.storage.objects import ObjectStore


def _get_file(session: Session, file_id: uuid.UUID) -> File:
    file = session.execute(select(File).where(File.id == file_id)).scalar_one_or_none()
    if file is None:
        raise ObjectNotFound(f"file row missing: {file_id}")
    return file


def trash_file(session: Session, file_id: uuid.UUID, *, actor_id: uuid.UUID | None = None) -> File:
    file = _get_file(session, file_id)
    if file.status == "trashed":
        return file
    if file.status != "ready":
        raise StorageConflict(f"only ready files can be trashed (status={file.status})")
    file.status = "trashed"
    file.trashed_at = datetime.now(UTC)
    outbox.emit(
        session,
        type="file.trashed",
        aggregate_type="file",
        aggregate_id=file.id,
        user_id=file.owner_id,
        payload={"name": file.name},
    )
    recorder.record(
        session,
        actor_type="user" if actor_id else "system",
        actor_id=actor_id,
        action="file.trash",
        target_type="file",
        target_id=file.id,
    )
    return file


def restore_file(
    session: Session, file_id: uuid.UUID, store: ObjectStore, *, actor_id: uuid.UUID | None = None
) -> File:
    file = _get_file(session, file_id)
    if file.status == "ready":
        return file
    if file.status != "trashed":
        raise StorageConflict(f"only trashed files can be restored (status={file.status})")
    obj = session.get(Object, file.object_id) if file.object_id is not None else None
    if obj is None or not store.exists(obj.sha256):
        raise StorageGone(f"object gone for file {file_id}")
    file.status = "ready"
    file.trashed_at = None
    outbox.emit(
        session,
        type="file.restored",
        aggregate_type="file",
        aggregate_id=file.id,
        user_id=file.owner_id,
    )
    recorder.record(
        session,
        actor_type="user" if actor_id else "system",
        actor_id=actor_id,
        action="file.restore",
        target_type="file",
        target_id=file.id,
    )
    return file


def purge_file(session: Session, file_id: uuid.UUID, *, actor_id: uuid.UUID | None = None) -> File:
    """Idempotent purge: trashed -> deleted, ref_count-- (never below zero)."""
    file = _get_file(session, file_id)
    if file.status == "deleted":
        return file
    if file.status != "trashed":
        raise StorageConflict(f"only trashed files can be purged (status={file.status})")
    if file.object_id is not None:
        refs.decref(session, file.object_id)
    # Sever the live reference so GC can remove the object row (FK RESTRICT);
    # files.sha256 keeps the content identity for history/audit.
    file.object_id = None
    file.status = "deleted"
    file.deleted_at = datetime.now(UTC)
    outbox.emit(
        session,
        type="file.purged",
        aggregate_type="file",
        aggregate_id=file.id,
        user_id=file.owner_id,
    )
    recorder.record(
        session,
        actor_type="user" if actor_id else "system",
        actor_id=actor_id,
        action="file.purge",
        target_type="file",
        target_id=file.id,
        payload={"basis": "explicit_or_retention"},
    )
    return file


def purge_expired_trash(
    session: Session, *, retention_days: int = 30, now: datetime | None = None
) -> list[uuid.UUID]:
    """Retention purge (agreed policy basis): trashed older than retention_days."""
    cutoff = (now or datetime.now(UTC)) - timedelta(days=retention_days)
    expired = (
        session.execute(select(File).where(File.status == "trashed", File.trashed_at < cutoff))
        .scalars()
        .all()
    )
    purged: list[uuid.UUID] = []
    for file in expired:
        purge_file(session, file.id)
        purged.append(file.id)
    return purged
