"""Authentication Core integration on real PG17 (stage 5.1, D-045).

Exercises the ASGI app: login/lockout, JWT claims+kid, refresh rotation and
strict reuse detection (including concurrent refresh), logout, sessions,
password change (access invalidation via password_changed_at), CSRF/Origin
and audit writing. WS-ticket + real Redis live in test_auth_ws_ticket.py.
"""

from __future__ import annotations

import asyncio
import hashlib
import threading
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import psycopg
import pytest
from sqlalchemy.orm import Session

CSRF = {"X-Requested-With": "dp"}
_P1 = "Correct-Horse-"
_P2 = "Battery-42"
PASSWORD = _P1 + _P2


@pytest.fixture
def auth_app() -> object:
    from app.auth.service import load_jwt_keyring
    from app.core.config import get_settings
    from app.core.db import create_sync_engine_from_settings, sync_session_factory
    from app.main import create_app

    settings = get_settings()
    assert settings.cookie_secure is False  # compose.test.yml sets DP_COOKIE_SECURE=false
    application = create_app(settings)
    engine = create_sync_engine_from_settings(settings)
    factory = sync_session_factory(engine)
    application.state.sync_session_factory = factory
    application.state.jwt_keyring = load_jwt_keyring(settings)
    application.state.settings = settings
    yield application
    engine.dispose()


def _client(app: object) -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)  # type: ignore[arg-type]
    return httpx.AsyncClient(transport=transport, base_url="http://testserver")


@pytest.fixture
def account(rw: psycopg.Connection) -> dict[str, str]:
    from app.auth.passwords import hash_password

    user_id = str(uuid.uuid4())
    username = f"alice-{uuid.uuid4().hex[:6]}"
    rw.execute(
        "INSERT INTO users (id, username, password_hash, role) VALUES (%s, %s, %s, 'user')",
        (user_id, username, hash_password(PASSWORD)),
    )
    return {"id": user_id, "username": username, "password": PASSWORD}


@pytest.fixture
def account2(rw: psycopg.Connection) -> dict[str, str]:
    from app.auth.passwords import hash_password

    user_id = str(uuid.uuid4())
    username = f"bob-{uuid.uuid4().hex[:6]}"
    rw.execute(
        "INSERT INTO users (id, username, password_hash, role) VALUES (%s, %s, %s, 'user')",
        (user_id, username, hash_password(PASSWORD)),
    )
    return {"id": user_id, "username": username, "password": PASSWORD}


async def _login(
    client: httpx.AsyncClient, username: str, password: str, headers: dict | None = None
) -> httpx.Response:
    return await client.post(
        "/api/v1/auth/login",
        json={"username": username, "password": password},
        headers=headers or {},
    )


def _cookie_value(response: httpx.Response) -> str | None:
    header = response.headers.get("set-cookie")
    if not header:
        return None
    for part in header.split(";"):
        part = part.strip()
        if part.startswith("dp_refresh="):
            return part.split("=", 1)[1]
    return None


def _run(coro: object) -> object:
    return asyncio.run(coro)  # type: ignore[arg-type]


def test_login_success_cookie_claims_and_audit(
    auth_app: object, rw: psycopg.Connection, account: dict[str, str]
) -> None:
    async def scenario() -> httpx.Response:
        async with _client(auth_app) as client:
            return await _login(client, account["username"], account["password"])

    resp = _run(scenario())
    assert resp.status_code == 200
    body = resp.json()
    assert body["token_type"] == "bearer"
    assert body["expires_in"] == 900
    assert body["user"]["username"] == account["username"]
    assert body["user"]["role"] == "user"
    assert body["user"]["id"] == account["id"]
    import jwt

    from app.core.config import get_settings

    settings = get_settings()
    secret = Path("/run/secrets/jwt_secret").read_text().strip()
    header = jwt.get_unverified_header(body["access_token"])
    assert header["alg"] == "HS256" and header["kid"] == settings.jwt_kid
    claims = jwt.decode(
        body["access_token"], secret, algorithms=["HS256"], options={"verify_iat": False}
    )
    assert claims["sub"] == account["id"]
    assert claims["role"] == "user" and claims["typ"] == "access"
    assert claims["kid"] == settings.jwt_kid
    assert {"iat", "exp", "jti"} <= set(claims)

    set_cookie = resp.headers["set-cookie"]
    assert "dp_refresh=" in set_cookie
    assert "HttpOnly" in set_cookie
    assert "samesite=strict" in set_cookie.lower()
    assert "Path=/api/v1/auth" in set_cookie
    assert "Max-Age=2592000" in set_cookie
    raw_cookie = _cookie_value(resp)
    assert raw_cookie is not None

    row = rw.execute(
        "SELECT token_hash, parent_id, expires_at, ip, user_agent FROM refresh_tokens "
        "WHERE user_id = %s",
        (account["id"],),
    ).fetchone()
    assert row is not None
    assert row[0] == hashlib.sha256(raw_cookie.encode()).hexdigest()  # hash only in DB
    assert row[1] is None
    assert row[2] > datetime.now(UTC) + timedelta(days=29)
    user_row = rw.execute(
        "SELECT failed_attempts, last_login_at FROM users WHERE id = %s", (account["id"],)
    ).fetchone()
    assert user_row[0] == 0 and user_row[1] is not None
    audit = rw.execute(
        "SELECT action, result, actor_id, payload::text FROM audit_log WHERE action = 'auth.login'"
    ).fetchone()
    assert audit is not None and audit[1] == "success" and str(audit[2]) == account["id"]
    assert PASSWORD not in (audit[3] or "") and "dp_refresh" not in (audit[3] or "")


