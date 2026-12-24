"""Auth verification core (D-006/D-045, SECURITY.md §5/§7).

Verifies `Authorization: Bearer <JWT HS256>` and `Authorization: ApiKey
dpk_...`. The user identity comes ONLY from the verified credential. Secrets
are read from secret files at startup; values are never logged and never
included in error messages. Secret comparison is constant-time.

JWT key rotation (D-045): the `kid` header/claim selects the verification key;
the current key signs, an optional previous key verifies only for the grace
window. Unknown/missing/mismatched kid is rejected. Tokens issued before the
user's last password change (iat < password_changed_at) are rejected.
"""

from __future__ import annotations

import hashlib
import hmac
import math
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import jwt
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth.models import ApiKey, User
from app.core.config import Settings
from app.core.secrets import SecretError, read_secret_file

MIN_JWT_SECRET_BYTES = 32  # >= 256 bit (SECURITY.md §5)
API_KEY_PREFIX = "dpk_"
API_KEY_PREFIX_LENGTH = 12  # "dpk_" + 8 chars for display (DATABASE.md §3.3)
API_KEY_SECRET_BYTES = 32  # 256-bit entropy -> 43 url-safe chars (SECURITY.md §7)
JWT_ALGORITHM = "HS256"

# API key scopes (SECURITY.md §7, API_SPECIFICATION.md §1.1, D-046).
SCOPE_FILES_READ = "files:read"
SCOPE_FILES_WRITE = "files:write"
SCOPE_JOBS_READ = "jobs:read"
SCOPE_JOBS_WRITE = "jobs:write"
SCOPE_NOTIFICATIONS_READ = "notifications:read"
SCOPE_ADMIN = "admin:*"
USER_SCOPES: tuple[str, ...] = (
    SCOPE_FILES_READ,
    SCOPE_FILES_WRITE,
    SCOPE_JOBS_READ,
    SCOPE_JOBS_WRITE,
    SCOPE_NOTIFICATIONS_READ,
)
ALLOWED_SCOPES: tuple[str, ...] = USER_SCOPES + (SCOPE_ADMIN,)

# Brute-force policy (SECURITY.md §10, D-045).
MAX_FAILED_ATTEMPTS = 5
LOCKOUT_BASE_SECONDS = 15 * 60
LOCKOUT_MAX_SECONDS = 24 * 3600


class AuthError(Exception):
    """Authentication/authorization failure; message is safe to expose."""

    def __init__(
        self,
        message: str = "Authentication required",
        *,
        status: int = 401,
        code: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code or {
            401: "unauthorized",
            403: "forbidden",
            404: "not_found",
            503: "service_unavailable",
        }.get(status, "forbidden")


@dataclass(frozen=True)
class Principal:
    user_id: uuid.UUID
    role: str
    kind: str  # "jwt" | "api_key"
    scopes: tuple[str, ...] = ()
    api_key_id: uuid.UUID | None = None


def api_key_has_scope(role: str, scopes: tuple[str, ...], required_scope: str) -> bool:
    """Check an API key scope against its owner's CURRENT role (D-046).

    `admin:*` is a wildcard ONLY for a user whose DB role is admin; a stale
    key carrying admin:* after demotion never gains admin rights. The other
    direction is also role-bound: `admin:*` satisfies admin-scoped endpoints
    only for an admin.
    """
    has_admin_scope = SCOPE_ADMIN in scopes
    if required_scope.startswith("admin:"):
        return role == "admin" and required_scope in scopes
    if required_scope in scopes:
        return True
    return role == "admin" and has_admin_scope


@dataclass(frozen=True)
class JwtKeyring:
    """Current (signing) key plus optional previous key for verification only."""

    current_kid: str
    current_secret: str
    previous_kid: str | None = None
    previous_secret: str | None = None

    def signing_key(self) -> tuple[str, str]:
        return self.current_kid, self.current_secret

    def verification_key(self, kid: object) -> str | None:
        if not isinstance(kid, str) or not kid:
            return None
        if kid == self.current_kid:
            return self.current_secret
        if self.previous_kid and self.previous_secret and kid == self.previous_kid:
            return self.previous_secret
        return None


def _load_secret(path: Path, *, label: str) -> str:
    secret = read_secret_file(path)
    if len(secret.encode("utf-8")) < MIN_JWT_SECRET_BYTES:
        raise SecretError(f"{label} must be at least 256 bits")
    return secret


def load_jwt_secret(path: Path | None) -> str:
    if path is None:
        raise SecretError("jwt secret file not configured")
    return _load_secret(path, label="jwt secret")


def load_jwt_keyring(settings: Settings) -> JwtKeyring:
    """Build the keyring from Settings secret files (D-045).

    Rotation is driven by DP_JWT_PREVIOUS_KID: when it is unset/empty the
    previous key is INACTIVE and its secret file is ignored (Compose always
    mounts the placeholder jwt_secret_previous file). When the previous kid
    is set, its secret file must exist and be valid (fail-closed). The
    previous kid must differ from the current one.
    """
    current_secret = load_jwt_secret(settings.jwt_secret_file)
    previous_kid = settings.jwt_previous_kid
    previous_secret: str | None = None
    if previous_kid is not None:
        if settings.jwt_previous_secret_file is None:
            raise SecretError("previous JWT key requires DP_JWT_PREVIOUS_SECRET_FILE")
        if previous_kid == settings.jwt_kid:
            raise SecretError("previous JWT kid must differ from the current kid")
        previous_secret = _load_secret(
            settings.jwt_previous_secret_file, label="previous jwt secret"
        )
    return JwtKeyring(
        current_kid=settings.jwt_kid,
        current_secret=current_secret,
        previous_kid=previous_kid,
        previous_secret=previous_secret,
    )


def verify_internal_token(provided: str | None, expected: str) -> bool:
    if not provided:
        return False
    return hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))


