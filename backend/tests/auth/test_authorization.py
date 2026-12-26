"""Centralized authorization policies, ownership and API-key usage tracker."""

from __future__ import annotations

import uuid

import pytest

from app.auth.authorization import (
    ADMIN_ONLY,
    AUTH_MANAGEMENT,
    FILES_READ,
    FILES_WRITE,
    AccessPolicy,
    ApiKeyUsageTracker,
    enforce_access,
    require_owner,
)
from app.auth.service import (
    SCOPE_ADMIN,
    SCOPE_FILES_READ,
    SCOPE_FILES_WRITE,
    SCOPE_JOBS_READ,
    AuthError,
    Principal,
    api_key_has_scope,
)


def _jwt(role: str = "user") -> Principal:
    return Principal(user_id=uuid.uuid4(), role=role, kind="jwt")


def _key(role: str, scopes: tuple[str, ...]) -> Principal:
    return Principal(
        user_id=uuid.uuid4(),
        role=role,
        kind="api_key",
        scopes=scopes,
        api_key_id=uuid.uuid4(),
    )


def test_jwt_passes_role_based_policies() -> None:
    enforce_access(_jwt("user"), AUTH_MANAGEMENT)
    enforce_access(_jwt("admin"), AUTH_MANAGEMENT)
    enforce_access(_jwt("user"), FILES_READ)
    enforce_access(_jwt("admin"), FILES_WRITE)
    enforce_access(_jwt("admin"), ADMIN_ONLY)
    with pytest.raises(AuthError) as exc:
        enforce_access(_jwt("user"), ADMIN_ONLY)
    assert exc.value.status == 403 and exc.value.code == "forbidden"


def test_api_keys_rejected_on_auth_management_endpoints() -> None:
    with pytest.raises(AuthError) as exc:
        enforce_access(_key("admin", (SCOPE_FILES_READ, SCOPE_ADMIN)), AUTH_MANAGEMENT)
    assert exc.value.status == 403
    assert exc.value.code == "forbidden"


def test_api_key_scope_checks_and_admin_wildcard() -> None:
    enforce_access(_key("user", (SCOPE_FILES_READ,)), FILES_READ)
    with pytest.raises(AuthError) as exc:
        enforce_access(_key("user", (SCOPE_FILES_READ,)), FILES_WRITE)
    assert exc.value.status == 403

    # admin:* is a wildcard only for an admin role.
    enforce_access(_key("admin", (SCOPE_ADMIN,)), FILES_READ)
    enforce_access(_key("admin", (SCOPE_ADMIN,)), ADMIN_ONLY)
    with pytest.raises(AuthError):
        enforce_access(_key("admin", (SCOPE_FILES_READ,)), ADMIN_ONLY)
    with pytest.raises(AuthError):
        enforce_access(_key("user", (SCOPE_ADMIN,)), FILES_READ)
    with pytest.raises(AuthError):
        enforce_access(_key("user", (SCOPE_ADMIN,)), ADMIN_ONLY)


def test_api_key_endpoint_without_declared_scope_fails_closed() -> None:
    with pytest.raises(AuthError) as exc:
        enforce_access(_key("admin", (SCOPE_ADMIN,)), AccessPolicy(allow_api_key=True))
    assert exc.value.status == 403


def test_api_key_has_scope_role_boundary() -> None:
    assert api_key_has_scope("user", (SCOPE_FILES_READ,), SCOPE_FILES_READ)
    assert not api_key_has_scope("user", (SCOPE_FILES_READ,), SCOPE_FILES_WRITE)
    assert not api_key_has_scope("user", (SCOPE_ADMIN,), SCOPE_FILES_READ)
    assert not api_key_has_scope("user", (SCOPE_ADMIN,), SCOPE_ADMIN)
    assert api_key_has_scope("admin", (SCOPE_ADMIN,), SCOPE_FILES_READ)
    assert api_key_has_scope("admin", (SCOPE_ADMIN,), SCOPE_ADMIN)
    assert not api_key_has_scope("admin", (SCOPE_JOBS_READ,), SCOPE_FILES_READ)


