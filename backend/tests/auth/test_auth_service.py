"""Minimal upload auth verification (stage 4, D-044) — deterministic unit tests.

DB access is stubbed; real-DB behavior is covered by tests/db integration.
"""

from __future__ import annotations

import hashlib
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import jwt
import pytest

from app.auth.models import ApiKey, User
from app.auth.service import (
    AuthError,
    authenticate,
    load_jwt_secret,
    mint_access_token,
    verify_internal_token,
)
from app.core.secrets import SecretError

SECRET = "unit-test-secret-0123456789-0123456789-abcdef"  # >= 256 bit


class _Result:
    def __init__(self, row: object) -> None:
        self._row = row

    def scalar_one_or_none(self) -> object:
        return self._row


class _StubSession:
    def __init__(self, user: User | None = None, api_key: ApiKey | None = None) -> None:
        self._user = user
        self._api_key = api_key

    def get(self, model: type, ident: object) -> object:
        if model is User and self._user is not None and self._user.id == ident:
            return self._user
        return None

    def execute(self, stmt: object) -> _Result:
        return _Result(self._api_key)


def _user(**overrides: object) -> User:
    base: dict = {
        "id": uuid.uuid4(),
        "username": "tester",
        "password_hash": "x",
        "role": "user",
        "is_active": True,
        "locked_until": None,
    }
    base.update(overrides)
    return User(**base)


def _token(user: User, secret: str = SECRET, **claims: object) -> str:
    return mint_access_token(user, secret, **claims)  # type: ignore[arg-type]


def test_jwt_roundtrip_and_claims() -> None:
    user = _user()
    token = _token(user, ttl_minutes=15)
    claims = jwt.decode(token, SECRET, algorithms=["HS256"])
    assert claims["sub"] == str(user.id)
    assert claims["typ"] == "access"
    assert claims["role"] == "user"
    assert {"iat", "exp", "jti"} <= set(claims)
    session = _StubSession(user=user)
    principal = authenticate(session, f"Bearer {token}", jwt_secret=SECRET)  # type: ignore[arg-type]
    assert principal.user_id == user.id
    assert principal.kind == "jwt"
    assert principal.role == "user"


def test_jwt_expired_rejected() -> None:
    user = _user()
    now = datetime.now(UTC)
    token = jwt.encode(
        {
            "sub": str(user.id),
            "typ": "access",
            "iat": int(now.timestamp()) - 3600,
            "exp": int(now.timestamp()) - 60,
        },
        SECRET,
        algorithm="HS256",
    )
    with pytest.raises(AuthError):
        authenticate(_StubSession(user=user), f"Bearer {token}", jwt_secret=SECRET)  # type: ignore[arg-type]


def test_jwt_forged_signature_rejected() -> None:
    user = _user()
    token = _token(user, secret="another-secret-0123456789-0123456789-xyz")
    with pytest.raises(AuthError):
        authenticate(_StubSession(user=user), f"Bearer {token}", jwt_secret=SECRET)  # type: ignore[arg-type]


def test_jwt_wrong_typ_rejected() -> None:
    user = _user()
    now = datetime.now(UTC)
    token = jwt.encode(
        {
            "sub": str(user.id),
            "typ": "refresh",
            "iat": int(now.timestamp()),
            "exp": int(now.timestamp()) + 900,
        },
        SECRET,
        algorithm="HS256",
    )
    with pytest.raises(AuthError):
        authenticate(_StubSession(user=user), f"Bearer {token}", jwt_secret=SECRET)  # type: ignore[arg-type]


def test_jwt_inactive_or_locked_user_rejected() -> None:
    for overrides in (
        {"is_active": False},
        {"locked_until": datetime.now(UTC) + timedelta(hours=1)},
    ):
        user = _user(**overrides)
        token = _token(user)
        with pytest.raises(AuthError):
            authenticate(_StubSession(user=user), f"Bearer {token}", jwt_secret=SECRET)  # type: ignore[arg-type]


def test_missing_or_malformed_authorization_rejected() -> None:
    for header in (None, "", "Bearer", "Basic abc", "Bearer not-a-jwt"):
        with pytest.raises(AuthError):
            authenticate(_StubSession(), header, jwt_secret=SECRET)  # type: ignore[arg-type]


def _api_key(user: User, key: str, **overrides: object) -> ApiKey:
    base: dict = {
        "id": uuid.uuid4(),
        "user_id": user.id,
        "name": "k",
        "key_prefix": key[:12],
        "key_hash": hashlib.sha256(key.encode()).hexdigest(),
        "scopes": ["files:write", "files:read"],
        "expires_at": None,
        "revoked_at": None,
    }
    base.update(overrides)
    return ApiKey(**base)