def lockout_seconds(failed_attempts: int) -> int:
    """15 min × 2^(n-5), capped at 24 h (SECURITY.md §10)."""
    exponent = max(0, min(failed_attempts - MAX_FAILED_ATTEMPTS, 16))
    return min(LOCKOUT_BASE_SECONDS * (1 << exponent), LOCKOUT_MAX_SECONDS)


def _active_user(session: Session, user_id: uuid.UUID) -> User:
    user = session.get(User, user_id)
    if user is None or not user.is_active:
        raise AuthError("Invalid credentials")
    if user.locked_until is not None and user.locked_until > datetime.now(UTC):
        raise AuthError("Account is temporarily locked")
    return user


def _verify_jwt(session: Session, token: str, keyring: JwtKeyring) -> Principal:
    try:
        header = jwt.get_unverified_header(token)
    except jwt.PyJWTError:
        raise AuthError("Invalid credentials") from None
    kid = header.get("kid")
    secret = keyring.verification_key(kid)
    if secret is None:
        # Unknown or missing kid: reject, never guess a key.
        raise AuthError("Invalid credentials")
    try:
        # Algorithm is fixed server-side, never taken from the token header.
        claims = jwt.decode(
            token,
            secret,
            algorithms=[JWT_ALGORITHM],
            # iat may be up to +1s (ceil of password_changed_at, D-045);
            # PyJWT's future-iat check is replaced by the explicit
            # password_changed_at rule below. exp stays verified by PyJWT.
            options={"require": ["exp", "iat", "sub", "jti"], "verify_iat": False},
        )
    except jwt.PyJWTError:
        raise AuthError("Invalid credentials") from None
    if claims.get("typ") != "access" or claims.get("kid") != kid:
        raise AuthError("Invalid credentials")
    try:
        # jti is mandatory and must be a valid UUID (minted per token).
        uuid.UUID(str(claims.get("jti")))
    except (ValueError, TypeError, AttributeError):
        raise AuthError("Invalid credentials") from None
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
    try:
        iat = float(claims["iat"])
    except (TypeError, ValueError):
        raise AuthError("Invalid credentials") from None
    changed = user.password_changed_at
    if changed is not None and iat < changed.timestamp():
        # Token predates the last password change (D-045): invalid.
        raise AuthError("Invalid credentials")
    return Principal(user_id=user.id, role=user.role, kind="jwt")


def _verify_api_key(session: Session, key: str, required_scope: str | None) -> Principal:
    # Every failure path returns the same generic 401: responses must not
    # reveal whether a prefix/hash matched or why the key was rejected.
    if not key.startswith(API_KEY_PREFIX):
        raise AuthError("Invalid credentials")
    key_hash = hashlib.sha256(key.encode("utf-8")).hexdigest()
    row = session.execute(select(ApiKey).where(ApiKey.key_hash == key_hash)).scalar_one_or_none()
    now = datetime.now(UTC)
    if row is None or row.revoked_at is not None:
        raise AuthError("Invalid credentials")
    if row.expires_at is not None and row.expires_at <= now:
        raise AuthError("Invalid credentials")
    try:
        user = _active_user(session, row.user_id)
    except AuthError:
        # Inactive/locked owner must look identical to an invalid key.
        raise AuthError("Invalid credentials") from None
    scopes = tuple(row.scopes)
    if required_scope is not None and not api_key_has_scope(user.role, scopes, required_scope):
        raise AuthError("Insufficient scope", status=403)
    return Principal(
        user_id=user.id,
        role=user.role,
        kind="api_key",
        scopes=scopes,
        api_key_id=row.id,
    )


def authenticate(
    session: Session,
    authorization: str | None,
    *,
    keyring: JwtKeyring,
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
        return _verify_jwt(session, value, keyring)
    if scheme.lower() == "apikey":
        return _verify_api_key(session, value, required_scope)
    raise AuthError("Invalid credentials")


def mint_access_token(
    user: User,
    keyring: JwtKeyring,
    *,
    ttl_minutes: int = 15,
    now: datetime | None = None,
) -> str:
    """Issue an access JWT signed with the current key (kid in header+claims).

    `iat` is never earlier than ceil(password_changed_at), so a token minted
    right after a password change is accepted by the iat rule (D-045).
    """
    current = now or datetime.now(UTC)
    changed = getattr(user, "password_changed_at", None)
    iat = int(current.timestamp())
    if changed is not None:
        iat = max(iat, math.ceil(changed.timestamp()))
    exp = iat + ttl_minutes * 60
    kid, secret = keyring.signing_key()
    claims = {
        "sub": str(user.id),
        "role": user.role,
        "iat": iat,
        "exp": exp,
        "jti": str(uuid.uuid4()),
        "typ": "access",
        "kid": kid,
    }
    return jwt.encode(claims, secret, algorithm=JWT_ALGORITHM, headers={"kid": kid})