def test_require_owner_or_404() -> None:
    owner = uuid.uuid4()
    stranger = uuid.uuid4()
    user = Principal(user_id=owner, role="user", kind="jwt")
    other = Principal(user_id=stranger, role="user", kind="jwt")
    admin = Principal(user_id=stranger, role="admin", kind="jwt")

    require_owner(user, owner)
    with pytest.raises(AuthError) as exc:
        require_owner(other, owner, resource="API key")
    assert exc.value.status == 404 and exc.value.code == "not_found"
    # Admin requires explicit opt-in per endpoint; ownership never defaults open.
    with pytest.raises(AuthError):
        require_owner(admin, owner)
    require_owner(admin, owner, allow_admin=True)


def test_auth_error_default_codes() -> None:
    assert AuthError().code == "unauthorized"
    assert AuthError(status=403).code == "forbidden"
    assert AuthError(status=404).code == "not_found"
    assert AuthError(status=503).code == "service_unavailable"


def test_api_key_usage_tracker_throttles_and_prunes() -> None:
    tracker = ApiKeyUsageTracker(interval_s=60)
    key = uuid.uuid4()
    assert tracker.should_update(key, now_monotonic=100.0)
    assert not tracker.should_update(key, now_monotonic=130.0)
    assert tracker.should_update(key, now_monotonic=161.0)
    # Many keys: old entries are pruned instead of growing unboundedly.
    for index in range(10_001):
        tracker.should_update(uuid.uuid4(), now_monotonic=1000.0 + index)
    assert len(tracker._seen) < 200  # noqa: SLF001 - old entries pruned


def test_every_api_route_is_explicitly_classified() -> None:
    """Guard against unprotected endpoints from forgotten checks.

    Any new /api/v1 route must be added here with an explicit decision
    (public vs protected), forcing a review of its authorization policy.
    """
    from app.core.config import Settings
    from app.main import create_app

    schema = create_app(Settings()).openapi()
    public = {
        ("/api/v1/auth/login", "POST"),
        ("/api/v1/auth/refresh", "POST"),
    }
    protected = {
        ("/api/v1/auth/logout", "POST"),
        ("/api/v1/auth/me", "GET"),
        ("/api/v1/auth/password", "POST"),
        ("/api/v1/auth/sessions", "GET"),
        ("/api/v1/auth/sessions/{family_id}", "DELETE"),
        ("/api/v1/auth/ws-ticket", "POST"),
        ("/api/v1/auth/api-keys", "GET"),
        ("/api/v1/auth/api-keys", "POST"),
        ("/api/v1/auth/api-keys/{key_id}", "DELETE"),
        ("/api/v1/uploads/{upload_id}", "GET"),
        ("/api/v1/users", "GET"),
        ("/api/v1/users", "POST"),
        ("/api/v1/users/{user_id}", "GET"),
        ("/api/v1/users/{user_id}", "PATCH"),
        ("/api/v1/users/{user_id}", "DELETE"),
        ("/api/v1/users/{user_id}/unlock", "POST"),
        ("/api/v1/files", "GET"),
        ("/api/v1/files/{file_id}", "GET"),
        ("/api/v1/files/{file_id}", "PATCH"),
        ("/api/v1/files/{file_id}", "DELETE"),
        ("/api/v1/files/{file_id}/trash", "POST"),
        ("/api/v1/files/{file_id}/restore", "POST"),
        ("/api/v1/files/{file_id}/download", "GET"),
        ("/api/v1/folders", "GET"),
        ("/api/v1/folders", "POST"),
        ("/api/v1/folders/{folder_id}", "GET"),
        ("/api/v1/folders/{folder_id}", "PATCH"),
    }
    actual: set[tuple[str, str]] = set()
    for path, operations in schema["paths"].items():
        if not path.startswith("/api/v1/"):
            continue
        for method in operations:
            if method.upper() in {"GET", "POST", "PUT", "PATCH", "DELETE"}:
                actual.add((path, method.upper()))
    assert actual == public | protected
    assert public.isdisjoint(protected)


def test_public_auth_policy_is_explicit() -> None:
    # Guards accidental loosening of policy definitions.
    assert AUTH_MANAGEMENT.allow_api_key is False
    assert FILES_READ.scopes == ("files:read",)
    assert FILES_WRITE.scopes == ("files:write",)
    assert ADMIN_ONLY.roles == ("admin",)
    assert ADMIN_ONLY.scopes == ("admin:*",)
