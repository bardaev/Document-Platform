"""Minimal upload authentication (stage 4, D-044) — compatible with stage 5.

Verifies `Authorization: Bearer <JWT HS256>` (D-006, SECURITY.md §5) and
`Authorization: ApiKey dpk_...` (SECURITY.md §7). Login/registration/refresh
flows belong to stage 5 and are NOT implemented here. The user identity comes
ONLY from the verified credential — never from client-supplied metadata.

Secrets are read from secret files at startup; values are never logged and
never included in error messages. Secret comparison is constant-time.
"""

from __future__ import annotations

import hashlib
import hmac
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import jwt
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth.models import ApiKey, User
from app.core.secrets import SecretError, read_secret_file

MIN_JWT_SECRET_BYTES = 32  # >= 256 bit (SECURITY.md §5)
API_KEY_PREFIX = "dpk_"


class AuthError(Exception):
    """Authentication/authorization failure; message is safe to expose."""

    def __init__(self, message: str = "Authentication required", *, status: int = 401) -> None:
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class Principal:
    user_id: uuid.UUID
    role: str
    kind: str  # "jwt" | "api_key"
    scopes: tuple[str, ...] = ()


def load_jwt_secret(path: Path | None) -> str:
    if path is None:
        raise SecretError("jwt secret file not configured")
    secret = read_secret_file(path)
    if len(secret.encode("utf-8")) < MIN_JWT_SECRET_BYTES:
        raise SecretError("jwt secret must be at least 256 bits")
    return secret


def verify_internal_token(provided: str | None, expected: str) -> bool:
    if not provided:
        return False
    return hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))


def _active_user(session: Session, user_id: uuid.UUID) -> User:
    user = session.get(User, user_id)
    if user is None or not user.is_active:
        raise AuthError("Invalid credentials")
    if user.locked_until is not None and user.locked_until > datetime.now(UTC):
        raise AuthError("Account is temporarily locked")
    return user


def _verify_jwt(session: Session, token: str, secret: str) -> Principal:
    try:
        claims = jwt.decode(
            token,
            secret,
            algorithms=["HS256"],
            options={"require": ["exp", "iat", "sub"]},
        )
    except jwt.PyJWTError:
        raise AuthError("Invalid credentials") from None
    if claims.get("typ") != "access":
        raise AuthError("Invalid credentials")
    claim_role = claims.get("role")
    if claim_role not in ("admin", "user"):
        # role is mandatory; a token without a valid role claim is rejected.
        raise AuthError("Invalid credentials")
    try:
        user_id = uuid.UUID(str(claims["sub"]))
    except (ValueError, KeyError):
        raise AuthError("Invalid credentials") from None
    user = _active_user(session, user_id)
    # The DB is the source of truth: a token issued for another role (stale
    # after demotion/promotion) must not be honored — reject, never upgrade.
    if user.role != claim_role:
        raise AuthError("Invalid credentials")
    return Principal(user_id=user.id, role=user.role, kind="jwt")


def _verify_api_key(session: Session, key: str, required_scope: str | None) -> Principal:
    if not key.startswith(API_KEY_PREFIX):
        raise AuthError("Invalid credentials")
    key_hash = hashlib.sha256(key.encode("utf-8")).hexdigest()
    row = session.execute(select(ApiKey).where(ApiKey.key_hash == key_hash)).scalar_one_or_none()
    now = datetime.now(UTC)
    if row is None or row.revoked_at is not None:
        raise AuthError("Invalid credentials")
    if row.expires_at is not None and row.expires_at <= now:
        raise AuthError("Invalid credentials")
    user = _active_user(session, row.user_id)
    scopes = tuple(row.scopes)
    if required_scope is not None:
        allowed = required_scope in scopes or (user.role == "admin" and "admin:*" in scopes)
        if not allowed:
            raise AuthError("Insufficient scope", status=403)
    return Principal(user_id=user.id, role=user.role, kind="api_key", scopes=scopes)


def authenticate(
    session: Session,
    authorization: str | None,
    *,
    jwt_secret: str,
    required_scope: str | None = None,
) -> Principal:
    """Resolve the principal from the Authorization header or raise AuthError."""
    if not authorization:
        raise AuthError("Authentication required")
    parts = authorization.split(None, 1)
    if len(parts) != 2:
        raise AuthError("Invalid credentials")
    scheme, value = parts[0], parts[1].strip()
    if scheme.lower() == "bearer":
        return _verify_jwt(session, value, jwt_secret)
    if scheme.lower() == "apikey":
        return _verify_api_key(session, value, required_scope)
    raise AuthError("Invalid credentials")


def mint_access_token(user: User, secret: str, *, ttl_minutes: int = 15) -> str:
    """Stage-4 stopgap issuance (CLI, admin tooling) until stage 5 login flow.

    Claims follow D-006/SECURITY.md §5 exactly so stage 5 tokens verify here
    and these tokens verify in stage 5.
    """
    now = datetime.now(UTC)
    claims = {
        "sub": str(user.id),
        "role": user.role,
        "iat": int(now.timestamp()),
        "exp": int(now.timestamp()) + ttl_minutes * 60,
        "jti": str(uuid.uuid4()),
        "typ": "access",
    }
    return jwt.encode(claims, secret, algorithm="HS256")
