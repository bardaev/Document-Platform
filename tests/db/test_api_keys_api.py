"""API keys management + centralized authorization on real PG17 (stage 5.2).

Exercises the ASGI app: CRUD contract, one-time secret, SHA256-only storage,
scope validation, owner isolation (including admin), API key authentication
lifecycle, role changes, last_used_at throttling under concurrency and
secret hygiene in audit/logs/responses.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import secrets
import threading
import time
import uuid
from collections.abc import Iterator
from datetime import datetime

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

from .test_auth_api import CSRF, PASSWORD, _client, _login

SECRET_RE = re.compile(r"^dpk_[A-Za-z0-9_-]{43}$")


@pytest.fixture
def api_app() -> Iterator[object]:
    settings = get_settings()
    assert settings.cookie_secure is False
    application = create_app(settings)
    engine = create_sync_engine_from_settings(settings)
    application.state.sync_session_factory = sync_session_factory(engine)
    application.state.jwt_keyring = load_jwt_keyring(settings)
    application.state.settings = settings
    # UploadService is only needed so the uploads status endpoint exists; the
    # status path itself only reads the DB (no storage access).
    application.state.upload_service = UploadService(None, max_size=settings.upload_max_size)  # type: ignore[arg-type]
    application.state.api_key_usage_tracker = ApiKeyUsageTracker(interval_s=60)
    yield application
    engine.dispose()


def _create_user(rw: psycopg.Connection, *, role: str = "user") -> dict[str, str]:
    user_id = str(uuid.uuid4())
    username = f"ak-{uuid.uuid4().hex[:8]}"
    rw.execute(
        "INSERT INTO users (id, username, password_hash, role) VALUES (%s, %s, %s, %s)",
        (user_id, username, hash_password(PASSWORD), role),
    )
    return {"id": user_id, "username": username, "password": PASSWORD, "role": role}


def _upload_session(rw: psycopg.Connection, user_id: str) -> str:
    session_id = str(uuid.uuid4())
    rw.execute(
        "INSERT INTO upload_sessions (id, user_id, file_name, status, expires_at) "
        "VALUES (%s, %s, 'file.bin', 'active', now() + interval '1 day')",
        (session_id, user_id),
    )
    return session_id


async def _token(client: httpx.AsyncClient, user: dict[str, str]) -> str:
    resp = await _login(client, user["username"], user["password"])
    assert resp.status_code == 200, resp.text
    return str(resp.json()["access_token"])


def _token_sync(app: object, user: dict[str, str]) -> str:
    async def scenario() -> str:
        async with _client(app) as client:
            return await _token(client, user)

    return asyncio.run(scenario())


async def _create_key(
    client: httpx.AsyncClient,
    token: str,
    *,
    name: str,
    scopes: list[str],
    expires_at: str | None = None,
) -> httpx.Response:
    body: dict[str, object] = {"name": name, "scopes": scopes}
    if expires_at is not None:
        body["expires_at"] = expires_at
    return await client.post(
        "/api/v1/auth/api-keys",
        headers={"Authorization": f"Bearer {token}"},
        json=body,
    )


def _create_key_sync(
    app: object,
    token: str,
    *,
    name: str,
    scopes: list[str],
    expires_at: str | None = None,
) -> httpx.Response:
    async def scenario() -> httpx.Response:
        async with _client(app) as client:
            return await _create_key(client, token, name=name, scopes=scopes, expires_at=expires_at)

    return asyncio.run(scenario())


def test_protected_endpoints_require_authentication(
    api_app: object, rw: psycopg.Connection
) -> None:
    account = _create_user(rw)
    upload_id = _upload_session(rw, account["id"])
    any_id = uuid.uuid4()

    async def scenario() -> dict[str, httpx.Response]:
        async with _client(api_app) as client:
            return {
                "me": await client.get("/api/v1/auth/me"),
                "logout": await client.post("/api/v1/auth/logout"),
                "password": await client.post(
                    "/api/v1/auth/password",
                    json={
                        "current_password": account["password"],
                        "new_password": "New-Password-123456",
                    },
                ),
                "sessions": await client.get("/api/v1/auth/sessions"),
                "session_delete": await client.delete(f"/api/v1/auth/sessions/{any_id}"),
                "ws_ticket": await client.post("/api/v1/auth/ws-ticket"),
                "keys_list": await client.get("/api/v1/auth/api-keys"),
                "keys_create": await client.post(
                    "/api/v1/auth/api-keys",
                    json={"name": "x", "scopes": ["files:read"]},
                ),
                "keys_delete": await client.delete(f"/api/v1/auth/api-keys/{any_id}"),
                "upload_status": await client.get(f"/api/v1/uploads/{upload_id}"),
                "wrong_scheme": await client.get(
                    "/api/v1/auth/me", headers={"Authorization": "Basic dXNlcjpwYXNz"}
                ),
                "bad_bearer": await client.get(
                    "/api/v1/auth/me", headers={"Authorization": "Bearer not-a-jwt"}
                ),
                "bad_api_key": await client.get(
                    "/api/v1/auth/me", headers={"Authorization": "ApiKey not-a-key"}
                ),
            }

    results = asyncio.run(scenario())
    for name, resp in results.items():
        assert resp.status_code == 401, (name, resp.text)
        body = resp.json()["error"]
        assert body["code"] == "unauthorized", (name, body)
        assert body.get("request_id")


def test_create_list_secret_once_and_hash_only(api_app: object, rw: psycopg.Connection) -> None:
    account = _create_user(rw)
    token = _token_sync(api_app, account)
    expires = "2035-01-01T12:00:00+00:00"

    async def scenario() -> tuple[httpx.Response, list[httpx.Response], httpx.Response]:
        async with _client(api_app) as client:
            created = await _create_key(
                client,
                token,
                name="CI key",
                scopes=["files:read", "jobs:read"],
                expires_at=expires,
            )
            more = [
                await _create_key(client, token, name=f"extra-{i}", scopes=["files:read"])
                for i in range(4)
            ]
            listing = await client.get(
                "/api/v1/auth/api-keys", headers={"Authorization": f"Bearer {token}"}
            )
            return created, more, listing

    created, more, listing = asyncio.run(scenario())
    assert created.status_code == 201, created.text
    body = created.json()
    assert set(body) == {
        "id",
        "name",
        "key_prefix",
        "scopes",
        "expires_at",
        "last_used_at",
        "created_at",
        "secret",
    }
    secret = body["secret"]
    assert SECRET_RE.match(secret)
    assert len(secret) == 47  # "dpk_" + 43 url-safe chars (256-bit entropy)
    assert body["key_prefix"] == secret[:12]
    assert body["name"] == "CI key"
    assert body["scopes"] == ["files:read", "jobs:read"]
    assert body["last_used_at"] is None
    assert datetime.fromisoformat(body["expires_at"]) == datetime.fromisoformat(expires)

    row = rw.execute(
        "SELECT key_hash, key_prefix, scopes, expires_at, revoked_at, last_used_at "
        "FROM api_keys WHERE id = %s",
        (body["id"],),
    ).fetchone()
    assert row is not None
    assert row[0] == hashlib.sha256(secret.encode()).hexdigest()
    assert row[0] != secret and len(row[0]) == 64
    assert row[1] == secret[:12]
    assert list(row[2]) == ["files:read", "jobs:read"]
    assert row[3] == datetime.fromisoformat(expires)
    assert row[4] is None and row[5] is None
    # Schema stores only the hash (no plaintext secret column exists).
    assert (
        rw.execute(
            "SELECT count(*) FROM information_schema.columns "
            "WHERE table_name = 'api_keys' AND column_name LIKE '%secret%'"
        ).fetchone()[0]
        == 0
    )

    audit = rw.execute(
        "SELECT actor_id, target_id, result, payload::text FROM audit_log "
        "WHERE action = 'apikey.create' AND target_id = %s",
        (body["id"],),
    ).fetchone()
    assert audit is not None
    payload = json.loads(audit[3])
    assert str(audit[0]) == account["id"] and str(audit[1]) == body["id"]
    assert audit[2] == "success"
    assert payload["name"] == "CI key"
    assert payload["key_prefix"] == secret[:12]
    assert payload["scopes"] == ["files:read", "jobs:read"]
    assert secret not in audit[3]
    assert row[0] not in audit[3]

    all_secrets = [secret] + [r.json()["secret"] for r in more if r.status_code == 201]
    assert len(all_secrets) == 5
    for extra in more:
        assert extra.status_code == 201
        assert SECRET_RE.match(extra.json()["secret"])
    assert len(set(all_secrets)) == 5  # distinct cryptographically random keys

    assert listing.status_code == 200
    items = listing.json()["items"]
    assert len(items) == 5
    listed = next(item for item in items if item["id"] == body["id"])
    assert set(listed) == {
        "id",
        "name",
        "key_prefix",
        "scopes",
        "expires_at",
        "last_used_at",
        "created_at",
    }
    assert listed["key_prefix"] == secret[:12]
    for item in items:
        assert "secret" not in item and "key_hash" not in item
    assert secret not in listing.text
    assert row[0] not in listing.text


def test_create_validation_and_name_uniqueness(api_app: object, rw: psycopg.Connection) -> None:
    user = _create_user(rw)
    other = _create_user(rw)
    admin = _create_user(rw, role="admin")
    user_token = _token_sync(api_app, user)
    other_token = _token_sync(api_app, other)
    admin_token = _token_sync(api_app, admin)

    # Duplicate name within one owner -> 409 name_conflict; other owner may reuse.
    first = _create_key_sync(api_app, user_token, name="dup", scopes=["files:read"])
    assert first.status_code == 201
    duplicate = _create_key_sync(api_app, user_token, name="dup", scopes=["files:read"])
    assert duplicate.status_code == 409
    assert duplicate.json()["error"]["code"] == "name_conflict"
    other_same = _create_key_sync(api_app, other_token, name="dup", scopes=["files:read"])
    assert other_same.status_code == 201

    # admin:* is allowed only for an admin user.
    forbidden_admin = _create_key_sync(api_app, user_token, name="adm", scopes=["admin:*"])
    assert forbidden_admin.status_code == 403
    assert forbidden_admin.json()["error"]["code"] == "forbidden"
    admin_key = _create_key_sync(api_app, admin_token, name="adm", scopes=["admin:*"])
    assert admin_key.status_code == 201
    assert admin_key.json()["scopes"] == ["admin:*"]

    bad_bodies: list[dict[str, object]] = [
        {"name": "x", "scopes": ["files:delete"]},
        {"name": "x", "scopes": []},
        {"name": "x", "scopes": ["admin:*", "unknown:scope"]},
        {"name": "", "scopes": ["files:read"]},
        {"name": "   ", "scopes": ["files:read"]},
        {"name": "a" * 101, "scopes": ["files:read"]},
        {"name": "bad\nname", "scopes": ["files:read"]},
        {"name": "past", "scopes": ["files:read"], "expires_at": "2000-01-01T00:00:00Z"},
        {"name": "naive", "scopes": ["files:read"], "expires_at": "2035-01-01T00:00:00"},
        {"scopes": ["files:read"]},
        {"name": "typed", "scopes": "files:read"},
    ]
    for payload in bad_bodies:
        resp = _create_key_sync_raw(api_app, user_token, payload)
        assert resp.status_code == 400, (payload, resp.text)
        assert resp.json()["error"]["code"] == "validation_error"

    # Malformed JSON and invalid expires type also map to the error envelope.
    malformed = _create_raw_body(api_app, user_token, "{not-json")
    assert malformed.status_code == 400
    assert malformed.json()["error"]["code"] == "validation_error"

    trimmed = _create_key_sync(api_app, user_token, name="  spaced  ", scopes=["files:read"])
    assert trimmed.status_code == 201 and trimmed.json()["name"] == "spaced"
    dedup = _create_key_sync(api_app, user_token, name="dedup", scopes=["files:read", "files:read"])
    assert dedup.status_code == 201 and dedup.json()["scopes"] == ["files:read"]


def _create_key_sync_raw(app: object, token: str, payload: dict[str, object]) -> httpx.Response:
    async def scenario() -> httpx.Response:
        async with _client(app) as client:
            return await client.post(
                "/api/v1/auth/api-keys",
                headers={"Authorization": f"Bearer {token}"},
                json=payload,
            )

    return asyncio.run(scenario())


def _create_raw_body(app: object, token: str, raw: str) -> httpx.Response:
    async def scenario() -> httpx.Response:
        async with _client(app) as client:
            return await client.post(
                "/api/v1/auth/api-keys",
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type": "application/json",
                },
                content=raw,
            )

    return asyncio.run(scenario())


def test_create_name_unicode_controls_and_boundaries(
    api_app: object, rw: psycopg.Connection
) -> None:
    user = _create_user(rw)
    token = _token_sync(api_app, user)

    bad_names = [
        f"bad{ch}name"
        for ch in (
            "\x00",
            "\x01",
            "\x09",
            "\x0a",
            "\x1f",
            "\x7f",
            "\x80",
            "\x85",
            "\x9f",
        )
    ] + ["trailing\x85", "trailing\x9f", "tab\tname", "line\nname"]
    for index, name in enumerate(bad_names):
        resp = _create_key_sync(api_app, token, name=name, scopes=["files:read"])
        assert resp.status_code == 400, (index, repr(name), resp.text)
        assert resp.json()["error"]["code"] == "validation_error"
        assert resp.json()["error"].get("details") == {"field": "name"}

    unicode_name = "Ключ API — テスト 🔑 café e\u0301"
    valid = _create_key_sync(api_app, token, name=unicode_name, scopes=["files:read"])
    assert valid.status_code == 201, valid.text
    assert valid.json()["name"] == unicode_name

    trimmed = _create_key_sync(api_app, token, name="  trimmed key  ", scopes=["files:read"])
    assert trimmed.status_code == 201 and trimmed.json()["name"] == "trimmed key"

    boundary_ok = _create_key_sync(api_app, token, name="n" * 100, scopes=["files:read"])
    assert boundary_ok.status_code == 201
    boundary_bad = _create_key_sync(api_app, token, name="n" * 101, scopes=["files:read"])
    assert boundary_bad.status_code == 400
    assert boundary_bad.json()["error"]["code"] == "validation_error"

    names = [item["name"] for item in asyncio.run(_list_keys(api_app, token))]
    assert unicode_name in names and "trimmed key" in names and "n" * 100 in names
    assert len(names) == 3  # rejected names never created rows


async def _list_keys(app: object, token: str) -> list[dict[str, object]]:
    async with _client(app) as client:
        resp = await client.get(
            "/api/v1/auth/api-keys", headers={"Authorization": f"Bearer {token}"}
        )
        assert resp.status_code == 200
        return list(resp.json()["items"])


def test_api_keys_endpoints_reject_api_key_credentials(
    api_app: object, rw: psycopg.Connection
) -> None:
    account = _create_user(rw)
    token = _token_sync(api_app, account)
    created = _create_key_sync(api_app, token, name="k", scopes=["files:read"])
    secret = created.json()["secret"]
    key_id = created.json()["id"]

    async def scenario() -> dict[str, httpx.Response]:
        headers = {"Authorization": f"ApiKey {secret}"}
        async with _client(api_app) as client:
            return {
                "list": await client.get("/api/v1/auth/api-keys", headers=headers),
                "create": await client.post(
                    "/api/v1/auth/api-keys",
                    headers=headers,
                    json={"name": "another", "scopes": ["files:read"]},
                ),
                "delete": await client.delete(f"/api/v1/auth/api-keys/{key_id}", headers=headers),
                "me": await client.get("/api/v1/auth/me", headers=headers),
            }

    results = asyncio.run(scenario())
    for name, resp in results.items():
        assert resp.status_code == 403, (name, resp.text)
        assert resp.json()["error"]["code"] == "forbidden", name


def test_admin_cannot_manage_other_users_keys_and_revoke_idempotent(
    api_app: object, rw: psycopg.Connection
) -> None:
    user = _create_user(rw)
    other = _create_user(rw)
    admin = _create_user(rw, role="admin")
    user_token = _token_sync(api_app, user)
    other_token = _token_sync(api_app, other)
    admin_token = _token_sync(api_app, admin)

    created = _create_key_sync(api_app, user_token, name="user-key", scopes=["files:read"])
    assert created.status_code == 201
    body = created.json()
    key_id = body["id"]
    secret = body["secret"]
    upload_id = _upload_session(rw, user["id"])

    async def foreign_revoke() -> tuple[httpx.Response, httpx.Response, httpx.Response]:
        async with _client(api_app) as client:
            by_other = await client.delete(
                f"/api/v1/auth/api-keys/{key_id}",
                headers={"Authorization": f"Bearer {other_token}", **CSRF},
            )
            by_admin = await client.delete(
                f"/api/v1/auth/api-keys/{key_id}",
                headers={"Authorization": f"Bearer {admin_token}", **CSRF},
            )
            unknown = await client.delete(
                f"/api/v1/auth/api-keys/{uuid.uuid4()}",
                headers={"Authorization": f"Bearer {other_token}", **CSRF},
            )
            return by_other, by_admin, unknown

    by_other, by_admin, unknown = asyncio.run(foreign_revoke())
    for resp in (by_other, by_admin, unknown):
        assert resp.status_code == 404
        assert resp.json()["error"]["code"] == "not_found"
    assert (
        rw.execute("SELECT revoked_at FROM api_keys WHERE id = %s", (key_id,)).fetchone()[0] is None
    )

    # Admin list contains only the admin's own keys.
    async def lists() -> tuple[httpx.Response, httpx.Response]:
        async with _client(api_app) as client:
            admin_list = await client.get(
                "/api/v1/auth/api-keys",
                headers={"Authorization": f"Bearer {admin_token}"},
            )
            other_list = await client.get(
                "/api/v1/auth/api-keys",
                headers={"Authorization": f"Bearer {other_token}"},
            )
            return admin_list, other_list

    admin_list, other_list = asyncio.run(lists())
    assert admin_list.json()["items"] == []
    assert other_list.json()["items"] == []

    # Revocation is immediate, owner-scoped, idempotent and audited once.
    async def key_use(client: httpx.AsyncClient) -> httpx.Response:
        return await client.get(
            f"/api/v1/uploads/{upload_id}",
            headers={"Authorization": f"ApiKey {secret}"},
        )

    async def revoke_flow() -> dict[str, object]:
        async with _client(api_app) as client:
            before = await key_use(client)
            first = await client.delete(
                f"/api/v1/auth/api-keys/{key_id}",
                headers={"Authorization": f"Bearer {user_token}", **CSRF},
            )
            second = await client.delete(
                f"/api/v1/auth/api-keys/{key_id}",
                headers={"Authorization": f"Bearer {user_token}", **CSRF},
            )
            after = await key_use(client)
            listing = await client.get(
                "/api/v1/auth/api-keys",
                headers={"Authorization": f"Bearer {user_token}"},
            )
            return {
                "before": before,
                "first": first,
                "second": second,
                "after": after,
                "listing": listing,
            }

    out = asyncio.run(revoke_flow())
    assert out["before"].status_code == 200  # type: ignore[union-attr]
    assert out["first"].status_code == 204  # type: ignore[union-attr]
    assert out["second"].status_code == 204  # type: ignore[union-attr]
    assert out["after"].status_code == 401  # type: ignore[union-attr]
    assert out["listing"].json()["items"] == []  # type: ignore[union-attr]

    audit_rows = rw.execute(
        "SELECT actor_id, target_id, result, payload::text FROM audit_log "
        "WHERE action = 'apikey.revoke' AND target_id = %s",
        (key_id,),
    ).fetchall()
    assert len(audit_rows) == 1  # repeat DELETE produces no second audit entry
    assert str(audit_rows[0][0]) == user["id"] and audit_rows[0][2] == "success"
    assert secret not in audit_rows[0][3]
    assert hashlib.sha256(secret.encode()).hexdigest() not in audit_rows[0][3]
    assert json.loads(audit_rows[0][3])["key_prefix"] == secret[:12]


def test_api_key_authentication_scopes_and_conditions(
    api_app: object, rw: psycopg.Connection
) -> None:
    user = _create_user(rw)
    other = _create_user(rw)
    admin = _create_user(rw, role="admin")
    token = _token_sync(api_app, user)
    other_token = _token_sync(api_app, other)
    admin_token = _token_sync(api_app, admin)
    upload_id = _upload_session(rw, user["id"])

    read_key = _create_key_sync(api_app, token, name="read", scopes=["files:read"]).json()
    wrong_scope = _create_key_sync(api_app, token, name="jobs", scopes=["jobs:read"]).json()
    expired_key = _create_key_sync(api_app, token, name="exp", scopes=["files:read"]).json()
    disabled_key = _create_key_sync(api_app, token, name="disabled", scopes=["files:read"]).json()

    rw.execute(
        "UPDATE api_keys SET expires_at = now() - interval '1 hour' WHERE id = %s",
        (expired_key["id"],),
    )

    async def scenario() -> dict[str, httpx.Response]:
        async with _client(api_app) as client:
            read_headers = {"Authorization": f"ApiKey {read_key['secret']}"}
            out: dict[str, httpx.Response] = {}
            out["ok"] = await client.get(f"/api/v1/uploads/{upload_id}", headers=read_headers)
            out["wrong_scope"] = await client.get(
                f"/api/v1/uploads/{upload_id}",
                headers={"Authorization": f"ApiKey {wrong_scope['secret']}"},
            )
            out["expired"] = await client.get(
                f"/api/v1/uploads/{upload_id}",
                headers={"Authorization": f"ApiKey {expired_key['secret']}"},
            )
            out["foreign_api_key"] = await client.get(
                f"/api/v1/uploads/{upload_id}",
                headers={"Authorization": f"ApiKey {wrong_scope['secret']}"},
            )
            out["foreign_jwt"] = await client.get(
                f"/api/v1/uploads/{upload_id}",
                headers={"Authorization": f"Bearer {other_token}"},
            )
            out["admin_jwt"] = await client.get(
                f"/api/v1/uploads/{upload_id}",
                headers={"Authorization": f"Bearer {admin_token}"},
            )
            unknown_key = "dpk_" + secrets.token_urlsafe(32)
            out["unknown"] = await client.get(
                f"/api/v1/uploads/{upload_id}",
                headers={"Authorization": f"ApiKey {unknown_key}"},
            )
            out["wrong_prefix"] = await client.get(
                f"/api/v1/uploads/{upload_id}",
                headers={"Authorization": "ApiKey wrong_prefix_value"},
            )
            out["wrong_scheme"] = await client.get(
                f"/api/v1/uploads/{upload_id}",
                headers={"Authorization": f"Basic {read_key['secret']}"},
            )
            out["bearer_as_key"] = await client.get(
                f"/api/v1/uploads/{upload_id}",
                headers={"Authorization": f"Bearer {read_key['secret']}"},
            )
            return out

    out = asyncio.run(scenario())
    assert out["ok"].status_code == 200
    assert out["ok"].json()["id"] == upload_id
    assert out["wrong_scope"].status_code == 403
    assert out["wrong_scope"].json()["error"]["code"] == "forbidden"
    assert out["expired"].status_code == 401
    assert out["expired"].json()["error"]["code"] == "unauthorized"
    assert out["foreign_api_key"].status_code == 403  # wrong_scope key lacks files:read
    assert out["foreign_jwt"].status_code == 404
    assert out["foreign_jwt"].json()["error"]["code"] == "not_found"
    assert out["admin_jwt"].status_code == 200  # API_SPEC §4.5: admin sees all
    for name in ("unknown", "wrong_prefix", "wrong_scheme", "bearer_as_key"):
        assert out[name].status_code == 401, name
        error = out[name].json()["error"]
        assert error["code"] == "unauthorized"
        assert error["message"] == "Invalid credentials"
        assert read_key["secret"] not in out[name].text

    # A key lacking the endpoint scope cannot see even its owner's foreign upload.
    foreign_read_key = _create_key_sync(
        api_app, token, name="read-foreign", scopes=["files:read"]
    ).json()
    other_upload = _upload_session(rw, other["id"])

    async def cross_owner() -> httpx.Response:
        async with _client(api_app) as client:
            return await client.get(
                f"/api/v1/uploads/{other_upload}",
                headers={"Authorization": f"ApiKey {foreign_read_key['secret']}"},
            )

    cross = asyncio.run(cross_owner())
    assert cross.status_code == 404 and cross.json()["error"]["code"] == "not_found"

    # Inactive / locked users: API key fails with a generic 401.
    rw.execute("UPDATE users SET is_active = false WHERE id = %s", (user["id"],))

    async def disabled_call() -> httpx.Response:
        async with _client(api_app) as client:
            return await client.get(
                f"/api/v1/uploads/{upload_id}",
                headers={"Authorization": f"ApiKey {disabled_key['secret']}"},
            )

    disabled = asyncio.run(disabled_call())
    assert disabled.status_code == 401
    assert disabled.json()["error"]["message"] == "Invalid credentials"

    rw.execute(
        "UPDATE users SET is_active = true, locked_until = now() + interval '1 hour' WHERE id = %s",
        (user["id"],),
    )
    locked = asyncio.run(disabled_call())
    assert locked.status_code == 401
    assert locked.json()["error"]["message"] == "Invalid credentials"
    rw.execute("UPDATE users SET locked_until = NULL WHERE id = %s", (user["id"],))

    # Key with files:read on a foreign upload (owner check) -> 404.
    read_other = asyncio.run(_get_upload(api_app, foreign_read_key["secret"], upload_id))
    assert read_other.status_code == 200  # own upload works again
    read_foreign = asyncio.run(_get_upload(api_app, foreign_read_key["secret"], other_upload))
    assert read_foreign.status_code == 404

    # GET /auth/api-keys lists only currently valid keys: the expired key is
    # absent, active keys remain (revoked keys are covered in another test).
    async def active_listing() -> list[str]:
        async with _client(api_app) as client:
            resp = await client.get(
                "/api/v1/auth/api-keys",
                headers={"Authorization": f"Bearer {token}"},
            )
            assert resp.status_code == 200
            return [item["id"] for item in resp.json()["items"]]

    listed_ids = asyncio.run(active_listing())
    assert expired_key["id"] not in listed_ids
    assert read_key["id"] in listed_ids
    assert wrong_scope["id"] in listed_ids and disabled_key["id"] in listed_ids


async def _get_upload(app: object, secret: str, upload_id: str) -> httpx.Response:
    async with _client(app) as client:
        return await client.get(
            f"/api/v1/uploads/{upload_id}",
            headers={"Authorization": f"ApiKey {secret}"},
        )


def test_role_changes_are_authoritative_for_jwt_and_api_keys(
    api_app: object, rw: psycopg.Connection
) -> None:
    admin = _create_user(rw, role="admin")
    user = _create_user(rw)
    admin_token = _token_sync(api_app, admin)
    upload_id = _upload_session(rw, user["id"])

    admin_key_read = _create_key_sync(
        api_app, admin_token, name="admin-read", scopes=["admin:*", "files:read"]
    ).json()
    admin_key_only = _create_key_sync(
        api_app, admin_token, name="admin-only", scopes=["admin:*"]
    ).json()

    async def admin_before() -> dict[str, httpx.Response]:
        async with _client(api_app) as client:
            return {
                "key_read": await client.get(
                    f"/api/v1/uploads/{upload_id}",
                    headers={"Authorization": f"ApiKey {admin_key_read['secret']}"},
                ),
                "key_admin": await client.get(
                    f"/api/v1/uploads/{upload_id}",
                    headers={"Authorization": f"ApiKey {admin_key_only['secret']}"},
                ),
                "jwt_me": await client.get(
                    "/api/v1/auth/me",
                    headers={"Authorization": f"Bearer {admin_token}"},
                ),
            }

    before = asyncio.run(admin_before())
    assert before["key_read"].status_code == 200
    # admin:* wildcard satisfies files:read for an admin owner.
    assert before["key_admin"].status_code == 200
    assert before["jwt_me"].status_code == 200 and before["jwt_me"].json()["role"] == "admin"

    rw.execute("UPDATE users SET role = 'user' WHERE id = %s", (admin["id"],))

    async def admin_after_demotion() -> dict[str, httpx.Response]:
        async with _client(api_app) as client:
            return {
                "stale_jwt": await client.get(
                    "/api/v1/auth/me",
                    headers={"Authorization": f"Bearer {admin_token}"},
                ),
                "key_read": await client.get(
                    f"/api/v1/uploads/{upload_id}",
                    headers={"Authorization": f"ApiKey {admin_key_read['secret']}"},
                ),
                "key_admin": await client.get(
                    f"/api/v1/uploads/{upload_id}",
                    headers={"Authorization": f"ApiKey {admin_key_only['secret']}"},
                ),
            }

    after = asyncio.run(admin_after_demotion())
    assert after["stale_jwt"].status_code == 401  # claim role != DB role
    # Current DB role is user: files:read no longer grants foreign access,
    # and the stale admin:* scope is not a wildcard for a non-admin.
    assert after["key_read"].status_code == 404
    assert after["key_admin"].status_code == 403

    # Promotion is also immediate for an existing API key (role from DB).
    user_token = _token_sync(api_app, user)
    user_key = _create_key_sync(api_app, user_token, name="user-key", scopes=["files:read"]).json()
    rw.execute("UPDATE users SET role = 'admin' WHERE id = %s", (user["id"],))

    async def promoted() -> dict[str, httpx.Response]:
        async with _client(api_app) as client:
            return {
                "stale_jwt": await client.get(
                    "/api/v1/auth/me",
                    headers={"Authorization": f"Bearer {user_token}"},
                ),
                "key": await client.get(
                    "/api/v1/auth/me",
                    headers={"Authorization": f"ApiKey {user_key['secret']}"},
                ),
            }

    promoted_out = asyncio.run(promoted())
    assert promoted_out["stale_jwt"].status_code == 401
    assert promoted_out["key"].status_code == 403  # API keys rejected on auth endpoints


def test_last_used_throttled_and_concurrent_requests_safe(
    api_app: object, rw: psycopg.Connection
) -> None:
    user = _create_user(rw)
    token = _token_sync(api_app, user)
    key = _create_key_sync(api_app, token, name="used", scopes=["files:read"]).json()
    upload_id = _upload_session(rw, user["id"])
    headers = {"Authorization": f"ApiKey {key['secret']}"}

    async def call() -> httpx.Response:
        async with _client(api_app) as client:
            return await client.get(f"/api/v1/uploads/{upload_id}", headers=headers)

    assert asyncio.run(call()).status_code == 200
    first_used = rw.execute(
        "SELECT last_used_at FROM api_keys WHERE id = %s", (key["id"],)
    ).fetchone()[0]
    assert first_used is not None
    assert asyncio.run(call()).status_code == 200
    second_used = rw.execute(
        "SELECT last_used_at FROM api_keys WHERE id = %s", (key["id"],)
    ).fetchone()[0]
    assert second_used == first_used  # throttled: no write on every request

    # Unthrottled concurrent requests: conditional updates stay safe.
    api_app.state.api_key_usage_tracker = ApiKeyUsageTracker(interval_s=0)  # type: ignore[attr-defined]
    time.sleep(0.02)
    barrier = threading.Barrier(5, timeout=30)
    results: list[int] = []
    errors: list[Exception] = []
    lock = threading.Lock()

    def worker() -> None:
        try:
            barrier.wait()
            resp = asyncio.run(call())
            with lock:
                results.append(resp.status_code)
        except Exception as exc:  # noqa: BLE001
            with lock:
                errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(5)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert not any(t.is_alive() for t in threads), "deadlock in last_used update"
    assert not errors, errors
    assert results == [200] * 5
    third_used = rw.execute(
        "SELECT last_used_at FROM api_keys WHERE id = %s", (key["id"],)
    ).fetchone()[0]
    assert third_used > first_used


def test_concurrent_same_name_create_single_winner(api_app: object, rw: psycopg.Connection) -> None:
    user = _create_user(rw)
    token = _token_sync(api_app, user)
    barrier = threading.Barrier(2, timeout=30)
    results: dict[str, httpx.Response] = {}
    errors: list[Exception] = []
    lock = threading.Lock()

    def worker(label: str) -> None:
        try:
            barrier.wait()
            resp = _create_key_sync(api_app, token, name="race-name", scopes=["files:read"])
            with lock:
                results[label] = resp
        except Exception as exc:  # noqa: BLE001
            with lock:
                errors.append(exc)

    threads = [
        threading.Thread(target=worker, args=("a",)),
        threading.Thread(target=worker, args=("b",)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert not any(t.is_alive() for t in threads), "deadlock in create race"
    assert not errors, errors
    statuses = sorted(resp.status_code for resp in results.values())
    assert statuses == [201, 409]
    loser = next(resp for resp in results.values() if resp.status_code == 409)
    assert loser.json()["error"]["code"] == "name_conflict"
    assert (
        rw.execute(
            "SELECT count(*) FROM api_keys WHERE user_id = %s AND name = 'race-name'",
            (user["id"],),
        ).fetchone()[0]
        == 1
    )
    assert (
        rw.execute("SELECT count(*) FROM audit_log WHERE action = 'apikey.create'").fetchone()[0]
        == 1
    )


def test_secrets_not_in_logs_audit_or_error_responses(
    api_app: object, rw: psycopg.Connection, caplog: pytest.LogCaptureFixture
) -> None:
    user = _create_user(rw)
    token = _token_sync(api_app, user)
    upload_id = _upload_session(rw, user["id"])

    with caplog.at_level(logging.DEBUG):
        created = _create_key_sync(api_app, token, name="secret-check", scopes=["files:read"])
        assert created.status_code == 201
        secret = created.json()["secret"]
        key_hash = hashlib.sha256(secret.encode()).hexdigest()
        assert created.text.count(secret) == 1

        async def attempts() -> list[httpx.Response]:
            async with _client(api_app) as client:
                return [
                    await client.get(
                        f"/api/v1/uploads/{upload_id}",
                        headers={"Authorization": f"ApiKey {secret}"},
                    ),
                    await client.get(
                        "/api/v1/auth/me",
                        headers={"Authorization": f"ApiKey {secret}"},
                    ),
                    await client.get(
                        f"/api/v1/uploads/{upload_id}",
                        headers={"Authorization": f"ApiKey {secret}x"},
                    ),
                    await client.post(
                        "/api/v1/auth/api-keys",
                        headers={"Authorization": f"Bearer {token}"},
                        json={"name": "secret-check", "scopes": ["files:read"]},
                    ),
                    await client.delete(
                        f"/api/v1/auth/api-keys/{created.json()['id']}",
                        headers={"Authorization": f"Bearer {token}"},
                    ),
                    await client.get(
                        f"/api/v1/uploads/{upload_id}",
                        headers={"Authorization": f"ApiKey {secret}"},
                    ),
                ]

        responses = asyncio.run(attempts())

    assert [r.status_code for r in responses] == [200, 403, 401, 409, 204, 401]
    for resp in responses:
        assert secret not in resp.text
        assert key_hash not in resp.text
    assert secret not in caplog.text
    assert key_hash not in caplog.text
    audit_payloads = [
        row[0]
        for row in rw.execute(
            "SELECT payload::text || ' ' || coalesce(user_agent, '') || ' ' "
            "|| coalesce(ip::text, '') FROM audit_log"
        ).fetchall()
    ]
    joined = "\n".join(audit_payloads)
    assert secret not in joined
    assert key_hash not in joined
    assert "secret-check" in joined  # safe metadata is still audited