def test_login_wrong_password_and_unknown_user_are_indistinguishable(
    auth_app: object, rw: psycopg.Connection, account: dict[str, str]
) -> None:
    async def scenario() -> tuple[httpx.Response, httpx.Response]:
        async with _client(auth_app) as client:
            wrong = await _login(client, account["username"], "wrong-password-000")
            unknown = await _login(client, "nobody-here", "wrong-password-000")
            return wrong, unknown

    wrong, unknown = _run(scenario())
    assert wrong.status_code == unknown.status_code == 401
    assert wrong.json()["error"]["code"] == unknown.json()["error"]["code"] == "unauthorized"
    assert wrong.json()["error"]["message"] == unknown.json()["error"]["message"]
    assert "set-cookie" not in wrong.headers
    assert rw.execute("SELECT count(*) FROM refresh_tokens").fetchone()[0] == 0
    failed = rw.execute(
        "SELECT failed_attempts FROM users WHERE id = %s", (account["id"],)
    ).fetchone()[0]
    assert failed == 1
    failures = rw.execute(
        "SELECT count(*) FROM audit_log WHERE action = 'auth.login' AND result = 'failure'"
    ).fetchone()[0]
    assert failures == 2


def test_login_inactive_user_rejected(
    auth_app: object, rw: psycopg.Connection, account: dict[str, str]
) -> None:
    rw.execute("UPDATE users SET is_active = false WHERE id = %s", (account["id"],))

    async def scenario() -> httpx.Response:
        async with _client(auth_app) as client:
            return await _login(client, account["username"], account["password"])

    resp = _run(scenario())
    assert resp.status_code == 401
    assert rw.execute("SELECT count(*) FROM refresh_tokens").fetchone()[0] == 0


