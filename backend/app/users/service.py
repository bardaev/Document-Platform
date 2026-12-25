"""Users Admin domain service (stage 5.3, API_SPECIFICATION.md §4.2).

All mutations are single-transaction: row locks serialize per target user,
the admin-invariant advisory lock serializes changes that can remove the last
active administrator, and audit entries are written in the same transaction
(rolled back together with the change). Password hashes are never returned
or audited; passwords are validated by the existing policy and hashed with
the existing Argon2id service.
"""

from __future__ import annotations

import base64
import binascii
import json
import re
import uuid
from datetime import UTC, datetime

from sqlalchemy import func, select, text, tuple_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.audit import recorder
from app.auth.flows import AuthFlowError, RequestMeta, revoke_user_sessions
from app.auth.models import User
from app.auth.passwords import hash_password, password_policy_error
from app.auth.service import Principal
from app.users.models import UserQuota
from app.users.quota import (
    effective_user_bytes,
    lock_user_quota,
    quota_used_bytes,
)
from app.users.schemas import UserCard, UserSummary, UserUpdateRequest

USERNAME_RE = re.compile(r"^[A-Za-z0-9._-]{3,64}$")
ALLOWED_ROLES = ("admin", "user")
MAX_QUOTA_BYTES = 2**63 - 1
MAX_CURSOR_LEN = 512
ADMIN_INVARIANT_LOCK_KEY = "users-admin-invariant"


def lock_admin_invariant(session: Session) -> None:
    """Serialize role/is_active mutations that can remove the last admin."""
    session.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
        {"key": ADMIN_INVARIANT_LOCK_KEY},
    )


def _constraint_name(exc: IntegrityError) -> str | None:
    orig = getattr(exc, "orig", None)
    diag = getattr(orig, "diag", None)
    return getattr(diag, "constraint_name", None)


def _validate_username(username: str) -> str:
    if not isinstance(username, str) or USERNAME_RE.fullmatch(username) is None:
        raise AuthFlowError(
            400,
            "validation_error",
            "Invalid username",
            details={"field": "username"},
        )
    return username


def _validate_role(role: str) -> str:
    if role not in ALLOWED_ROLES:
        raise AuthFlowError(
            400,
            "validation_error",
            "Invalid role",
            details={"field": "role"},
        )
    return role


def _validate_password(password: str) -> None:
    problem = password_policy_error(password)
    if problem is not None:
        raise AuthFlowError(
            400,
            "validation_error",
            problem,
            details={"field": "password"},
        )


def _validate_quota(quota: int | None) -> int | None:
    if quota is None:
        return None
    if isinstance(quota, bool) or not isinstance(quota, int):
        raise AuthFlowError(400, "validation_error", "Invalid quota", details={"field": "quota"})
    if quota < 0 or quota > MAX_QUOTA_BYTES:
        raise AuthFlowError(400, "validation_error", "Invalid quota", details={"field": "quota"})
    return quota


def _count_active_admins(session: Session) -> int:
    return int(
        session.execute(
            select(func.count())
            .select_from(User)
            .where(User.role == "admin", User.is_active.is_(True))
        ).scalar_one()
    )


def _audit(
    session: Session,
    meta: RequestMeta,
    *,
    admin: Principal,
    action: str,
    target: User,
    payload: dict[str, object],
) -> None:
    recorder.record(
        session,
        actor_type="user",
        actor_id=admin.user_id,
        action=action,
        target_type="user",
        target_id=target.id,
        payload=payload,
        request_id=meta.request_id,
        ip=meta.ip,
        user_agent=meta.user_agent,
    )


def _summary(user: User) -> UserSummary:
    return UserSummary(
        id=user.id,
        username=user.username,
        role=user.role,
        is_active=user.is_active,
        failed_attempts=user.failed_attempts,
        locked_until=user.locked_until,
        last_login_at=user.last_login_at,
        created_at=user.created_at,
        updated_at=user.updated_at,
    )


def get_user_card(session: Session, user: User) -> UserCard:
    return UserCard(
        **_summary(user).model_dump(),
        quota=effective_user_bytes(session, user.id),
        quota_used_bytes=quota_used_bytes(session, user.id),
    )


