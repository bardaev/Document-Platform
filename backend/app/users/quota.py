"""Effective quota resolution and accounting shared by users/uploads/auth.

Existing quota model (STORAGE.md §8): one kind — storage bytes from the
global setting `quota.user_bytes` (int | null = unlimited). Stage 5.3 adds
per-user overrides in `user_quotas.user_bytes`; absence of a row or NULL
inherits the system setting. A user always has at most one effective limit.
"""

from __future__ import annotations

import uuid

from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.core.settings_repo import get_setting
from app.files.models import File, UploadSession
from app.users.models import UserQuota


def lock_user_quota(session: Session, user_id: uuid.UUID) -> None:
    """Serialize quota accounting/changes per user across transactions.

    Transaction-scoped advisory lock (released on commit/rollback/disconnect):
    concurrent pre-create calls for the same user cannot both observe the same
    used-bytes snapshot and over-admit; concurrent finishes of the same user
    cannot both pass the final quota check; admin quota updates serialize with
    both checks. Distinct users stay parallel.
    Lock order: upload flock -> session row -> quota advisory -> storage SHA
    advisory (promote) -> object row -> objects flock.
    """
    session.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
        {"key": f"upload-quota:{user_id}"},
    )


def get_global_user_bytes(session: Session) -> int | None:
    value = get_setting(session, "quota.user_bytes", None)
    return int(value) if value is not None else None


def get_user_override_bytes(session: Session, user_id: uuid.UUID) -> int | None:
    value = session.execute(
        select(UserQuota.user_bytes).where(UserQuota.user_id == user_id)
    ).scalar_one_or_none()
    return int(value) if value is not None else None


def effective_user_bytes(session: Session, user_id: uuid.UUID) -> int | None:
    """Per-user override if set, otherwise the global `quota.user_bytes`."""
    override = get_user_override_bytes(session, user_id)
    if override is not None:
        return override
    return get_global_user_bytes(session)


def quota_used_bytes(
    session: Session, user_id: uuid.UUID, *, exclude_upload_id: uuid.UUID | None = None
) -> int:
    """Used storage: user's non-deleted files + active upload reservations."""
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
