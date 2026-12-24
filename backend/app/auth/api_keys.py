"""API keys CRUD service (stage 5.2, D-046, API_SPECIFICATION.md §4.1).

Keys are owned by their user; even admin endpoints here are owner-scoped
(no cross-user key management through user endpoints). Only the SHA256 hash
is stored; the full `dpk_...` secret is returned exactly once on creation.
Audit payloads contain safe metadata only (never the secret, hash, or a
recoverable prefix of the secret).
"""

from __future__ import annotations

import hashlib
import secrets
import unicodedata
import uuid
from datetime import UTC, datetime

from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.audit import recorder
from app.auth.authorization import require_owner
from app.auth.flows import AuthFlowError, RequestMeta
from app.auth.models import ApiKey
from app.auth.service import (
    ALLOWED_SCOPES,
    API_KEY_PREFIX,
    API_KEY_PREFIX_LENGTH,
    API_KEY_SECRET_BYTES,
    SCOPE_ADMIN,
    AuthError,
    Principal,
)

API_KEY_NAME_MAX_LENGTH = 100
_NAME_CONSTRAINT = "uq_api_keys_user_id_name"
_HASH_CONSTRAINT = "uq_api_keys_key_hash"


def _constraint_name(exc: IntegrityError) -> str | None:
    orig = getattr(exc, "orig", None)
    diag = getattr(orig, "diag", None)
    return getattr(diag, "constraint_name", None)


def _audit(
    session: Session,
    meta: RequestMeta,
    *,
    principal: Principal,
    action: str,
    row: ApiKey,
) -> None:
    payload: dict[str, object] = {
        "name": row.name,
        "key_prefix": row.key_prefix,
        "scopes": list(row.scopes),
    }
    if row.expires_at is not None:
        payload["expires_at"] = row.expires_at.isoformat()
    recorder.record(
        session,
        actor_type="user",
        actor_id=principal.user_id,
        action=action,
        target_type="api_key",
        target_id=row.id,
        payload=payload,
        request_id=meta.request_id,
        ip=meta.ip,
        user_agent=meta.user_agent,
    )


def _validate_create(
    principal: Principal,
    name: str,
    scopes: list[str],
    expires_at: datetime | None,
    now: datetime,
) -> tuple[str, list[str], datetime | None]:
    if not isinstance(name, str):
        raise AuthFlowError(400, "validation_error", "Invalid API key name")
    # Block ALL Unicode control characters (Cc: C0, DEL, C1 incl. U+0085/U+009F)
    # before trimming: checking after trim would let trailing C1 whitespace
    # (U+0085) slip through str.strip().
    if any(unicodedata.category(ch) == "Cc" for ch in name):
        raise AuthFlowError(
            400,
            "validation_error",
            "Invalid API key name",
            details={"field": "name"},
        )
    cleaned_name = name.strip()
    if not (1 <= len(cleaned_name) <= API_KEY_NAME_MAX_LENGTH):
        raise AuthFlowError(
            400,
            "validation_error",
            "Invalid API key name",
            details={"field": "name"},
        )
    if not isinstance(scopes, list) or not scopes:
        raise AuthFlowError(
            400,
            "validation_error",
            "At least one scope is required",
            details={"field": "scopes"},
        )
    cleaned: list[str] = []
    for scope in scopes:
        if not isinstance(scope, str) or scope not in ALLOWED_SCOPES:
            raise AuthFlowError(
                400,
                "validation_error",
                "Unknown scope",
                details={"field": "scopes"},
            )
        if scope not in cleaned:
            cleaned.append(scope)
    if SCOPE_ADMIN in cleaned and principal.role != "admin":
        raise AuthFlowError(
            403,
            "forbidden",
            "Scope admin:* requires the admin role",
            details={"field": "scopes"},
        )
    expires_utc: datetime | None = None
    if expires_at is not None:
        if expires_at.tzinfo is None:
            raise AuthFlowError(
                400,
                "validation_error",
                "expires_at must be timezone-aware",
                details={"field": "expires_at"},
            )
        expires_utc = expires_at.astimezone(UTC)
        if expires_utc <= now:
            raise AuthFlowError(
                400,
                "validation_error",
                "expires_at must be in the future",
                details={"field": "expires_at"},
            )
    return cleaned_name, cleaned, expires_utc