def _encode_cursor(user: User) -> str:
    payload = json.dumps(
        {"created_at": user.created_at.isoformat(), "id": str(user.id)},
        separators=(",", ":"),
    ).encode("utf-8")
    return base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")


def _decode_cursor(cursor: str) -> tuple[datetime, uuid.UUID]:
    if not isinstance(cursor, str) or not cursor or len(cursor) > MAX_CURSOR_LEN:
        raise AuthFlowError(400, "validation_error", "Invalid cursor", details={"field": "cursor"})
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        raw = base64.urlsafe_b64decode(padded.encode("ascii"))
        data = json.loads(raw)
        created_raw = data["created_at"]
        created = datetime.fromisoformat(str(created_raw))
        if created.tzinfo is None:
            raise ValueError("naive cursor timestamp")
        cursor_id = uuid.UUID(str(data["id"]))
    except (ValueError, KeyError, TypeError, binascii.Error, json.JSONDecodeError):
        raise AuthFlowError(
            400, "validation_error", "Invalid cursor", details={"field": "cursor"}
        ) from None
    return created, cursor_id


def list_users(
    session: Session, *, limit: int, cursor: str | None
) -> tuple[list[UserSummary], str | None]:
    """Keyset pagination by (created_at DESC, id DESC); no OFFSET."""
    stmt = select(User)
    if cursor is not None:
        created, cursor_id = _decode_cursor(cursor)
        stmt = stmt.where(tuple_(User.created_at, User.id) < (created, cursor_id))
    stmt = stmt.order_by(User.created_at.desc(), User.id.desc()).limit(limit + 1)
    rows = list(session.execute(stmt).scalars().all())
    next_cursor: str | None = None
    if len(rows) > limit:
        rows = rows[:limit]
        next_cursor = _encode_cursor(rows[-1])
    return [_summary(row) for row in rows], next_cursor


def create_user(
    session: Session,
    *,
    admin: Principal,
    username: str,
    role: str,
    password: str,
    meta: RequestMeta,
) -> User:
    cleaned_username = _validate_username(username)
    validated_role = _validate_role(role)
    _validate_password(password)
    existing = session.execute(
        select(User.id).where(User.username == cleaned_username)
    ).scalar_one_or_none()
    if existing is not None:
        raise AuthFlowError(
            409,
            "name_conflict",
            "Username already exists",
            details={"field": "username"},
        )
    password_hash = hash_password(password)
    del password
    user = User(
        username=cleaned_username,
        role=validated_role,
        password_hash=password_hash,
        is_active=True,
    )
    session.add(user)
    try:
        session.flush()
    except IntegrityError as exc:
        session.rollback()
        constraint = _constraint_name(exc)
        if constraint == "uq_users_username":
            raise AuthFlowError(
                409,
                "name_conflict",
                "Username already exists",
                details={"field": "username"},
            ) from None
        raise
    _audit(
        session,
        meta,
        admin=admin,
        action="user.create",
        target=user,
        payload={"username": user.username, "role": user.role, "is_active": True},
    )
    session.commit()
    return user