def test_api_key_valid_with_scope() -> None:
    user = _user()
    key = "dpk_" + "a" * 43
    session = _StubSession(user=user, api_key=_api_key(user, key))
    principal = authenticate(
        session,
        f"ApiKey {key}",
        jwt_secret=SECRET,
        required_scope="files:write",  # type: ignore[arg-type]
    )
    assert principal.kind == "api_key"
    assert principal.user_id == user.id


def test_api_key_missing_scope_forbidden() -> None:
    user = _user()
    key = "dpk_" + "b" * 43
    session = _StubSession(user=user, api_key=_api_key(user, key, scopes=["files:read"]))
    with pytest.raises(AuthError) as exc:
        authenticate(session, f"ApiKey {key}", jwt_secret=SECRET, required_scope="files:write")  # type: ignore[arg-type]
    assert exc.value.status == 403


def test_api_key_revoked_or_expired_rejected() -> None:
    user = _user()
    key = "dpk_" + "c" * 43
    for overrides in (
        {"revoked_at": datetime.now(UTC)},
        {"expires_at": datetime.now(UTC) - timedelta(seconds=1)},
    ):
        session = _StubSession(user=user, api_key=_api_key(user, key, **overrides))
        with pytest.raises(AuthError):
            authenticate(session, f"ApiKey {key}", jwt_secret=SECRET)  # type: ignore[arg-type]


def test_api_key_unknown_or_bad_prefix_rejected() -> None:
    user = _user()
    session = _StubSession(user=user, api_key=None)
    for key in ("dpk_" + "d" * 43, "wrong_" + "e" * 43):
        with pytest.raises(AuthError):
            authenticate(session, f"ApiKey {key}", jwt_secret=SECRET)  # type: ignore[arg-type]


def test_internal_token_comparison() -> None:
    assert verify_internal_token("tok-123", "tok-123")
    assert not verify_internal_token("tok-124", "tok-123")
    assert not verify_internal_token(None, "tok-123")
    assert not verify_internal_token("", "tok-123")


def _raw_token(user: User, *, role: str | None = "user", **overrides: object) -> str:
    now = datetime.now(UTC)
    claims: dict[str, object] = {
        "sub": str(user.id),
        "typ": "access",
        "iat": int(now.timestamp()),
        "exp": int(now.timestamp()) + 900,
    }
    if role is not None:
        claims["role"] = role
    claims.update(overrides)
    return jwt.encode(claims, SECRET, algorithm="HS256")


def test_jwt_missing_role_claim_rejected() -> None:
    user = _user()
    token = _raw_token(user, role=None)
    with pytest.raises(AuthError):
        authenticate(_StubSession(user=user), f"Bearer {token}", jwt_secret=SECRET)  # type: ignore[arg-type]


def test_jwt_role_mismatch_with_current_user_role_rejected() -> None:
    user = _user(role="user")  # DB role is 'user'
    token = _raw_token(user, role="admin")  # stale/forged elevated claim
    with pytest.raises(AuthError):
        authenticate(_StubSession(user=user), f"Bearer {token}", jwt_secret=SECRET)  # type: ignore[arg-type]


def test_jwt_unknown_role_value_rejected() -> None:
    user = _user(role="user")
    token = _raw_token(user, role="superuser")
    with pytest.raises(AuthError):
        authenticate(_StubSession(user=user), f"Bearer {token}", jwt_secret=SECRET)  # type: ignore[arg-type]


def test_jwt_matching_role_accepted_for_both_roles() -> None:
    for role in ("user", "admin"):
        user = _user(role=role)
        token = _raw_token(user, role=role)
        principal = authenticate(_StubSession(user=user), f"Bearer {token}", jwt_secret=SECRET)  # type: ignore[arg-type]
        assert principal.role == role


def test_load_jwt_secret_validation(tmp_path: Path) -> None:
    with pytest.raises(SecretError):
        load_jwt_secret(None)
    missing = tmp_path / "missing"
    with pytest.raises(SecretError):
        load_jwt_secret(missing)
    short = tmp_path / "short"
    short.write_text("too-short")
    with pytest.raises(SecretError):
        load_jwt_secret(short)
    good = tmp_path / "good"
    good.write_text(SECRET)
    assert load_jwt_secret(good) == SECRET
