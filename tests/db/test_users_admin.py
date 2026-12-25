"""Users Admin API on real PostgreSQL 17 (stage 5.3, API_SPECIFICATION.md §4.2).

Covers RBAC (admin JWT / admin:* API key / role-bound scope), CRUD, input
validation and mass-assignment protection, cursor pagination, per-user quota
inheritance/override/reset (table user_quotas), audit without secrets,
deactivation lifecycle (refresh revocation, dead JWT/API key, data preserved),
unlock, and the last-active-administrator invariant.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import secrets
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import httpx
import psycopg
import pytest

from app.auth.authorization import ApiKeyUsageTracker
from app.auth.passwords import hash_password, verify_password
from app.auth.service import load_jwt_keyring
from app.core.config import get_settings
from app.core.db import create_sync_engine_from_settings, sync_session_factory
from app.main import create_app
from app.uploads.service import UploadService

from .test_auth_api import CSRF, PASSWORD, _client, _cookie_value, _login

_PASSWORD_HASH = hash_password(PASSWORD)
CARD_FIELDS = {
    "id",
    "username",
    "role",
    "is_active",
    "failed_attempts",
    "locked_until",
    "last_login_at",
    "created_at",
    "updated_at",
    "quota",
    "quota_used_bytes",
}
LIST_ITEM_FIELDS = CARD_FIELDS - {"quota", "quota_used_bytes"}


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
    username: str | None = None,
    role: str = "user",
    is_active: bool = True,
) -> dict[str, object]:
    name = username or f"usr-{uuid.uuid4().hex[:10]}"
    user_id = str(uuid.uuid4())
    rw.execute(
        "INSERT INTO users (id, username, password_hash, role, is_active) "
        "VALUES (%s, %s, %s, %s, %s)",
        (user_id, name, _PASSWORD_HASH, role, is_active),
    )
    return {"id": user_id, "username": name, "password": PASSWORD, "role": role}


async def _token(client: httpx.AsyncClient, user: dict[str, object]) -> str:
    resp = await _login(client, str(user["username"]), str(user["password"]))
    assert resp.status_code == 200, resp.text
    return str(resp.json()["access_token"])


def _token_sync(app: object, user: dict[str, object]) -> str:
    async def scenario() -> str:
        async with _client(app) as client:
            return await _token(client, user)

    return asyncio.run(scenario())


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _insert_api_key(rw: psycopg.Connection, user_id: str, scopes: list[str]) -> str:
    raw = "dpk_" + secrets.token_urlsafe(32)
    placeholders = ", ".join(["%s"] * len(scopes))
    rw.execute(
        f"INSERT INTO api_keys (user_id, name, key_prefix, key_hash, scopes) "
        f"VALUES (%s, %s, %s, %s, ARRAY[{placeholders}])",
        (
            user_id,
            f"key-{uuid.uuid4().hex[:8]}",
            raw[:12],
            hashlib.sha256(raw.encode()).hexdigest(),
            *scopes,
        ),
    )
    return raw


def _insert_upload_session(
    rw: psycopg.Connection, user_id: str, declared: int, status: str = "active"
) -> str:
    session_id = str(uuid.uuid4())
    rw.execute(
        "INSERT INTO upload_sessions (id, user_id, file_name, status, declared_size, expires_at) "
        "VALUES (%s, %s, 'u.bin', %s, %s, now() + interval '1 day')",
        (session_id, user_id, status, declared),
    )
    return session_id


def _insert_file(rw: psycopg.Connection, user_id: str, name: str, size: int, status: str) -> None:
    rw.execute(
        "INSERT INTO files (owner_id, name, size, sha256, mime_type, status) "
        "VALUES (%s, %s, %s, %s, 'application/octet-stream', %s)",
        (user_id, name, size, hashlib.sha256(name.encode()).hexdigest(), status),
    )


async def _request(
    client: httpx.AsyncClient,
    method: str,
    path: str,
    *,
    headers: dict[str, str] | None = None,
    body: dict[str, object] | None = None,
) -> httpx.Response:
    request_headers = dict(headers or {})
    if body is None:
        return await client.request(method, path, headers=request_headers)
    return await client.request(method, path, headers=request_headers, json=body)


async def _call_many(
    app: object,
    token: str,
    targets: list[tuple[str, str, dict[str, object] | None]],
) -> list[httpx.Response]:
    async with _client(app) as client:
        out: list[httpx.Response] = []
        for method, path, body in targets:
            out.append(await _request(client, method, path, headers=_bearer(token), body=body))
        return out


def _audit_count(rw: psycopg.Connection, action: str) -> int:
    return int(
        rw.execute("SELECT count(*) FROM audit_log WHERE action = %s", (action,)).fetchone()[0]
    )


def test_users_endpoints_require_admin_jwt_or_admin_scope_api_key(
    users_app: object, rw: psycopg.Connection
) -> None:
    admin = _user(rw, role="admin")
    regular = _user(rw)
    target = _user(rw)
    regular_token = _token_sync(users_app, regular)
    admin_read_key = _insert_api_key(rw, str(admin["id"]), ["files:read"])
    admin_admin_key = _insert_api_key(rw, str(admin["id"]), ["admin:*"])
    regular_legacy_admin_key = _insert_api_key(rw, str(regular["id"]), ["admin:*"])

    target_id = str(target["id"])
    create_body = {
        "username": f"via-{uuid.uuid4().hex[:8]}",
        "role": "user",
        "password": PASSWORD,
    }
    matrix: list[tuple[str, str, dict[str, object] | None]] = [
        ("GET", "/api/v1/users", None),
        ("POST", "/api/v1/users", create_body),
        ("GET", f"/api/v1/users/{target_id}", None),
        ("PATCH", f"/api/v1/users/{target_id}", {"quota": 123}),
        ("POST", f"/api/v1/users/{target_id}/unlock", None),
        ("DELETE", f"/api/v1/users/{target_id}", None),
    ]

    async def unauthorized() -> dict[str, list[int]]:
        out: dict[str, list[int]] = {}
        async with _client(users_app) as client:
            for label, headers in (
                ("none", {}),
                ("user_jwt", _bearer(regular_token)),
                (
                    "user_legacy_admin_scope",
                    {"Authorization": f"ApiKey {regular_legacy_admin_key}"},
                ),
                ("admin_without_scope", {"Authorization": f"ApiKey {admin_read_key}"}),
            ):
                statuses: list[int] = []
                for method, path, body in matrix:
                    resp = await _request(client, method, path, headers=headers, body=body)
                    statuses.append(resp.status_code)
                    if resp.status_code in (401, 403):
                        assert resp.json()["error"]["code"] in ("unauthorized", "forbidden")
                out[label] = statuses
        return out

    denied = asyncio.run(unauthorized())
    assert denied["none"] == [401] * len(matrix)
    assert all(code == 403 for code in denied["user_jwt"])
    assert all(code == 403 for code in denied["user_legacy_admin_scope"])
    assert all(code == 403 for code in denied["admin_without_scope"])

    # admin:* API key works for all six endpoints (role admin + scope admin:*).
    api_key_headers = {"Authorization": f"ApiKey {admin_admin_key}"}
    created_name = f"key-created-{uuid.uuid4().hex[:8]}"

    async def via_admin_key() -> list[httpx.Response]:
        async with _client(users_app) as client:
            out = [
                await _request(client, "GET", "/api/v1/users", headers=api_key_headers),
                await _request(
                    client,
                    "POST",
                    "/api/v1/users",
                    headers=api_key_headers,
                    body={"username": created_name, "role": "user", "password": PASSWORD},
                ),
                await _request(
                    client, "GET", f"/api/v1/users/{target_id}", headers=api_key_headers
                ),
                await _request(
                    client,
                    "PATCH",
                    f"/api/v1/users/{target_id}",
                    headers=api_key_headers,
                    body={"quota": 123},
                ),
                await _request(
                    client, "POST", f"/api/v1/users/{target_id}/unlock", headers=api_key_headers
                ),
            ]
            created_id = out[1].json()["id"]
            out.append(
                await _request(
                    client, "DELETE", f"/api/v1/users/{created_id}", headers=api_key_headers
                )
            )
            return out

    responses = asyncio.run(via_admin_key())
    assert [r.status_code for r in responses] == [200, 201, 200, 200, 204, 204]
    assert responses[3].json()["quota"] == 123


def test_create_user_roles_duplicates_validation_and_audit(
    users_app: object, rw: psycopg.Connection
) -> None:
    admin = _user(rw, role="admin")
    token = _token_sync(users_app, admin)

    async def create(payload: dict[str, object]) -> httpx.Response:
        async with _client(users_app) as client:
            return await client.post("/api/v1/users", headers=_bearer(token), json=payload)

    async def flow() -> dict[str, httpx.Response]:
        user_resp = await create({"username": "new.user_1", "role": "user", "password": PASSWORD})
        admin_resp = await create({"username": "new-admin", "role": "admin", "password": PASSWORD})
        duplicate = await create({"username": "new.user_1", "role": "user", "password": PASSWORD})
        bad: dict[str, httpx.Response] = {}
        cases = {
            "short_username": {"username": "ab", "role": "user", "password": PASSWORD},
            "long_username": {"username": "a" * 65, "role": "user", "password": PASSWORD},
            "bad_username": {"username": "bad user", "role": "user", "password": PASSWORD},
            "bad_role": {"username": "okname", "role": "superadmin", "password": PASSWORD},
            "short_password": {"username": "okname", "role": "user", "password": "short"},
            "trivial_password": {"username": "okname", "role": "user", "password": "a" * 14},
            "long_password": {"username": "okname", "role": "user", "password": "b" * 1025},
            "extra_password_hash": {
                "username": "okname",
                "role": "user",
                "password": PASSWORD,
                "password_hash": "x",
            },
            "missing_password": {"username": "okname", "role": "user"},
        }
        for name, payload in cases.items():
            bad[name] = await create(payload)
        return {"user": user_resp, "admin": admin_resp, "duplicate": duplicate, **bad}

    out = asyncio.run(flow())
    user_resp = out["user"]
    assert user_resp.status_code == 201, user_resp.text
    body = user_resp.json()
    assert set(body) == CARD_FIELDS
    assert body["username"] == "new.user_1" and body["role"] == "user"
    assert body["is_active"] is True and body["failed_attempts"] == 0
    assert body["locked_until"] is None and body["quota"] is None
    assert body["quota_used_bytes"] == 0
    assert "password" not in user_resp.text and "argon2" not in user_resp.text

    row = rw.execute(
        "SELECT password_hash, role, is_active FROM users WHERE id = %s", (body["id"],)
    ).fetchone()
    assert row is not None and row[1] == "user" and row[2] is True
    assert row[0].startswith("$argon2id$")
    assert verify_password(PASSWORD, row[0])[0] is True
    assert out["admin"].status_code == 201 and out["admin"].json()["role"] == "admin"

    duplicate = out["duplicate"]
    assert duplicate.status_code == 409
    assert duplicate.json()["error"]["code"] == "name_conflict"

    for name, resp in out.items():
        if name in ("user", "admin", "duplicate"):
            continue
        assert resp.status_code == 400, (name, resp.status_code, resp.text)
        assert resp.json()["error"]["code"] == "validation_error", name
        assert PASSWORD not in resp.text
        assert "argon2" not in resp.text

    audit = rw.execute(
        "SELECT actor_id, target_id, result, payload::text FROM audit_log "
        "WHERE action = 'user.create' AND target_id = %s",
        (body["id"],),
    ).fetchone()
    assert audit is not None
    assert str(audit[0]) == admin["id"] and audit[2] == "success"
    assert str(audit[1]) == body["id"]
    payload = json.loads(audit[3])
    assert payload == {"username": "new.user_1", "role": "user", "is_active": True}
    assert PASSWORD not in audit[3] and row[0] not in audit[3]
    assert _audit_count(rw, "user.create") == 2

    # Newly created admin can authenticate with the submitted password.
    new_admin = {"username": "new-admin", "password": PASSWORD}
    assert _token_sync(users_app, new_admin)


def test_create_username_strict_fullmatch_and_lengths_api(
    users_app: object, rw: psycopg.Connection
) -> None:
    admin = _user(rw, role="admin")
    token = _token_sync(users_app, admin)

    async def create(username: str) -> httpx.Response:
        async with _client(users_app) as client:
            return await client.post(
                "/api/v1/users",
                headers=_bearer(token),
                json={"username": username, "role": "user", "password": PASSWORD},
            )

    async def flow() -> tuple[list[httpx.Response], list[httpx.Response]]:
        valid = [
            await create("abc"),  # boundary min 3
            await create("x" * 64),  # boundary max 64
            await create("a.b-c_1"),
        ]
        invalid_names = [
            "ab",
            "y" * 65,
            "abc\n",  # trailing newline must be rejected (fullmatch)
            "abc\r",
            "ab\nc",
            "ab\rc",
            "ab c",
            "ab\tc",
            "ab/c",
        ]
        return valid, [await create(name) for name in invalid_names]

    valid, invalid = asyncio.run(flow())
    assert [r.status_code for r in valid] == [201, 201, 201]
    assert [r.json()["username"] for r in valid] == ["abc", "x" * 64, "a.b-c_1"]
    for resp in invalid:
        assert resp.status_code == 400, resp.text
        assert resp.json()["error"]["code"] == "validation_error"
        assert resp.json()["error"].get("details") == {"field": "username"}
    usernames = {row[0] for row in rw.execute("SELECT username FROM users").fetchall()}
    assert usernames == {str(admin["username"]), "abc", "x" * 64, "a.b-c_1"}


def test_list_users_keyset_pagination(users_app: object, rw: psycopg.Connection) -> None:
    admin = _user(rw, role="admin")
    token = _token_sync(users_app, admin)
    base = datetime.now(UTC)
    for index in range(5):
        user_id = str(uuid.uuid4())
        rw.execute(
            "INSERT INTO users (id, username, password_hash, role, created_at, updated_at) "
            "VALUES (%s, %s, %s, 'user', %s, %s)",
            (
                user_id,
                f"page-{index}",
                _PASSWORD_HASH,
                base - timedelta(minutes=index + 1),
                base - timedelta(minutes=index + 1),
            ),
        )
    expected = [
        row[0]
        for row in rw.execute("SELECT id FROM users ORDER BY created_at DESC, id DESC").fetchall()
    ]
    assert len(expected) == 6

    async def paginate() -> tuple[list[str], list[int], list[list[str]]]:
        collected: list[str] = []
        pages: list[list[str]] = []
        cursors: list[int] = []
        async with _client(users_app) as client:
            cursor: str | None = None
            for _ in range(10):
                params: dict[str, object] = {"limit": 2}
                if cursor is not None:
                    params["cursor"] = cursor
                resp = await client.get("/api/v1/users", headers=_bearer(token), params=params)
                assert resp.status_code == 200, resp.text
                body = resp.json()
                items = body["items"]
                cursors.append(len(items))
                for item in items:
                    assert set(item) == LIST_ITEM_FIELDS
                    collected.append(str(item["id"]))
                pages.append([str(item["id"]) for item in items])
                cursor = body["next_cursor"]
                if cursor is None:
                    break
            return collected, cursors, pages

    collected, page_sizes, pages = asyncio.run(paginate())
    assert collected == [str(x) for x in expected]
    assert len(set(collected)) == 6
    assert page_sizes == [2, 2, 2]
    assert pages[-1][-1] == str(expected[-1])

    async def bad_params() -> list[int]:
        statuses: list[int] = []
        async with _client(users_app) as client:
            for params in (
                {"limit": 0},
                {"limit": 201},
                {"limit": "abc"},
                {"cursor": "not-base64!!"},
                {"cursor": base64.urlsafe_b64encode(b"{}").decode().rstrip("=")},
                {"cursor": "x" * 513},
            ):
                resp = await client.get("/api/v1/users", headers=_bearer(token), params=params)
                statuses.append(resp.status_code)
                if resp.status_code == 400:
                    assert resp.json()["error"]["code"] == "validation_error"
        return statuses

    assert asyncio.run(bad_params()) == [400] * 6


def test_get_user_card_and_quota_used_bytes(users_app: object, rw: psycopg.Connection) -> None:
    admin = _user(rw, role="admin")
    target = _user(rw)
    token = _token_sync(users_app, admin)
    _insert_upload_session(rw, str(target["id"]), 100)
    _insert_upload_session(rw, str(target["id"]), 25, status="cancelled")
    _insert_file(rw, str(target["id"]), "ready.bin", 50, "ready")
    _insert_file(rw, str(target["id"]), "deleted.bin", 70, "deleted")

    async def flow() -> tuple[httpx.Response, httpx.Response]:
        async with _client(users_app) as client:
            card = await client.get(f"/api/v1/users/{target['id']}", headers=_bearer(token))
            missing = await client.get(f"/api/v1/users/{uuid.uuid4()}", headers=_bearer(token))
            return card, missing

    card, missing = asyncio.run(flow())
    assert card.status_code == 200, card.text
    body = card.json()
    assert set(body) == CARD_FIELDS
    assert body["quota"] is None
    assert body["quota_used_bytes"] == 150  # active reservation 100 + ready file 50
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "not_found"


def test_patch_allowed_fields_and_mass_assignment_rejected(
    users_app: object, rw: psycopg.Connection
) -> None:
    admin = _user(rw, role="admin")
    target = _user(rw)
    token = _token_sync(users_app, admin)
    target_id = str(target["id"])

    async def patch(payload: dict[str, object]) -> httpx.Response:
        async with _client(users_app) as client:
            return await client.patch(
                f"/api/v1/users/{target_id}", headers=_bearer(token), json=payload
            )

    async def flow() -> dict[str, httpx.Response]:
        out: dict[str, httpx.Response] = {}
        for name, payload in {
            "username": {"username": "hacked"},
            "password_hash": {"password_hash": "x"},
            "failed_attempts": {"failed_attempts": 0},
            "locked_until": {"locked_until": None},
            "change_controlled": {"password_changed_at": "2020-01-01T00:00:00Z"},
            "id": {"id": str(uuid.uuid4())},
            "email": {"email": "x@example.org"},
            "empty": {},
            "null_active": {"is_active": None},
            "null_role": {"role": None},
            "bad_role": {"role": "superadmin"},
            "neg_quota": {"quota": -1},
            "str_quota": {"quota": "100"},
            "bool_quota": {"quota": True},
            "huge_quota": {"quota": 2**63},
        }.items():
            out[name] = await patch(payload)
        out["allowed"] = await patch({"role": "admin", "quota": 4096})
        out["deactivate"] = await patch({"is_active": False})
        return out

    out = asyncio.run(flow())
    before = rw.execute(
        "SELECT username, password_hash, failed_attempts, locked_until, role, is_active "
        "FROM users WHERE id = %s",
        (target_id,),
    ).fetchone()
    for name in (
        "username",
        "password_hash",
        "failed_attempts",
        "locked_until",
        "change_controlled",
        "id",
        "email",
        "empty",
        "null_active",
        "null_role",
        "bad_role",
        "neg_quota",
        "str_quota",
        "bool_quota",
        "huge_quota",
    ):
        assert out[name].status_code == 400, (name, out[name].text)
        assert out[name].json()["error"]["code"] == "validation_error"
    # Only allowed changes were applied; nothing from rejected payloads leaked in.
    after = rw.execute(
        "SELECT username, password_hash, failed_attempts, locked_until, role, is_active "
        "FROM users WHERE id = %s",
        (target_id,),
    ).fetchone()
    assert after is not None
    assert after[:4] == before[:4]
    assert out["allowed"].status_code == 200
    assert out["allowed"].json()["role"] == "admin"
    assert out["allowed"].json()["quota"] == 4096
    assert out["deactivate"].status_code == 200
    assert out["deactivate"].json()["is_active"] is False

    rows = rw.execute(
        "SELECT action, payload::text FROM audit_log WHERE target_id = %s ORDER BY id",
        (target_id,),
    ).fetchall()
    assert [row[0] for row in rows] == ["user.update", "user.update"]
    first_payload = json.loads(rows[0][1])
    assert first_payload == {"changed_fields": ["quota", "role"], "role": "admin", "quota": 4096}
    second_payload = json.loads(rows[1][1])
    assert second_payload == {"changed_fields": ["is_active"], "is_active": False}


def test_quota_inheritance_override_reset_boundaries_and_me(
    users_app: object, rw: psycopg.Connection
) -> None:
    admin = _user(rw, role="admin")
    target = _user(rw)
    other = _user(rw)
    admin_token = _token_sync(users_app, admin)
    target_token = _token_sync(users_app, target)
    rw.execute(
        "INSERT INTO settings (key, value) VALUES ('quota.user_bytes', '5000'::jsonb) "
        "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value"
    )

    async def get_card(user_id: str) -> httpx.Response:
        async with _client(users_app) as client:
            return await client.get(f"/api/v1/users/{user_id}", headers=_bearer(admin_token))

    async def me(token: str) -> httpx.Response:
        async with _client(users_app) as client:
            return await client.get("/api/v1/auth/me", headers=_bearer(token))

    async def patch(payload: dict[str, object]) -> httpx.Response:
        async with _client(users_app) as client:
            return await client.patch(
                f"/api/v1/users/{target['id']}", headers=_bearer(admin_token), json=payload
            )

    async def flow() -> dict[str, object]:
        out: dict[str, object] = {}
        out["card_default"] = await get_card(str(target["id"]))
        out["me_default"] = await me(target_token)
        out["other_default"] = await get_card(str(other["id"]))
        out["patch_override"] = await patch({"quota": 1000})
        out["override_row"] = rw.execute(
            "SELECT user_bytes FROM user_quotas WHERE user_id = %s", (str(target["id"]),)
        ).fetchone()
        out["card_override"] = await get_card(str(target["id"]))
        out["me_override"] = await me(target_token)
        out["other_override"] = await get_card(str(other["id"]))
        out["patch_reset"] = await patch({"quota": None})
        out["reset_count"] = rw.execute(
            "SELECT count(*) FROM user_quotas WHERE user_id = %s", (str(target["id"]),)
        ).fetchone()[0]
        out["card_reset"] = await get_card(str(target["id"]))
        out["me_reset"] = await me(target_token)
        out["patch_zero"] = await patch({"quota": 0})
        out["card_zero"] = await get_card(str(target["id"]))
        out["patch_max"] = await patch({"quota": 2**63 - 1})
        out["card_max"] = await get_card(str(target["id"]))
        out["patch_too_big"] = await patch({"quota": 2**63})
        return out

    out = asyncio.run(flow())
    assert out["card_default"].json()["quota"] == 5000  # type: ignore[union-attr]
    assert out["me_default"].json()["quota"] == 5000  # type: ignore[union-attr]
    assert out["other_default"].json()["quota"] == 5000  # type: ignore[union-attr]

    assert out["patch_override"].status_code == 200  # type: ignore[union-attr]
    assert out["card_override"].json()["quota"] == 1000  # type: ignore[union-attr]
    assert out["me_override"].json()["quota"] == 1000  # type: ignore[union-attr]
    assert out["other_override"].json()["quota"] == 5000  # type: ignore[union-attr]
    override_row = out["override_row"]
    assert override_row is not None and override_row[0] == 1000  # type: ignore[index]

    assert out["patch_reset"].status_code == 200  # type: ignore[union-attr]
    assert out["card_reset"].json()["quota"] == 5000  # type: ignore[union-attr]
    assert out["me_reset"].json()["quota"] == 5000  # type: ignore[union-attr]
    assert out["reset_count"] == 0  # reset deletes the override row
    assert out["patch_zero"].status_code == 200  # type: ignore[union-attr]
    assert out["card_zero"].json()["quota"] == 0  # type: ignore[union-attr]
    assert out["patch_max"].status_code == 200  # type: ignore[union-attr]
    assert out["card_max"].json()["quota"] == 2**63 - 1  # type: ignore[union-attr]
    assert out["patch_too_big"].status_code == 400  # type: ignore[union-attr]
    assert out["patch_too_big"].json()["error"]["code"] == "validation_error"  # type: ignore[union-attr]

    payloads = [
        json.loads(row[0])
        for row in rw.execute(
            "SELECT payload::text FROM audit_log WHERE action = 'user.update' ORDER BY id"
        ).fetchall()
    ]
    assert [p["quota"] for p in payloads] == [1000, None, 0, 2**63 - 1]


def test_role_change_immediate_for_jwt_and_api_keys(
    users_app: object, rw: psycopg.Connection
) -> None:
    admin = _user(rw, role="admin")
    target = _user(rw)
    admin_token = _token_sync(users_app, admin)
    target_token = _token_sync(users_app, target)
    foreign_upload = _insert_upload_session(rw, str(admin["id"]), 10)

    async def create_key() -> str:
        async with _client(users_app) as client:
            resp = await client.post(
                "/api/v1/auth/api-keys",
                headers=_bearer(target_token),
                json={"name": "read", "scopes": ["files:read"]},
            )
            assert resp.status_code == 201, resp.text
            return str(resp.json()["secret"])

    secret = asyncio.run(create_key())

    async def use_key() -> httpx.Response:
        async with _client(users_app) as client:
            return await client.get(
                f"/api/v1/uploads/{foreign_upload}",
                headers={"Authorization": f"ApiKey {secret}"},
            )

    async def patch_role(role: str) -> httpx.Response:
        async with _client(users_app) as client:
            return await client.patch(
                f"/api/v1/users/{target['id']}",
                headers=_bearer(admin_token),
                json={"role": role},
            )

    async def me(token: str) -> httpx.Response:
        async with _client(users_app) as client:
            return await client.get("/api/v1/auth/me", headers=_bearer(token))

    async def flow() -> dict[str, httpx.Response]:
        out: dict[str, httpx.Response] = {}
        out["key_before"] = await use_key()
        out["me_before"] = await me(target_token)
        out["promote"] = await patch_role("admin")
        out["stale_jwt"] = await me(target_token)
        out["key_after_promote"] = await use_key()
        out["demote"] = await patch_role("user")
        out["key_after_demote"] = await use_key()
        return out

    out = asyncio.run(flow())
    assert out["key_before"].status_code == 404
    assert out["me_before"].status_code == 200
    assert out["promote"].status_code == 200 and out["promote"].json()["role"] == "admin"
    assert out["stale_jwt"].status_code == 401  # role claim != DB role
    assert out["key_after_promote"].status_code == 200  # key inherits current admin role
    assert out["demote"].status_code == 200 and out["demote"].json()["role"] == "user"
    assert out["key_after_demote"].status_code == 404

    # admin:* API key loses admin privileges immediately after demotion.
    second_admin = _user(rw, role="admin")
    second_token = _token_sync(users_app, second_admin)
    admin_token2 = _token_sync(users_app, admin)
    admin_star_key = _insert_api_key(rw, str(admin["id"]), ["admin:*"])
    old_admin_jwt = _token_sync(users_app, admin)

    async def demote_admin() -> httpx.Response:
        async with _client(users_app) as client:
            return await client.patch(
                f"/api/v1/users/{admin['id']}",
                headers=_bearer(second_token),
                json={"role": "user"},
            )

    async def admin_calls() -> tuple[httpx.Response, httpx.Response]:
        async with _client(users_app) as client:
            with_key = await client.get(
                "/api/v1/users",
                headers={"Authorization": f"ApiKey {admin_star_key}"},
            )
            with_jwt = await client.get("/api/v1/users", headers=_bearer(old_admin_jwt))
            return with_key, with_jwt

    async def scenario2() -> tuple[httpx.Response, httpx.Response, httpx.Response]:
        demoted = await demote_admin()
        with_key, with_jwt = await admin_calls()
        return demoted, with_key, with_jwt

    demoted, with_key, with_jwt = asyncio.run(scenario2())
    assert demoted.status_code == 200
    assert with_key.status_code == 403  # stale admin:* scope, role now user
    assert with_jwt.status_code == 401
    assert admin_token2


def test_deactivate_revokes_sessions_and_preserves_data_and_audit(
    users_app: object, rw: psycopg.Connection, caplog: pytest.LogCaptureFixture
) -> None:
    admin = _user(rw, role="admin")
    target = _user(rw)
    admin_token = _token_sync(users_app, admin)
    target_id = str(target["id"])
    secret = _insert_api_key(rw, target_id, ["files:read"])
    upload_id = _insert_upload_session(rw, target_id, 10)
    folder_id = rw.execute(
        "INSERT INTO folders (owner_id, name) VALUES (%s, 'docs') RETURNING id",
        (target_id,),
    ).fetchone()[0]
    _insert_file(rw, target_id, "keep.bin", 5, "ready")

    async def login_target() -> tuple[str, str | None]:
        async with _client(users_app) as client:
            resp = await _login(client, str(target["username"]), str(target["password"]))
            assert resp.status_code == 200
            return str(resp.json()["access_token"]), _cookie_value(resp)

    target_token, refresh_cookie = asyncio.run(login_target())
    assert refresh_cookie is not None

    async def deactivate() -> dict[str, httpx.Response]:
        with caplog.at_level(logging.DEBUG):
            async with _client(users_app) as client:
                resp1 = await client.delete(
                    f"/api/v1/users/{target_id}", headers=_bearer(admin_token)
                )
                resp2 = await client.delete(
                    f"/api/v1/users/{target_id}", headers=_bearer(admin_token)
                )
                me = await client.get("/api/v1/auth/me", headers=_bearer(target_token))
                key_resp = await client.get(
                    f"/api/v1/uploads/{upload_id}",
                    headers={"Authorization": f"ApiKey {secret}"},
                )
                refresh = await client.post(
                    "/api/v1/auth/refresh",
                    headers={**CSRF, "Cookie": f"dp_refresh={refresh_cookie}"},
                )
                return {
                    "first": resp1,
                    "second": resp2,
                    "me": me,
                    "key": key_resp,
                    "refresh": refresh,
                }

    out = asyncio.run(deactivate())
    assert out["first"].status_code == 204
    assert out["second"].status_code == 204  # idempotent
    assert out["me"].status_code == 401
    assert out["key"].status_code == 401
    assert out["key"].json()["error"]["message"] == "Invalid credentials"
    assert out["refresh"].status_code == 401

    user_row = rw.execute(
        "SELECT is_active, password_hash FROM users WHERE id = %s", (target_id,)
    ).fetchone()
    assert user_row is not None and user_row[0] is False and user_row[1].startswith("$argon2id$")
    tokens = rw.execute(
        "SELECT revoked_at, revoke_reason FROM refresh_tokens WHERE user_id = %s", (target_id,)
    ).fetchall()
    assert tokens and all(row[0] is not None and row[1] == "account_disabled" for row in tokens)
    assert rw.execute("SELECT count(*) FROM folders WHERE id = %s", (folder_id,)).fetchone()[0] == 1
    assert (
        rw.execute("SELECT count(*) FROM files WHERE owner_id = %s", (target_id,)).fetchone()[0]
        == 1
    )
    assert (
        rw.execute(
            "SELECT count(*) FROM upload_sessions WHERE user_id = %s", (target_id,)
        ).fetchone()[0]
        == 1
    )
    assert (
        rw.execute(
            "SELECT count(*) FROM audit_log WHERE action = 'user.deactivate' AND target_id = %s",
            (target_id,),
        ).fetchone()[0]
        == 1
    )
    audit_payload = rw.execute(
        "SELECT actor_id, payload::text FROM audit_log "
        "WHERE action = 'user.deactivate' AND target_id = %s",
        (target_id,),
    ).fetchone()
    assert audit_payload is not None and str(audit_payload[0]) == admin["id"]
    assert json.loads(audit_payload[1]) == {
        "changed_fields": ["is_active"],
        "is_active": False,
    }
    assert PASSWORD not in caplog.text
    assert PASSWORD not in audit_payload[1]


def test_patch_is_active_false_also_deactivates_safely(
    users_app: object, rw: psycopg.Connection
) -> None:
    admin = _user(rw, role="admin")
    target = _user(rw)
    admin_token = _token_sync(users_app, admin)
    target_token = _token_sync(users_app, target)
    target_id = str(target["id"])

    async def flow() -> dict[str, httpx.Response]:
        async with _client(users_app) as client:
            patch = await client.patch(
                f"/api/v1/users/{target_id}",
                headers=_bearer(admin_token),
                json={"is_active": False},
            )
            me = await client.get("/api/v1/auth/me", headers=_bearer(target_token))
            return {"patch": patch, "me": me}

    out = asyncio.run(flow())
    assert out["patch"].status_code == 200 and out["patch"].json()["is_active"] is False
    assert out["me"].status_code == 401
    tokens = rw.execute(
        "SELECT revoked_at, revoke_reason FROM refresh_tokens WHERE user_id = %s", (target_id,)
    ).fetchall()
    assert tokens and all(row[0] is not None and row[1] == "account_disabled" for row in tokens)
    audit = rw.execute(
        "SELECT action, payload::text FROM audit_log "
        "WHERE target_id = %s AND action LIKE 'user.%%' ORDER BY id",
        (target_id,),
    ).fetchall()
    assert [row[0] for row in audit] == ["user.update"]
    assert json.loads(audit[0][1]) == {
        "changed_fields": ["is_active"],
        "is_active": False,
    }


def test_unlock_resets_lockout_atomically_and_is_idempotent(
    users_app: object, rw: psycopg.Connection
) -> None:
    admin = _user(rw, role="admin")
    target = _user(rw)
    admin_token = _token_sync(users_app, admin)
    target_id = str(target["id"])
    hash_before = rw.execute(
        "SELECT password_hash FROM users WHERE id = %s", (target_id,)
    ).fetchone()[0]
    rw.execute(
        "UPDATE users SET failed_attempts = 5, locked_until = now() + interval '1 hour' "
        "WHERE id = %s",
        (target_id,),
    )

    async def unlock(user_id: str) -> httpx.Response:
        async with _client(users_app) as client:
            return await client.post(
                f"/api/v1/users/{user_id}/unlock", headers=_bearer(admin_token)
            )

    async def flow() -> dict[str, httpx.Response]:
        return {
            "first": await unlock(target_id),
            "second": await unlock(target_id),
            "missing": await unlock(str(uuid.uuid4())),
        }

    out = asyncio.run(flow())
    assert out["first"].status_code == 204
    assert out["second"].status_code == 204
    assert out["missing"].status_code == 404
    row = rw.execute(
        "SELECT failed_attempts, locked_until, password_hash, is_active FROM users WHERE id = %s",
        (target_id,),
    ).fetchone()
    assert row is not None
    assert row[0] == 0 and row[1] is None and row[2] == hash_before and row[3] is True
    audit = rw.execute(
        "SELECT actor_id, payload::text FROM audit_log "
        "WHERE action = 'user.unlock' AND target_id = %s",
        (target_id,),
    ).fetchall()
    assert len(audit) == 1  # repeated unlock without lockout is a silent no-op
    assert str(audit[0][0]) == admin["id"]
    assert json.loads(audit[0][1]) == {
        "changed_fields": ["failed_attempts", "locked_until"],
        "failed_attempts": 0,
        "locked_until": None,
    }
    assert _token_sync(users_app, target)  # login works after unlock


def test_last_active_admin_protection(users_app: object, rw: psycopg.Connection) -> None:
    admin = _user(rw, role="admin")
    admin_token = _token_sync(users_app, admin)
    admin_id = str(admin["id"])

    async def patch(payload: dict[str, object], token: str = admin_token) -> httpx.Response:
        async with _client(users_app) as client:
            return await client.patch(
                f"/api/v1/users/{admin_id}", headers=_bearer(token), json=payload
            )

    async def delete(target_id: str, token: str = admin_token) -> httpx.Response:
        async with _client(users_app) as client:
            return await client.delete(f"/api/v1/users/{target_id}", headers=_bearer(token))

    async def flow() -> dict[str, httpx.Response]:
        out: dict[str, httpx.Response] = {
            "demote": await patch({"role": "user"}),
            "deactivate": await patch({"is_active": False}),
            "delete": await delete(admin_id),
            "quota_ok": await patch({"quota": 777}),
        }
        second = _user(rw, role="admin")
        out["delete_second"] = await delete(str(second["id"]), admin_token)
        out["demote_last_again"] = await patch({"role": "user"}, admin_token)
        # Inactive admins do not count as active administrators.
        inactive_admin = _user(rw, role="admin", is_active=False)
        out["delete_inactive_admin"] = await delete(str(inactive_admin["id"]), admin_token)
        out["demote_with_inactive_admin_present"] = await patch({"role": "user"}, admin_token)
        return out

    out = asyncio.run(flow())
    for key in (
        "demote",
        "deactivate",
        "delete",
        "demote_last_again",
        "demote_with_inactive_admin_present",
    ):
        assert out[key].status_code == 409, (key, out[key].text)
        assert out[key].json()["error"]["code"] == "conflict"
    assert out["quota_ok"].status_code == 200
    assert out["delete_second"].status_code == 204
    assert out["delete_inactive_admin"].status_code == 204
    row = rw.execute("SELECT role, is_active FROM users WHERE id = %s", (admin_id,)).fetchone()
    assert row is not None and row[0] == "admin" and row[1] is True
    assert _audit_count(rw, "user.deactivate") == 1  # only the active second admin
    assert _audit_count(rw, "user.update") == 1  # quota only