def update_user(
    session: Session,
    *,
    admin: Principal,
    user_id: uuid.UUID,
    changes: UserUpdateRequest,
    meta: RequestMeta,
    now: datetime | None = None,
) -> User:
    current = now or datetime.now(UTC)
    fields = changes.model_fields_set
    if not fields:
        raise AuthFlowError(400, "validation_error", "No fields to update")

    new_role: str | None = None
    if "role" in fields:
        if changes.role is None:
            raise AuthFlowError(400, "validation_error", "Invalid role", details={"field": "role"})
        new_role = _validate_role(changes.role)
    if "is_active" in fields and changes.is_active is None:
        raise AuthFlowError(
            400, "validation_error", "Invalid is_active", details={"field": "is_active"}
        )
    new_quota = _validate_quota(changes.quota) if "quota" in fields else None

    # Lock order: admin-invariant advisory -> target user row -> quota
    # advisory -> refresh_tokens bulk update (same users->tokens order as D-045).
    if "role" in fields or "is_active" in fields:
        lock_admin_invariant(session)
    user = session.execute(
        select(User).where(User.id == user_id).with_for_update()
    ).scalar_one_or_none()
    if user is None:
        session.rollback()
        raise AuthFlowError(404, "not_found", "User not found")

    old_role = user.role
    old_active = user.is_active
    target_role = new_role if new_role is not None else old_role
    target_active = (
        bool(changes.is_active)
        if "is_active" in fields and changes.is_active is not None
        else old_active
    )
    removes_active_admin = not (target_role == "admin" and target_active)
    if (
        old_role == "admin"
        and old_active
        and removes_active_admin
        and _count_active_admins(session) <= 1
    ):
        session.rollback()
        raise AuthFlowError(409, "conflict", "Cannot remove the last active administrator")

    changed: list[str] = []
    if target_role != old_role:
        user.role = target_role
        changed.append("role")
    if target_active != old_active:
        user.is_active = target_active
        changed.append("is_active")

    quota_override_changed = False
    if "quota" in fields:
        lock_user_quota(session, user_id)
        quota_row = session.execute(
            select(UserQuota).where(UserQuota.user_id == user_id).with_for_update()
        ).scalar_one_or_none()
        old_override = quota_row.user_bytes if quota_row is not None else None
        if new_quota != old_override:
            quota_override_changed = True
            if new_quota is None:
                if quota_row is not None:
                    session.delete(quota_row)
            elif quota_row is None:
                session.add(UserQuota(user_id=user_id, user_bytes=new_quota, updated_at=current))
            else:
                quota_row.user_bytes = new_quota
                quota_row.updated_at = current
            changed.append("quota")

    if not changed:
        session.commit()
        return user

    user.updated_at = current
    if old_active and not target_active:
        revoke_user_sessions(session, user_id, reason="account_disabled", now=current)

    payload: dict[str, object] = {"changed_fields": sorted(changed)}
    if "role" in changed:
        payload["role"] = target_role
    if "is_active" in changed:
        payload["is_active"] = target_active
    if quota_override_changed:
        payload["quota"] = new_quota
    _audit(session, meta, admin=admin, action="user.update", target=user, payload=payload)
    session.commit()
    return user


def unlock_user(
    session: Session,
    *,
    admin: Principal,
    user_id: uuid.UUID,
    meta: RequestMeta,
    now: datetime | None = None,
) -> None:
    current = now or datetime.now(UTC)
    user = session.execute(
        select(User).where(User.id == user_id).with_for_update()
    ).scalar_one_or_none()
    if user is None:
        session.rollback()
        raise AuthFlowError(404, "not_found", "User not found")
    if user.failed_attempts == 0 and user.locked_until is None:
        session.rollback()
        return
    user.failed_attempts = 0
    user.locked_until = None
    user.updated_at = current
    _audit(
        session,
        meta,
        admin=admin,
        action="user.unlock",
        target=user,
        payload={
            "changed_fields": ["failed_attempts", "locked_until"],
            "failed_attempts": 0,
            "locked_until": None,
        },
    )
    session.commit()


def deactivate_user(
    session: Session,
    *,
    admin: Principal,
    user_id: uuid.UUID,
    meta: RequestMeta,
    now: datetime | None = None,
) -> None:
    current = now or datetime.now(UTC)
    lock_admin_invariant(session)
    user = session.execute(
        select(User).where(User.id == user_id).with_for_update()
    ).scalar_one_or_none()
    if user is None:
        session.rollback()
        raise AuthFlowError(404, "not_found", "User not found")
    if not user.is_active:
        # Idempotent: already deactivated -> no changes, no duplicate audit.
        session.rollback()
        return
    if user.role == "admin" and _count_active_admins(session) <= 1:
        session.rollback()
        raise AuthFlowError(409, "conflict", "Cannot remove the last active administrator")
    user.is_active = False
    user.updated_at = current
    revoke_user_sessions(session, user_id, reason="account_disabled", now=current)
    _audit(
        session,
        meta,
        admin=admin,
        action="user.deactivate",
        target=user,
        payload={"changed_fields": ["is_active"], "is_active": False},
    )
    session.commit()