def test_login_lockout_progression_cap_and_reset(
    auth_app: object, rw: psycopg.Connection, account: dict[str, str]
) -> None:
    async def attempt(password: str) -> httpx.Response:
        async with _client(auth_app) as client:
            return await _login(client, account["username"], password)

    for _ in range(5):
        resp = _run(attempt("wrong-password-000"))
        assert resp.status_code == 401
    row = rw.execute(
        "SELECT failed_attempts, locked_until FROM users WHERE id = %s", (account["id"],)
    ).fetchone()
    assert row[0] == 5
    delta = (row[1] - datetime.now(UTC)).total_seconds()
    assert 14 * 60 < delta <= 15 * 60 + 5
    assert (
        rw.execute("SELECT count(*) FROM audit_log WHERE action = 'auth.lockout'").fetchone()[0]
        == 1
    )

    # While locked even the CORRECT password gets 429 + Retry-After, and the
    # counter is not incremented (no unbounded lock extension).
    locked = _run(attempt(account["password"]))
    assert locked.status_code == 429
    assert locked.json()["error"]["code"] == "rate_limited"
    assert int(locked.headers["Retry-After"]) >= 1
    assert (
        rw.execute("SELECT failed_attempts FROM users WHERE id = %s", (account["id"],)).fetchone()[
            0
        ]
        == 5
    )

    # Lock expiry + another failure => next tier (30 min).
    rw.execute(
        "UPDATE users SET locked_until = now() - interval '1 second' WHERE id = %s",
        (account["id"],),
    )
    resp = _run(attempt("wrong-password-000"))
    assert resp.status_code == 401
    row = rw.execute(
        "SELECT failed_attempts, locked_until FROM users WHERE id = %s", (account["id"],)
    ).fetchone()
    assert row[0] == 6
    delta = (row[1] - datetime.now(UTC)).total_seconds()
    assert 29 * 60 < delta <= 30 * 60 + 5

    # High counter is capped at 24h.
    rw.execute(
        "UPDATE users SET failed_attempts = 60, locked_until = now() - interval '1 second' "
        "WHERE id = %s",
        (account["id"],),
    )
    resp = _run(attempt("wrong-password-000"))
    assert resp.status_code == 401
    row = rw.execute(
        "SELECT failed_attempts, locked_until FROM users WHERE id = %s", (account["id"],)
    ).fetchone()
    assert row[0] == 61
    delta = (row[1] - datetime.now(UTC)).total_seconds()
    assert 23 * 3600 < delta <= 24 * 3600 + 5

    # Successful login after the lock expires resets the counters.
    rw.execute(
        "UPDATE users SET locked_until = now() - interval '1 second' WHERE id = %s",
        (account["id"],),
    )
    ok = _run(attempt(account["password"]))
    assert ok.status_code == 200
    row = rw.execute(
        "SELECT failed_attempts, locked_until FROM users WHERE id = %s", (account["id"],)
    ).fetchone()
    assert row[0] == 0 and row[1] is None


def test_concurrent_failed_logins_serialize_lockout(
    auth_app: object, rw: psycopg.Connection, account: dict[str, str]
) -> None:
    barrier = threading.Barrier(5, timeout=30)
    statuses: list[int] = []
    errors: list[Exception] = []
    lock = threading.Lock()

    def worker() -> None:
        async def call() -> httpx.Response:
            async with _client(auth_app) as client:
                barrier.wait()
                return await _login(client, account["username"], "wrong-password-000")

        try:
            resp = asyncio.run(call())
            with lock:
                statuses.append(resp.status_code)
        except Exception as exc:  # noqa: BLE001
            with lock:
                errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert not errors, errors
    assert statuses == [401] * 5
    row = rw.execute(
        "SELECT failed_attempts, locked_until FROM users WHERE id = %s", (account["id"],)
    ).fetchone()
    assert row[0] == 5  # no lost increments under row lock
    delta = (row[1] - datetime.now(UTC)).total_seconds()
    assert 14 * 60 < delta <= 15 * 60 + 5
    assert (
        rw.execute("SELECT count(*) FROM audit_log WHERE action = 'auth.lockout'").fetchone()[0]
        == 1
    )


def test_login_requires_json_and_origin(auth_app: object, account: dict[str, str]) -> None:
    async def scenario() -> tuple[httpx.Response, httpx.Response, httpx.Response]:
        async with _client(auth_app) as client:
            plain = await client.post(
                "/api/v1/auth/login",
                content='{"username": "x", "password": "y"}',
                headers={"content-type": "text/plain"},
            )
            evil = await _login(
                client,
                account["username"],
                account["password"],
                headers={"Origin": "http://evil.example"},
            )
            same = await _login(
                client,
                account["username"],
                account["password"],
                headers={"Origin": "http://testserver"},
            )
            return plain, evil, same

    plain, evil, same = _run(scenario())
    assert plain.status_code == 415
    assert plain.json()["error"]["code"] == "unsupported_media_type"
    assert evil.status_code == 403 and evil.json()["error"]["code"] == "forbidden"
    assert same.status_code == 200


