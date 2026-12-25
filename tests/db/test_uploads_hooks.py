"""tus hook integration on real PG17 + real FS (stage 4, D-044).

Exercises the ASGI app (router -> UploadService -> StorageManager) with the
exact tusd hook JSON shapes. Concurrency/crash scenarios use threads and
deliberately interrupted state, not just happy paths.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import secrets
import threading
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import psycopg
import pytest

from .test_storage_promote import _png_bytes


@pytest.fixture
def app(sm: object, storage_root: Path) -> object:
    from app.core.config import get_settings
    from app.core.db import create_sync_engine_from_settings, sync_session_factory
    from app.main import create_app
    from app.storage.scan.clamav import ClamdUnavailable
    from app.storage.service import StorageManager
    from app.uploads.service import UploadService

    settings = get_settings()
    application = create_app(settings)
    engine = create_sync_engine_from_settings(settings)
    factory = sync_session_factory(engine)
    storage = StorageManager(storage_root, factory, clamav_scanner=ClamdUnavailable())
    application.state.sync_session_factory = factory
    application.state.upload_service = UploadService(storage, max_size=settings.upload_max_size)
    from app.auth.service import JwtKeyring

    secret = Path("/run/secrets/jwt_secret").read_text().strip()
    application.state.jwt_keyring = JwtKeyring(current_kid="v1", current_secret=secret)
    application.state.jwt_secret = secret
    application.state.internal_hook_token = (
        Path("/run/secrets/internal_hook_token").read_text().strip()
    )
    yield application
    engine.dispose()


@pytest.fixture
def token(app: object) -> str:
    return app.state.internal_hook_token  # type: ignore[attr-defined]


@pytest.fixture
def jwt_secret(app: object) -> str:
    return app.state.jwt_secret  # type: ignore[attr-defined]


def _mint(jwt_secret: str, user_id: str, role: str = "admin") -> str:
    from app.auth.models import User
    from app.auth.service import JwtKeyring, mint_access_token

    user = User(id=uuid.UUID(user_id), username="u", password_hash="x", role=role, is_active=True)
    keyring = JwtKeyring(current_kid="v1", current_secret=jwt_secret)
    return mint_access_token(user, keyring)


def _hook(
    type_: str,
    upload_id: str = "",
    *,
    size: int | None = None,
    offset: int = 0,
    metadata: dict | None = None,
    auth: str | None = None,
    deferred: bool = False,
) -> dict:
    header: dict = {}
    if auth is not None:
        header["Authorization"] = [auth]
    return {
        "Type": type_,
        "Event": {
            "Upload": {
                "ID": upload_id,
                "Size": size,
                "SizeIsDeferred": deferred,
                "Offset": offset,
                "MetaData": metadata or {},
            },
            "HTTPRequest": {"Method": "POST", "URI": "/files/tus/", "Header": header},
        },
    }


def _client(app: object) -> httpx.AsyncClient:
    # raise_app_exceptions=False: the ASGI error handler already produced the
    # 500 envelope (what a real HTTP client would see); re-raising would only
    # hide that response from the test.
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)  # type: ignore[arg-type]
    return httpx.AsyncClient(transport=transport, base_url="http://test")


async def _call(client: httpx.AsyncClient, body: dict, token: str) -> httpx.Response:
    return await client.post("/internal/tus", json=body, headers={"X-Internal-Token": token})


def _rejection(resp: httpx.Response) -> dict:
    assert resp.status_code == 200
    data = resp.json()
    assert data["RejectUpload"] is True
    return json.loads(data["HTTPResponse"]["Body"])["error"]


def test_pre_create_success_returns_uuid_and_session(
    app: object,
    rw: psycopg.Connection,
    user_id: str,
    clamav_mode: object,
    token: str,
    jwt_secret: str,
) -> None:
    async def scenario() -> None:
        async with _client(app) as client:
            resp = await _call(
                client,
                _hook(
                    "pre-create",
                    size=1024,
                    metadata={"filename": "../evil/name.bin"},
                    auth=f"Bearer {_mint(jwt_secret, user_id)}",
                ),
                token,
            )
        assert resp.status_code == 200
        data = resp.json()
        assert data.get("RejectUpload", False) is False
        new_id = data["ChangeFileInfo"]["ID"]
        uuid.UUID(new_id)  # valid UUID assigned by the hook
        assert data["ChangeFileInfo"]["MetaData"]["filename"] == "evilname.bin"
        row = rw.execute(
            "SELECT user_id, status, declared_size, file_name, expires_at "
            "FROM upload_sessions WHERE id = %s",
            (new_id,),
        ).fetchone()
        assert str(row[0]) == user_id
        assert row[1] == "active"
        assert row[2] == 1024
        assert row[3] == "evilname.bin"
        assert row[4] > datetime.now(UTC) + timedelta(hours=23)

    asyncio.run(scenario())


def test_pre_create_rejects_missing_invalid_and_foreign_auth(
    app: object,
    rw: psycopg.Connection,
    user_id: str,
    clamav_mode: object,
    token: str,
    jwt_secret: str,
) -> None:
    async def scenario() -> None:
        async with _client(app) as client:
            resp = await _call(client, _hook("pre-create", size=10), token)
            assert _rejection(resp)["code"] == "unauthorized"
            resp = await _call(client, _hook("pre-create", size=10, auth="Bearer forged"), token)
            assert _rejection(resp)["code"] == "unauthorized"
            # Valid JWT of ANOTHER user must create the session for THAT user,
            # never for a client-claimed identity.
            other = rw.execute(
                "INSERT INTO users (username, password_hash, role, password_changed_at) "
                "VALUES ('other', 'x', 'user', now() - interval '1 hour') RETURNING id"
            ).fetchone()[0]
            resp = await _call(
                client,
                _hook(
                    "pre-create", size=10, auth=f"Bearer {_mint(jwt_secret, str(other), 'user')}"
                ),
                token,
            )
            new_id = resp.json()["ChangeFileInfo"]["ID"]
            row = rw.execute(
                "SELECT user_id FROM upload_sessions WHERE id = %s", (new_id,)
            ).fetchone()
            assert str(row[0]) == str(other)

    asyncio.run(scenario())


def test_hook_endpoint_requires_internal_token(
    app: object, user_id: str, clamav_mode: object, jwt_secret: str
) -> None:
    async def scenario() -> None:
        async with _client(app) as client:
            resp = await client.post(
                "/internal/tus",
                json=_hook("pre-create", size=10, auth=f"Bearer {_mint(jwt_secret, user_id)}"),
            )
            assert resp.status_code == 401
            resp = await client.post(
                "/internal/tus",
                json=_hook("pre-create", size=10),
                headers={"X-Internal-Token": "wrong"},
            )
            assert resp.status_code == 401

    asyncio.run(scenario())


def test_pre_create_size_cap_and_quota(
    app: object,
    rw: psycopg.Connection,
    user_id: str,
    clamav_mode: object,
    token: str,
    jwt_secret: str,
) -> None:
    auth = f"Bearer {_mint(jwt_secret, user_id)}"

    async def scenario() -> None:
        async with _client(app) as client:
            resp = await _call(client, _hook("pre-create", size=5368709121, auth=auth), token)
            assert _rejection(resp)["code"] == "payload_too_large"
            rw.execute(
                "INSERT INTO settings (key, value) VALUES ('quota.user_bytes', '1000'::jsonb) "
                "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value"
            )
            resp = await _call(client, _hook("pre-create", size=2000, auth=auth), token)
            error = _rejection(resp)
            assert error["code"] == "quota_exceeded"
            assert error["details"]["quota_bytes"] == 1000

    asyncio.run(scenario())


def test_pre_create_disk_and_clamav_fail_closed(
    app: object,
    rw: psycopg.Connection,
    user_id: str,
    clamav_mode: object,
    token: str,
    jwt_secret: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    auth = f"Bearer {_mint(jwt_secret, user_id)}"
    service = app.state.upload_service  # type: ignore[attr-defined]

    async def scenario() -> None:
        async with _client(app) as client:
            monkeypatch.setattr(service.storage, "disk_admission", lambda: (False, 1, 20 * 1024**3))
            resp = await _call(client, _hook("pre-create", size=10, auth=auth), token)
            error = _rejection(resp)
            assert error["code"] == "admission_rejected"
            assert error["details"]["disk_free_bytes"] == 1
            monkeypatch.undo()
            # required mode + unavailable clamd => fail-closed admission
            clamav_mode("required")  # type: ignore[operator]
            resp = await _call(client, _hook("pre-create", size=10, auth=auth), token)
            assert _rejection(resp)["code"] == "admission_rejected"
            clamav_mode("off")  # type: ignore[operator]
            resp = await _call(client, _hook("pre-create", size=10, auth=auth), token)
            assert resp.json().get("RejectUpload", False) is False

    asyncio.run(scenario())


def test_pre_create_foreign_folder_not_found(
    app: object,
    rw: psycopg.Connection,
    user_id: str,
    clamav_mode: object,
    token: str,
    jwt_secret: str,
) -> None:
    other = rw.execute(
        "INSERT INTO users (username, password_hash, role, password_changed_at) "
        "VALUES ('other2', 'x', 'user', now() - interval '1 hour') RETURNING id"
    ).fetchone()[0]
    folder = rw.execute(
        "INSERT INTO folders (owner_id, name) VALUES (%s, 'private') RETURNING id", (str(other),)
    ).fetchone()[0]

    async def scenario() -> None:
        async with _client(app) as client:
            resp = await _call(
                client,
                _hook(
                    "pre-create",
                    size=10,
                    metadata={"folder_id": str(folder)},
                    auth=f"Bearer {_mint(jwt_secret, user_id)}",
                ),
                token,
            )
            # Foreign and missing folders are indistinguishable (404, SECURITY §1).
            assert _rejection(resp)["code"] == "not_found"

    asyncio.run(scenario())


def _create_session(client_body_auth: str, token: str, app: object, size: int) -> str:
    async def scenario() -> str:
        async with _client(app) as client:
            resp = await _call(client, _hook("pre-create", size=size, auth=client_body_auth), token)
            assert resp.status_code == 200
            return str(resp.json()["ChangeFileInfo"]["ID"])

    return asyncio.run(scenario())


def test_post_receive_offset_monotonic_and_no_reactivation(
    app: object,
    rw: psycopg.Connection,
    user_id: str,
    clamav_mode: object,
    token: str,
    jwt_secret: str,
) -> None:
    auth = f"Bearer {_mint(jwt_secret, user_id)}"
    sid = _create_session(auth, token, app, 4096)

    async def scenario() -> None:
        async with _client(app) as client:
            await _call(client, _hook("post-receive", sid, offset=1000), token)
            await _call(client, _hook("post-receive", sid, offset=500), token)  # stale replay
            await _call(client, _hook("post-receive", sid, offset=1000), token)  # duplicate
            row = rw.execute(
                'SELECT "offset", status FROM upload_sessions WHERE id = %s', (sid,)
            ).fetchone()
            assert row[0] == 1000 and row[1] == "active"
            rw.execute("UPDATE upload_sessions SET status = 'finished' WHERE id = %s", (sid,))
            await _call(client, _hook("post-receive", sid, offset=4096), token)
            row = rw.execute(
                'SELECT "offset", status FROM upload_sessions WHERE id = %s', (sid,)
            ).fetchone()
            assert row[0] == 1000 and row[1] == "finished"

    asyncio.run(scenario())


def test_finish_promotes_quarantine_outbox_and_idempotent(
    app: object,
    rw: psycopg.Connection,
    user_id: str,
    clamav_mode: object,
    token: str,
    jwt_secret: str,
    storage_root: Path,
) -> None:
    auth = f"Bearer {_mint(jwt_secret, user_id)}"
    payload = _png_bytes(9, 9)
    sid = _create_session(auth, token, app, len(payload))
    data = storage_root / "staging" / "uploads" / sid
    data.write_bytes(payload)
    (storage_root / "staging" / "uploads" / f"{sid}.info").write_text("{}")

    async def scenario() -> None:
        async with _client(app) as client:
            resp = await _call(client, _hook("pre-finish", sid), token)
            assert resp.status_code == 200
            assert resp.json().get("HTTPResponse") is None
            # Redelivery (post-finish async + repeated pre-finish) is safe.
            for type_ in ("post-finish", "pre-finish", "post-finish"):
                resp = await _call(client, _hook(type_, sid), token)
                assert resp.status_code == 200

    asyncio.run(scenario())
    row = rw.execute(
        "SELECT status, file_id, sha256, finished_at FROM upload_sessions WHERE id = %s", (sid,)
    ).fetchone()
    assert row[0] == "finished" and row[1] is not None and row[3] is not None
    file_row = rw.execute(
        "SELECT status, scan_status, sha256, size FROM files WHERE id = %s", (str(row[1]),)
    ).fetchone()
    assert file_row[0] == "ready"  # structural scan passed, clamav off
    assert file_row[2] == row[2] and file_row[3] == len(payload)
    assert rw.execute("SELECT count(*) FROM files").fetchone()[0] == 1
    assert rw.execute("SELECT ref_count FROM objects").fetchone()[0] == 1
    scans = rw.execute("SELECT count(*) FROM events WHERE type = 'file.scan'").fetchone()[0]
    assert scans == 1  # no duplicate task publication on redelivery
    assert data.is_file()  # tusd original kept for HEAD/termination
    assert not (storage_root / "staging" / "uploads" / f"{sid}.handoff").exists()


def test_finish_size_mismatch_fails_closed(
    app: object,
    rw: psycopg.Connection,
    user_id: str,
    clamav_mode: object,
    token: str,
    jwt_secret: str,
    storage_root: Path,
) -> None:
    auth = f"Bearer {_mint(jwt_secret, user_id)}"
    sid = _create_session(auth, token, app, 100)
    (storage_root / "staging" / "uploads" / sid).write_bytes(b"x" * 101)

    async def scenario() -> None:
        async with _client(app) as client:
            resp = await _call(client, _hook("pre-finish", sid), token)
            body = json.loads(resp.json()["HTTPResponse"]["Body"])
            assert body["error"]["code"] == "conflict"
            assert resp.json()["HTTPResponse"]["StatusCode"] == 409

    asyncio.run(scenario())
    row = rw.execute("SELECT status, file_id FROM upload_sessions WHERE id = %s", (sid,)).fetchone()
    assert row[0] == "active" and row[1] is None
    assert rw.execute("SELECT count(*) FROM files").fetchone()[0] == 0


def test_terminate_cancels_idempotent_and_spares_published(
    app: object,
    rw: psycopg.Connection,
    user_id: str,
    clamav_mode: object,
    token: str,
    jwt_secret: str,
    storage_root: Path,
) -> None:
    auth = f"Bearer {_mint(jwt_secret, user_id)}"
    sid = _create_session(auth, token, app, 10)
    uploads = storage_root / "staging" / "uploads"
    (uploads / sid).write_bytes(b"partial")
    (uploads / f"{sid}.info").write_text("{}")

    async def scenario() -> None:
        async with _client(app) as client:
            for _ in range(2):
                resp = await _call(client, _hook("post-terminate", sid), token)
                assert resp.status_code == 200

    asyncio.run(scenario())
    assert (
        rw.execute("SELECT status FROM upload_sessions WHERE id = %s", (sid,)).fetchone()[0]
        == "cancelled"
    )
    assert not (uploads / sid).exists()
    assert not (uploads / f"{sid}.info").exists()

    # Terminating a FINISHED upload never touches the published file.
    payload = _png_bytes(5, 5)
    sid2 = _create_session(auth, token, app, len(payload))
    (uploads / sid2).write_bytes(payload)

    async def finish_then_terminate() -> None:
        async with _client(app) as client:
            await _call(client, _hook("pre-finish", sid2), token)
            await _call(client, _hook("post-terminate", sid2), token)

    asyncio.run(finish_then_terminate())
    row = rw.execute(
        "SELECT status, file_id FROM upload_sessions WHERE id = %s", (sid2,)
    ).fetchone()
    assert row[0] == "finished"
    assert (
        rw.execute("SELECT status FROM files WHERE id = %s", (str(row[1]),)).fetchone()[0]
        == "ready"
    )


def test_status_endpoint_owner_foreign_admin(
    app: object,
    rw: psycopg.Connection,
    user_id: str,
    clamav_mode: object,
    token: str,
    jwt_secret: str,
) -> None:
    sid = _create_session(f"Bearer {_mint(jwt_secret, user_id)}", token, app, 77)
    other = rw.execute(
        "INSERT INTO users (username, password_hash, role, password_changed_at) "
        "VALUES ('other3', 'x', 'user', now() - interval '1 hour') RETURNING id"
    ).fetchone()[0]

    async def scenario() -> None:
        async with _client(app) as client:
            resp = await client.get(
                f"/api/v1/uploads/{sid}",
                headers={"Authorization": f"Bearer {_mint(jwt_secret, user_id)}"},
            )
            assert resp.status_code == 200
            body = resp.json()
            assert body["status"] == "active" and body["offset"] == 0
            assert body["file_id"] is None and body["scan_status"] is None
            resp = await client.get(
                f"/api/v1/uploads/{sid}",
                headers={"Authorization": f"Bearer {_mint(jwt_secret, str(other), 'user')}"},
            )
            assert resp.status_code == 404  # foreign id never leaks
            resp = await client.get(f"/api/v1/uploads/{sid}")
            assert resp.status_code == 401
            resp = await client.get(f"/api/v1/uploads/{uuid.uuid4()}")
            assert resp.status_code == 401

    asyncio.run(scenario())


def test_concurrent_finish_and_terminate_consistent(
    app: object,
    rw: psycopg.Connection,
    user_id: str,
    clamav_mode: object,
    token: str,
    jwt_secret: str,
    storage_root: Path,
) -> None:
    auth = f"Bearer {_mint(jwt_secret, user_id)}"
    for _ in range(5):
        payload = _png_bytes(4, 4)
        sid = _create_session(auth, token, app, len(payload))
        (storage_root / "staging" / "uploads" / sid).write_bytes(payload)
        barrier = threading.Barrier(2, timeout=30)
        errors: list[Exception] = []

        def worker(
            type_: str,
            sid: str = sid,
            barrier: threading.Barrier = barrier,
            errors: list[Exception] = errors,
        ) -> None:
            async def call() -> None:
                async with _client(app) as client:
                    barrier.wait()
                    resp = await _call(client, _hook(type_, sid), token)
                    assert resp.status_code == 200

            try:
                asyncio.run(call())
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [
            threading.Thread(target=worker, args=("pre-finish",)),
            threading.Thread(target=worker, args=("post-terminate",)),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=60)
        assert not errors, errors
        row = rw.execute(
            "SELECT status, file_id FROM upload_sessions WHERE id = %s", (sid,)
        ).fetchone()
        if row[0] == "finished":
            assert row[1] is not None
            assert rw.execute("SELECT status FROM files WHERE id = %s", (str(row[1]),)).fetchone()[
                0
            ] in ("ready", "quarantined")
        else:
            assert row[0] == "cancelled" and row[1] is None


def test_cleanup_waits_for_finish_and_never_expires_finished_session(
    app: object,
    rw: psycopg.Connection,
    user_id: str,
    clamav_mode: object,
    token: str,
    jwt_secret: str,
    storage_root: Path,
) -> None:
    """Cleanup serializes with finish via the shared per-upload flock.

    While finish runs, cleanup waits (no staging deletion, no expiry); after
    finish completes the session is finished, so cleanup only drops staging
    remnants — the published object is untouched.
    """
    auth = f"Bearer {_mint(jwt_secret, user_id)}"
    payload = _png_bytes(6, 6)
    sid = _create_session(auth, token, app, len(payload))
    uploads = storage_root / "staging" / "uploads"
    (uploads / sid).write_bytes(payload)
    rw.execute(
        "UPDATE upload_sessions SET expires_at = now() - interval '1 hour' WHERE id = %s", (sid,)
    )
    service = app.state.upload_service  # type: ignore[attr-defined]
    finish_started = threading.Event()
    release_finish = threading.Event()
    real_promote = service.storage.promote

    def gated_promote(*args: object, **kwargs: object) -> object:
        finish_started.set()
        assert release_finish.wait(timeout=30)
        return real_promote(*args, **kwargs)

    service.storage.promote = gated_promote  # type: ignore[method-assign]
    errors: list[Exception] = []

    def finish_worker() -> None:
        async def call() -> None:
            async with _client(app) as client:
                resp = await _call(client, _hook("pre-finish", sid), token)
                assert resp.status_code == 200

        try:
            asyncio.run(call())
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    t_finish = threading.Thread(target=finish_worker)
    t_finish.start()
    assert finish_started.wait(timeout=30)

    cleanup_reports: list[object] = []
    cleanup_errors: list[Exception] = []

    def cleanup_worker() -> None:
        try:
            cleanup_reports.append(service.storage.cleanup_staging())
        except Exception as exc:  # noqa: BLE001
            cleanup_errors.append(exc)

    t_cleanup = threading.Thread(target=cleanup_worker)
    t_cleanup.start()
    t_cleanup.join(timeout=1.5)
    assert t_cleanup.is_alive(), "cleanup ran while finish held the upload flock"
    # Finish is gated before promote: the session is NOT expired, files intact.
    assert (
        rw.execute("SELECT status FROM upload_sessions WHERE id = %s", (sid,)).fetchone()[0]
        == "active"
    )
    assert (uploads / sid).is_file()

    release_finish.set()
    t_finish.join(timeout=60)
    t_cleanup.join(timeout=60)
    assert not t_finish.is_alive() and not t_cleanup.is_alive()
    assert not errors, errors
    assert not cleanup_errors, cleanup_errors
    service.storage.promote = real_promote  # type: ignore[method-assign]
    row = rw.execute("SELECT status, file_id FROM upload_sessions WHERE id = %s", (sid,)).fetchone()
    assert row[0] == "finished" and row[1] is not None
    # Cleanup saw the finished session after the flock was released: staging
    # remnants removed, never expired, published object survives.
    details = cleanup_reports[0].details  # type: ignore[attr-defined]
    assert f"session_expired:{sid}" not in details
    assert not (uploads / sid).exists()
    assert rw.execute("SELECT count(*) FROM objects").fetchone()[0] == 1


def test_finish_recovers_from_leftover_handoff(
    app: object,
    rw: psycopg.Connection,
    user_id: str,
    clamav_mode: object,
    token: str,
    jwt_secret: str,
    storage_root: Path,
) -> None:
    auth = f"Bearer {_mint(jwt_secret, user_id)}"
    payload = _png_bytes(7, 7)
    sid = _create_session(auth, token, app, len(payload))
    uploads = storage_root / "staging" / "uploads"
    (uploads / sid).write_bytes(payload)
    os.link(uploads / sid, uploads / f"{sid}.handoff")  # crashed previous attempt

    async def scenario() -> None:
        async with _client(app) as client:
            resp = await _call(client, _hook("pre-finish", sid), token)
            assert resp.status_code == 200

    asyncio.run(scenario())
    assert (
        rw.execute("SELECT status FROM upload_sessions WHERE id = %s", (sid,)).fetchone()[0]
        == "finished"
    )
    assert not (uploads / f"{sid}.handoff").exists()


def test_expired_session_cleanup_and_status_check_constraint(
    app: object,
    rw: psycopg.Connection,
    user_id: str,
    clamav_mode: object,
    storage_root: Path,
) -> None:
    service = app.state.upload_service  # type: ignore[attr-defined]
    uploads = storage_root / "staging" / "uploads"
    expired_id = str(uuid.uuid4())
    fresh_id = str(uuid.uuid4())
    for sid, age in ((expired_id, "-2 hours"), (fresh_id, "2 hours")):
        rw.execute(
            "INSERT INTO upload_sessions (id, user_id, file_name, status, expires_at) "
            "VALUES (%s, %s, 'f.bin', 'active', now() + %s::interval)",
            (sid, user_id, age),
        )
        (uploads / sid).write_bytes(b"data")
        (uploads / f"{sid}.info").write_text("{}")
        (uploads / f"{sid}.handoff").write_bytes(b"data")
    report = service.storage.cleanup_staging()
    assert f"session_expired:{expired_id}" in report.details
    assert (
        rw.execute("SELECT status FROM upload_sessions WHERE id = %s", (expired_id,)).fetchone()[0]
        == "expired"
    )
    for suffix in ("", ".info", ".handoff"):
        assert not (uploads / f"{expired_id}{suffix}").exists()
        assert (uploads / f"{fresh_id}{suffix}").exists()
    # Idempotent re-run.
    report2 = service.storage.cleanup_staging()
    assert f"session_expired:{expired_id}" not in report2.details
    # Migration 0002: invalid status is rejected by the database.
    with pytest.raises(psycopg.errors.CheckViolation):
        rw.execute(
            "INSERT INTO upload_sessions (id, user_id, file_name, status, expires_at) "
            "VALUES (%s, %s, 'x', 'bogus', now())",
            (str(uuid.uuid4()), user_id),
        )


def _set_quota(rw: psycopg.Connection, quota: int) -> None:
    rw.execute(
        "INSERT INTO settings (key, value) VALUES ('quota.user_bytes', %s::jsonb) "
        "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
        (str(quota),),
    )


def test_quota_pre_create_atomic_under_concurrency(
    app: object,
    rw: psycopg.Connection,
    user_id: str,
    clamav_mode: object,
    token: str,
    jwt_secret: str,
) -> None:
    """Concurrent pre-create cannot over-admit against the same snapshot."""
    auth = f"Bearer {_mint(jwt_secret, user_id)}"
    _set_quota(rw, 1000)
    workers = 6
    barrier = threading.Barrier(workers, timeout=30)
    lock = threading.Lock()
    admitted: list[str] = []
    rejected: list[int] = []
    errors: list[Exception] = []

    def worker() -> None:
        async def call() -> httpx.Response:
            async with _client(app) as client:
                barrier.wait()
                return await _call(client, _hook("pre-create", size=500, auth=auth), token)

        try:
            resp = asyncio.run(call())
        except Exception as exc:  # noqa: BLE001
            with lock:
                errors.append(exc)
            return
        data = resp.json()
        with lock:
            if data.get("RejectUpload"):
                rejected.append(int(data["HTTPResponse"]["StatusCode"]))
            else:
                admitted.append(str(data["ChangeFileInfo"]["ID"]))

    threads = [threading.Thread(target=worker) for _ in range(workers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert not errors, errors
    assert len(admitted) == 2, f"exactly 2 sessions fit the quota, admitted={admitted}"
    assert sorted(rejected) == [429] * (workers - 2)
    reserved = rw.execute(
        "SELECT coalesce(sum(declared_size), 0) FROM upload_sessions WHERE status = 'active'"
    ).fetchone()[0]
    assert reserved == 1000  # reserved bytes never exceed the quota


def test_quota_counts_reservations_and_deferred_finish(
    app: object,
    rw: psycopg.Connection,
    user_id: str,
    clamav_mode: object,
    token: str,
    jwt_secret: str,
    storage_root: Path,
) -> None:
    """Active sessions reserve declared_size; deferred length is gated at finish."""
    auth = f"Bearer {_mint(jwt_secret, user_id)}"
    _set_quota(rw, 1000)

    async def deferred_pre_create() -> httpx.Response:
        async with _client(app) as client:
            return await _call(client, _hook("pre-create", size=0, auth=auth, deferred=True), token)

    resp = asyncio.run(deferred_pre_create())
    assert resp.json().get("RejectUpload", False) is False
    deferred_id = str(resp.json()["ChangeFileInfo"]["ID"])
    row = rw.execute(
        "SELECT declared_size FROM upload_sessions WHERE id = %s", (deferred_id,)
    ).fetchone()
    assert row[0] is None  # deferred: no reservation possible at creation

    _create_session(auth, token, app, 600)  # reserves 600 of 1000

    async def second_regular() -> httpx.Response:
        async with _client(app) as client:
            return await _call(client, _hook("pre-create", size=500, auth=auth), token)

    rejected = asyncio.run(second_regular()).json()
    assert rejected["RejectUpload"] is True
    assert rejected["HTTPResponse"]["StatusCode"] == 429  # 600 reserved + 500 > 1000

    payload = _png_bytes(500, 500)
    assert len(payload) > 400
    uploads = storage_root / "staging" / "uploads"
    (uploads / deferred_id).write_bytes(payload)

    async def prefinish() -> httpx.Response:
        async with _client(app) as client:
            return await _call(client, _hook("pre-finish", deferred_id, size=len(payload)), token)

    # 600 (other active) + actual > quota => finish rejects, nothing published.
    _set_quota(rw, 600 + len(payload) - 1)
    denied = asyncio.run(prefinish()).json()
    assert denied["HTTPResponse"]["StatusCode"] == 429
    assert "quota_exceeded" in denied["HTTPResponse"]["Body"]
    assert (
        rw.execute("SELECT status FROM upload_sessions WHERE id = %s", (deferred_id,)).fetchone()[0]
        == "active"
    )
    assert rw.execute("SELECT count(*) FROM files").fetchone()[0] == 0
    assert rw.execute("SELECT count(*) FROM objects").fetchone()[0] == 0

    _set_quota(rw, 600 + len(payload))  # exact fit
    allowed = asyncio.run(prefinish())
    assert allowed.status_code == 200
    assert allowed.json().get("HTTPResponse") is None
    final = rw.execute(
        "SELECT status, file_id, declared_size FROM upload_sessions WHERE id = %s",
        (deferred_id,),
    ).fetchone()
    assert final[0] == "finished" and final[1] is not None and final[2] == len(payload)
    assert rw.execute("SELECT count(*) FROM files").fetchone()[0] == 1


def test_concurrent_pre_finish_waits_for_synchronous_scan(
    app: object,
    rw: psycopg.Connection,
    user_id: str,
    clamav_mode: object,
    token: str,
    jwt_secret: str,
    storage_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Repeat pre-finish is never confirmed before the first scan completes."""
    auth = f"Bearer {_mint(jwt_secret, user_id)}"
    payload = _png_bytes(10, 10)
    sid = _create_session(auth, token, app, len(payload))
    (storage_root / "staging" / "uploads" / sid).write_bytes(payload)
    service = app.state.upload_service  # type: ignore[attr-defined]
    real_scan = service.storage._scan
    scan_started = threading.Event()
    release_scan = threading.Event()

    def gated_scan(path: object, declared_ext: object, session: object) -> object:
        if not scan_started.is_set():
            scan_started.set()
            assert release_scan.wait(timeout=30)
        return real_scan(path, declared_ext, session)

    monkeypatch.setattr(service.storage, "_scan", gated_scan)
    results: list[httpx.Response] = []
    lock = threading.Lock()

    def worker() -> None:
        async def call() -> httpx.Response:
            async with _client(app) as client:
                return await _call(client, _hook("pre-finish", sid), token)

        resp = asyncio.run(call())
        with lock:
            results.append(resp)

    t1 = threading.Thread(target=worker)
    t1.start()
    assert scan_started.wait(timeout=30)
    # promote's intermediate commit is already visible — exactly the state
    # that used to trigger a premature idempotent confirmation.
    row = rw.execute("SELECT status, file_id FROM upload_sessions WHERE id = %s", (sid,)).fetchone()
    assert row[0] == "finished" and row[1] is not None
    pending = rw.execute(
        "SELECT status, scan_status FROM files WHERE id = %s", (str(row[1]),)
    ).fetchone()
    assert pending == ("quarantined", "pending")

    t2 = threading.Thread(target=worker)
    t2.start()
    t2.join(timeout=1.5)
    assert t2.is_alive(), "repeat pre-finish confirmed before the first scan finished"

    release_scan.set()
    t1.join(timeout=30)
    t2.join(timeout=30)
    assert not t1.is_alive() and not t2.is_alive()
    assert len(results) == 2
    for resp in results:
        assert resp.status_code == 200
        assert resp.json().get("HTTPResponse") is None  # success only AFTER scan
    assert rw.execute("SELECT count(*) FROM files").fetchone()[0] == 1
    assert rw.execute("SELECT ref_count FROM objects").fetchone()[0] == 1
    assert rw.execute("SELECT count(*) FROM events WHERE type = 'file.scan'").fetchone()[0] == 1
    assert rw.execute("SELECT status FROM files").fetchone()[0] == "ready"


