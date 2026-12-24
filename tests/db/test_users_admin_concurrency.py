"""Users Admin concurrency + rollback on real PostgreSQL 17 (stage 5.3).

Deterministic interleavings for the last-active-administrator invariant:
the first transaction is paused INSIDE the admin-invariant advisory lock
while the second request has already passed authentication and is waiting on
that lock; after release the second must re-check the invariant against the
committed state and be rejected (409 conflict).
"""

from __future__ import annotations

import asyncio
import json
import threading
import uuid
from collections.abc import Iterator

import httpx
import psycopg
import pytest

from app.auth.authorization import ApiKeyUsageTracker
from app.auth.passwords import hash_password
from app.auth.service import load_jwt_keyring
from app.core.config import get_settings
from app.core.db import create_sync_engine_from_settings, sync_session_factory
from app.main import create_app
from app.uploads.service import UploadService
from app.users import service

from .test_auth_api import PASSWORD, _client, _login

_PASSWORD_HASH = hash_password(PASSWORD)


@pytest.fixture
def users_app() -> Iterator[object]:
    settings = get_settings()
    assert settings.cookie_secure is False
    application = create_app(settings)
    engine = create_sync_engine_from_settings(settings)
    application.state.sync_session_factory = sync_session_factory(engine)
    application.state.jwt_keyring = load_jwt_keyring(settings)
    application.state.settings = settings
    application.state.upload_service = UploadService(None, max_size=settings.upload_max_size)  # type: ignore[arg-type]
    application.state.api_key_usage_tracker = ApiKeyUsageTracker(interval_s=60)
    yield application
    engine.dispose()


def _user(
    rw: psycopg.Connection,
    *,
    role: str = "user",
    is_active: bool = True,
) -> dict[str, object]:
    user_id = str(uuid.uuid4())
    username = f"c-{uuid.uuid4().hex[:10]}"
    rw.execute(
        "INSERT INTO users (id, username, password_hash, role, is_active) "
        "VALUES (%s, %s, %s, %s, %s)",
        (user_id, username, _PASSWORD_HASH, role, is_active),
    )
    return {"id": user_id, "username": username, "password": PASSWORD}


def _token_sync(app: object, user: dict[str, object]) -> str:
    async def scenario() -> str:
        async with _client(app) as client:
            resp = await _login(client, str(user["username"]), str(user["password"]))
            assert resp.status_code == 200, resp.text
            return str(resp.json()["access_token"])

    return asyncio.run(scenario())


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _threaded(
    results: dict[str, object],
    errors: list[Exception],
    key: str,
    fn: object,
) -> threading.Thread:
    def worker() -> None:
        try:
            results[key] = fn()  # type: ignore[operator]
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    thread = threading.Thread(target=worker)
    thread.start()
    return thread


def _install_lock_gate(monkeypatch: pytest.MonkeyPatch) -> tuple[threading.Event, threading.Event]:
    entered = threading.Event()
    release = threading.Event()
    real_lock = service.lock_admin_invariant
    state = {"calls": 0}
    guard = threading.Lock()

    def gated_lock(session: object) -> None:
        real_lock(session)  # type: ignore[arg-type]
        with guard:
            state["calls"] += 1
            order = state["calls"]
        if order == 1:
            entered.set()
            assert release.wait(timeout=30)

    monkeypatch.setattr(service, "lock_admin_invariant", gated_lock)
    return entered, release