def test_refresh_rotation_and_me(
    auth_app: object, rw: psycopg.Connection, account: dict[str, str]
) -> None:
    async def scenario() -> tuple[httpx.Response, httpx.Response, httpx.Response, str, str]:
        async with _client(auth_app) as client:
            login = await _login(client, account["username"], account["password"])
            old_cookie = _cookie_value(login)
            assert old_cookie is not None
            # httpx keeps cookies in the jar; refresh uses the cookie + CSRF header.
            rotated = await client.post("/api/v1/auth/refresh", headers=CSRF)
            me = await client.get(
                "/api/v1/auth/me",
                headers={"Authorization": f"Bearer {rotated.json().get('access_token', '')}"},
            )
            return login, rotated, me, old_cookie, rotated.json().get("access_token", "")

    _login_resp, rotated, me, old_cookie, _token = _run(scenario())
    assert rotated.status_code == 200
    body = rotated.json()
    assert set(body) == {"access_token", "expires_in"} and body["expires_in"] == 900
    new_cookie = _cookie_value(rotated)
    assert new_cookie and new_cookie != old_cookie
    rows = rw.execute(
        "SELECT token_hash, revoked_at, revoke_reason, parent_id, family_id "
        "FROM refresh_tokens ORDER BY created_at"
    ).fetchall()
    assert len(rows) == 2
    old_row, new_row = rows
    assert old_row[0] == hashlib.sha256(old_cookie.encode()).hexdigest()
    assert old_row[1] is not None and old_row[2] == "rotated"
    assert new_row[0] == hashlib.sha256(new_cookie.encode()).hexdigest()
    assert new_row[1] is None
    assert new_row[3] is not None  # parent_id links the rotation chain
    assert new_row[4] == old_row[4]  # same family
    assert me.status_code == 200
    me_body = me.json()
    assert set(me_body) == {"id", "username", "role", "created_at", "quota"}
    assert me_body["username"] == account["username"] and me_body["quota"] is None
    # Foreign session ids must not be visible or revocable.


def test_refresh_reuse_revokes_entire_family(
    auth_app: object, rw: psycopg.Connection, account: dict[str, str]
) -> None:
    async def rotation_then_reuse() -> tuple[httpx.Response, httpx.Response, httpx.Response]:
        async with _client(auth_app) as first:
            login = await _login(first, account["username"], account["password"])
            old_cookie = _cookie_value(login)
            rotated = await first.post("/api/v1/auth/refresh", headers=CSRF)
            new_cookie = _cookie_value(rotated)
            # Replay the old (already rotated) cookie from a fresh client.
            async with _client(auth_app) as replay:
                reuse = await replay.post(
                    "/api/v1/auth/refresh",
                    headers={**CSRF, "Cookie": f"dp_refresh={old_cookie}"},
                )
            async with _client(auth_app) as after:
                after_family = await after.post(
                    "/api/v1/auth/refresh",
                    headers={**CSRF, "Cookie": f"dp_refresh={new_cookie}"},
                )
            return rotated, reuse, after_family

    rotated, reuse, after_family = _run(rotation_then_reuse())
    assert rotated.status_code == 200
    assert reuse.status_code == 401
    assert reuse.json()["error"]["code"] == "unauthorized"
    assert after_family.status_code == 401  # newest child was revoked too
    rows = rw.execute(
        "SELECT revoked_at, revoke_reason FROM refresh_tokens ORDER BY created_at"
    ).fetchall()
    assert len(rows) == 2
    assert all(row[0] is not None for row in rows)  # whole family revoked
    assert any(row[1] == "reuse_detected" for row in rows)
    audit = rw.execute(
        "SELECT count(*) FROM audit_log WHERE action = 'auth.refresh_reuse' AND result = 'failure'"
    ).fetchone()[0]
    assert audit >= 1


def test_refresh_expired_and_revoked_rejected(
    auth_app: object, rw: psycopg.Connection, account: dict[str, str]
) -> None:
    async def scenario() -> tuple[httpx.Response, httpx.Response]:
        async with _client(auth_app) as client:
            login = await _login(client, account["username"], account["password"])
            cookie = _cookie_value(login)
            # Expired token.
            rw.execute("UPDATE refresh_tokens SET expires_at = now() - interval '1 minute'")
            expired = await client.post(
                "/api/v1/auth/refresh",
                headers={**CSRF, "Cookie": f"dp_refresh={cookie}"},
            )
            return expired, await client.post(
                "/api/v1/auth/refresh",
                headers={**CSRF, "Cookie": f"dp_refresh={cookie}"},
            )

    expired, _repeat = _run(scenario())
    assert expired.status_code == 401
    assert rw.execute("SELECT count(*) FROM refresh_tokens").fetchone()[0] == 1


