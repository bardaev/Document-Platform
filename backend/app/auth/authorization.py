"""Centralized authentication/authorization (stage 5.2, D-046, SECURITY.md §5–7).

Every protected endpoint declares an explicit AccessPolicy through the
`require_access(policy)` FastAPI dependency; routers never re-implement token
parsing, role/scope checks or ownership rules. Failures use one mapping:
invalid/absent credential -> 401 unauthorized; insufficient role/scope -> 403
forbidden; foreign/missing resource -> 404 not_found (IDOR-safe, SECURITY §1).

Roles are fixed (`admin`, `user`); PostgreSQL is the source of truth. API key
scopes are checked against the owner's current role on every request, so a
demoted admin's stale `admin:*` key cannot retain admin privileges.
"""

from __future__ import annotations

import threading
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any

from fastapi import Depends, FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from sqlalchemy import or_, update
from sqlalchemy.orm import Session, sessionmaker

from app.auth.models import ApiKey
from app.auth.service import (
    SCOPE_ADMIN,
    SCOPE_FILES_READ,
    SCOPE_FILES_WRITE,
    AuthError,
    JwtKeyring,
    Principal,
    api_key_has_scope,
    authenticate,
)
from app.core.errors import _envelope

API_KEY_LAST_USED_INTERVAL_S = 60.0


@dataclass(frozen=True)
class AccessPolicy:
    """Declarative access rule for one endpoint."""

    scopes: tuple[str, ...] = ()
    roles: tuple[str, ...] | None = None
    allow_jwt: bool = True
    allow_api_key: bool = True


# Explicit policies (JWT is role-based; API keys additionally need a scope).
AUTH_MANAGEMENT = AccessPolicy(allow_jwt=True, allow_api_key=False)
FILES_READ = AccessPolicy(scopes=(SCOPE_FILES_READ,), allow_api_key=True)
FILES_WRITE = AccessPolicy(scopes=(SCOPE_FILES_WRITE,), allow_api_key=True)
ADMIN_ONLY = AccessPolicy(scopes=(SCOPE_ADMIN,), roles=("admin",), allow_api_key=True)


def enforce_access(principal: Principal, policy: AccessPolicy) -> None:
    """Apply role and scope rules; raise AuthError(401/403) on denial."""
    if principal.kind == "jwt":
        if not policy.allow_jwt:
            raise AuthError("JWT authentication is not accepted for this endpoint", status=403)
    elif principal.kind == "api_key":
        if not policy.allow_api_key:
            raise AuthError("API keys are not accepted for this endpoint", status=403)
        # An endpoint reachable by API keys MUST declare at least one scope:
        # a missing scope declaration fails closed instead of becoming open.
        if not policy.scopes or not any(
            api_key_has_scope(principal.role, principal.scopes, scope) for scope in policy.scopes
        ):
            raise AuthError("Insufficient scope", status=403)
    else:
        raise AuthError("Invalid credentials")

    if policy.roles is not None and principal.role not in policy.roles:
        raise AuthError("Forbidden", status=403)


def require_owner(
    principal: Principal,
    owner_id: uuid.UUID,
    *,
    allow_admin: bool = False,
    resource: str = "Resource",
) -> None:
    """Owner check (IDOR-safe): foreign and missing resources both yield 404.

    `allow_admin` is opt-in per endpoint; API key management never enables it
    (even an admin manages only their own keys, D-046).
    """
    if principal.user_id == owner_id:
        return
    if allow_admin and principal.role == "admin":
        return
    raise AuthError(f"{resource} not found", status=404, code="not_found")


class ApiKeyUsageTracker:
    """In-process throttle for api_keys.last_used_at updates (SECURITY §7).

    Avoids a DB write on every request; the SQL UPDATE itself is conditional
    on the old value, so concurrent processes cannot regress the timestamp.
    """

    def __init__(self, interval_s: float = API_KEY_LAST_USED_INTERVAL_S) -> None:
        self.interval_s = interval_s
        self._seen: dict[uuid.UUID, float] = {}
        self._lock = threading.Lock()

    def should_update(self, key_id: uuid.UUID, now_monotonic: float | None = None) -> bool:
        now = time.monotonic() if now_monotonic is None else now_monotonic
        with self._lock:
            previous = self._seen.get(key_id)
            if previous is not None and now - previous < self.interval_s:
                return False
            self._seen[key_id] = now
            if len(self._seen) > 10_000:
                cutoff = now - max(self.interval_s, 1.0)
                self._seen = {k: v for k, v in self._seen.items() if v >= cutoff}
            return True