def test_pre_finish_scan_error_then_retry_recovers(
    app: object,
    rw: psycopg.Connection,
    user_id: str,
    clamav_mode: object,
    token: str,
    jwt_secret: str,
    storage_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """First finish fails on scan; a retry finalizes the pending file exactly once."""
    auth = f"Bearer {_mint(jwt_secret, user_id)}"
    payload = _png_bytes(11, 11)
    sid = _create_session(auth, token, app, len(payload))
    (storage_root / "staging" / "uploads" / sid).write_bytes(payload)
    service = app.state.upload_service  # type: ignore[attr-defined]
    real_scan = service.storage._scan
    calls = {"n": 0}

    def flaky_scan(path: object, declared_ext: object, session: object) -> object:
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("scan boom")
        return real_scan(path, declared_ext, session)

    monkeypatch.setattr(service.storage, "_scan", flaky_scan)

    async def deliver(type_: str) -> httpx.Response:
        async with _client(app) as client:
            return await _call(client, _hook(type_, sid), token)

    first = asyncio.run(deliver("pre-finish"))
    assert first.status_code == 500  # failed hook — no false success
    row = rw.execute("SELECT status, file_id FROM upload_sessions WHERE id = %s", (sid,)).fetchone()
    assert row[0] == "finished" and row[1] is not None
    pending = rw.execute(
        "SELECT status, scan_status, scan_report FROM files WHERE id = %s", (str(row[1]),)
    ).fetchone()
    assert pending == ("quarantined", "pending", None)
    assert rw.execute("SELECT count(*) FROM objects").fetchone()[0] == 0

    retry = asyncio.run(deliver("post-finish"))
    assert retry.status_code == 200
    assert retry.json().get("HTTPResponse") is None
    ready = rw.execute("SELECT status FROM files WHERE id = %s", (str(row[1]),)).fetchone()
    assert ready[0] == "ready"
    assert rw.execute("SELECT ref_count FROM objects").fetchone()[0] == 1
    assert rw.execute("SELECT count(*) FROM files").fetchone()[0] == 1

    again = asyncio.run(deliver("post-finish"))
    assert again.status_code == 200 and again.json().get("HTTPResponse") is None
    assert rw.execute("SELECT ref_count FROM objects").fetchone()[0] == 1  # no double incref


def test_pre_finish_persistent_scan_error_never_confirms_success(
    app: object,
    rw: psycopg.Connection,
    user_id: str,
    clamav_mode: object,
    token: str,
    jwt_secret: str,
    storage_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    auth = f"Bearer {_mint(jwt_secret, user_id)}"
    payload = _png_bytes(12, 12)
    sid = _create_session(auth, token, app, len(payload))
    (storage_root / "staging" / "uploads" / sid).write_bytes(payload)
    service = app.state.upload_service  # type: ignore[attr-defined]

    def always_fail(path: object, declared_ext: object, session: object) -> object:
        raise RuntimeError("persistent scan failure")

    monkeypatch.setattr(service.storage, "_scan", always_fail)

    async def deliver() -> httpx.Response:
        async with _client(app) as client:
            return await _call(client, _hook("pre-finish", sid), token)

    first = asyncio.run(deliver())
    assert first.status_code == 500
    second = asyncio.run(deliver())
    assert second.status_code == 200
    body = second.json()
    assert body.get("HTTPResponse") is not None, "must not confirm success"
    assert body["HTTPResponse"]["StatusCode"] == 503
    assert rw.execute("SELECT count(*) FROM objects").fetchone()[0] == 0
    state = rw.execute("SELECT status, scan_status FROM files").fetchone()
    assert state == ("quarantined", "pending")


def test_cleanup_waits_for_running_pre_finish_and_preserves_handoff(
    app: object,
    rw: psycopg.Connection,
    user_id: str,
    clamav_mode: object,
    token: str,
    jwt_secret: str,
    storage_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Expired finished session: cleanup must wait for the running promote."""
    auth = f"Bearer {_mint(jwt_secret, user_id)}"
    payload = _png_bytes(13, 13)
    sid = _create_session(auth, token, app, len(payload))
    uploads = storage_root / "staging" / "uploads"
    (uploads / sid).write_bytes(payload)
    (uploads / f"{sid}.info").write_text("{}")
    rw.execute(
        "UPDATE upload_sessions SET expires_at = now() - interval '1 hour' WHERE id = %s", (sid,)
    )
    service = app.state.upload_service  # type: ignore[attr-defined]
    real_scan = service.storage._scan
    scan_started = threading.Event()
    release_scan = threading.Event()

    def gated_scan(path: object, declared_ext: object, session: object) -> object:
        if not scan_started.is_set():
            scan_started.set()
            assert release_scan.wait(timeout=30)
        return real_scan(path, declared_ext, session)

    monkeypatch.setattr(service.storage, "_scan", gated_scan)
    finish_results: list[httpx.Response] = []
    finish_errors: list[Exception] = []

    def finish_worker() -> None:
        async def call() -> httpx.Response:
            async with _client(app) as client:
                return await _call(client, _hook("pre-finish", sid), token)

        try:
            finish_results.append(asyncio.run(call()))
        except Exception as exc:  # noqa: BLE001
            finish_errors.append(exc)

    t_finish = threading.Thread(target=finish_worker)
    t_finish.start()
    assert scan_started.wait(timeout=30)
    # promote's intermediate commit: status=finished + pending file, the scan
    # still owns the handoff.
    row = rw.execute("SELECT status, file_id FROM upload_sessions WHERE id = %s", (sid,)).fetchone()
    assert row[0] == "finished" and row[1] is not None
    assert (uploads / sid).is_file()
    assert (uploads / f"{sid}.handoff").is_file()

    cleanup_reports: list[object] = []
    cleanup_errors: list[Exception] = []

    def cleanup_worker() -> None:
        try:
            cleanup_reports.append(service.storage.cleanup_staging())
        except Exception as exc:  # noqa: BLE001
            cleanup_errors.append(exc)

    t_cleanup = threading.Thread(target=cleanup_worker)
    t_cleanup.start()
    t_cleanup.join(timeout=1.5)
    assert t_cleanup.is_alive(), "cleanup ran while pre-finish still held the upload"
    # Nothing of the in-flight promote was deleted.
    assert (uploads / sid).is_file()
    assert (uploads / f"{sid}.info").is_file()
    assert (uploads / f"{sid}.handoff").is_file()

    release_scan.set()
    t_finish.join(timeout=30)
    t_cleanup.join(timeout=30)
    assert not t_finish.is_alive() and not t_cleanup.is_alive()
    assert not finish_errors, finish_errors
    assert not cleanup_errors, cleanup_errors
    assert finish_results[0].status_code == 200
    assert finish_results[0].json().get("HTTPResponse") is None

    # After finish released the flock, cleanup removed the staging remnants
    # (tusd original, .info, .handoff) and kept the published object.
    for suffix in ("", ".info", ".handoff"):
        assert not (uploads / f"{sid}{suffix}").exists()
    file_row = rw.execute("SELECT status FROM files WHERE id = %s", (str(row[1]),)).fetchone()
    assert file_row[0] == "ready"
    assert rw.execute("SELECT ref_count FROM objects").fetchone()[0] == 1
    assert (
        rw.execute("SELECT status FROM upload_sessions WHERE id = %s", (sid,)).fetchone()[0]
        == "finished"
    )
    # Idempotent re-run: nothing left to remove for this session.
    again = service.storage.cleanup_staging()
    assert again.removed == 0
    assert f"session_expired:{sid}" not in again.details
    assert f"session_staging_removed:{sid}" not in again.details
    assert rw.execute("SELECT count(*) FROM objects").fetchone()[0] == 1


def test_cleanup_concurrent_and_cancelled_sessions(
    rw: psycopg.Connection,
    user_id: str,
    clamav_mode: object,
    storage_root: Path,
    app: object,
) -> None:
    """Concurrent cleanup of active/finished/cancelled expired sessions."""
    service = app.state.upload_service  # type: ignore[attr-defined]
    uploads = storage_root / "staging" / "uploads"
    specs = [
        ("active", "expired"),
        ("cancelled", "cancelled"),
        ("finished", "finished"),
        ("finished", "finished"),
    ]
    ids: list[tuple[str, str, str]] = []
    for initial, expected in specs:
        sid = str(uuid.uuid4())
        rw.execute(
            "INSERT INTO upload_sessions (id, user_id, file_name, status, expires_at) "
            "VALUES (%s, %s, 'old.bin', %s, now() - interval '2 hours')",
            (sid, user_id, initial),
        )
        for suffix in ("", ".info", ".handoff"):
            (uploads / f"{sid}{suffix}").write_bytes(b"stale")
        ids.append((sid, initial, expected))

    barrier = threading.Barrier(2, timeout=30)
    errors: list[Exception] = []
    reports: list[object] = []
    lock = threading.Lock()

    def worker() -> None:
        try:
            barrier.wait()
            report = service.storage.cleanup_staging()
            with lock:
                reports.append(report)
        except Exception as exc:  # noqa: BLE001
            with lock:
                errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert not errors, errors
    assert len(reports) == 2

    for sid, initial, expected in ids:
        status = rw.execute("SELECT status FROM upload_sessions WHERE id = %s", (sid,)).fetchone()[
            0
        ]
        assert status == expected, f"{initial} -> {expected}, got {status}"
        for suffix in ("", ".info", ".handoff"):
            assert not (uploads / f"{sid}{suffix}").exists()

    # Re-run is idempotent: no session details repeated, nothing removed.
    again = service.storage.cleanup_staging()
    for sid, _, _ in ids:
        assert f"session_expired:{sid}" not in again.details
        assert f"session_staging_removed:{sid}" not in again.details
    assert service.storage.cleanup_staging().removed == 0


def test_cleanup_between_failed_scan_and_recovery_preserves_recovery(
    app: object,
    rw: psycopg.Connection,
    user_id: str,
    clamav_mode: object,
    token: str,
    jwt_secret: str,
    storage_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cleanup after a failed scan removes staging but recovery still succeeds
    (the quarantine copy is what recovery scans/seals)."""
    auth = f"Bearer {_mint(jwt_secret, user_id)}"
    payload = _png_bytes(14, 14)
    sid = _create_session(auth, token, app, len(payload))
    uploads = storage_root / "staging" / "uploads"
    (uploads / sid).write_bytes(payload)
    rw.execute(
        "UPDATE upload_sessions SET expires_at = now() - interval '1 hour' WHERE id = %s", (sid,)
    )
    service = app.state.upload_service  # type: ignore[attr-defined]
    real_scan = service.storage._scan
    calls = {"n": 0}

    def flaky_scan(path: object, declared_ext: object, session: object) -> object:
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("scan boom")
        return real_scan(path, declared_ext, session)

    monkeypatch.setattr(service.storage, "_scan", flaky_scan)

    async def deliver(type_: str) -> httpx.Response:
        async with _client(app) as client:
            return await _call(client, _hook(type_, sid), token)

    first = asyncio.run(deliver("pre-finish"))
    assert first.status_code == 500

    # Flock released after the failed finish: cleanup may drop staging remnants.
    report = service.storage.cleanup_staging()
    assert f"session_staging_removed:{sid}" in report.details
    for suffix in ("", ".info", ".handoff"):
        assert not (uploads / f"{sid}{suffix}").exists()

    retry = asyncio.run(deliver("post-finish"))
    assert retry.status_code == 200
    assert retry.json().get("HTTPResponse") is None
    file_row = rw.execute("SELECT status FROM files").fetchone()
    assert file_row[0] == "ready"
    assert rw.execute("SELECT ref_count FROM objects").fetchone()[0] == 1
    assert rw.execute("SELECT count(*) FROM files").fetchone()[0] == 1
    # Published object survives subsequent cleanups.
    service.storage.cleanup_staging()
    assert rw.execute("SELECT count(*) FROM objects").fetchone()[0] == 1


def _insert_api_key(rw: psycopg.Connection, user_id: str, scope: str) -> tuple[str, str]:
    raw = "dpk_" + secrets.token_urlsafe(32)
    key_id = rw.execute(
        "INSERT INTO api_keys (user_id, name, key_prefix, key_hash, scopes) "
        "VALUES (%s, %s, %s, %s, ARRAY[%s]) RETURNING id",
        (
            user_id,
            f"tus-{uuid.uuid4().hex[:8]}",
            raw[:12],
            hashlib.sha256(raw.encode()).hexdigest(),
            scope,
        ),
    ).fetchone()[0]
    return str(key_id), raw


def _last_used(rw: psycopg.Connection, key_id: str) -> object:
    return rw.execute("SELECT last_used_at FROM api_keys WHERE id = %s", (key_id,)).fetchone()[0]


def test_pre_create_api_key_updates_last_used_at_with_throttle(
    app: object,
    rw: psycopg.Connection,
    user_id: str,
    clamav_mode: object,
    token: str,
) -> None:
    key_id, raw = _insert_api_key(rw, user_id, "files:write")
    assert _last_used(rw, key_id) is None

    async def call() -> httpx.Response:
        async with _client(app) as client:
            return await _call(
                client,
                _hook("pre-create", size=10, auth=f"ApiKey {raw}"),
                token,
            )

    first = asyncio.run(call())
    assert first.status_code == 200
    assert first.json().get("RejectUpload", False) is False
    first_used = _last_used(rw, key_id)
    assert first_used is not None

    # Second request within the 60s throttle must not write last_used_at.
    second = asyncio.run(call())
    assert second.status_code == 200
    assert second.json().get("RejectUpload", False) is False
    assert _last_used(rw, key_id) == first_used
    assert rw.execute("SELECT count(*) FROM upload_sessions").fetchone()[0] == 2


def test_pre_create_api_key_invalid_auth_does_not_update_last_used(
    app: object,
    rw: psycopg.Connection,
    user_id: str,
    clamav_mode: object,
    token: str,
) -> None:
    key_id, raw = _insert_api_key(rw, user_id, "files:write")
    unknown = "dpk_" + secrets.token_urlsafe(32)

    async def scenario() -> tuple[httpx.Response, httpx.Response, httpx.Response, httpx.Response]:
        async with _client(app) as client:
            unknown_key = await _call(
                client,
                _hook("pre-create", size=10, auth=f"ApiKey {unknown}"),
                token,
            )
            missing = await _call(client, _hook("pre-create", size=10), token)
            tampered = await _call(
                client,
                _hook("pre-create", size=10, auth=f"ApiKey {raw}x"),
                token,
            )
            bad_internal = await _call(
                client,
                _hook("pre-create", size=10, auth=f"ApiKey {raw}"),
                "wrong-internal-token",
            )
            return unknown_key, missing, tampered, bad_internal

    unknown_key, missing, tampered, bad_internal = asyncio.run(scenario())
    for resp in (unknown_key, missing, tampered):
        assert _rejection(resp)["code"] == "unauthorized"
    assert bad_internal.status_code == 401
    assert bad_internal.json()["error"]["code"] == "unauthorized"
    assert _last_used(rw, key_id) is None
    assert rw.execute("SELECT count(*) FROM upload_sessions").fetchone()[0] == 0


def test_pre_create_api_key_insufficient_scope_does_not_update_last_used(
    app: object,
    rw: psycopg.Connection,
    user_id: str,
    clamav_mode: object,
    token: str,
) -> None:
    key_id, raw = _insert_api_key(rw, user_id, "files:read")

    async def call() -> httpx.Response:
        async with _client(app) as client:
            return await _call(
                client,
                _hook("pre-create", size=10, auth=f"ApiKey {raw}"),
                token,
            )

    resp = asyncio.run(call())
    assert _rejection(resp)["code"] == "forbidden"
    assert _last_used(rw, key_id) is None
    assert rw.execute("SELECT count(*) FROM upload_sessions").fetchone()[0] == 0


def test_pre_create_api_key_parallel_requests_update_safely(
    app: object,
    rw: psycopg.Connection,
    user_id: str,
    clamav_mode: object,
    token: str,
) -> None:
    from app.auth.authorization import ApiKeyUsageTracker

    key_id, raw = _insert_api_key(rw, user_id, "files:write")
    old = datetime.now(UTC) - timedelta(days=1)
    rw.execute("UPDATE api_keys SET last_used_at = %s WHERE id = %s", (old, key_id))
    app.state.api_key_usage_tracker = ApiKeyUsageTracker(interval_s=0)  # type: ignore[attr-defined]

    barrier = threading.Barrier(5, timeout=30)
    results: list[tuple[int, bool]] = []
    errors: list[Exception] = []
    lock = threading.Lock()

    def worker() -> None:
        try:
            barrier.wait()

            async def scenario() -> httpx.Response:
                async with _client(app) as client:
                    return await _call(
                        client,
                        _hook("pre-create", size=10, auth=f"ApiKey {raw}"),
                        token,
                    )

            resp = asyncio.run(scenario())
            with lock:
                results.append((resp.status_code, bool(resp.json().get("RejectUpload", False))))
        except Exception as exc:  # noqa: BLE001
            with lock:
                errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(5)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert not any(t.is_alive() for t in threads), "deadlock in parallel pre-create"
    assert not errors, errors
    assert len(results) == 5
    assert all(status == 200 and not rejected for status, rejected in results)
    updated = _last_used(rw, key_id)
    assert updated is not None and updated > old
    assert rw.execute("SELECT count(*) FROM upload_sessions").fetchone()[0] == 5


def test_user_quota_override_used_by_pre_create_and_finish(
    app: object,
    rw: psycopg.Connection,
    user_id: str,
    clamav_mode: object,
    token: str,
    jwt_secret: str,
    storage_root: Path,
) -> None:
    """Effective quota = user_quotas override, else global settings value."""
    auth = f"Bearer {_mint(jwt_secret, user_id)}"
    _set_quota(rw, 5000)
    rw.execute("INSERT INTO user_quotas (user_id, user_bytes) VALUES (%s, 1000)", (user_id,))

    async def pre_create(size: int, *, deferred: bool = False) -> httpx.Response:
        async with _client(app) as client:
            return await _call(
                client,
                _hook("pre-create", size=size, auth=auth, deferred=deferred),
                token,
            )

    # Override 1000 is stricter than global 5000 and enforced at pre-create.
    rejected = asyncio.run(pre_create(1001)).json()
    assert rejected["RejectUpload"] is True
    assert rejected["HTTPResponse"]["StatusCode"] == 429
    body = json.loads(rejected["HTTPResponse"]["Body"])
    assert body["error"]["code"] == "quota_exceeded"
    assert body["error"]["details"] == {"quota_bytes": 1000, "used_bytes": 0}

    # Removing the override falls back to the global default 5000.
    rw.execute("DELETE FROM user_quotas WHERE user_id = %s", (user_id,))
    allowed = asyncio.run(pre_create(1001))
    assert allowed.status_code == 200
    assert allowed.json().get("RejectUpload", False) is False
    first_id = str(allowed.json()["ChangeFileInfo"]["ID"])
    rw.execute("UPDATE upload_sessions SET status = 'cancelled' WHERE id = %s", (first_id,))

    # Deferred-length finish also enforces the per-user override (100).
    rw.execute("INSERT INTO user_quotas (user_id, user_bytes) VALUES (%s, 100)", (user_id,))
    deferred = asyncio.run(pre_create(0, deferred=True))
    assert deferred.json().get("RejectUpload", False) is False
    deferred_id = str(deferred.json()["ChangeFileInfo"]["ID"])
    payload = _png_bytes(150, 500)
    assert len(payload) > 100
    (storage_root / "staging" / "uploads" / deferred_id).write_bytes(payload)

    async def pre_finish() -> httpx.Response:
        async with _client(app) as client:
            return await _call(
                client,
                _hook("pre-finish", deferred_id, size=len(payload), auth=auth),
                token,
            )

    denied = asyncio.run(pre_finish()).json()
    assert denied["HTTPResponse"]["StatusCode"] == 429
    assert "quota_exceeded" in denied["HTTPResponse"]["Body"]
    assert rw.execute("SELECT count(*) FROM files").fetchone()[0] == 0

    rw.execute("DELETE FROM user_quotas WHERE user_id = %s", (user_id,))
    finished = asyncio.run(pre_finish())
    assert finished.status_code == 200
    assert finished.json().get("HTTPResponse") is None
    assert rw.execute("SELECT count(*) FROM files").fetchone()[0] == 1


def _wait_for_advisory_waiter(rw: psycopg.Connection, *, timeout: float = 10.0) -> None:
    """Prove in PostgreSQL catalogs that another backend is blocked on our lock."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        found = rw.execute(
            "SELECT count(*) FROM pg_locks l "
            "JOIN pg_stat_activity a ON a.pid = l.pid "
            "WHERE l.locktype = 'advisory' AND NOT l.granted "
            "AND a.datname = current_database() "
            "AND a.query ILIKE '%pg_advisory_xact_lock%'"
        ).fetchone()[0]
        if found:
            return
        time.sleep(0.02)
    raise AssertionError("upload transaction did not block on PostgreSQL advisory lock")


def _run_threaded(
    results: dict[str, object], errors: list[Exception], key: str, fn: object
) -> threading.Thread:
    def worker() -> None:
        try:
            results[key] = fn()  # type: ignore[operator]
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    thread = threading.Thread(target=worker)
    thread.start()
    return thread


def _install_admin_quota_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[threading.Event, threading.Event]:
    from app.users import service as users_service

    entered = threading.Event()
    release = threading.Event()
    real_lock = users_service.lock_user_quota

    def gated_lock(session: object, user_id: uuid.UUID) -> None:
        real_lock(session, user_id)  # type: ignore[arg-type]
        entered.set()
        assert release.wait(timeout=30)

    monkeypatch.setattr(users_service, "lock_user_quota", gated_lock)
    return entered, release


def test_concurrent_pre_create_and_admin_quota_override(
    app: object,
    rw: psycopg.Connection,
    clamav_mode: object,
    token: str,
    jwt_secret: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No quota initially; admin installs a finite override while pre-create runs.

    The admin transaction holds the per-user quota advisory lock before the
    override is committed; pre-create must block on that lock, then re-read the
    committed effective quota and reject the 150-byte upload (limit 100).
    """
    admin_id = rw.execute(
        "INSERT INTO users (username, password_hash, role, password_changed_at) "
        "VALUES ('quota-admin', 'x', 'admin', now() - interval '1 hour') RETURNING id"
    ).fetchone()[0]
    target_id = rw.execute(
        "INSERT INTO users (username, password_hash, role, password_changed_at) "
        "VALUES ('quota-target', 'x', 'user', now() - interval '1 hour') RETURNING id"
    ).fetchone()[0]
    admin_token = _mint(jwt_secret, str(admin_id), "admin")
    user_token = _mint(jwt_secret, str(target_id), "user")
    entered, release = _install_admin_quota_gate(monkeypatch)
    results: dict[str, object] = {}
    errors: list[Exception] = []

    def patch_quota() -> httpx.Response:
        async def call() -> httpx.Response:
            async with _client(app) as client:
                return await client.patch(
                    f"/api/v1/users/{target_id}",
                    headers={"Authorization": f"Bearer {admin_token}"},
                    json={"quota": 100},
                )

        return asyncio.run(call())

    def pre_create() -> httpx.Response:
        async def call() -> httpx.Response:
            async with _client(app) as client:
                return await _call(
                    client,
                    _hook("pre-create", size=150, auth=f"Bearer {user_token}"),
                    token,
                )

        return asyncio.run(call())

    thread_admin = _run_threaded(results, errors, "admin", patch_quota)
    assert entered.wait(timeout=30)  # admin holds quota advisory, override not committed
    thread_upload = _run_threaded(results, errors, "upload", pre_create)
    _wait_for_advisory_waiter(rw)  # upload is blocked in PostgreSQL on that lock
    release.set()
    thread_admin.join(timeout=30)
    thread_upload.join(timeout=30)
    assert not thread_admin.is_alive() and not thread_upload.is_alive(), "deadlock"
    assert not errors, errors
    assert results["admin"].status_code == 200  # type: ignore[attr-defined]
    assert results["admin"].json()["quota"] == 100  # type: ignore[attr-defined]
    rejected = results["upload"].json()  # type: ignore[attr-defined]
    assert rejected["RejectUpload"] is True
    assert rejected["HTTPResponse"]["StatusCode"] == 429
    error = json.loads(rejected["HTTPResponse"]["Body"])["error"]
    assert error["code"] == "quota_exceeded"
    assert error["details"]["quota_bytes"] == 100
    assert error["details"]["used_bytes"] == 0
    assert (
        rw.execute(
            "SELECT user_bytes FROM user_quotas WHERE user_id = %s", (target_id,)
        ).fetchone()[0]
        == 100
    )
    assert rw.execute("SELECT count(*) FROM upload_sessions").fetchone()[0] == 0


def test_concurrent_finish_and_admin_quota_override(
    app: object,
    rw: psycopg.Connection,
    clamav_mode: object,
    token: str,
    jwt_secret: str,
    storage_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Deferred-length upload exists while unlimited; admin installs quota 100.

    pre-finish must block on the quota advisory lock, then re-read the
    committed effective quota and reject the actual 150-byte payload; rollback
    leaves declared_size NULL (used bytes 0 <= quota), no file published.
    """
    admin_id = rw.execute(
        "INSERT INTO users (username, password_hash, role, password_changed_at) "
        "VALUES ('finish-admin', 'x', 'admin', now() - interval '1 hour') RETURNING id"
    ).fetchone()[0]
    target_id = rw.execute(
        "INSERT INTO users (username, password_hash, role, password_changed_at) "
        "VALUES ('finish-target', 'x', 'user', now() - interval '1 hour') RETURNING id"
    ).fetchone()[0]
    admin_token = _mint(jwt_secret, str(admin_id), "admin")
    user_token = _mint(jwt_secret, str(target_id), "user")
    auth = f"Bearer {user_token}"

    async def deferred_pre_create() -> httpx.Response:
        async with _client(app) as client:
            return await _call(client, _hook("pre-create", size=0, auth=auth, deferred=True), token)

    created = asyncio.run(deferred_pre_create())
    assert created.json().get("RejectUpload", False) is False
    deferred_id = str(created.json()["ChangeFileInfo"]["ID"])
    assert rw.execute("SELECT declared_size FROM upload_sessions").fetchone()[0] is None
    payload = _png_bytes(150, 500)
    assert len(payload) > 100
    (storage_root / "staging" / "uploads" / deferred_id).write_bytes(payload)

    entered, release = _install_admin_quota_gate(monkeypatch)
    results: dict[str, object] = {}
    errors: list[Exception] = []

    def patch_quota() -> httpx.Response:
        async def call() -> httpx.Response:
            async with _client(app) as client:
                return await client.patch(
                    f"/api/v1/users/{target_id}",
                    headers={"Authorization": f"Bearer {admin_token}"},
                    json={"quota": 100},
                )

        return asyncio.run(call())

    def pre_finish() -> httpx.Response:
        async def call() -> httpx.Response:
            async with _client(app) as client:
                return await _call(
                    client,
                    _hook("pre-finish", deferred_id, size=len(payload), auth=auth),
                    token,
                )

        return asyncio.run(call())

    thread_admin = _run_threaded(results, errors, "admin", patch_quota)
    assert entered.wait(timeout=30)  # admin holds quota advisory, override not committed
    thread_finish = _run_threaded(results, errors, "finish", pre_finish)
    _wait_for_advisory_waiter(rw)  # pre-finish is blocked in PostgreSQL on that lock
    release.set()
    thread_admin.join(timeout=30)
    thread_finish.join(timeout=30)
    assert not thread_admin.is_alive() and not thread_finish.is_alive(), "deadlock"
    assert not errors, errors
    assert results["admin"].status_code == 200  # type: ignore[attr-defined]
    assert results["admin"].json()["quota"] == 100  # type: ignore[attr-defined]
    denied = results["finish"].json()  # type: ignore[attr-defined]
    assert denied["HTTPResponse"]["StatusCode"] == 429
    assert "quota_exceeded" in denied["HTTPResponse"]["Body"]
    session_row = rw.execute(
        "SELECT status, declared_size FROM upload_sessions WHERE id = %s", (deferred_id,)
    ).fetchone()
    assert session_row is not None and session_row[0] == "active" and session_row[1] is None
    assert rw.execute("SELECT count(*) FROM files").fetchone()[0] == 0
    assert (
        rw.execute(
            "SELECT user_bytes FROM user_quotas WHERE user_id = %s", (target_id,)
        ).fetchone()[0]
        == 100
    )
    # Actual quota usage after both transactions: 0 (no published file, no reservation).
    used = (
        rw.execute(
            "SELECT coalesce(sum(size), 0) FROM files WHERE owner_id = %s AND status != 'deleted'",
            (target_id,),
        ).fetchone()[0]
        + rw.execute(
            "SELECT coalesce(sum(declared_size), 0) FROM upload_sessions "
            "WHERE user_id = %s AND status = 'active'",
            (target_id,),
        ).fetchone()[0]
    )
    assert used <= 100