def create_api_key(
    session: Session,
    *,
    principal: Principal,
    name: str,
    scopes: list[str],
    expires_at: datetime | None,
    meta: RequestMeta,
    now: datetime | None = None,
) -> tuple[ApiKey, str]:
    current = now or datetime.now(UTC)
    cleaned_name, cleaned_scopes, expires_utc = _validate_create(
        principal, name, scopes, expires_at, current
    )
    row: ApiKey | None = None
    raw = ""
    for _attempt in range(3):
        raw = API_KEY_PREFIX + secrets.token_urlsafe(API_KEY_SECRET_BYTES)
        key_hash = hashlib.sha256(raw.encode("utf-8")).hexdigest()
        row = ApiKey(
            user_id=principal.user_id,
            name=cleaned_name,
            key_prefix=raw[:API_KEY_PREFIX_LENGTH],
            key_hash=key_hash,
            scopes=cleaned_scopes,
            expires_at=expires_utc,
        )
        session.add(row)
        try:
            session.flush()
            break
        except IntegrityError as exc:
            session.rollback()
            constraint = _constraint_name(exc)
            if constraint == _NAME_CONSTRAINT:
                raise AuthFlowError(
                    409,
                    "name_conflict",
                    "API key with this name already exists",
                    details={"field": "name"},
                ) from None
            if constraint == _HASH_CONSTRAINT:
                continue
            raise
    else:
        raise AuthFlowError(409, "conflict", "Could not create API key")
    if row is None:  # pragma: no cover - loop guarantees a row or raises
        raise AuthFlowError(409, "conflict", "Could not create API key")
    _audit(session, meta, principal=principal, action="apikey.create", row=row)
    session.commit()
    return row, raw


def list_api_keys(
    session: Session, *, principal: Principal, now: datetime | None = None
) -> list[ApiKey]:
    """Return CURRENTLY VALID keys of the owner, newest first (D-046).

    Only non-revoked and non-expired keys (`revoked_at IS NULL` and
    `expires_at IS NULL OR expires_at > now`) are listed; contract fields
    only (no secret/hash, no revocation-status field).
    """
    current = now or datetime.now(UTC)
    rows = (
        session.execute(
            select(ApiKey)
            .where(
                ApiKey.user_id == principal.user_id,
                ApiKey.revoked_at.is_(None),
                or_(ApiKey.expires_at.is_(None), ApiKey.expires_at > current),
            )
            .order_by(ApiKey.created_at.desc(), ApiKey.id.desc())
        )
        .scalars()
        .all()
    )
    return list(rows)


def revoke_api_key(
    session: Session,
    *,
    principal: Principal,
    key_id: uuid.UUID,
    meta: RequestMeta,
    now: datetime | None = None,
) -> None:
    """Idempotently revoke an owned key; foreign/missing -> 404 (D-046).

    Audit `apikey.revoke` is written only on the first actual revocation.
    """
    current = now or datetime.now(UTC)
    row = session.execute(
        select(ApiKey).where(ApiKey.id == key_id).with_for_update()
    ).scalar_one_or_none()
    if row is None:
        raise AuthFlowError(404, "not_found", "API key not found")
    try:
        # Admin does NOT get access to other users' keys (D-046).
        require_owner(principal, row.user_id, allow_admin=False, resource="API key")
    except AuthError as exc:
        session.rollback()
        raise AuthFlowError(exc.status, exc.code, str(exc)) from None
    if row.revoked_at is not None:
        session.rollback()
        return
    row.revoked_at = current
    _audit(session, meta, principal=principal, action="apikey.revoke", row=row)
    session.commit()