def test_concurrent_deactivation_two_last_admins_keeps_one(
    users_app: object, rw: psycopg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    admin_a = _user(rw, role="admin")
    admin_b = _user(rw, role="admin")
    id_a, id_b = str(admin_a["id"]), str(admin_b["id"])
    token_a = _token_sync(users_app, admin_a)
    token_b = _token_sync(users_app, admin_b)

    entered, release = _install_lock_gate(monkeypatch)
    b_in_service = threading.Event()
    real_deactivate = service.deactivate_user

    def gated_deactivate(
        session: object,
        *,
        admin: object,
        user_id: uuid.UUID,
        meta: object,
        now: object = None,
    ) -> None:
        if str(user_id) == id_b:
            b_in_service.set()
        real_deactivate(
            session,  # type: ignore[arg-type]
            admin=admin,  # type: ignore[arg-type]
            user_id=user_id,
            meta=meta,  # type: ignore[arg-type]
            now=now,  # type: ignore[arg-type]
        )

    monkeypatch.setattr(service, "deactivate_user", gated_deactivate)
    results: dict[str, object] = {}
    errors: list[Exception] = []

    def deactivate_a() -> httpx.Response:
        async def call() -> httpx.Response:
            async with _client(users_app) as client:
                return await client.delete(f"/api/v1/users/{id_a}", headers=_bearer(token_b))

        return asyncio.run(call())

    def deactivate_b() -> httpx.Response:
        async def call() -> httpx.Response:
            async with _client(users_app) as client:
                return await client.delete(f"/api/v1/users/{id_b}", headers=_bearer(token_a))

        return asyncio.run(call())

    thread_a = _threaded(results, errors, "a", deactivate_a)
    assert entered.wait(timeout=30)
    thread_b = _threaded(results, errors, "b", deactivate_b)
    assert b_in_service.wait(timeout=30)
    release.set()
    thread_a.join(timeout=30)
    thread_b.join(timeout=30)
    assert not thread_a.is_alive() and not thread_b.is_alive(), "deadlock"
    assert not errors, errors
    assert results["a"].status_code == 204  # type: ignore[attr-defined]
    assert results["b"].status_code == 409  # type: ignore[attr-defined]
    assert results["b"].json()["error"]["code"] == "conflict"  # type: ignore[attr-defined]

    active_admins = rw.execute(
        "SELECT id FROM users WHERE role = 'admin' AND is_active = true"
    ).fetchall()
    assert len(active_admins) >= 1
    assert [str(row[0]) for row in active_admins] == [id_b]
    assert (
        rw.execute("SELECT count(*) FROM audit_log WHERE action = 'user.deactivate'").fetchone()[0]
        == 1
    )


def test_concurrent_role_demotion_two_last_admins_keeps_one(
    users_app: object, rw: psycopg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    admin_a = _user(rw, role="admin")
    admin_b = _user(rw, role="admin")
    id_a, id_b = str(admin_a["id"]), str(admin_b["id"])
    token_a = _token_sync(users_app, admin_a)
    token_b = _token_sync(users_app, admin_b)

    entered, release = _install_lock_gate(monkeypatch)
    b_in_service = threading.Event()
    real_update = service.update_user

    def gated_update(
        session: object,
        *,
        admin: object,
        user_id: uuid.UUID,
        changes: object,
        meta: object,
        now: object = None,
    ) -> object:
        if str(user_id) == id_b:
            b_in_service.set()
        return real_update(
            session,  # type: ignore[arg-type]
            admin=admin,  # type: ignore[arg-type]
            user_id=user_id,
            changes=changes,  # type: ignore[arg-type]
            meta=meta,  # type: ignore[arg-type]
            now=now,  # type: ignore[arg-type]
        )

    monkeypatch.setattr(service, "update_user", gated_update)
    results: dict[str, object] = {}
    errors: list[Exception] = []

    def demote_a() -> httpx.Response:
        async def call() -> httpx.Response:
            async with _client(users_app) as client:
                return await client.patch(
                    f"/api/v1/users/{id_a}",
                    headers=_bearer(token_b),
                    json={"role": "user"},
                )

        return asyncio.run(call())

    def demote_b() -> httpx.Response:
        async def call() -> httpx.Response:
            async with _client(users_app) as client:
                return await client.patch(
                    f"/api/v1/users/{id_b}",
                    headers=_bearer(token_a),
                    json={"role": "user"},
                )

        return asyncio.run(call())

    thread_a = _threaded(results, errors, "a", demote_a)
    assert entered.wait(timeout=30)
    thread_b = _threaded(results, errors, "b", demote_b)
    assert b_in_service.wait(timeout=30)
    release.set()
    thread_a.join(timeout=30)
    thread_b.join(timeout=30)
    assert not thread_a.is_alive() and not thread_b.is_alive(), "deadlock"
    assert not errors, errors
    assert results["a"].status_code == 200  # type: ignore[attr-defined]
    assert results["b"].status_code == 409  # type: ignore[attr-defined]
    assert results["b"].json()["error"]["code"] == "conflict"  # type: ignore[attr-defined]

    rows = rw.execute(
        "SELECT id, role FROM users WHERE role = 'admin' AND is_active = true"
    ).fetchall()
    assert len(rows) >= 1
    assert [(str(row[0]), row[1]) for row in rows] == [(id_b, "admin")]
    audit = rw.execute(
        "SELECT payload::text FROM audit_log WHERE action = 'user.update'"
    ).fetchall()
    assert len(audit) == 1
    assert '"role": "user"' in audit[0][0]


def test_concurrent_quota_updates_serialize(users_app: object, rw: psycopg.Connection) -> None:
    admin = _user(rw, role="admin")
    target = _user(rw)
    token = _token_sync(users_app, admin)
    barrier = threading.Barrier(2, timeout=30)
    results: dict[str, object] = {}
    errors: list[Exception] = []
    target_id = str(target["id"])

    def patch_quota(value: int, key: str) -> object:
        def call() -> httpx.Response:
            async def scenario() -> httpx.Response:
                async with _client(users_app) as client:
                    barrier.wait()
                    return await client.patch(
                        f"/api/v1/users/{target_id}",
                        headers=_bearer(token),
                        json={"quota": value},
                    )

            return asyncio.run(scenario())

        return _threaded(results, errors, key, call)

    thread_a = patch_quota(1000, "a")
    thread_b = patch_quota(2000, "b")
    thread_a.join(timeout=30)  # type: ignore[union-attr]
    thread_b.join(timeout=30)  # type: ignore[union-attr]
    assert not thread_a.is_alive() and not thread_b.is_alive()  # type: ignore[union-attr]
    assert not errors, errors
    assert results["a"].status_code == 200  # type: ignore[attr-defined]
    assert results["b"].status_code == 200  # type: ignore[attr-defined]
    rows = rw.execute(
        "SELECT user_bytes FROM user_quotas WHERE user_id = %s", (target_id,)
    ).fetchall()
    assert len(rows) == 1 and rows[0][0] in (1000, 2000)
    payloads = [
        json.loads(row[0])
        for row in rw.execute(
            "SELECT payload::text FROM audit_log WHERE action = 'user.update' ORDER BY id"
        ).fetchall()
    ]
    assert len(payloads) == 2
    assert all(p["changed_fields"] == ["quota"] for p in payloads)
    assert sorted(p["quota"] for p in payloads) == [1000, 2000]


def test_audit_failure_rolls_back_patch_and_deactivate(
    users_app: object, rw: psycopg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    admin = _user(rw, role="admin")
    target = _user(rw)
    admin_token = _token_sync(users_app, admin)
    target_id = str(target["id"])

    async def login_target() -> str:
        async with _client(users_app) as client:
            resp = await _login(client, str(target["username"]), str(target["password"]))
            assert resp.status_code == 200
            return str(resp.json()["access_token"])

    target_token = asyncio.run(login_target())
    assert (
        rw.execute(
            "SELECT count(*) FROM refresh_tokens WHERE user_id = %s", (target_id,)
        ).fetchone()[0]
        == 1
    )

    def broken_record(*args: object, **kwargs: object) -> object:
        raise RuntimeError("audit storage failure")

    monkeypatch.setattr(service.recorder, "record", broken_record)

    async def failing_calls() -> tuple[httpx.Response, httpx.Response]:
        async with _client(users_app) as client:
            patch = await client.patch(
                f"/api/v1/users/{target_id}",
                headers=_bearer(admin_token),
                json={"role": "admin", "is_active": False, "quota": 100},
            )
            deactivate = await client.delete(
                f"/api/v1/users/{target_id}", headers=_bearer(admin_token)
            )
            return patch, deactivate

    patch_resp, delete_resp = asyncio.run(failing_calls())
    assert patch_resp.status_code == 500
    assert patch_resp.json()["error"]["code"] == "internal_error"
    assert delete_resp.status_code == 500
    assert delete_resp.json()["error"]["code"] == "internal_error"

    row = rw.execute("SELECT role, is_active FROM users WHERE id = %s", (target_id,)).fetchone()
    assert row is not None and row[0] == "user" and row[1] is True
    assert (
        rw.execute("SELECT count(*) FROM user_quotas WHERE user_id = %s", (target_id,)).fetchone()[
            0
        ]
        == 0
    )
    active_tokens = rw.execute(
        "SELECT count(*) FROM refresh_tokens WHERE user_id = %s AND revoked_at IS NULL",
        (target_id,),
    ).fetchone()[0]
    assert active_tokens >= 1
    assert (
        rw.execute(
            "SELECT count(*) FROM audit_log WHERE target_id = %s AND action LIKE 'user.%%'",
            (target_id,),
        ).fetchone()[0]
        == 0
    )
    assert (
        asyncio.run(_me_status(users_app, target_token)) == 200
    )  # user still active and functional


async def _me_status(app: object, token: str) -> int:
    async with _client(app) as client:
        resp = await client.get("/api/v1/auth/me", headers=_bearer(token))
        return resp.status_code
