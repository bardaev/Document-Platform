"""Transactional ref_count management (STORAGE.md §2, DATABASE.md objects).

Row-level locks (SELECT ... FOR UPDATE) serialize incref/decref against each
other and against GC sweeps. ref_count counts live files references
(status != deleted); it can never go negative.
"""

from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.storage.errors import ObjectNotFound, StorageConflict
from app.storage.models import Object


def lock_object(session: Session, object_id: uuid.UUID) -> Object:
    obj = session.execute(
        select(Object).where(Object.id == object_id).with_for_update()
    ).scalar_one_or_none()
    if obj is None:
        raise ObjectNotFound(f"object row missing: {object_id}")
    return obj


def incref(session: Session, object_id: uuid.UUID) -> int:
    obj = lock_object(session, object_id)
    obj.ref_count += 1
    return obj.ref_count


def decref(session: Session, object_id: uuid.UUID) -> int:
    obj = lock_object(session, object_id)
    if obj.ref_count <= 0:
        raise StorageConflict(f"ref_count already zero for {object_id}")
    obj.ref_count -= 1
    return obj.ref_count


def live_reference_count(session: Session, object_id: uuid.UUID) -> int:
    """Actual live references: files (not deleted) + job_inputs/job_outputs links."""
    from sqlalchemy import func

    from app.files.models import File
    from app.jobs.models import JobInput, JobOutput

    files_count = session.execute(
        select(func.count())
        .select_from(File)
        .where(File.object_id == object_id, File.status != "deleted")
    ).scalar_one()
    # Job links are independent references (STORAGE.md §7 mark): they keep the
    # object alive even if the files row was deleted, until the link is removed.
    inputs = session.execute(
        select(func.count())
        .select_from(JobInput)
        .join(File, File.id == JobInput.file_id)
        .where(File.object_id == object_id)
    ).scalar_one()
    outputs = session.execute(
        select(func.count())
        .select_from(JobOutput)
        .join(File, File.id == JobOutput.file_id)
        .where(File.object_id == object_id)
    ).scalar_one()
    return int(files_count + inputs + outputs)
