"""Deterministic concurrency races for auth flows on real PG17 (D-045).

Lock order: users row -> refresh_tokens rows. These tests hold the first
operation inside its transaction (event gate while it owns locks) and prove
the second serializes on the users row, so no active child refresh token can
appear after password change / session revoke / logout.
"""

from __future__ import annotations

import asyncio
import hashlib
import threading
import uuid
from datetime import UTC, datetime

import httpx
import psycopg
import pytest

from .test_auth_api import CSRF, PASSWORD, _client, _cookie_value, _login


@pytest.fixture
def auth_app() -> object:
    from app.auth.service import load_jwt_keyring
    from app.core.config import get_settings
    from app.core.db import create_sync_engine_from_settings, sync_session_factory
    from app.main import create_app

    settings = get_settings()
    application = create_app(settings)
    engine = create_sync_engine_from_settings(settings)
    factory = sync_session_factory(engine)
    application.state.sync_session_factory = factory
    application.state.jwt_keyring = load_jwt_keyring(settings)
    application.state.settings = settings
    yield application
    engine.dispose()


@pytest.fixture
def account(rw: psycopg.Connection) -> dict[str, str]:
    from app.auth.passwords import hash_password

    user_id = str(uuid.uuid4())
    username = f"race-{uuid.uuid4().hex[:6]}"
    rw.execute(
        "INSERT INTO users (id, username, password_hash, role) VALUES (%s, %s, %s, 'user')",
        (user_id, username, hash_password(PASSWORD)),
    )
    return {"id": user_id, "username": username, "password": PASSWORD}


def _active_tokens(rw: psycopg.Connection, user_id: str) -> int:
    return int(
        rw.execute(
            "SELECT count(*) FROM refresh_tokens WHERE user_id = %s AND revoked_at IS NULL",
            (user_id,),
        ).fetchone()[0]
    )


def _login_sync(auth_app: object, account: dict[str, str]) -> tuple[str, str]:
    async def call() -> tuple[str, str]:
        async with _client(auth_app) as client:
            resp = await _login(client, account["username"], account["password"])
            assert resp.status_code == 200
            cookie = _cookie_value(resp)
            assert cookie is not None
            return cookie, resp.json()["access_token"]

    return asyncio.run(call())


def _threaded(
    results: dict[str, object], errors: list[Exception], key: str, fn: object
) -> threading.Thread:
    def worker() -> None:
        try:
            results[key] = fn()  # type: ignore[operator]
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    t = threading.Thread(target=worker)
    t.start()
    return t


