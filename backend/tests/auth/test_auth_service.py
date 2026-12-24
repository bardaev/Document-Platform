"""Auth verification core (D-006/D-045) — deterministic unit tests.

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
    LOCKOUT_MAX_SECONDS,
    AuthError,
    JwtKeyring,
    authenticate,
    load_jwt_keyring,
    load_jwt_secret,
    lockout_seconds,
    mint_access_token,
    verify_internal_token,
)
from app.core.config import Settings
from app.core.secrets import SecretError

SECRET = "unit-test-secret-0123456789-0123456789-abcdef"  # >= 256 bit
PREVIOUS_SECRET = "previous-secret-0123456789-0123456789-xyz"
KEYRING = JwtKeyring(current_kid="v1", current_secret=SECRET)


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
        "password_changed_at": None,
    }
    base.update(overrides)
    return User(**base)


def _raw_token(
    user: User,
    *,
    secret: str = SECRET,
    header_kid: str | None = "v1",
    claim_kid: str | None = "v1",
    role: str | None = "user",
    typ: str = "access",
    iat: int | None = None,
    exp: int | None = None,
    **overrides: object,
) -> str:
    now = datetime.now(UTC)
    issued = int(now.timestamp()) if iat is None else iat
    expires = issued + 900 if exp is None else exp
    claims: dict[str, object] = {
        "sub": str(user.id),
        "typ": typ,
        "iat": issued,
        "exp": expires,
    }
    if role is not None:
        claims["role"] = role
    if claim_kid is not None:
        claims["kid"] = claim_kid
    claims.update(overrides)
    headers = {"kid": header_kid} if header_kid is not None else None
    return jwt.encode(claims, secret, algorithm="HS256", headers=headers)


def test_jwt_roundtrip_claims_and_kid() -> None:
    user = _user()
    token = mint_access_token(user, KEYRING, ttl_minutes=15)
    header = jwt.get_unverified_header(token)
    assert header["kid"] == "v1"
    assert header["alg"] == "HS256"
    claims = jwt.decode(token, SECRET, algorithms=["HS256"])
    assert claims["sub"] == str(user.id)
    assert claims["typ"] == "access"
    assert claims["role"] == "user"
    assert claims["kid"] == "v1"
    assert {"iat", "exp", "jti"} <= set(claims)
    principal = authenticate(_StubSession(user=user), f"Bearer {token}", keyring=KEYRING)  # type: ignore[arg-type]
    assert principal.user_id == user.id
    assert principal.kind == "jwt"
    assert principal.role == "user"


def test_jwt_expired_rejected() -> None:
    user = _user()
    now = datetime.now(UTC)
    token = _raw_token(user, iat=int(now.timestamp()) - 3600, exp=int(now.timestamp()) - 60)
    with pytest.raises(AuthError):
        authenticate(_StubSession(user=user), f"Bearer {token}", keyring=KEYRING)  # type: ignore[arg-type]


def test_jwt_forged_signature_rejected() -> None:
    user = _user()
    token = _raw_token(user, secret="another-secret-0123456789-0123456789-xyz")
    with pytest.raises(AuthError):
        authenticate(_StubSession(user=user), f"Bearer {token}", keyring=KEYRING)  # type: ignore[arg-type]


def test_jwt_unknown_and_missing_kid_rejected() -> None:
    user = _user()
    for token in (
        _raw_token(user, header_kid="unknown", claim_kid="unknown"),
        _raw_token(user, header_kid=None, claim_kid=None),
        _raw_token(user, header_kid="v1", claim_kid="other"),
        _raw_token(user, header_kid="v1", claim_kid=None),
    ):
        with pytest.raises(AuthError):
            authenticate(_StubSession(user=user), f"Bearer {token}", keyring=KEYRING)  # type: ignore[arg-type]


def test_jwt_previous_key_verifies_only_for_previous_kid() -> None:
    user = _user()
    keyring = JwtKeyring(
        current_kid="v2",
        current_secret=SECRET,
        previous_kid="v1",
        previous_secret=PREVIOUS_SECRET,
    )
    old_token = _raw_token(user, secret=PREVIOUS_SECRET, header_kid="v1", claim_kid="v1")
    principal = authenticate(_StubSession(user=user), f"Bearer {old_token}", keyring=keyring)  # type: ignore[arg-type]
    assert principal.user_id == user.id
    # A new token is signed with the CURRENT kid only.
    fresh = mint_access_token(user, keyring)
    assert jwt.get_unverified_header(fresh)["kid"] == "v2"
    # The previous secret must not verify under the current kid.
    forged = _raw_token(user, secret=PREVIOUS_SECRET, header_kid="v2", claim_kid="v2")
    with pytest.raises(AuthError):
        authenticate(_StubSession(user=user), f"Bearer {forged}", keyring=keyring)  # type: ignore[arg-type]


def test_jwt_token_older_than_password_change_rejected() -> None:
    changed = datetime.now(UTC) - timedelta(minutes=5)
    user = _user(password_changed_at=changed)
    old_token = _raw_token(user, iat=int(changed.timestamp()) - 10)
    with pytest.raises(AuthError):
        authenticate(_StubSession(user=user), f"Bearer {old_token}", keyring=KEYRING)  # type: ignore[arg-type]
    # Tokens minted after the change verify (iat is raised to ceil(change)).
    new_token = mint_access_token(user, KEYRING)
    principal = authenticate(_StubSession(user=user), f"Bearer {new_token}", keyring=KEYRING)  # type: ignore[arg-type]
    assert principal.user_id == user.id


def test_mint_sets_iat_not_before_password_change() -> None:
    changed = datetime.now(UTC)
    user = _user(password_changed_at=changed)
    token = mint_access_token(user, KEYRING, now=changed)
    claims = jwt.decode(token, SECRET, algorithms=["HS256"], options={"verify_iat": False})
    assert claims["iat"] >= changed.timestamp()
    # And the freshly minted token (iat possibly +1s) is accepted right away.
    principal = authenticate(_StubSession(user=user), f"Bearer {token}", keyring=KEYRING)  # type: ignore[arg-type]
    assert principal.user_id == user.id


def test_jwt_wrong_typ_rejected() -> None:
    user = _user()
    token = _raw_token(user, typ="refresh")
    with pytest.raises(AuthError):
        authenticate(_StubSession(user=user), f"Bearer {token}", keyring=KEYRING)  # type: ignore[arg-type]


def test_jwt_inactive_or_locked_user_rejected() -> None:
    for overrides in (
        {"is_active": False},
        {"locked_until": datetime.now(UTC) + timedelta(hours=1)},
    ):
        user = _user(**overrides)
        token = _raw_token(user)
        with pytest.raises(AuthError):
            authenticate(_StubSession(user=user), f"Bearer {token}", keyring=KEYRING)  # type: ignore[arg-type]


def test_missing_or_malformed_authorization_rejected() -> None:
    for header in (None, "", "Bearer", "Basic abc", "Bearer not-a-jwt"):
        with pytest.raises(AuthError):
            authenticate(_StubSession(), header, keyring=KEYRING)  # type: ignore[arg-type]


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
        keyring=KEYRING,
        required_scope="files:write",  # type: ignore[arg-type]
    )
    assert principal.kind == "api_key"
    assert principal.user_id == user.id


def test_api_key_missing_scope_forbidden() -> None:
    user = _user()
    key = "dpk_" + "b" * 43
    session = _StubSession(user=user, api_key=_api_key(user, key, scopes=["files:read"]))
    with pytest.raises(AuthError) as exc:
        authenticate(session, f"ApiKey {key}", keyring=KEYRING, required_scope="files:write")  # type: ignore[arg-type]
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
            authenticate(session, f"ApiKey {key}", keyring=KEYRING)  # type: ignore[arg-type]


def test_api_key_unknown_or_bad_prefix_rejected() -> None:
    user = _user()
    session = _StubSession(user=user, api_key=None)
    for key in ("dpk_" + "d" * 43, "wrong_" + "e" * 43):
        with pytest.raises(AuthError):
            authenticate(session, f"ApiKey {key}", keyring=KEYRING)  # type: ignore[arg-type]


def test_internal_token_comparison() -> None:
    assert verify_internal_token("tok-123", "tok-123")
    assert not verify_internal_token("tok-124", "tok-123")
    assert not verify_internal_token(None, "tok-123")
    assert not verify_internal_token("", "tok-123")


def test_jwt_missing_role_claim_rejected() -> None:
    user = _user()
    token = _raw_token(user, role=None)
    with pytest.raises(AuthError):
        authenticate(_StubSession(user=user), f"Bearer {token}", keyring=KEYRING)  # type: ignore[arg-type]


def test_jwt_role_mismatch_with_current_user_role_rejected() -> None:
    user = _user(role="user")  # DB role is 'user'
    token = _raw_token(user, role="admin")  # stale/forged elevated claim
    with pytest.raises(AuthError):
        authenticate(_StubSession(user=user), f"Bearer {token}", keyring=KEYRING)  # type: ignore[arg-type]


def test_jwt_unknown_role_value_rejected() -> None:
    user = _user(role="user")
    token = _raw_token(user, role="superuser")
    with pytest.raises(AuthError):
        authenticate(_StubSession(user=user), f"Bearer {token}", keyring=KEYRING)  # type: ignore[arg-type]


def test_jwt_matching_role_accepted_for_both_roles() -> None:
    for role in ("user", "admin"):
        user = _user(role=role)
        token = _raw_token(user, role=role)
        principal = authenticate(_StubSession(user=user), f"Bearer {token}", keyring=KEYRING)  # type: ignore[arg-type]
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


def test_load_jwt_keyring_current_and_previous(tmp_path: Path) -> None:
    current = tmp_path / "jwt_secret"
    current.write_text(SECRET)
    settings = Settings(
        jwt_secret_file=current,
        jwt_kid="v2",
        jwt_previous_kid="v1",
        jwt_previous_secret_file=tmp_path / "jwt_previous",
    )
    (tmp_path / "jwt_previous").write_text(PREVIOUS_SECRET)
    keyring = load_jwt_keyring(settings)
    assert keyring.current_kid == "v2"
    assert keyring.verification_key("v1") == PREVIOUS_SECRET
    assert keyring.verification_key("v2") == SECRET
    assert keyring.verification_key("v9") is None


def test_load_jwt_keyring_rejects_misconfiguration(tmp_path: Path) -> None:
    current = tmp_path / "jwt_secret"
    current.write_text(SECRET)
    prev = tmp_path / "prev"
    prev.write_text(PREVIOUS_SECRET)
    # previous kid without a secret file
    with pytest.raises(SecretError):
        load_jwt_keyring(Settings(jwt_secret_file=current, jwt_previous_kid="v1"))
    # previous secret file without a kid
    with pytest.raises(SecretError):
        load_jwt_keyring(Settings(jwt_secret_file=current, jwt_previous_secret_file=prev))
    # previous kid equal to the current one
    with pytest.raises(SecretError):
        load_jwt_keyring(
            Settings(
                jwt_secret_file=current,
                jwt_kid="v1",
                jwt_previous_kid="v1",
                jwt_previous_secret_file=prev,
            )
        )
    # short previous secret
    short = tmp_path / "short"
    short.write_text("too-short")
    with pytest.raises(SecretError):
        load_jwt_keyring(
            Settings(
                jwt_secret_file=current,
                jwt_previous_kid="v1",
                jwt_previous_secret_file=short,
            )
        )


def test_lockout_seconds_progression_and_cap() -> None:
    assert lockout_seconds(5) == 15 * 60
    assert lockout_seconds(6) == 30 * 60
    assert lockout_seconds(7) == 60 * 60
    assert lockout_seconds(80) == LOCKOUT_MAX_SECONDS
    assert lockout_seconds(4) == 15 * 60  # below threshold is never used, clamped
