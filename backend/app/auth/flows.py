"""Authentication flows on real PostgreSQL (D-045, SECURITY.md §5/§6/§10).

login (lockout counters under a row lock), refresh rotation with strict reuse
detection (family revoke), logout, password change (revokes all families),
session listing/revocation. Every token change is committed BEFORE the
response is built: a failed/rolled-back transaction never leaks an
unpersisted refresh token. Audit entries never contain passwords, hashes,
JWTs, refresh tokens, cookies or keys.
"""

from __future__ import annotations

import hashlib
import math
import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.audit import recorder
from app.auth.models import RefreshToken, User
from app.auth.passwords import (
    MAX_PASSWORD_LEN,
    dummy_verify,
    hash_password,
    password_policy_error,
    verify_password,
)
from app.auth.service import (
    MAX_FAILED_ATTEMPTS,
    JwtKeyring,
    lockout_seconds,
    mint_access_token,
)

REFRESH_TOKEN_BYTES = 32  # 256-bit entropy -> 43 url-safe chars


class AuthFlowError(Exception):
    """Contract-level auth error (router renders the unified envelope)."""

    def __init__(
        self,
        status: int,
        code: str,
        message: str,
        *,
        retry_after: int | None = None,
        details: dict[str, object] | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.retry_after = retry_after
        self.details = details


@dataclass(frozen=True)
class RequestMeta:
    ip: str | None = None
    user_agent: str | None = None
    request_id: uuid.UUID | None = None


@dataclass(frozen=True)
class LoginResult:
    access_token: str
    expires_in: int
    refresh_token: str
    refresh_expires_at: datetime
    user: User


@dataclass(frozen=True)
class RefreshResult:
    access_token: str
    expires_in: int
    refresh_token: str
    refresh_expires_at: datetime


@dataclass(frozen=True)
class SessionInfo:
    family_id: uuid.UUID
    created_at: datetime
    ip: str | None
    user_agent: str | None
    current: bool


def token_hash(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def _audit(
    session: Session,
    meta: RequestMeta,
    *,
    actor_type: str,
    action: str,
    actor_id: uuid.UUID | None = None,
    target_type: str | None = None,
    target_id: uuid.UUID | None = None,
    result: str = "success",
    payload: dict[str, object] | None = None,
) -> None:
    recorder.record(
        session,
        actor_type=actor_type,
        actor_id=actor_id,
        action=action,
        target_type=target_type,
        target_id=target_id,
        result=result,
        payload=payload or {},
        request_id=meta.request_id,
        ip=meta.ip,
        user_agent=meta.user_agent,
    )


def _create_refresh_token(
    session: Session,
    *,
    user_id: uuid.UUID,
    family_id: uuid.UUID,
    parent_id: uuid.UUID | None,
    now: datetime,
    ttl_days: int,
    meta: RequestMeta,
) -> tuple[str, datetime]:
    raw = secrets.token_urlsafe(REFRESH_TOKEN_BYTES)
    expires_at = now + timedelta(days=ttl_days)
    session.add(
        RefreshToken(
            user_id=user_id,
            token_hash=token_hash(raw),
            family_id=family_id,
            parent_id=parent_id,
            expires_at=expires_at,
            ip=meta.ip,
            user_agent=meta.user_agent,
        )
    )
    session.flush()
    return raw, expires_at


def _revoke_family(session: Session, family_id: uuid.UUID, *, reason: str, now: datetime) -> int:
    # RETURNING gives an exact affected-rows count (ORM UPDATE rowcount is None).
    revoked_ids = (
        session.execute(
            update(RefreshToken)
            .where(RefreshToken.family_id == family_id, RefreshToken.revoked_at.is_(None))
            .values(revoked_at=now, revoke_reason=reason)
            .returning(RefreshToken.id)
        )
        .scalars()
        .all()
    )
    return len(revoked_ids)


def revoke_user_sessions(
    session: Session, user_id: uuid.UUID, *, reason: str, now: datetime | None = None
) -> None:
    """Revoke every active refresh family of a user (D-045 lock order)."""
    current = now or datetime.now(UTC)
    session.execute(
        update(RefreshToken)
        .where(RefreshToken.user_id == user_id, RefreshToken.revoked_at.is_(None))
        .values(revoked_at=current, revoke_reason=reason)
    )


def _revoke_user_families(session: Session, user_id: uuid.UUID, *, reason: str) -> None:
    revoke_user_sessions(session, user_id, reason=reason)


def _lock_user(session: Session, user_id: uuid.UUID) -> User | None:
    """Row lock on users taken FIRST by every token-mutating flow.

    Unified lock order (D-045 concurrency): users row (FOR UPDATE) ->
    refresh_tokens rows (FOR UPDATE / bulk UPDATE). refresh, change_password,
    revoke_session, logout and login all follow it, so:
    - a rotating refresh cannot insert an active child after a concurrent
      password change / session revoke / logout (they serialize on the user);
    - a refresh that loses the race re-reads the token under the locks and
      sees the revocation (strict reuse detection still applies);
    - no lock-order cycle (no flow locks a refresh token row before the user).
    """
    return session.execute(
        select(User).where(User.id == user_id).with_for_update()
    ).scalar_one_or_none()


def login(
    session: Session,
    *,
    username: str,
    password: str,
    meta: RequestMeta,
    keyring: JwtKeyring,
    access_ttl_minutes: int,
    refresh_ttl_days: int,
    now: datetime | None = None,
) -> LoginResult:
    """Authenticate a user. Uses the users row lock for lockout atomicity."""
    if not isinstance(username, str) or not (3 <= len(username) <= 64):
        raise AuthFlowError(400, "validation_error", "Invalid credentials payload")
    if not isinstance(password, str) or not password or len(password) > MAX_PASSWORD_LEN:
        raise AuthFlowError(400, "validation_error", "Invalid credentials payload")
    current = now or datetime.now(UTC)
    # Row lock serializes concurrent logins for the same account so failed
    # attempts and lockout windows never lose updates (§10, D-045).
    user = session.execute(
        select(User).where(User.username == username).with_for_update()
    ).scalar_one_or_none()
    if user is None:
        # Anti-enumeration: same timing and response as a wrong password.
        dummy_verify(password)
        _audit(
            session,
            meta,
            actor_type="anonymous",
            action="auth.login",
            result="failure",
            payload={"reason": "invalid_credentials"},
        )
        session.commit()
        raise AuthFlowError(401, "unauthorized", "Invalid credentials")

    if user.locked_until is not None and user.locked_until > current:
        retry_after = max(1, math.ceil((user.locked_until - current).total_seconds()))
        _audit(
            session,
            meta,
            actor_type="user",
            actor_id=user.id,
            action="auth.login",
            result="failure",
            payload={"reason": "locked"},
        )
        session.commit()
        raise AuthFlowError(
            429,
            "rate_limited",
            "Account temporarily locked; retry later",
            retry_after=retry_after,
        )

    valid, needs_rehash = verify_password(password, user.password_hash)
    if not valid or not user.is_active:
        # Inactive accounts get the same generic failure as a wrong password.
        if user.is_active:
            failed = (user.failed_attempts or 0) + 1
            user.failed_attempts = failed
            locked_until: datetime | None = None
            if failed >= MAX_FAILED_ATTEMPTS:
                seconds = lockout_seconds(failed)
                locked_until = current + timedelta(seconds=seconds)
                user.locked_until = locked_until
            _audit(
                session,
                meta,
                actor_type="user",
                actor_id=user.id,
                action="auth.login",
                result="failure",
                payload={"reason": "invalid_credentials", "failed_attempts": failed},
            )
            if locked_until is not None:
                _audit(
                    session,
                    meta,
                    actor_type="user",
                    actor_id=user.id,
                    action="auth.lockout",
                    target_type="user",
                    target_id=user.id,
                    payload={
                        "failed_attempts": failed,
                        "locked_until": locked_until.isoformat(),
                    },
                )
        else:
            _audit(
                session,
                meta,
                actor_type="user",
                actor_id=user.id,
                action="auth.login",
                result="failure",
                payload={"reason": "invalid_credentials"},
            )
        session.commit()
        raise AuthFlowError(401, "unauthorized", "Invalid credentials")

    if needs_rehash:
        # Transparent strengthening when Argon2 parameters were upgraded (§4).
        user.password_hash = hash_password(password)
    user.failed_attempts = 0
    user.locked_until = None
    user.last_login_at = current
    refresh_raw, refresh_expires = _create_refresh_token(
        session,
        user_id=user.id,
        family_id=uuid.uuid4(),
        parent_id=None,
        now=current,
        ttl_days=refresh_ttl_days,
        meta=meta,
    )
    access = mint_access_token(user, keyring, ttl_minutes=access_ttl_minutes, now=current)
    _audit(
        session,
        meta,
        actor_type="user",
        actor_id=user.id,
        action="auth.login",
        target_type="user",
        target_id=user.id,
    )
    # Commit BEFORE the caller may use/return any token (D-045).
    session.commit()
    return LoginResult(
        access_token=access,
        expires_in=access_ttl_minutes * 60,
        refresh_token=refresh_raw,
        refresh_expires_at=refresh_expires,
        user=user,
    )


def refresh(
    session: Session,
    *,
    raw_token: str | None,
    meta: RequestMeta,
    keyring: JwtKeyring,
    access_ttl_minutes: int,
    refresh_ttl_days: int,
    now: datetime | None = None,
) -> RefreshResult:
    """Rotate a refresh token atomically with strict reuse detection (§6).

    Lock order: users row -> refresh_tokens row. The token is first located
    without a lock to learn its owner, then re-read FOR UPDATE (populate_existing)
    after the user lock — state checked here is always post-lock.
    """
    if not raw_token or len(raw_token) > 256:
        raise AuthFlowError(401, "unauthorized", "Invalid refresh token")
    current = now or datetime.now(UTC)
    peek = session.execute(
        select(RefreshToken).where(RefreshToken.token_hash == token_hash(raw_token))
    ).scalar_one_or_none()
    if peek is None:
        raise AuthFlowError(401, "unauthorized", "Invalid refresh token")
    token_id = peek.id
    user_id = peek.user_id
    user = _lock_user(session, user_id)
    token = session.execute(
        select(RefreshToken)
        .where(RefreshToken.id == token_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()
    if token is None or user is None:
        session.rollback()
        raise AuthFlowError(401, "unauthorized", "Invalid refresh token")
    if token.revoked_at is not None:
        # Reuse of a rotated/revoked token => revoke the whole family.
        _revoke_family(session, token.family_id, reason="reuse_detected", now=current)
        _audit(
            session,
            meta,
            actor_type="user",
            actor_id=token.user_id,
            action="auth.refresh_reuse",
            target_type="refresh_family",
            target_id=token.family_id,
            result="failure",
            payload={"family_id": str(token.family_id)},
        )
        session.commit()
        raise AuthFlowError(401, "unauthorized", "Refresh token reuse detected")
    if token.expires_at <= current:
        session.rollback()
        raise AuthFlowError(401, "unauthorized", "Refresh token expired")
    if not user.is_active or (user.locked_until is not None and user.locked_until > current):
        _revoke_family(session, token.family_id, reason="account_disabled", now=current)
        session.commit()
        raise AuthFlowError(401, "unauthorized", "Invalid refresh token")
    if user.password_changed_at is not None and token.created_at < user.password_changed_at:
        # Defense in depth: a token predating the password change never rotates.
        _revoke_family(session, token.family_id, reason="password_changed", now=current)
        session.commit()
        raise AuthFlowError(401, "unauthorized", "Invalid refresh token")

    token.revoked_at = current
    token.revoke_reason = "rotated"
    new_raw, new_expires = _create_refresh_token(
        session,
        user_id=token.user_id,
        family_id=token.family_id,
        parent_id=token.id,
        now=current,
        ttl_days=refresh_ttl_days,
        meta=meta,
    )
    access = mint_access_token(user, keyring, ttl_minutes=access_ttl_minutes, now=current)
    session.flush()
    # Commit BEFORE returning: a rollback must not leave a token handed out
    # but absent from the database (D-045).
    session.commit()
    return RefreshResult(
        access_token=access,
        expires_in=access_ttl_minutes * 60,
        refresh_token=new_raw,
        refresh_expires_at=new_expires,
    )


def logout(
    session: Session,
    *,
    principal_user_id: uuid.UUID,
    raw_token: str | None,
    meta: RequestMeta,
    now: datetime | None = None,
) -> None:
    """Revoke the refresh family of the presented cookie; idempotent."""
    if not raw_token or len(raw_token) > 256:
        return
    current = now or datetime.now(UTC)
    # Unified lock order: users row first, then refresh token rows.
    if _lock_user(session, principal_user_id) is None:
        session.rollback()
        return
    token = session.execute(
        select(RefreshToken)
        .where(RefreshToken.token_hash == token_hash(raw_token))
        .with_for_update()
    ).scalar_one_or_none()
    if token is None or token.user_id != principal_user_id:
        session.rollback()
        return
    revoked = _revoke_family(session, token.family_id, reason="logout", now=current)
    if revoked:
        _audit(
            session,
            meta,
            actor_type="user",
            actor_id=principal_user_id,
            action="auth.logout",
            target_type="refresh_family",
            target_id=token.family_id,
        )
    session.commit()


def change_password(
    session: Session,
    *,
    principal_user_id: uuid.UUID,
    current_password: str,
    new_password: str,
    meta: RequestMeta,
    now: datetime | None = None,
) -> None:
    """Change password, revoke all refresh families, bump password_changed_at."""
    current = now or datetime.now(UTC)
    if not isinstance(current_password, str) or len(current_password) > MAX_PASSWORD_LEN:
        raise AuthFlowError(400, "validation_error", "Invalid password payload")
    # Unified lock order: users row first — serializes with refresh/revoke/logout,
    # so no refresh can insert an active child while families are being revoked.
    user = _lock_user(session, principal_user_id)
    if user is None or not user.is_active:
        raise AuthFlowError(401, "unauthorized", "Invalid credentials")
    valid, _ = verify_password(current_password, user.password_hash)
    if not valid:
        session.rollback()
        raise AuthFlowError(
            400,
            "validation_error",
            "Current password is incorrect",
            details={"field": "current_password"},
        )
    err = password_policy_error(new_password)
    if err is not None:
        session.rollback()
        raise AuthFlowError(400, "validation_error", err, details={"field": "new_password"})
    if new_password == current_password:
        session.rollback()
        raise AuthFlowError(
            400,
            "validation_error",
            "New password must differ from the current one",
            details={"field": "new_password"},
        )
    user.password_hash = hash_password(new_password)
    user.password_changed_at = current
    _revoke_user_families(session, user.id, reason="password_changed")
    _audit(
        session,
        meta,
        actor_type="user",
        actor_id=user.id,
        action="password.change",
        target_type="user",
        target_id=user.id,
    )
    session.commit()


def list_sessions(
    session: Session,
    *,
    principal_user_id: uuid.UUID,
    current_refresh_raw: str | None,
    now: datetime | None = None,
) -> list[SessionInfo]:
    """Active sessions (= refresh token families) of the principal."""
    current = now or datetime.now(UTC)
    rows = (
        session.execute(
            select(RefreshToken)
            .where(
                RefreshToken.user_id == principal_user_id,
                RefreshToken.revoked_at.is_(None),
                RefreshToken.expires_at > current,
            )
            .order_by(RefreshToken.created_at.asc())
        )
        .scalars()
        .all()
    )
    families: dict[uuid.UUID, SessionInfo] = {}
    for row in rows:
        existing = families.get(row.family_id)
        if existing is None:
            families[row.family_id] = SessionInfo(
                family_id=row.family_id,
                created_at=row.created_at,
                ip=str(row.ip) if row.ip is not None else None,
                user_agent=row.user_agent,
                current=False,
            )
        else:
            # Latest token of the family carries the most recent activity meta.
            families[row.family_id] = SessionInfo(
                family_id=row.family_id,
                created_at=existing.created_at,
                ip=str(row.ip) if row.ip is not None else None,
                user_agent=row.user_agent,
                current=False,
            )
    current_family: uuid.UUID | None = None
    if current_refresh_raw:
        tok = session.execute(
            select(RefreshToken).where(RefreshToken.token_hash == token_hash(current_refresh_raw))
        ).scalar_one_or_none()
        if (
            tok is not None
            and tok.user_id == principal_user_id
            and tok.revoked_at is None
            and tok.expires_at > current
        ):
            current_family = tok.family_id
    # Session created_at = family creation time: min(created_at) across ALL
    # tokens of the family (rotated ancestors included), not the time of the
    # first still-active token. No schema change needed.
    family_created: dict[uuid.UUID, datetime] = {}
    if families:
        created_rows = session.execute(
            select(RefreshToken.family_id, func.min(RefreshToken.created_at))
            .where(RefreshToken.family_id.in_(list(families.keys())))
            .group_by(RefreshToken.family_id)
        ).all()
        family_created = {fid: created for fid, created in created_rows}
    result = [
        SessionInfo(
            family_id=info.family_id,
            created_at=family_created.get(info.family_id, info.created_at),
            ip=info.ip,
            user_agent=info.user_agent,
            current=info.family_id == current_family,
        )
        for info in families.values()
    ]
    return sorted(result, key=lambda i: i.created_at, reverse=True)


def revoke_session(
    session: Session,
    *,
    principal_user_id: uuid.UUID,
    family_id: uuid.UUID,
    meta: RequestMeta,
    current_refresh_raw: str | None = None,
    now: datetime | None = None,
) -> bool:
    """Revoke one of the principal's sessions (families); others' -> 404.

    Returns True when the revoked family is the one of the presented refresh
    cookie (the caller should clear that cookie).
    """
    current = now or datetime.now(UTC)
    # Unified lock order: users row first, then the family's refresh token rows.
    if _lock_user(session, principal_user_id) is None:
        session.rollback()
        raise AuthFlowError(404, "not_found", "Session not found")
    owned = session.execute(
        select(RefreshToken.id)
        .where(RefreshToken.family_id == family_id, RefreshToken.user_id == principal_user_id)
        .limit(1)
    ).first()
    if owned is None:
        session.rollback()
        raise AuthFlowError(404, "not_found", "Session not found")
    was_current = False
    if current_refresh_raw:
        cur = session.execute(
            select(RefreshToken.family_id).where(
                RefreshToken.token_hash == token_hash(current_refresh_raw),
                RefreshToken.user_id == principal_user_id,
            )
        ).first()
        was_current = cur is not None and cur[0] == family_id
    revoked = _revoke_family(session, family_id, reason="session_revoked", now=current)
    if revoked:
        _audit(
            session,
            meta,
            actor_type="user",
            actor_id=principal_user_id,
            action="session.revoke",
            target_type="refresh_family",
            target_id=family_id,
        )
    session.commit()
    return was_current