def test_refresh_then_password_change_serializes_on_user_lock(
    auth_app: object,
    rw: psycopg.Connection,
    account: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.auth import flows

    cookie, access = _login_sync(auth_app, account)
    entered = threading.Event()
    release = threading.Event()
    real_create = flows._create_refresh_token

    def gated_create(*args: object, **kwargs: object) -> object:
        entered.set()
        assert release.wait(timeout=30)
        return real_create(*args, **kwargs)

    monkeypatch.setattr(flows, "_create_refresh_token", gated_create)
    results: dict[str, object] = {}
    errors: list[Exception] = []

    def do_refresh() -> httpx.Response:
        async def call() -> httpx.Response:
            async with _client(auth_app) as client:
                return await client.post(
                    "/api/v1/auth/refresh", headers={**CSRF, "Cookie": f"dp_refresh={cookie}"}
                )

        return asyncio.run(call())

    def do_password() -> httpx.Response:
        async def call() -> httpx.Response:
            async with _client(auth_app) as client:
                return await client.post(
                    "/api/v1/auth/password",
                    headers={"Authorization": f"Bearer {access}", **CSRF},
                    json={
                        "current_password": account["password"],
                        "new_password": "New-Password-123456",
                    },
                )

        return asyncio.run(call())

    t_refresh = _threaded(results, errors, "refresh", do_refresh)
    assert entered.wait(timeout=30)
    t_password = _threaded(results, errors, "password", do_password)
    t_password.join(timeout=1.5)
    assert t_password.is_alive(), "password change must wait for the in-flight refresh"
    release.set()
    t_refresh.join(timeout=30)
    t_password.join(timeout=30)
    assert not errors, errors
    assert not t_refresh.is_alive() and not t_password.is_alive()
    assert results["refresh"].status_code == 200  # type: ignore[attr-defined]
    assert results["password"].status_code == 204  # type: ignore[attr-defined]
    # No active child survives the password change (child was revoked with family).
    assert _active_tokens(rw, account["id"]) == 0
    reasons = rw.execute(
        "SELECT revoke_reason FROM refresh_tokens WHERE user_id = %s", (account["id"],)
    ).fetchall()
    assert any(row[0] == "password_changed" for row in reasons)
    assert rw.execute("SELECT count(*) FROM refresh_tokens").fetchone()[0] == 2
    # Sequential follow-up: the rotated child never works again.
    child_cookie = _cookie_value(results["refresh"])  # type: ignore[arg-type]
    assert child_cookie is not None

    async def try_child() -> httpx.Response:
        async with _client(auth_app) as client:
            return await client.post(
                "/api/v1/auth/refresh",
                headers={**CSRF, "Cookie": f"dp_refresh={child_cookie}"},
            )

    assert asyncio.run(try_child()).status_code == 401


def test_password_change_then_refresh_rejected_no_child(
    auth_app: object,
    rw: psycopg.Connection,
    account: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.auth import flows

    cookie, access = _login_sync(auth_app, account)
    entered = threading.Event()
    release = threading.Event()
    real_revoke = flows._revoke_user_families

    def gated_revoke(*args: object, **kwargs: object) -> None:
        entered.set()
        assert release.wait(timeout=30)
        real_revoke(*args, **kwargs)

    monkeypatch.setattr(flows, "_revoke_user_families", gated_revoke)
    results: dict[str, object] = {}
    errors: list[Exception] = []

    def do_password() -> httpx.Response:
        async def call() -> httpx.Response:
            async with _client(auth_app) as client:
                return await client.post(
                    "/api/v1/auth/password",
                    headers={"Authorization": f"Bearer {access}", **CSRF},
                    json={
                        "current_password": account["password"],
                        "new_password": "New-Password-123456",
                    },
                )

        return asyncio.run(call())

    def do_refresh() -> httpx.Response:
        async def call() -> httpx.Response:
            async with _client(auth_app) as client:
                return await client.post(
                    "/api/v1/auth/refresh", headers={**CSRF, "Cookie": f"dp_refresh={cookie}"}
                )

        return asyncio.run(call())

    t_password = _threaded(results, errors, "password", do_password)
    assert entered.wait(timeout=30)  # password change holds users row lock
    t_refresh = _threaded(results, errors, "refresh", do_refresh)
    t_refresh.join(timeout=1.5)
    assert t_refresh.is_alive(), "refresh must wait for the in-flight password change"
    release.set()
    t_password.join(timeout=30)
    t_refresh.join(timeout=30)
    assert not errors, errors
    assert results["password"].status_code == 204  # type: ignore[attr-defined]
    assert results["refresh"].status_code == 401  # type: ignore[attr-defined]
    # After the user lock releases, refresh re-reads the revoked token:
    # strict reuse detection fires, nothing is issued.
    assert _active_tokens(rw, account["id"]) == 0
    reuse_audit = rw.execute(
        "SELECT count(*) FROM audit_log WHERE action = 'auth.refresh_reuse' AND result = 'failure'"
    ).fetchone()[0]
    assert reuse_audit >= 1
    assert rw.execute("SELECT count(*) FROM refresh_tokens").fetchone()[0] == 1


def test_refresh_then_revoke_session_serializes(
    auth_app: object,
    rw: psycopg.Connection,
    account: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.auth import flows

    cookie, access = _login_sync(auth_app, account)
    family_id = str(
        rw.execute(
            "SELECT family_id FROM refresh_tokens WHERE token_hash = %s",
            (hashlib.sha256(cookie.encode()).hexdigest(),),
        ).fetchone()[0]
    )
    entered = threading.Event()
    release = threading.Event()
    real_create = flows._create_refresh_token

    def gated_create(*args: object, **kwargs: object) -> object:
        entered.set()
        assert release.wait(timeout=30)
        return real_create(*args, **kwargs)

    monkeypatch.setattr(flows, "_create_refresh_token", gated_create)
    results: dict[str, object] = {}
    errors: list[Exception] = []

    def do_refresh() -> httpx.Response:
        async def call() -> httpx.Response:
            async with _client(auth_app) as client:
                return await client.post(
                    "/api/v1/auth/refresh", headers={**CSRF, "Cookie": f"dp_refresh={cookie}"}
                )

        return asyncio.run(call())

    def do_revoke() -> httpx.Response:
        async def call() -> httpx.Response:
            async with _client(auth_app) as client:
                return await client.delete(
                    f"/api/v1/auth/sessions/{family_id}",
                    headers={"Authorization": f"Bearer {access}", **CSRF},
                )

        return asyncio.run(call())

    t_refresh = _threaded(results, errors, "refresh", do_refresh)
    assert entered.wait(timeout=30)
    t_revoke = _threaded(results, errors, "revoke", do_revoke)
    t_revoke.join(timeout=1.5)
    assert t_revoke.is_alive(), "session revoke must wait for the in-flight refresh"
    release.set()
    t_refresh.join(timeout=30)
    t_revoke.join(timeout=30)
    assert not errors, errors
    assert results["refresh"].status_code == 200  # type: ignore[attr-defined]
    assert results["revoke"].status_code == 204  # type: ignore[attr-defined]
    # The child issued by refresh is revoked together with the family.
    assert _active_tokens(rw, account["id"]) == 0
    reasons = rw.execute(
        "SELECT revoke_reason FROM refresh_tokens WHERE user_id = %s", (account["id"],)
    ).fetchall()
    assert any(row[0] == "session_revoked" for row in reasons)
    child_cookie = _cookie_value(results["refresh"])  # type: ignore[arg-type]
    assert child_cookie is not None

    async def try_child() -> httpx.Response:
        async with _client(auth_app) as client:
            return await client.post(
                "/api/v1/auth/refresh",
                headers={**CSRF, "Cookie": f"dp_refresh={child_cookie}"},
            )

    assert asyncio.run(try_child()).status_code == 401


def test_refresh_then_logout_serializes(
    auth_app: object,
    rw: psycopg.Connection,
    account: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.auth import flows

    cookie, access = _login_sync(auth_app, account)
    entered = threading.Event()
    release = threading.Event()
    real_create = flows._create_refresh_token

    def gated_create(*args: object, **kwargs: object) -> object:
        entered.set()
        assert release.wait(timeout=30)
        return real_create(*args, **kwargs)

    monkeypatch.setattr(flows, "_create_refresh_token", gated_create)
    results: dict[str, object] = {}
    errors: list[Exception] = []

    def do_refresh() -> httpx.Response:
        async def call() -> httpx.Response:
            async with _client(auth_app) as client:
                return await client.post(
                    "/api/v1/auth/refresh", headers={**CSRF, "Cookie": f"dp_refresh={cookie}"}
                )

        return asyncio.run(call())

    def do_logout() -> httpx.Response:
        async def call() -> httpx.Response:
            async with _client(auth_app) as client:
                return await client.post(
                    "/api/v1/auth/logout",
                    headers={
                        "Authorization": f"Bearer {access}",
                        **CSRF,
                        "Cookie": f"dp_refresh={cookie}",
                    },
                )

        return asyncio.run(call())

    t_refresh = _threaded(results, errors, "refresh", do_refresh)
    assert entered.wait(timeout=30)
    t_logout = _threaded(results, errors, "logout", do_logout)
    t_logout.join(timeout=1.5)
    assert t_logout.is_alive(), "logout must wait for the in-flight refresh"
    release.set()
    t_refresh.join(timeout=30)
    t_logout.join(timeout=30)
    assert not errors, errors
    assert results["refresh"].status_code == 200  # type: ignore[attr-defined]
    assert results["logout"].status_code == 204  # type: ignore[attr-defined]
    assert _active_tokens(rw, account["id"]) == 0
    reasons = rw.execute(
        "SELECT revoke_reason FROM refresh_tokens WHERE user_id = %s", (account["id"],)
    ).fetchall()
    assert any(row[0] == "logout" for row in reasons)
    child_cookie = _cookie_value(results["refresh"])  # type: ignore[arg-type]
    assert child_cookie is not None

    async def try_child() -> httpx.Response:
        async with _client(auth_app) as client:
            return await client.post(
                "/api/v1/auth/refresh",
                headers={**CSRF, "Cookie": f"dp_refresh={child_cookie}"},
            )

    assert asyncio.run(try_child()).status_code == 401


def test_refresh_vs_password_change_parallel_no_deadlock(
    auth_app: object, rw: psycopg.Connection, account: dict[str, str]
) -> None:
    """Un-gated parallel run: no deadlock, consistent final state."""
    cookie, access = _login_sync(auth_app, account)
    barrier = threading.Barrier(2, timeout=30)
    results: dict[str, object] = {}
    errors: list[Exception] = []

    def do_refresh() -> httpx.Response:
        async def call() -> httpx.Response:
            async with _client(auth_app) as client:
                barrier.wait()
                return await client.post(
                    "/api/v1/auth/refresh", headers={**CSRF, "Cookie": f"dp_refresh={cookie}"}
                )

        return asyncio.run(call())

    def do_password() -> httpx.Response:
        async def call() -> httpx.Response:
            async with _client(auth_app) as client:
                barrier.wait()
                return await client.post(
                    "/api/v1/auth/password",
                    headers={"Authorization": f"Bearer {access}", **CSRF},
                    json={
                        "current_password": account["password"],
                        "new_password": "New-Password-123456",
                    },
                )

        return asyncio.run(call())

    threads = [
        _threaded(results, errors, "refresh", do_refresh),
        _threaded(results, errors, "password", do_password),
    ]
    for t in threads:
        t.join(timeout=60)
    assert not any(t.is_alive() for t in threads), "deadlock: threads hung"
    assert not errors, errors
    assert results["password"].status_code == 204  # type: ignore[attr-defined]
    assert results["refresh"].status_code in (200, 401)  # type: ignore[attr-defined]
    # Whatever the interleaving, nothing stays active after password change.
    assert _active_tokens(rw, account["id"]) == 0
    changed_at = rw.execute(
        "SELECT password_changed_at FROM users WHERE id = %s", (account["id"],)
    ).fetchone()[0]
    assert isinstance(changed_at, datetime) and changed_at.tzinfo is not None
    assert changed_at <= datetime.now(UTC)