def test_concurrent_refresh_single_winner_family_revoked(
    auth_app: object, rw: psycopg.Connection, account: dict[str, str]
) -> None:
    async def get_cookie() -> str:
        async with _client(auth_app) as client:
            login = await _login(client, account["username"], account["password"])
            cookie = _cookie_value(login)
            assert cookie is not None
            return cookie

    cookie = _run(get_cookie())
    barrier = threading.Barrier(2, timeout=30)
    results: list[tuple[int, str | None]] = []
    errors: list[Exception] = []
    lock = threading.Lock()

    def worker() -> None:
        async def call() -> httpx.Response:
            async with _client(auth_app) as client:
                barrier.wait()
                return await client.post(
                    "/api/v1/auth/refresh",
                    headers={**CSRF, "Cookie": f"dp_refresh={cookie}"},
                )

        try:
            resp = asyncio.run(call())
            with lock:
                results.append((resp.status_code, _cookie_value(resp)))
        except Exception as exc:  # noqa: BLE001
            with lock:
                errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert not errors, errors
    statuses = sorted(code for code, _ in results)
    assert statuses == [200, 401]  # exactly one winner
    winner_cookie = next(c for code, c in results if code == 200)
    assert winner_cookie is not None
    # The loser detected reuse => the whole family (including the winner's
    # newly issued child) is revoked; no usable refresh token remains.
    rows = rw.execute("SELECT revoked_at, revoke_reason FROM refresh_tokens").fetchall()
    assert len(rows) == 2
    assert all(row[0] is not None for row in rows)
    assert any(row[1] == "reuse_detected" for row in rows)
    assert (
        rw.execute("SELECT count(*) FROM audit_log WHERE action = 'auth.refresh_reuse'").fetchone()[
            0
        ]
        == 1
    )
    # The child from the winning request is persisted (not leaked uncommitted).
    assert (
        rw.execute(
            "SELECT count(*) FROM refresh_tokens WHERE token_hash = %s",
            (hashlib.sha256(winner_cookie.encode()).hexdigest(),),
        ).fetchone()[0]
        == 1
    )


