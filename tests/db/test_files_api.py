"""Files read/download API on real PostgreSQL 17 + real object storage (Stage 5.4.1)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import secrets
import urllib.parse
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import psycopg
import pytest
from redis import Redis as SyncRedis

from app.auth.models import User
from app.auth.service import JwtKeyring, mint_access_token
from app.core.config import get_settings
from app.core.db import create_sync_engine_from_settings, sync_session_factory
from app.files.limiter import DownloadLimiter, DownloadLimitExceeded
from app.main import create_app
from app.storage.paths import object_relpath

from .test_auth_api import _client

PASSWORD_HASH = "$argon2id$v=19$m=65536,t=3,p=4$c2FsdA$hash"


@pytest.fixture(scope="session")
def jwt_secret() -> str:
    return Path("/run/secrets/jwt_secret").read_text().strip()


@pytest.fixture
def files_app(storage_root: Path, sm: object, jwt_secret: str) -> Iterator[object]:
    settings = get_settings()
    application = create_app(settings)
    engine = create_sync_engine_from_settings(settings)
    application.state.sync_session_factory = sync_session_factory(engine)
    application.state.storage_manager = sm
    application.state.jwt_keyring = JwtKeyring(
        current_kid=settings.jwt_kid, current_secret=jwt_secret
    )
    application.state.settings = settings
    # Most tests are limiter-independent; limiter tests attach a real limiter.
    application.state.download_limiter_checked = True
    yield application
    client = getattr(application.state, "sync_redis_client", None)
    if client is not None:
        client.close()
    engine.dispose()


def _user(rw: psycopg.Connection, *, role: str = "user") -> dict[str, str]:
    user_id = str(uuid.uuid4())
    username = f"files-{uuid.uuid4().hex[:10]}"
    rw.execute(
        "INSERT INTO users (id, username, password_hash, role, password_changed_at) "
        "VALUES (%s, %s, %s, %s, now() - interval '1 hour')",
        (user_id, username, PASSWORD_HASH, role),
    )
    return {"id": user_id, "username": username, "role": role}


def _mint(secret: str, user_id: str, role: str = "user") -> str:
    settings = get_settings()
    user = User(
        id=uuid.UUID(user_id),
        username="u",
        password_hash="x",
        role=role,
        is_active=True,
    )
    return mint_access_token(user, JwtKeyring(current_kid=settings.jwt_kid, current_secret=secret))


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _api_key(rw: psycopg.Connection, user_id: str, scopes: list[str]) -> str:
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


def _one(
    app: object, method: str, path: str, headers: dict[str, str] | None = None
) -> httpx.Response:
    async def scenario() -> httpx.Response:
        async with _client(app) as client:
            return await client.request(method, path, headers=headers or {})

    return asyncio.run(scenario())


def _many(app: object, requests: list[tuple[str, str, dict[str, str]]]) -> list[httpx.Response]:
    async def scenario() -> list[httpx.Response]:
        out: list[httpx.Response] = []
        async with _client(app) as client:
            for method, path, headers in requests:
                out.append(await client.request(method, path, headers=headers))
        return out

    return asyncio.run(scenario())


def _folder(
    rw: psycopg.Connection,
    owner_id: str,
    name: str,
    *,
    parent_id: str | None = None,
    trashed_at: datetime | None = None,
) -> str:
    folder_id = str(uuid.uuid4())
    trash_batch_id: str | None = None
    if trashed_at is not None:
        trash_batch_id = str(uuid.uuid4())
        rw.execute(
            "INSERT INTO trash_batches (id, owner_id, root_type, root_id, actor_id, created_at) "
            "VALUES (%s, %s, 'folder', %s, NULL, %s)",
            (trash_batch_id, owner_id, folder_id, trashed_at),
        )
    rw.execute(
        "INSERT INTO folders (id, owner_id, parent_id, name, trashed_at, trash_batch_id) "
        "VALUES (%s, %s, %s, %s, %s, %s)",
        (folder_id, owner_id, parent_id, name, trashed_at, trash_batch_id),
    )
    return folder_id


def _object(
    rw: psycopg.Connection,
    sm: object,
    storage_root: Path,
    payload: bytes,
) -> tuple[str, str, int]:
    sha = hashlib.sha256(payload).hexdigest()
    source = storage_root / "staging" / "uploads" / f"src-{uuid.uuid4().hex}"
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_bytes(payload)
    sm.store.seal_from(source, sha, len(payload))  # type: ignore[attr-defined]
    source.unlink(missing_ok=True)
    object_id = str(uuid.uuid4())
    rw.execute(
        "INSERT INTO objects (id, sha256, size, storage_path, ref_count) "
        "VALUES (%s, %s, %s, %s, 1)",
        (object_id, sha, len(payload), object_relpath(sha)),
    )
    return object_id, sha, len(payload)


def _file(
    rw: psycopg.Connection,
    sm: object,
    storage_root: Path,
    owner_id: str,
    name: str,
    *,
    status: str = "ready",
    scan_status: str = "clean",
    infected_at: datetime | None = None,
    scan_history_verified: bool = True,
    mime_type: str = "application/pdf",
    payload: bytes | None = None,
    with_object: bool = False,
    folder_id: str | None = None,
    scan_report: dict[str, object] | None = None,
    created_at: datetime | None = None,
    updated_at: datetime | None = None,
    trashed_at: datetime | None = None,
    deleted_at: datetime | None = None,
) -> dict[str, object]:
    raw = payload if payload is not None else f"payload-{uuid.uuid4().hex}".encode()
    sha = hashlib.sha256(raw).hexdigest()
    size = len(raw)
    object_id: str | None = None
    if with_object:
        object_id, sha, size = _object(rw, sm, storage_root, raw)
    file_id = str(uuid.uuid4())
    trash_batch_id: str | None = None
    if status == "trashed":
        trash_batch_id = str(uuid.uuid4())
        rw.execute(
            "INSERT INTO trash_batches (id, owner_id, root_type, root_id, actor_id, created_at) "
            "VALUES (%s, %s, 'file', %s, NULL, COALESCE(%s, now()))",
            (trash_batch_id, owner_id, file_id, trashed_at),
        )
    rw.execute(
        "INSERT INTO files (id, owner_id, folder_id, object_id, trash_batch_id, name, size, "
        "sha256, mime_type, declared_ext, status, scan_status, scan_report, source, infected_at, "
        "scan_history_verified, created_at, updated_at, trashed_at, deleted_at) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, NULL, %s, %s, %s::jsonb, 'upload', %s, "
        "%s, COALESCE(%s, now()), COALESCE(%s, now()), %s, %s)",
        (
            file_id,
            owner_id,
            folder_id,
            object_id,
            trash_batch_id,
            name,
            size,
            sha,
            mime_type,
            status,
            scan_status,
            json.dumps(scan_report) if scan_report is not None else None,
            infected_at,
            scan_history_verified,
            created_at,
            updated_at,
            trashed_at,
            deleted_at,
        ),
    )
    return {
        "id": file_id,
        "name": name,
        "sha": sha,
        "size": size,
        "payload": raw,
        "object_id": object_id,
    }


def _state(rw: psycopg.Connection, file_id: str) -> tuple[object, ...]:
    row = rw.execute(
        "SELECT status, scan_status, scan_history_verified, infected_at, object_id, scan_report "
        "FROM files WHERE id = %s",
        (file_id,),
    ).fetchone()
    assert row is not None
    return tuple(row)


def _events_count(rw: psycopg.Connection) -> int:
    return int(rw.execute("SELECT count(*) FROM events").fetchone()[0])


def _audit_count(rw: psycopg.Connection, action: str = "file.download") -> int:
    return int(
        rw.execute("SELECT count(*) FROM audit_log WHERE action = %s", (action,)).fetchone()[0]
    )


def test_files_list_owner_isolation_filters_and_preview(
    files_app: object,
    sm: object,
    storage_root: Path,
    rw: psycopg.Connection,
    jwt_secret: str,
) -> None:
    owner = _user(rw)
    other = _user(rw)
    admin = _user(rw, role="admin")
    owner_token = _mint(jwt_secret, owner["id"], "user")
    admin_token = _mint(jwt_secret, admin["id"], "admin")

    root_file = _file(
        rw,
        sm,
        storage_root,
        owner["id"],
        "root.pdf",
        mime_type="application/pdf",
        scan_report={"format_key": "pdf"},
    )
    active_folder = _folder(rw, owner["id"], "active")
    trashed_folder = _folder(rw, owner["id"], "trashed-folder", trashed_at=datetime.now(UTC))
    folder_file = _file(
        rw,
        sm,
        storage_root,
        owner["id"],
        "folder.html",
        folder_id=active_folder,
        mime_type="text/html",
        scan_report={"format_key": "html"},
    )
    _file(
        rw,
        sm,
        storage_root,
        owner["id"],
        "in-trashed-folder.pdf",
        folder_id=trashed_folder,
        status="trashed",
        trashed_at=datetime.now(UTC),
        scan_history_verified=False,
    )
    legacy = _file(
        rw,
        sm,
        storage_root,
        owner["id"],
        "legacy.pdf",
        scan_history_verified=False,
    )
    quarantined = _file(
        rw,
        sm,
        storage_root,
        owner["id"],
        "q.pdf",
        status="quarantined",
        scan_status="infected",
        infected_at=datetime.now(UTC),
    )
    _file(
        rw,
        sm,
        storage_root,
        owner["id"],
        "trashed.pdf",
        status="trashed",
        trashed_at=datetime.now(UTC),
    )
    _file(
        rw,
        sm,
        storage_root,
        owner["id"],
        "deleted.pdf",
        status="deleted",
        deleted_at=datetime.now(UTC),
    )
    _file(rw, sm, storage_root, other["id"], "other.pdf")
    _file(
        rw,
        sm,
        storage_root,
        admin["id"],
        "admin-q.pdf",
        status="quarantined",
        scan_status="suspicious",
    )

    events_before = _events_count(rw)
    audit_before = _audit_count(rw)

    resp = _one(files_app, "GET", "/api/v1/files", _bearer(owner_token))
    assert resp.status_code == 200
    body = resp.json()
    names = {item["name"] for item in body["items"]}
    assert names == {"root.pdf", "folder.html", "legacy.pdf"}
    assert body["next_cursor"] is None
    by_name = {item["name"]: item for item in body["items"]}
    assert by_name["root.pdf"]["preview_available"] is True
    assert by_name["folder.html"]["preview_available"] is False
    assert by_name["legacy.pdf"]["preview_available"] is False
    assert by_name["root.pdf"]["status"] == "ready"
    assert "storage_path" not in by_name["root.pdf"]
    assert _events_count(rw) == events_before and _audit_count(rw) == audit_before

    # Owner filtering: other users/admin cannot cross-read.
    assert _one(files_app, "GET", "/api/v1/files", _bearer(admin_token)).json()["items"] == []
    other_token = _mint(jwt_secret, other["id"], "user")
    assert (
        _one(files_app, "GET", "/api/v1/files", _bearer(other_token)).json()["items"][0]["name"]
        == "other.pdf"
    )
    r = _one(
        files_app,
        "GET",
        f"/api/v1/files?owner_id={owner['id']}",
        _bearer(owner_token),
    )
    assert r.status_code == 200
    assert {i["name"] for i in r.json()["items"]} == names
    for header in (_bearer(admin_token), _bearer(other_token)):
        r = _one(
            files_app,
            "GET",
            f"/api/v1/files?owner_id={owner['id']}",
            header,
        )
        assert r.status_code == 403 and r.json()["error"]["code"] == "forbidden"
    r = _one(
        files_app,
        "GET",
        f"/api/v1/files?owner_id={admin['id']}&status=quarantined",
        _bearer(admin_token),
    )
    assert r.status_code == 200
    assert {i["name"] for i in r.json()["items"]} == {"admin-q.pdf"}

    # Folder filters.
    r = _one(files_app, "GET", "/api/v1/files?folder_id=root", _bearer(owner_token))
    assert {i["name"] for i in r.json()["items"]} == {"root.pdf", "legacy.pdf"}
    r = _one(files_app, "GET", f"/api/v1/files?folder_id={active_folder}", _bearer(owner_token))
    assert {i["name"] for i in r.json()["items"]} == {"folder.html"}
    r = _one(files_app, "GET", f"/api/v1/files?folder_id={trashed_folder}", _bearer(owner_token))
    assert r.status_code == 404
    r = _one(
        files_app,
        "GET",
        f"/api/v1/files?folder_id={trashed_folder}&status=trashed",
        _bearer(owner_token),
    )
    assert {i["name"] for i in r.json()["items"]} == {"in-trashed-folder.pdf"}
    foreign_folder = _folder(rw, other["id"], "foreign")
    assert (
        _one(
            files_app, "GET", f"/api/v1/files?folder_id={foreign_folder}", _bearer(owner_token)
        ).status_code
        == 404
    )
    for bad in ("folder_id=null", "folder_id=", "folder_id=not-a-uuid"):
        r = _one(files_app, "GET", f"/api/v1/files?{bad}", _bearer(owner_token))
        assert r.status_code == 400 and r.json()["error"]["code"] == "validation_error"

    # Status filters.
    r = _one(files_app, "GET", "/api/v1/files?status=trashed", _bearer(owner_token))
    assert {i["name"] for i in r.json()["items"]} == {"trashed.pdf", "in-trashed-folder.pdf"}
    assert (
        _one(files_app, "GET", "/api/v1/files?status=quarantined", _bearer(owner_token)).status_code
        == 403
    )
    r = _one(files_app, "GET", "/api/v1/files?status=quarantined", _bearer(admin_token))
    assert {i["name"] for i in r.json()["items"]} == {"admin-q.pdf"}
    for bad_status in ("deleted", "staged", "nope"):
        r = _one(files_app, "GET", f"/api/v1/files?status={bad_status}", _bearer(owner_token))
        assert r.status_code == 400
    assert folder_file["id"] != root_file["id"]
    assert _state(rw, str(legacy["id"]))[2] is False
    assert _state(rw, str(quarantined["id"]))[0] == "quarantined"


def test_files_list_search_sort_cursor_and_limits(
    files_app: object,
    sm: object,
    storage_root: Path,
    rw: psycopg.Connection,
    jwt_secret: str,
) -> None:
    owner = _user(rw)
    token = _mint(jwt_secret, owner["id"])
    base = datetime(2026, 1, 1, tzinfo=UTC)
    files = [
        (
            "100%_report.pdf",
            30,
            base + timedelta(seconds=3),
            base + timedelta(seconds=1),
            "application/pdf",
        ),
        (
            "report_100.pdf",
            10,
            base + timedelta(seconds=1),
            base + timedelta(seconds=4),
            "text/plain",
        ),
        (
            "other.pdf",
            20,
            base + timedelta(seconds=2),
            base + timedelta(seconds=2),
            "application/pdf",
        ),
        (
            "alpha.pdf",
            20,
            base + timedelta(seconds=4),
            base + timedelta(seconds=3),
            "application/pdf",
        ),
        (
            "zeta.pdf",
            40,
            base + timedelta(seconds=5),
            base + timedelta(seconds=5),
            "application/pdf",
        ),
    ]
    inserted = []
    for idx, (name, size, created, updated, mime) in enumerate(files):
        payload = bytes([idx]) * size
        item = _file(
            rw,
            sm,
            storage_root,
            owner["id"],
            name,
            payload=payload,
            mime_type=mime,
            created_at=created,
            updated_at=updated,
        )
        inserted.append(item)

    # Search: trim + literal escaping of % and _.
    r = _one(files_app, "GET", "/api/v1/files?q=%20report%20", _bearer(token))
    assert {i["name"] for i in r.json()["items"]} == {"100%_report.pdf", "report_100.pdf"}
    r = _one(files_app, "GET", "/api/v1/files?q=%25", _bearer(token))
    assert {i["name"] for i in r.json()["items"]} == {"100%_report.pdf"}
    r = _one(files_app, "GET", "/api/v1/files?q=_report", _bearer(token))
    assert {i["name"] for i in r.json()["items"]} == {"100%_report.pdf"}
    for path in ("/api/v1/files?q=%20", "/api/v1/files?q=" + "x" * 256):
        assert _one(files_app, "GET", path, _bearer(token)).status_code == 400
    r = _one(files_app, "GET", "/api/v1/files?mime=text/plain", _bearer(token))
    assert {i["name"] for i in r.json()["items"]} == {"report_100.pdf"}
    assert _one(files_app, "GET", "/api/v1/files?mime=", _bearer(token)).status_code == 400

    # Sorting supported fields in both directions (tie-breaker id is monotonic).
    id_by_name = {str(item["name"]): str(item["id"]) for item in inserted}

    def _ordered(index: int, reverse: bool = False) -> list[str]:
        ordered = sorted(files, key=lambda x: (x[index], id_by_name[x[0]]))
        if reverse:
            ordered = list(reversed(ordered))
        return [f[0] for f in ordered]

    expected_by_sort = {
        "name": _ordered(0),
        "-name": _ordered(0, True),
        "size": _ordered(1),
        "-size": _ordered(1, True),
        "created_at": _ordered(2),
        "-created_at": _ordered(2, True),
        "updated_at": _ordered(3),
        "-updated_at": _ordered(3, True),
    }
    for sort_spec, expected in expected_by_sort.items():
        r = _one(
            files_app,
            "GET",
            f"/api/v1/files?sort={urllib.parse.quote(sort_spec)}",
            _bearer(token),
        )
        assert r.status_code == 200
        assert [i["name"] for i in r.json()["items"]] == expected, sort_spec
    assert _one(files_app, "GET", "/api/v1/files?sort=bad", _bearer(token)).status_code == 400
    for bad_limit in ("0", "201", "abc", ""):
        assert (
            _one(
                files_app,
                "GET",
                f"/api/v1/files?limit={bad_limit}",
                _bearer(token),
            ).status_code
            == 400
        )

    # Cursor pagination: stable order, no duplicates, last page cursor=null.
    seen: list[str] = []
    cursor: str | None = None
    pages = 0
    while True:
        path = "/api/v1/files?sort=name&limit=2"
        if cursor is not None:
            path += f"&cursor={urllib.parse.quote(cursor)}"
        r = _one(files_app, "GET", path, _bearer(token))
        assert r.status_code == 200
        body = r.json()
        seen.extend(i["name"] for i in body["items"])
        pages += 1
        cursor = body["next_cursor"]
        if cursor is None:
            break
        assert pages < 10
    assert seen == sorted(f[0] for f in files)
    assert pages == 3

    r = _one(files_app, "GET", "/api/v1/files?sort=name&limit=2", _bearer(token))
    first_cursor = r.json()["next_cursor"]
    assert first_cursor
    assert (
        _one(
            files_app,
            "GET",
            f"/api/v1/files?sort=-name&limit=2&cursor={urllib.parse.quote(first_cursor)}",
            _bearer(token),
        ).status_code
        == 400
    )
    assert (
        _one(
            files_app,
            "GET",
            f"/api/v1/files?sort=name&limit=2&q=report&cursor={urllib.parse.quote(first_cursor)}",
            _bearer(token),
        ).status_code
        == 400
    )
    assert (
        _one(files_app, "GET", "/api/v1/files?cursor=not-base64!!!", _bearer(token)).status_code
        == 400
    )
    r = _one(files_app, "GET", "/api/v1/files?q=no-such-file", _bearer(token))
    assert r.status_code == 200 and r.json()["items"] == [] and r.json()["next_cursor"] is None


def test_file_metadata_auth_statuses_and_preview(
    files_app: object,
    sm: object,
    storage_root: Path,
    rw: psycopg.Connection,
    jwt_secret: str,
) -> None:
    owner = _user(rw)
    other = _user(rw)
    admin = _user(rw, role="admin")
    owner_token = _mint(jwt_secret, owner["id"])
    foreign_token = _mint(jwt_secret, other["id"])
    admin_token = _mint(jwt_secret, admin["id"], "admin")

    ready = _file(
        rw,
        sm,
        storage_root,
        owner["id"],
        "ready.pdf",
        scan_report={"format_key": "pdf"},
    )
    blocked = _file(
        rw,
        sm,
        storage_root,
        owner["id"],
        "blocked.pdf",
        scan_history_verified=False,
        scan_report={"format_key": "pdf"},
    )
    quarantined = _file(
        rw,
        sm,
        storage_root,
        owner["id"],
        "q.pdf",
        status="quarantined",
        scan_status="suspicious",
        infected_at=datetime.now(UTC),
    )
    trashed = _file(
        rw,
        sm,
        storage_root,
        owner["id"],
        "t.pdf",
        status="trashed",
        trashed_at=datetime.now(UTC),
    )
    deleted = _file(
        rw,
        sm,
        storage_root,
        owner["id"],
        "d.pdf",
        status="deleted",
        deleted_at=datetime.now(UTC),
    )
    staged = _file(
        rw, sm, storage_root, owner["id"], "s.pdf", status="staged", scan_status="pending"
    )
    _file(rw, sm, storage_root, other["id"], "foreign.pdf")
    events_before = _events_count(rw)
    audit_before = _audit_count(rw)

    r = _one(files_app, "GET", f"/api/v1/files/{ready['id']}", _bearer(owner_token))
    assert r.status_code == 200
    body = r.json()
    assert set(body) == {
        "id",
        "name",
        "size",
        "sha256",
        "mime_type",
        "status",
        "scan_status",
        "folder_id",
        "created_at",
        "origin_job_id",
        "preview_available",
    }
    assert body["id"] == ready["id"] and body["preview_available"] is True
    assert _state(rw, str(ready["id"])) == (
        "ready",
        "clean",
        True,
        None,
        None,
        {"format_key": "pdf"},
    )

    assert (
        _one(files_app, "GET", f"/api/v1/files/{blocked['id']}", _bearer(owner_token)).json()[
            "preview_available"
        ]
        is False
    )
    assert (
        _one(
            files_app, "GET", f"/api/v1/files/{quarantined['id']}", _bearer(owner_token)
        ).status_code
        == 200
    )
    assert (
        _one(files_app, "GET", f"/api/v1/files/{trashed['id']}", _bearer(owner_token)).status_code
        == 200
    )
    assert (
        _one(files_app, "GET", f"/api/v1/files/{deleted['id']}", _bearer(owner_token)).status_code
        == 410
    )
    assert (
        _one(files_app, "GET", f"/api/v1/files/{staged['id']}", _bearer(owner_token)).status_code
        == 404
    )
    assert (
        _one(files_app, "GET", f"/api/v1/files/{ready['id']}", _bearer(foreign_token)).status_code
        == 404
    )
    assert (
        _one(files_app, "GET", f"/api/v1/files/{ready['id']}", _bearer(admin_token)).status_code
        == 404
    )
    assert (
        _one(files_app, "GET", "/api/v1/files/not-a-uuid", _bearer(owner_token)).status_code == 400
    )
    assert _one(files_app, "GET", f"/api/v1/files/{uuid.uuid4()}").status_code == 401

    read_key = _api_key(rw, owner["id"], ["files:read"])
    wrong_key = _api_key(rw, owner["id"], ["jobs:read"])
    assert (
        _one(
            files_app,
            "GET",
            f"/api/v1/files/{ready['id']}",
            {"Authorization": f"ApiKey {read_key}"},
        ).status_code
        == 200
    )
    assert (
        _one(
            files_app,
            "GET",
            f"/api/v1/files/{ready['id']}",
            {"Authorization": f"ApiKey {wrong_key}"},
        ).status_code
        == 403
    )
    assert _events_count(rw) == events_before and _audit_count(rw) == audit_before


def test_download_full_head_headers_audit_and_ownership(
    files_app: object,
    sm: object,
    storage_root: Path,
    rw: psycopg.Connection,
    jwt_secret: str,
) -> None:
    owner = _user(rw)
    other = _user(rw)
    token = _mint(jwt_secret, owner["id"])
    other_token = _mint(jwt_secret, other["id"])
    payload = b"0123456789abcdef"
    item = _file(
        rw,
        sm,
        storage_root,
        owner["id"],
        "report.pdf",
        payload=payload,
        mime_type="application/pdf",
        with_object=True,
        scan_report={"format_key": "pdf"},
    )
    events_before = _events_count(rw)
    state_before = _state(rw, str(item["id"]))

    resp = _one(
        files_app,
        "GET",
        f"/api/v1/files/{item['id']}/download",
        {**_bearer(token), "User-Agent": "dp-test-agent", "X-Forwarded-For": "203.0.113.9"},
    )
    assert resp.status_code == 200
    assert resp.content == payload
    assert resp.headers["Content-Length"] == str(len(payload))
    assert resp.headers["Accept-Ranges"] == "bytes"
    assert resp.headers["ETag"] == f'"{item["sha"]}"'
    assert resp.headers["Content-Type"] == "application/pdf"
    assert resp.headers["X-Content-Type-Options"] == "nosniff"
    cd = resp.headers["Content-Disposition"]
    assert cd == "attachment; filename=\"report.pdf\"; filename*=UTF-8''report.pdf"
    assert _audit_count(rw) == 1
    audit = rw.execute(
        "SELECT actor_id, target_id, result, payload, ip, user_agent "
        "FROM audit_log WHERE action = 'file.download'"
    ).fetchone()
    assert audit is not None
    assert str(audit[0]) == owner["id"] and str(audit[1]) == str(item["id"])
    assert audit[2] == "success"
    assert audit[3]["file_id"] == str(item["id"])
    assert audit[3]["name"] == "report.pdf"
    assert audit[3]["range"] is None
    assert audit[3]["bytes_expected"] == len(payload)
    assert "payload" not in json.dumps(audit[3])
    assert str(audit[4]) == "203.0.113.9" and audit[5] == "dp-test-agent"
    assert _state(rw, str(item["id"])) == state_before

    # HEAD: same headers, empty body, no audit/slot side effects.
    head = _one(
        files_app,
        "HEAD",
        f"/api/v1/files/{item['id']}/download",
        _bearer(token),
    )
    assert head.status_code == 200
    assert head.content == b""
    assert head.headers["Content-Length"] == str(len(payload))
    assert head.headers["ETag"] == f'"{item["sha"]}"'
    assert _audit_count(rw) == 1
    # Range on HEAD is ignored (200 full headers).
    head_range = _one(
        files_app,
        "HEAD",
        f"/api/v1/files/{item['id']}/download",
        {**_bearer(token), "Range": "bytes=0-3"},
    )
    assert head_range.status_code == 200
    assert head_range.headers["Content-Length"] == str(len(payload))
    assert _audit_count(rw) == 1

    # Ownership/API key scope.
    for method, headers in (
        ("GET", _bearer(other_token)),
        ("HEAD", _bearer(other_token)),
        ("GET", {**_bearer(other_token), "Range": "bytes=0-1"}),
    ):
        r = _one(files_app, method, f"/api/v1/files/{item['id']}/download", headers)
        assert r.status_code == 404
    read_key = _api_key(rw, owner["id"], ["files:read"])
    wrong_key = _api_key(rw, owner["id"], ["jobs:write"])
    assert (
        _one(
            files_app,
            "GET",
            f"/api/v1/files/{item['id']}/download",
            {"Authorization": f"ApiKey {read_key}"},
        ).status_code
        == 200
    )
    assert (
        _one(
            files_app,
            "GET",
            f"/api/v1/files/{item['id']}/download",
            {"Authorization": f"ApiKey {wrong_key}"},
        ).status_code
        == 403
    )
    assert _events_count(rw) == events_before


def test_download_ranges_416_and_empty_file(
    files_app: object,
    sm: object,
    storage_root: Path,
    rw: psycopg.Connection,
    jwt_secret: str,
) -> None:
    owner = _user(rw)
    token = _mint(jwt_secret, owner["id"])
    payload = b"0123456789"
    item = _file(
        rw,
        sm,
        storage_root,
        owner["id"],
        "r.pdf",
        payload=payload,
        with_object=True,
    )
    etag = f'"{item["sha"]}"'
    cases = [
        ("bytes=0-3", 206, b"0123", "bytes 0-3/10"),
        ("bytes=4-", 206, b"456789", "bytes 4-9/10"),
        ("bytes=-3", 206, b"789", "bytes 7-9/10"),
        ("bytes=0-999", 206, b"0123456789", "bytes 0-9/10"),
        ("bytes=9-9", 206, b"9", "bytes 9-9/10"),
    ]
    for range_header, status, content, content_range in cases:
        r = _one(
            files_app,
            "GET",
            f"/api/v1/files/{item['id']}/download",
            {**_bearer(token), "Range": range_header},
        )
        assert r.status_code == status, range_header
        assert r.content == content
        assert r.headers["Content-Range"] == content_range
        assert r.headers["Content-Length"] == str(len(content))
        assert r.headers["ETag"] == etag
        assert "Content-Range" not in r.headers if status == 200 else True
    assert _audit_count(rw) == len(cases)
    audit_ranges = rw.execute(
        "SELECT payload FROM audit_log WHERE action = 'file.download' ORDER BY id"
    ).fetchall()
    assert [a[0]["range"] for a in audit_ranges] == [
        {"start": 0, "end": 3},
        {"start": 4, "end": 9},
        {"start": 7, "end": 9},
        {"start": 0, "end": 9},
        {"start": 9, "end": 9},
    ]
    audit_before = _audit_count(rw)
    for bad_range in (
        "bytes=0-1,2-3",
        "items=0-1",
        "bytes=10-",
        "bytes=5-2",
        "bytes=-0",
        "bytes=",
    ):
        r = _one(
            files_app,
            "GET",
            f"/api/v1/files/{item['id']}/download",
            {**_bearer(token), "Range": bad_range},
        )
        assert r.status_code == 416, bad_range
        assert r.json()["error"]["code"] == "range_not_satisfiable"
        assert r.json()["error"]["details"] == {"size": len(payload)}
        assert r.headers["Content-Range"] == "bytes */10"
        assert r.headers["Accept-Ranges"] == "bytes"
        assert _audit_count(rw) == audit_before

    empty = _file(
        rw,
        sm,
        storage_root,
        owner["id"],
        "empty.bin",
        payload=b"",
        mime_type="application/octet-stream",
        with_object=True,
    )
    r = _one(files_app, "GET", f"/api/v1/files/{empty['id']}/download", _bearer(token))
    assert r.status_code == 200 and r.content == b""
    assert r.headers["Content-Length"] == "0"
    r = _one(
        files_app,
        "GET",
        f"/api/v1/files/{empty['id']}/download",
        {**_bearer(token), "Range": "bytes=0-0"},
    )
    assert r.status_code == 416 and r.headers["Content-Range"] == "bytes */0"


def test_download_conditionals_if_range_if_none_match(
    files_app: object,
    sm: object,
    storage_root: Path,
    rw: psycopg.Connection,
    jwt_secret: str,
) -> None:
    owner = _user(rw)
    token = _mint(jwt_secret, owner["id"])
    item = _file(
        rw,
        sm,
        storage_root,
        owner["id"],
        "c.pdf",
        payload=b"0123456789",
        with_object=True,
    )
    etag = f'"{item["sha"]}"'
    url = f"/api/v1/files/{item['id']}/download"

    for header in (etag, f"W/{etag}", "*", f'"other", {etag}'):
        r = _one(files_app, "GET", url, {**_bearer(token), "If-None-Match": header})
        assert r.status_code == 304 and r.content == b""
        assert r.headers["ETag"] == etag
        r = _one(files_app, "HEAD", url, {**_bearer(token), "If-None-Match": header})
        assert r.status_code == 304
    assert _audit_count(rw) == 0

    r = _one(
        files_app,
        "GET",
        url,
        {**_bearer(token), "If-None-Match": '"other"', "Range": "bytes=0-2"},
    )
    assert r.status_code == 206 and r.content == b"012"
    assert _audit_count(rw) == 1

    r = _one(
        files_app,
        "GET",
        url,
        {**_bearer(token), "Range": "bytes=0-2", "If-Range": etag},
    )
    assert r.status_code == 206 and r.content == b"012"
    for if_range in ('"different"', f"W/{etag}", "Wed, 21 Oct 2015 07:28:00 GMT"):
        r = _one(
            files_app,
            "GET",
            url,
            {**_bearer(token), "Range": "bytes=0-2", "If-Range": if_range},
        )
        assert r.status_code == 200 and r.content == b"0123456789"

    # Conditional headers never bypass release gate or status checks.
    blocked = _file(
        rw,
        sm,
        storage_root,
        owner["id"],
        "blocked.pdf",
        scan_history_verified=False,
        payload=b"secret",
        with_object=True,
    )
    for headers in (
        {**_bearer(token), "If-None-Match": etag},
        {**_bearer(token), "Range": "bytes=0-1"},
        {**_bearer(token), "If-Range": etag, "Range": "bytes=0-1"},
    ):
        r = _one(files_app, "GET", f"/api/v1/files/{blocked['id']}/download", headers)
        assert r.status_code == 409 and r.json()["error"]["code"] == "release_blocked"
        r = _one(files_app, "HEAD", f"/api/v1/files/{blocked['id']}/download", headers)
        assert r.status_code == 409


def test_download_status_release_gate_and_no_storage_read(
    files_app: object,
    sm: object,
    storage_root: Path,
    rw: psycopg.Connection,
    jwt_secret: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = _user(rw)
    token = _mint(jwt_secret, owner["id"])
    infected = _file(
        rw,
        sm,
        storage_root,
        owner["id"],
        "infected.pdf",
        infected_at=datetime.now(UTC),
        with_object=True,
    )
    legacy = _file(
        rw,
        sm,
        storage_root,
        owner["id"],
        "legacy.pdf",
        scan_history_verified=False,
        with_object=True,
    )
    both = _file(
        rw,
        sm,
        storage_root,
        owner["id"],
        "both.pdf",
        infected_at=datetime.now(UTC),
        scan_history_verified=False,
        with_object=True,
    )
    quarantined = _file(
        rw,
        sm,
        storage_root,
        owner["id"],
        "q.pdf",
        status="quarantined",
        scan_status="infected",
        infected_at=datetime.now(UTC),
        with_object=True,
    )
    trashed = _file(
        rw,
        sm,
        storage_root,
        owner["id"],
        "t.pdf",
        status="trashed",
        trashed_at=datetime.now(UTC),
        with_object=True,
    )
    staged = _file(
        rw,
        sm,
        storage_root,
        owner["id"],
        "s.pdf",
        status="staged",
        scan_status="pending",
        with_object=True,
    )
    deleted = _file(
        rw,
        sm,
        storage_root,
        owner["id"],
        "d.pdf",
        status="deleted",
        deleted_at=datetime.now(UTC),
        with_object=True,
    )
    missing = _file(
        rw,
        sm,
        storage_root,
        owner["id"],
        "missing.pdf",
        with_object=False,
    )

    def _must_not_read(*args: object, **kwargs: object) -> object:
        raise AssertionError("storage must not be touched for a rejected download")

    monkeypatch.setattr(sm.store, "exists", _must_not_read)
    monkeypatch.setattr(sm.store, "open_range", _must_not_read)

    expectations = [
        (infected, 409, "release_blocked", {"reason": "ever_infected"}),
        (legacy, 409, "release_blocked", {"reason": "legacy_unverified"}),
        (both, 409, "release_blocked", {"reason": "ever_infected"}),
        (quarantined, 403, "scan_blocked", None),
        (trashed, 409, "conflict", None),
        (staged, 409, "conflict", None),
        (deleted, 410, "gone", None),
    ]
    for item, status, code, details in expectations:
        for method in ("GET", "HEAD"):
            for extra in ({}, {"Range": "bytes=0-1"}, {"If-None-Match": "*"}):
                r = _one(
                    files_app,
                    method,
                    f"/api/v1/files/{item['id']}/download",
                    {**_bearer(token), **extra},
                )
                assert r.status_code == status, (item["id"], method, extra)
                if method == "GET":
                    assert r.json()["error"]["code"] == code
                    if details is not None:
                        assert r.json()["error"]["details"] == details
                else:
                    assert r.content == b""
    assert _audit_count(rw) == 0

    # Once storage check is allowed again, missing ready object -> 410.
    monkeypatch.undo()
    r = _one(files_app, "GET", f"/api/v1/files/{missing['id']}/download", _bearer(token))
    assert r.status_code == 410 and r.json()["error"]["code"] == "gone"


def test_download_safe_filename_mime_and_active_content(
    files_app: object,
    sm: object,
    storage_root: Path,
    rw: psycopg.Connection,
    jwt_secret: str,
) -> None:
    owner = _user(rw)
    token = _mint(jwt_secret, owner["id"])
    name = 'отчёт "x"\n\r.html'
    item = _file(
        rw,
        sm,
        storage_root,
        owner["id"],
        name,
        mime_type="text/html",
        payload=b"<html><script>alert(1)</script></html>",
        with_object=True,
        scan_report={"format_key": "html"},
    )
    r = _one(files_app, "GET", f"/api/v1/files/{item['id']}/download", _bearer(token))
    assert r.status_code == 200
    assert r.headers["Content-Type"] == "text/html"
    assert r.headers["X-Content-Type-Options"] == "nosniff"
    cd = r.headers["Content-Disposition"]
    assert cd.startswith('attachment; filename="')
    assert "\r" not in cd and "\n" not in cd
    suffix = cd.split("filename*=UTF-8''", 1)[1]
    assert urllib.parse.unquote(suffix) == name
    fallback = cd.split('filename="', 1)[1].split('"', 1)[0]
    assert fallback.isascii() and "\r" not in fallback and "\n" not in fallback
    assert name not in r.headers.get("Content-Type", "")
    assert _audit_count(rw) == 1


def test_preview_available_requires_ready_release_allowed_and_previewable(
    files_app: object,
    sm: object,
    storage_root: Path,
    rw: psycopg.Connection,
    jwt_secret: str,
) -> None:
    owner = _user(rw)
    admin = _user(rw, role="admin")
    owner_token = _mint(jwt_secret, owner["id"], "user")
    admin_token = _mint(jwt_secret, admin["id"], "admin")
    ready = _file(
        rw,
        sm,
        storage_root,
        owner["id"],
        "ready-preview.pdf",
        mime_type="application/pdf",
        scan_report={"format_key": "pdf"},
    )
    trashed = _file(
        rw,
        sm,
        storage_root,
        owner["id"],
        "trashed-preview.pdf",
        status="trashed",
        trashed_at=datetime.now(UTC),
        mime_type="application/pdf",
        scan_report={"format_key": "pdf"},
    )
    quarantined = _file(
        rw,
        sm,
        storage_root,
        owner["id"],
        "quarantined-preview.pdf",
        status="quarantined",
        scan_status="clean",
        mime_type="application/pdf",
        scan_report={"format_key": "pdf"},
    )
    infected = _file(
        rw,
        sm,
        storage_root,
        owner["id"],
        "infected-preview.pdf",
        infected_at=datetime.now(UTC),
        mime_type="application/pdf",
        scan_report={"format_key": "pdf"},
    )
    unverified = _file(
        rw,
        sm,
        storage_root,
        owner["id"],
        "unverified-preview.pdf",
        scan_history_verified=False,
        mime_type="application/pdf",
        scan_report={"format_key": "pdf"},
    )
    unsupported = _file(
        rw,
        sm,
        storage_root,
        owner["id"],
        "unsupported-preview.zip",
        mime_type="application/zip",
        scan_report={"format_key": "zip"},
    )
    admin_ready = _file(
        rw,
        sm,
        storage_root,
        admin["id"],
        "admin-ready.pdf",
        mime_type="application/pdf",
        scan_report={"format_key": "pdf"},
    )

    expectations = {
        ready["id"]: True,
        trashed["id"]: False,
        quarantined["id"]: False,
        infected["id"]: False,
        unverified["id"]: False,
        unsupported["id"]: False,
    }
    for file_id, expected in expectations.items():
        r = _one(files_app, "GET", f"/api/v1/files/{file_id}", _bearer(owner_token))
        assert r.status_code == 200, file_id
        assert r.json()["preview_available"] is expected, file_id

    r = _one(files_app, "GET", "/api/v1/files", _bearer(owner_token))
    listed = {item["id"]: item["preview_available"] for item in r.json()["items"]}
    assert listed == {
        ready["id"]: True,
        infected["id"]: False,
        unverified["id"]: False,
        unsupported["id"]: False,
    }
    r = _one(files_app, "GET", "/api/v1/files?status=trashed", _bearer(owner_token))
    assert {i["id"]: i["preview_available"] for i in r.json()["items"]} == {trashed["id"]: False}
    r = _one(
        files_app,
        "GET",
        "/api/v1/files?status=quarantined",
        _bearer(admin_token),
    )
    assert {i["id"]: i["preview_available"] for i in r.json()["items"]} == {}
    r = _one(
        files_app,
        "GET",
        f"/api/v1/files/{quarantined['id']}",
        _bearer(admin_token),
    )
    assert r.status_code == 404  # foreign metadata for admin (owner-only)
    r = _one(
        files_app,
        "GET",
        f"/api/v1/files/{admin_ready['id']}",
        _bearer(admin_token),
    )
    assert r.status_code == 200 and r.json()["preview_available"] is True


def test_download_redis_limiter_slots_and_fail_open(
    files_app: object,
    sm: object,
    storage_root: Path,
    rw: psycopg.Connection,
    jwt_secret: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = _user(rw)
    other = _user(rw)
    token = _mint(jwt_secret, owner["id"])
    other_token = _mint(jwt_secret, other["id"])
    item = _file(
        rw,
        sm,
        storage_root,
        owner["id"],
        "limit.pdf",
        payload=b"0123456789",
        with_object=True,
    )
    blocked = _file(
        rw,
        sm,
        storage_root,
        owner["id"],
        "blocked.pdf",
        scan_history_verified=False,
        with_object=True,
    )
    host = os.environ.get("DP_REDIS_HOST", "redis")
    port = int(os.environ.get("DP_REDIS_PORT", "6379"))
    password = Path("/run/secrets/redis_password").read_text().strip()
    client = SyncRedis(
        host=host,
        port=port,
        password=password,
        decode_responses=True,
        socket_timeout=2.0,
        socket_connect_timeout=2.0,
    )
    key = f"dl:{owner['id']}"
    try:
        client.delete(key)
        limiter = DownloadLimiter(client)
        files_app.state.download_limiter = limiter  # type: ignore[attr-defined]
        leases = [limiter.acquire(owner["id"], 4) for _ in range(4)]
        with pytest.raises(DownloadLimitExceeded) as exc:
            limiter.acquire(owner["id"], 4)
        assert exc.value.limit == 4 and exc.value.retry_after >= 1

        url = f"/api/v1/files/{item['id']}/download"
        r = _one(files_app, "GET", url, _bearer(token))
        assert r.status_code == 429
        assert r.json()["error"]["code"] == "rate_limited"
        assert int(r.headers["Retry-After"]) >= 1
        assert r.headers["X-RateLimit-Limit"] == "4"
        assert r.headers["X-RateLimit-Remaining"] == "0"
        assert _audit_count(rw) == 0

        # Other users are independent; HEAD/blocked/304 do not need a slot.
        assert _one(files_app, "GET", url, _bearer(other_token)).status_code == 404
        assert _one(files_app, "HEAD", url, _bearer(token)).status_code == 200
        assert (
            _one(
                files_app,
                "GET",
                f"/api/v1/files/{blocked['id']}/download",
                _bearer(token),
            ).status_code
            == 409
        )
        assert (
            _one(files_app, "GET", url, {**_bearer(token), "If-None-Match": "*"}).status_code == 304
        )
        assert _audit_count(rw) == 0

        leases[0].release()
        r = _one(files_app, "GET", url, _bearer(token))
        assert r.status_code == 200 and r.content == b"0123456789"
        assert _audit_count(rw) == 1
        assert int(client.zcard(key)) == 3  # slot released after the stream
        for lease in leases[1:]:
            lease.release()
        assert int(client.zcard(key)) == 0

        # Setting changes the cap globally.
        rw.execute(
            "INSERT INTO settings (key, value) VALUES "
            "('rate_limit.download_concurrent', '1'::jsonb) "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value"
        )
        one = limiter.acquire(owner["id"], 1)
        assert _one(files_app, "GET", url, _bearer(token)).status_code == 429
        one.release()

        # Redis outage: fail-open with warning; download is still authorized/audited.
        bad_client = SyncRedis(
            host="127.0.0.1",
            port=1,
            decode_responses=True,
            socket_timeout=0.05,
            socket_connect_timeout=0.05,
        )
        files_app.state.download_limiter = DownloadLimiter(bad_client)  # type: ignore[attr-defined]
        r = _one(files_app, "GET", url, _bearer(token))
        assert r.status_code == 200 and r.content == b"0123456789"
        assert _audit_count(rw) == 2
        bad_client.close()
    finally:
        client.delete(key)
        client.close()
        monkeypatch.undo()