def touch_api_key_last_used(
    session: Session,
    key_id: uuid.UUID,
    tracker: ApiKeyUsageTracker,
    *,
    now: datetime | None = None,
) -> bool:
    """Persist last_used_at at most once per interval per process."""
    if not tracker.should_update(key_id):
        return False
    current = now or datetime.now(UTC)
    cutoff = current - timedelta(seconds=tracker.interval_s)
    session.execute(
        update(ApiKey)
        .where(
            ApiKey.id == key_id,
            ApiKey.revoked_at.is_(None),
            or_(ApiKey.last_used_at.is_(None), ApiKey.last_used_at <= cutoff),
        )
        .values(last_used_at=current)
    )
    session.commit()
    return True


def resolve_principal(
    session: Session,
    authorization: str | None,
    *,
    keyring: JwtKeyring,
    policy: AccessPolicy,
    tracker: ApiKeyUsageTracker,
    now: datetime | None = None,
) -> Principal:
    """Single synchronous auth/authz path shared by HTTP deps and internal hooks.

    Authenticates the credential, applies the endpoint policy, and only after
    both succeed records API key usage throttled via `touch_api_key_last_used`
    (invalid credentials or insufficient scope never touch last_used_at).
    """
    principal = authenticate(session, authorization, keyring=keyring)
    enforce_access(principal, policy)
    if principal.kind == "api_key" and principal.api_key_id is not None:
        touch_api_key_last_used(session, principal.api_key_id, tracker, now=now)
    return principal


def get_usage_tracker(state: Any) -> ApiKeyUsageTracker:
    tracker: ApiKeyUsageTracker | None = getattr(state, "api_key_usage_tracker", None)
    if tracker is None:
        tracker = ApiKeyUsageTracker()
        state.api_key_usage_tracker = tracker
    return tracker


def _state(request: Request) -> tuple[JwtKeyring | None, sessionmaker[Session] | None]:
    state = request.app.state
    return (
        getattr(state, "jwt_keyring", None),
        getattr(state, "sync_session_factory", None),
    )


async def _resolve_principal(request: Request, policy: AccessPolicy) -> Principal:
    keyring, factory = _state(request)
    if keyring is None or factory is None:
        raise AuthError("Authentication is not configured", status=503, code="service_unavailable")
    tracker = get_usage_tracker(request.app.state)
    authorization = request.headers.get("Authorization")

    def work() -> Principal:
        with factory() as session:
            return resolve_principal(
                session,
                authorization,
                keyring=keyring,
                policy=policy,
                tracker=tracker,
            )

    return await run_in_threadpool(work)


def require_access(
    policy: AccessPolicy,
) -> Callable[[Request], Awaitable[Principal]]:
    """Build a FastAPI dependency enforcing `policy` for the request."""

    async def dependency(request: Request) -> Principal:
        return await _resolve_principal(request, policy)

    return dependency


def register_authorization_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(AuthError)
    async def auth_error_handler(request: Request, exc: AuthError) -> JSONResponse:
        return _envelope(exc.status, exc.code, str(exc))


# Reusable FastAPI annotation dependencies (endpoints declare the policy by
# type; the check itself is never duplicated in routers).
AuthManagementPrincipal = Annotated[Principal, Depends(require_access(AUTH_MANAGEMENT))]
FilesReadPrincipal = Annotated[Principal, Depends(require_access(FILES_READ))]
FilesWritePrincipal = Annotated[Principal, Depends(require_access(FILES_WRITE))]
AdminPrincipal = Annotated[Principal, Depends(require_access(ADMIN_ONLY))]