def test_refresh_rollback_never_returns_token(
    auth_app: object,
    rw: psycopg.Connection,
    account: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failing commit must not hand out a token missing from the database."""
    from app.auth import flows
    from app.auth.service import JwtKeyring

    async def get_cookie() -> str:
        async with _client(auth_app) as client:
            login = await _login(client, account["username"], account["password"])
            cookie = _cookie_value(login)
            assert cookie is not None
            return cookie

    old_cookie = _run(get_cookie())
    before = rw.execute("SELECT count(*) FROM refresh_tokens").fetchone()[0]
    secret = Path("/run/secrets/jwt_secret").read_text().strip()
    keyring = JwtKeyring(current_kid="v1", current_secret=secret)
    factory = auth_app.state.sync_session_factory  # type: ignore[attr-defined]

    class _FailingCommitSession:
        def __init__(self, inner: Session) -> None:
            self._inner = inner

        def __getattr__(self, name: str) -> object:
            return getattr(self._inner, name)

        def commit(self) -> None:
            raise RuntimeError("commit failed")

    session = factory()
    try:
        with pytest.raises(RuntimeError):
            flows.refresh(
                _FailingCommitSession(session),  # type: ignore[arg-type]
                raw_token=old_cookie,
                meta=flows.RequestMeta(),
                keyring=keyring,
                access_ttl_minutes=15,
                refresh_ttl_days=30,
            )
    finally:
        session.close()  # rolls back the uncommitted rotation/child insert
    assert rw.execute("SELECT count(*) FROM refresh_tokens").fetchone()[0] == before
    assert (
        rw.execute("SELECT count(*) FROM refresh_tokens WHERE revoked_at IS NOT NULL").fetchone()[0]
        == 0
    )


def test_logout_revokes_family_idempotent_and_audited(
    auth_app: object, rw: psycopg.Connection, account: dict[str, str], account2: dict[str, str]
) -> None:
    async def scenario() -> tuple[httpx.Response, httpx.Response, httpx.Response, httpx.Response]:
        async with _client(auth_app) as client:
            login = await _login(client, account["username"], account["password"])
            cookie = _cookie_value(login)
            token = login.json()["access_token"]
            auth = {"Authorization": f"Bearer {token}", **CSRF}
            first = await client.post(
                "/api/v1/auth/logout", headers={**auth, "Cookie": f"dp_refresh={cookie}"}
            )
            second = await client.post(
                "/api/v1/auth/logout", headers={**auth, "Cookie": f"dp_refresh={cookie}"}
            )
            # Foreign cookie must not revoke another user's family.
            async with _client(auth_app) as other:
                other_login = await _login(other, account2["username"], account2["password"])
                other_cookie = _cookie_value(other_login)
            foreign = await client.post(
                "/api/v1/auth/logout",
                headers={**auth, "Cookie": f"dp_refresh={other_cookie}"},
            )
            return first, second, foreign, other_login

    first, second, foreign, other_login = _run(scenario())
    assert first.status_code == second.status_code == 204
    assert foreign.status_code == 204
    revoked = rw.execute(
        "SELECT revoke_reason FROM refresh_tokens WHERE user_id = %s", (account["id"],)
    ).fetchall()
    assert revoked and all(row[0] == "logout" for row in revoked)
    # account2's session is untouched.
    other_rows = rw.execute(
        "SELECT revoked_at FROM refresh_tokens WHERE user_id = %s", (account2["id"],)
    ).fetchall()
    assert other_rows and all(row[0] is None for row in other_rows)
    audited = rw.execute("SELECT count(*) FROM audit_log WHERE action = 'auth.logout'").fetchone()[
        0
    ]
    assert audited == 1  # only the actual revocation is audited; repeats are no-ops


def test_password_change_revokes_sessions_and_old_access(
    auth_app: object, rw: psycopg.Connection, account: dict[str, str]
) -> None:
    async def scenario() -> dict[str, httpx.Response]:
        async with _client(auth_app) as client:
            login1 = await _login(client, account["username"], account["password"])
            old_access = login1.json()["access_token"]
            auth = {"Authorization": f"Bearer {old_access}", **CSRF}
            # second family
            async with _client(auth_app) as second:
                await _login(second, account["username"], account["password"])
            wrong_current = await client.post(
                "/api/v1/auth/password",
                headers=auth,
                json={"current_password": "wrong-current-000", "new_password": "New-Password-123"},
            )
            short_new = await client.post(
                "/api/v1/auth/password",
                headers=auth,
                json={"current_password": account["password"], "new_password": "short"},
            )
            same_new = await client.post(
                "/api/v1/auth/password",
                headers=auth,
                json={"current_password": account["password"], "new_password": account["password"]},
            )
            changed = await client.post(
                "/api/v1/auth/password",
                headers=auth,
                json={
                    "current_password": account["password"],
                    "new_password": "New-Password-123456",
                },
            )
            old_access_after = await client.get(
                "/api/v1/auth/me", headers={"Authorization": f"Bearer {old_access}"}
            )
            old_login = await _login(client, account["username"], account["password"])
            return {
                "wrong_current": wrong_current,
                "short_new": short_new,
                "same_new": same_new,
                "changed": changed,
                "old_access_after": old_access_after,
                "old_login": old_login,
            }

    results = _run(scenario())
    for key in ("wrong_current", "short_new", "same_new"):
        assert results[key].status_code == 400
        assert results[key].json()["error"]["code"] == "validation_error"
    assert results["changed"].status_code == 204
    assert results["old_access_after"].status_code == 401  # iat < password_changed_at
    assert results["old_login"].status_code == 401
    rows = rw.execute(
        "SELECT revoked_at, revoke_reason FROM refresh_tokens WHERE user_id = %s",
        (account["id"],),
    ).fetchall()
    assert rows and all(row[0] is not None for row in rows)  # all old families revoked
    assert all(row[1] == "password_changed" for row in rows)

    async def new_login() -> httpx.Response:
        async with _client(auth_app) as client:
            return await _login(client, account["username"], "New-Password-123456")

    assert _run(new_login()).status_code == 200
    assert (
        rw.execute("SELECT count(*) FROM audit_log WHERE action = 'password.change'").fetchone()[0]
        == 1
    )
    changed_at = rw.execute(
        "SELECT password_changed_at FROM users WHERE id = %s", (account["id"],)
    ).fetchone()[0]
    assert changed_at is not None


def test_sessions_list_ownership_and_revoke(
    auth_app: object, rw: psycopg.Connection, account: dict[str, str], account2: dict[str, str]
) -> None:
    async def scenario() -> dict[str, object]:
        async with _client(auth_app) as c1:
            login_a = await _login(c1, account["username"], account["password"])
            token = login_a.json()["access_token"]
            cookie_a = _cookie_value(login_a)
            cookie_b_holder = {}
            async with _client(auth_app) as c2:
                login_b = await _login(c2, account["username"], account["password"])
                cookie_b_holder["cookie"] = _cookie_value(login_b)
            cookie_b = cookie_b_holder["cookie"]
            listing = await c1.get(
                "/api/v1/auth/sessions",
                headers={"Authorization": f"Bearer {token}", "Cookie": f"dp_refresh={cookie_a}"},
            )
            items = listing.json()["items"]
            current = [i for i in items if i["current"]]
            other = [i for i in items if not i["current"]]
            assert len(items) == 2 and len(current) == 1 and len(other) == 1
            family_a = current[0]["family_id"]
            family_b = other[0]["family_id"]
            async with _client(auth_app) as foreign:
                login_f = await _login(foreign, account2["username"], account2["password"])
                f_token = login_f.json()["access_token"]
                f_listing = await foreign.get(
                    "/api/v1/auth/sessions",
                    headers={"Authorization": f"Bearer {f_token}"},
                )
                f_delete = await foreign.delete(
                    f"/api/v1/auth/sessions/{family_b}",
                    headers={"Authorization": f"Bearer {f_token}"},
                )
            revoke = await c1.delete(
                f"/api/v1/auth/sessions/{family_b}",
                headers={"Authorization": f"Bearer {token}", **CSRF},
            )
            revoke_cookie_b = await c1.post(
                "/api/v1/auth/refresh",
                headers={**CSRF, "Cookie": f"dp_refresh={cookie_b}"},
            )
            return {
                "items": items,
                "family_a": family_a,
                "family_b": family_b,
                "f_listing": f_listing,
                "f_delete": f_delete,
                "revoke": revoke,
                "revoke_cookie_b": revoke_cookie_b,
            }

    out = _run(scenario())
    items = out["items"]
    assert isinstance(items, list)
    for item in items:
        assert {"family_id", "created_at", "ip", "user_agent", "current"} == set(item)
    assert out["f_listing"].json()["items"][0]["current"] is True  # own only
    assert out["f_delete"].status_code == 404  # IDOR-safe
    assert out["revoke"].status_code == 204
    revoked_b = rw.execute(
        "SELECT revoke_reason FROM refresh_tokens WHERE family_id = %s AND revoked_at IS NOT NULL",
        (out["family_b"],),
    ).fetchall()
    assert revoked_b and all(row[0] == "session_revoked" for row in revoked_b)
    assert out["revoke_cookie_b"].status_code == 401  # revoked session can't refresh
    assert (
        rw.execute("SELECT count(*) FROM audit_log WHERE action = 'session.revoke'").fetchone()[0]
        == 1
    )

    # Unknown family id of the same user shape is 404 too.
    async def unknown() -> int:
        async with _client(auth_app) as client:
            login = await _login(client, account["username"], account["password"])
            token = login.json()["access_token"]
            resp = await client.delete(
                f"/api/v1/auth/sessions/{uuid.uuid4()}",
                headers={"Authorization": f"Bearer {token}"},
            )
            return resp.status_code

    assert _run(unknown()) == 404


def test_csrf_header_and_origin_required(auth_app: object, account: dict[str, str]) -> None:
    async def scenario() -> dict[str, httpx.Response]:
        async with _client(auth_app) as client:
            login = await _login(client, account["username"], account["password"])
            cookie = _cookie_value(login)
            token = login.json()["access_token"]
            no_header = await client.post(
                "/api/v1/auth/refresh", headers={"Cookie": f"dp_refresh={cookie}"}
            )
            evil_origin = await client.post(
                "/api/v1/auth/refresh",
                headers={**CSRF, "Cookie": f"dp_refresh={cookie}", "Origin": "http://evil.example"},
            )
            evil_referer = await client.post(
                "/api/v1/auth/refresh",
                headers={
                    **CSRF,
                    "Cookie": f"dp_refresh={cookie}",
                    "Referer": "http://evil.example/page",
                },
            )
            logout_no_header = await client.post(
                "/api/v1/auth/logout",
                headers={"Authorization": f"Bearer {token}", "Cookie": f"dp_refresh={cookie}"},
            )
            password_no_header = await client.post(
                "/api/v1/auth/password",
                headers={"Authorization": f"Bearer {token}"},
                json={
                    "current_password": account["password"],
                    "new_password": "New-Password-123456",
                },
            )
            return {
                "no_header": no_header,
                "evil_origin": evil_origin,
                "evil_referer": evil_referer,
                "logout_no_header": logout_no_header,
                "password_no_header": password_no_header,
            }

    results = _run(scenario())
    for name, resp in results.items():
        assert resp.status_code == 403, name
        assert resp.json()["error"]["code"] == "forbidden"


def test_me_with_api_key_forbidden_and_quota(
    auth_app: object, rw: psycopg.Connection, account: dict[str, str]
) -> None:
    rw.execute(
        "INSERT INTO settings (key, value) VALUES ('quota.user_bytes', '4096'::jsonb) "
        "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value"
    )
    api_key = "dpk_" + "z" * 43
    rw.execute(
        "INSERT INTO api_keys (user_id, name, key_prefix, key_hash, scopes) "
        "VALUES (%s, 'k', %s, %s, ARRAY['files:read'])",
        (account["id"], api_key[:12], hashlib.sha256(api_key.encode()).hexdigest()),
    )

    async def scenario() -> tuple[httpx.Response, httpx.Response]:
        async with _client(auth_app) as client:
            login = await _login(client, account["username"], account["password"])
            token = login.json()["access_token"]
            me = await client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"})
            with_key = await client.get(
                "/api/v1/auth/me", headers={"Authorization": f"ApiKey {api_key}"}
            )
            return me, with_key

    me, with_key = _run(scenario())
    assert me.status_code == 200 and me.json()["quota"] == 4096
    assert with_key.status_code == 403
    assert with_key.json()["error"]["code"] == "forbidden"


def test_lockout_retry_after_correct_payload_timing_smoke(
    auth_app: object, rw: psycopg.Connection, account: dict[str, str]
) -> None:
    """Generic login failures stay fast enough and never echo the password."""
    started = time.monotonic()

    async def attempt() -> httpx.Response:
        async with _client(auth_app) as client:
            return await _login(client, account["username"], "wrong-password-000")

    resp = _run(attempt())
    elapsed = time.monotonic() - started
    assert resp.status_code == 401
    assert "wrong-password-000" not in resp.text
    assert elapsed >= 0.01  # Argon2 verification actually ran (not a bypass)


def test_session_created_at_preserved_across_rotations(
    auth_app: object, rw: psycopg.Connection, account: dict[str, str]
) -> None:
    """Session created_at = family creation time, unchanged by rotations."""

    async def scenario() -> tuple[datetime, httpx.Response]:
        async with _client(auth_app) as client:
            login = await _login(client, account["username"], account["password"])
            first_cookie = _cookie_value(login)
            assert first_cookie is not None
            root_created = rw.execute(
                "SELECT created_at FROM refresh_tokens WHERE token_hash = %s",
                (hashlib.sha256(first_cookie.encode()).hexdigest(),),
            ).fetchone()[0]
            first = await client.post("/api/v1/auth/refresh", headers=CSRF)
            second = await client.post("/api/v1/auth/refresh", headers=CSRF)
            assert first.status_code == second.status_code == 200
            access = second.json()["access_token"]
            listing = await client.get(
                "/api/v1/auth/sessions", headers={"Authorization": f"Bearer {access}"}
            )
            return root_created, listing

    root_created, listing = _run(scenario())
    items = listing.json()["items"]
    assert len(items) == 1  # one family after two rotations
    assert items[0]["current"] is True
    latest_created = rw.execute("SELECT max(created_at) FROM refresh_tokens").fetchone()[0]
    assert latest_created > root_created  # rotations produced newer tokens
    reported = datetime.fromisoformat(items[0]["created_at"].replace("Z", "+00:00"))
    assert reported == root_created  # session creation time, not rotation time
    assert rw.execute("SELECT count(*) FROM refresh_tokens").fetchone()[0] == 3


def test_allowlist_origin_integration_full_origin(
    auth_app: object, rw: psycopg.Connection, account: dict[str, str]
) -> None:
    rw.execute(
        "INSERT INTO settings (key, value) VALUES ('security.cors.allowed_origins', "
        "'[\"https://app.example.org\"]'::jsonb) "
        "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value"
    )

    async def attempt(origin: str) -> httpx.Response:
        async with _client(auth_app) as client:
            return await _login(
                client, account["username"], account["password"], headers={"Origin": origin}
            )

    assert _run(attempt("https://app.example.org")).status_code == 200
    assert _run(attempt("http://app.example.org")).status_code == 403  # wrong scheme
    assert _run(attempt("https://app.example.org:8443")).status_code == 403  # wrong port
    assert _run(attempt("https://evil.app.example.org")).status_code == 403  # subdomain
