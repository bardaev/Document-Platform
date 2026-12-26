"""Files mutation API on real PostgreSQL 17 + real storage (Stage 5.4.2)."""

from __future__ import annotations

import asyncio
import hashlib
import threading
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import psycopg
import pytest
from sqlalchemy.exc import SQLAlchemyError

from app.auth.models import User
from app.auth.service import JwtKeyring, Principal, mint_access_token
from app.core.config import get_settings
from app.core.db import create_sync_engine_from_settings, sync_session_factory
from app.files.schemas import FileUpdateRequest
from app.files.service import (
    FilesError,
    patch_owned_file,
    purge_owned_file,
    restore_owned_file,
    trash_owned_file,
)
from app.main import create_app
from app.storage.paths import object_relpath

from .test_auth_api import _client

PASSWORD_HASH = "$argon2id$v=19$m=65536,t=3,p=4$c2FsdA$hash"
_UNSET = object()


@pytest.fixture(scope="session")
def jwt_secret() -> str:
    return Path("/run/secrets/jwt_secret").read_text().strip()


@pytest.fixture
def mutations_app(storage_root: Path, sm: object, jwt_secret: str) -> Iterator[object]:
    settings = get_settings()
    application = create_app(settings)
    engine = create_sync_engine_from_settings(settings)
    application.state.sync_session_factory = sync_session_factory(engine)
    application.state.storage_manager = sm
    application.state.jwt_keyring = JwtKeyring(
        current_kid=settings.jwt_kid, current_secret=jwt_secret
    )
    application.state.settings = settings
    application.state.download_limiter_checked = True
    yield application
    client = getattr(application.state, "sync_redis_client", None)
    if client is not None:
        client.close()
    engine.dispose()


def _user(rw: psycopg.Connection, *, role: str = "user") -> dict[str, str]:
    user_id = str(uuid.uuid4())
    username = f"mut-{uuid.uuid4().hex[:10]}"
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


def _request(
    app: object,
    method: str,
    path: str,
    *,
    token: str | None = None,
    json_body: Any = _UNSET,
    content: bytes | None = None,
) -> httpx.Response:
    headers = _bearer(token) if token else {}

    async def scenario() -> httpx.Response:
        async with _client(app) as client:
            if content is not None:
                return await client.request(
                    method,
                    path,
                    headers={**headers, "Content-Type": "application/json"},
                    content=content,
                )
            if json_body is not _UNSET:
                return await client.request(method, path, headers=headers, json=json_body)
            return await client.request(method, path, headers=headers)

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
    *,
    ref_count: int = 1,
) -> tuple[str, str, int, str]:
    sha = hashlib.sha256(payload).hexdigest()
    source = storage_root / "staging" / "uploads" / f"src-{uuid.uuid4().hex}"
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_bytes(payload)
    sm.store.seal_from(source, sha, len(payload))  # type: ignore[attr-defined]
    source.unlink(missing_ok=True)
    object_id = str(uuid.uuid4())
    rw.execute(
        "INSERT INTO objects (id, sha256, size, storage_path, ref_count) "
        "VALUES (%s, %s, %s, %s, %s)",
        (object_id, sha, len(payload), object_relpath(sha), ref_count),
    )
    return object_id, sha, len(payload), object_relpath(sha)


def _file(
    rw: psycopg.Connection,
    sm: object,
    storage_root: Path,
    owner_id: str,
    name: str,
    *,
    status: str = "ready",
    folder_id: str | None = None,
    payload: bytes | None = None,
    with_object: bool = True,
    object_id: str | None = None,
    ref_count: int = 1,
    infected_at: datetime | None = None,
    scan_history_verified: bool = True,
    scan_status: str = "clean",
    trashed_at: datetime | None = None,
    deleted_at: datetime | None = None,
    trash_batch_id: str | None = None,
    mime_type: str = "application/pdf",
    origin_job_id: str | None = None,
    created_at: datetime | None = None,
    updated_at: datetime | None = None,
) -> dict[str, Any]:
    raw = payload if payload is not None else f"payload-{uuid.uuid4().hex}".encode()
    sha = hashlib.sha256(raw).hexdigest()
    size = len(raw)
    relpath: str | None = None
    if object_id is None and with_object:
        object_id, sha, size, relpath = _object(rw, sm, storage_root, raw, ref_count=ref_count)
    file_id = str(uuid.uuid4())
    if status == "trashed" and trash_batch_id is None:
        trash_batch_id = str(uuid.uuid4())
        rw.execute(
            "INSERT INTO trash_batches (id, owner_id, root_type, root_id, actor_id, created_at) "
            "VALUES (%s, %s, 'file', %s, NULL, COALESCE(%s, now()))",
            (trash_batch_id, owner_id, file_id, trashed_at),
        )
    rw.execute(
        "INSERT INTO files (id, owner_id, folder_id, object_id, trash_batch_id, name, size, "
        "sha256, mime_type, declared_ext, status, scan_status, scan_report, source, infected_at, "
        "scan_history_verified, origin_job_id, created_at, updated_at, trashed_at, deleted_at) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'pdf', %s, %s, NULL, 'upload', %s, %s, "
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
            infected_at,
            scan_history_verified,
            origin_job_id,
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
        "object_id": object_id,
        "payload": raw,
        "relpath": relpath,
        "trash_batch_id": trash_batch_id,
    }


def _state(rw: psycopg.Connection, file_id: str) -> tuple[Any, ...]:
    row = rw.execute(
        "SELECT status, name, folder_id, object_id, sha256, size, mime_type, declared_ext, "
        "trashed_at, deleted_at, trash_batch_id, infected_at, scan_history_verified, "
        "scan_status, origin_job_id, updated_at "
        "FROM files WHERE id = %s",
        (file_id,),
    ).fetchone()
    assert row is not None
    return tuple(row)


def _events(
    rw: psycopg.Connection,
    *,
    type: str | None = None,
    aggregate_id: str | None = None,
) -> list[tuple[Any, ...]]:
    clauses: list[str] = []
    params: list[Any] = []
    if type is not None:
        clauses.append("type = %s")
        params.append(type)
    if aggregate_id is not None:
        clauses.append("aggregate_id = %s")
        params.append(aggregate_id)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    return rw.execute(
        "SELECT type, aggregate_id, user_id, payload FROM events" + where + " ORDER BY seq",
        tuple(params),
    ).fetchall()


def _audit(rw: psycopg.Connection, action: str | None = None) -> list[tuple[Any, ...]]:
    if action is None:
        return rw.execute(
            "SELECT action, actor_id, target_id, result, payload FROM audit_log ORDER BY id"
        ).fetchall()
    return rw.execute(
        "SELECT action, actor_id, target_id, result, payload FROM audit_log "
        "WHERE action = %s ORDER BY id",
        (action,),
    ).fetchall()


def _ref_count(rw: psycopg.Connection, object_id: str) -> int:
    row = rw.execute("SELECT ref_count FROM objects WHERE id = %s", (object_id,)).fetchone()
    assert row is not None
    return int(row[0])


def _assert_no_events_audit(rw: psycopg.Connection, events_before: int, audit_before: int) -> None:
    assert len(_events(rw)) == events_before
    assert len(_audit(rw)) == audit_before


def test_patch_rename_move_rename_move_root_and_noop(
    mutations_app: object,
    sm: object,
    storage_root: Path,
    rw: psycopg.Connection,
    jwt_secret: str,
) -> None:
    owner = _user(rw)
    token = _mint(jwt_secret, owner["id"])
    folder_a = _folder(rw, owner["id"], "A")
    folder_b = _folder(rw, owner["id"], "B")
    folder_c = _folder(rw, owner["id"], "C")
    item = _file(rw, sm, storage_root, owner["id"], "report.pdf", folder_id=folder_a)

    resp = _request(
        mutations_app,
        "PATCH",
        f"/api/v1/files/{item['id']}",
        token=token,
        json_body={"name": "  renamed report.pdf  "},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["name"] == "renamed report.pdf" and body["folder_id"] == folder_a
    assert _state(rw, str(item["id"]))[1] == "renamed report.pdf"
    assert _ref_count(rw, str(item["object_id"])) == 1
    events = _events(rw, type="file.updated")
    assert len(events) == 1 and events[0][3] == {
        "changed_fields": ["name"],
        "name": "renamed report.pdf",
    }
    audits = _audit(rw, "file.rename")
    assert len(audits) == 1
    assert audits[0][1] == uuid.UUID(owner["id"]) and audits[0][2] == uuid.UUID(str(item["id"]))
    assert audits[0][4]["name"] == "renamed report.pdf"

    resp = _request(
        mutations_app,
        "PATCH",
        f"/api/v1/files/{item['id']}",
        token=token,
        json_body={"folder_id": folder_b},
    )
    assert resp.status_code == 200
    assert resp.json()["folder_id"] == folder_b
    assert _state(rw, str(item["id"]))[1] == "renamed report.pdf"
    assert _events(rw, type="file.moved")[0][3] == {
        "changed_fields": ["folder_id"],
        "folder_id": folder_b,
    }
    assert len(_audit(rw, "file.move")) == 1

    resp = _request(
        mutations_app,
        "PATCH",
        f"/api/v1/files/{item['id']}",
        token=token,
        json_body={"name": "both.pdf", "folder_id": folder_c},
    )
    assert resp.status_code == 200
    assert resp.json()["name"] == "both.pdf" and resp.json()["folder_id"] == folder_c
    assert len(_events(rw, type="file.updated")) == 2
    assert len(_events(rw, type="file.moved")) == 2
    assert len(_audit(rw, "file.rename")) == 2
    assert len(_audit(rw, "file.move")) == 2

    resp = _request(
        mutations_app,
        "PATCH",
        f"/api/v1/files/{item['id']}",
        token=token,
        json_body={"folder_id": None},
    )
    assert resp.status_code == 200
    assert resp.json()["folder_id"] is None
    assert _events(rw, type="file.moved")[-1][3] == {
        "changed_fields": ["folder_id"],
        "folder_id": None,
    }

    before = _state(rw, str(item["id"]))
    events_before = len(_events(rw))
    audit_before = len(_audit(rw))
    resp = _request(
        mutations_app,
        "PATCH",
        f"/api/v1/files/{item['id']}",
        token=token,
        json_body={"name": "both.pdf", "folder_id": None},
    )
    assert resp.status_code == 200
    assert _state(rw, str(item["id"])) == before
    assert len(_events(rw)) == events_before and len(_audit(rw)) == audit_before


def test_patch_validation_mass_assignment_and_name_conflicts(
    mutations_app: object,
    sm: object,
    storage_root: Path,
    rw: psycopg.Connection,
    jwt_secret: str,
) -> None:
    owner = _user(rw)
    other = _user(rw)
    token = _mint(jwt_secret, owner["id"])
    folder = _folder(rw, owner["id"], "active")
    trashed_folder = _folder(rw, owner["id"], "trashed", trashed_at=datetime.now(UTC))
    foreign_folder = _folder(rw, other["id"], "foreign")
    first = _file(rw, sm, storage_root, owner["id"], "first.pdf")
    second = _file(rw, sm, storage_root, owner["id"], "second.pdf")
    trashed = _file(
        rw,
        sm,
        storage_root,
        owner["id"],
        "taken-by-trash.pdf",
        status="trashed",
        trashed_at=datetime.now(UTC),
    )
    events_before, audit_before = len(_events(rw)), len(_audit(rw))

    bad_bodies = [
        {},
        {"status": "deleted"},
        {"name": "ok.pdf", "owner_id": str(uuid.uuid4())},
        {"name": None},
        {"name": 123},
        {"name": "..."},
        {"name": "x" * 256},
        {"folder_id": "not-a-uuid"},
        {"name": "ok.pdf", "folder_id": "not-a-uuid"},
    ]
    for body in bad_bodies:
        resp = _request(
            mutations_app,
            "PATCH",
            f"/api/v1/files/{first['id']}",
            token=token,
            json_body=body,
        )
        assert resp.status_code == 400, body
        assert resp.json()["error"]["code"] == "validation_error", body
    raw = _request(
        mutations_app,
        "PATCH",
        f"/api/v1/files/{first['id']}",
        token=token,
        content=b"not-json",
    )
    assert raw.status_code == 400 and raw.json()["error"]["code"] == "validation_error"

    resp = _request(
        mutations_app,
        "PATCH",
        f"/api/v1/files/{second['id']}",
        token=token,
        json_body={"name": "first.pdf"},
    )
    assert resp.status_code == 409 and resp.json()["error"]["code"] == "name_conflict"
    assert _state(rw, str(second["id"]))[1] == "second.pdf"

    # Deleted/trashed names do not reserve the ready namespace.
    resp = _request(
        mutations_app,
        "PATCH",
        f"/api/v1/files/{first['id']}",
        token=token,
        json_body={"name": "taken-by-trash.pdf"},
    )
    assert resp.status_code == 200 and resp.json()["name"] == "taken-by-trash.pdf"
    assert _state(rw, str(trashed["id"]))[0] == "trashed"

    # Move to an active folder and conflict inside that folder.
    third = _file(rw, sm, storage_root, owner["id"], "third.pdf", folder_id=folder)
    resp = _request(
        mutations_app,
        "PATCH",
        f"/api/v1/files/{second['id']}",
        token=token,
        json_body={"folder_id": folder, "name": "third.pdf"},
    )
    assert resp.status_code == 409 and resp.json()["error"]["code"] == "name_conflict"
    assert _state(rw, str(second["id"]))[0] == "ready"

    # Target folder unavailable/foreign -> 404; file unchanged.
    for target in (trashed_folder, foreign_folder, str(uuid.uuid4())):
        resp = _request(
            mutations_app,
            "PATCH",
            f"/api/v1/files/{third['id']}",
            token=token,
            json_body={"folder_id": target},
        )
        assert resp.status_code == 404 and resp.json()["error"]["code"] == "not_found"
    # Failed validation/conflict/mass-assignment/404 do not emit audit/outbox.
    new_events = len(_events(rw)) - events_before
    new_audit = len(_audit(rw)) - audit_before
    # The only successful patch was the rename of first.pdf.
    assert new_events == 1 and new_audit == 1
    assert len(_events(rw, type="file.updated")) == 1
    assert len(_audit(rw, "file.rename")) == 1


def test_mutations_owner_only_idor_and_admin_no_cross_owner(
    mutations_app: object,
    sm: object,
    storage_root: Path,
    rw: psycopg.Connection,
    jwt_secret: str,
) -> None:
    owner = _user(rw)
    other = _user(rw)
    admin = _user(rw, role="admin")
    other_token = _mint(jwt_secret, other["id"])
    admin_token = _mint(jwt_secret, admin["id"], "admin")
    ready = _file(rw, sm, storage_root, owner["id"], "owner-ready.pdf")
    trashed = _file(
        rw,
        sm,
        storage_root,
        owner["id"],
        "owner-trashed.pdf",
        status="trashed",
        trashed_at=datetime.now(UTC),
    )
    before_ready = _state(rw, str(ready["id"]))
    before_trashed = _state(rw, str(trashed["id"]))
    events_before, audit_before = len(_events(rw)), len(_audit(rw))

    for token in (other_token, admin_token):
        checks = [
            ("PATCH", f"/api/v1/files/{ready['id']}", {"name": "hijacked.pdf"}),
            ("POST", f"/api/v1/files/{ready['id']}/trash", _UNSET),
            ("POST", f"/api/v1/files/{trashed['id']}/restore", _UNSET),
            ("DELETE", f"/api/v1/files/{trashed['id']}", _UNSET),
        ]
        for method, path, body in checks:
            resp = _request(
                mutations_app,
                method,
                path,
                token=token,
                json_body=body,
            )
            assert resp.status_code == 404, (method, path)
            assert resp.json()["error"]["code"] == "not_found", (method, path)
    assert _state(rw, str(ready["id"])) == before_ready
    assert _state(rw, str(trashed["id"])) == before_trashed
    _assert_no_events_audit(rw, events_before, audit_before)

    # Admin may still mutate own files (owner scope, not role denial).
    admin_file = _file(rw, sm, storage_root, admin["id"], "admin-own.pdf")
    resp = _request(
        mutations_app,
        "PATCH",
        f"/api/v1/files/{admin_file['id']}",
        token=admin_token,
        json_body={"name": "admin-renamed.pdf"},
    )
    assert resp.status_code == 200 and resp.json()["name"] == "admin-renamed.pdf"
    resp = _request(
        mutations_app, "POST", f"/api/v1/files/{admin_file['id']}/trash", token=admin_token
    )
    assert resp.status_code == 200 and resp.json()["status"] == "trashed"
    resp = _request(
        mutations_app, "POST", f"/api/v1/files/{admin_file['id']}/restore", token=admin_token
    )
    assert resp.status_code == 200 and resp.json()["status"] == "ready"
    resp = _request(
        mutations_app, "POST", f"/api/v1/files/{admin_file['id']}/trash", token=admin_token
    )
    assert resp.status_code == 200
    resp = _request(mutations_app, "DELETE", f"/api/v1/files/{admin_file['id']}", token=admin_token)
    assert resp.status_code == 204


def test_trash_batch_provenance_idempotence_and_status_matrix(
    mutations_app: object,
    sm: object,
    storage_root: Path,
    rw: psycopg.Connection,
    jwt_secret: str,
) -> None:
    owner = _user(rw)
    token = _mint(jwt_secret, owner["id"])
    ready = _file(rw, sm, storage_root, owner["id"], "ready.pdf")
    before_ready = _state(rw, str(ready["id"]))
    events_before, audit_before = len(_events(rw)), len(_audit(rw))

    resp = _request(mutations_app, "POST", f"/api/v1/files/{ready['id']}/trash", token=token)
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "trashed" and body["preview_available"] is False
    row = rw.execute(
        "SELECT status, trashed_at, trash_batch_id, object_id, infected_at, scan_history_verified "
        "FROM files WHERE id = %s",
        (ready["id"],),
    ).fetchone()
    assert row is not None
    assert row[0] == "trashed" and row[1] is not None and row[2] is not None
    assert str(row[3]) == str(ready["object_id"])
    assert row[4] == before_ready[11] and row[5] == before_ready[12]
    assert _ref_count(rw, str(ready["object_id"])) == 1
    batch = rw.execute(
        "SELECT owner_id, root_type, root_id, actor_id, created_at "
        "FROM trash_batches WHERE id = %s",
        (str(row[2]),),
    ).fetchone()
    assert batch is not None
    assert str(batch[0]) == owner["id"] and batch[1] == "file"
    assert str(batch[2]) == str(ready["id"])
    assert str(batch[3]) == owner["id"] and batch[4] is not None
    event = _events(rw, type="file.trashed")[-1]
    assert event[3] == {
        "name": "ready.pdf",
        "folder_id": None,
        "trash_batch_id": str(row[2]),
        "root_id": str(ready["id"]),
    }
    assert len(_events(rw, type="file.trashed")) == 1
    assert len(_audit(rw, "file.trash")) == 1
    assert _audit(rw, "file.trash")[-1][4]["trash_batch_id"] == str(row[2])

    before_repeat = _state(rw, str(ready["id"]))
    events_after_trash = len(_events(rw))
    audit_after_trash = len(_audit(rw))
    resp = _request(mutations_app, "POST", f"/api/v1/files/{ready['id']}/trash", token=token)
    assert resp.status_code == 200 and resp.json()["status"] == "trashed"
    assert _state(rw, str(ready["id"])) == before_repeat
    assert len(_events(rw)) == events_after_trash
    assert len(_audit(rw)) == audit_after_trash

    quarantined = _file(
        rw,
        sm,
        storage_root,
        owner["id"],
        "q.pdf",
        status="quarantined",
        with_object=False,
        scan_status="suspicious",
    )
    staged = _file(
        rw,
        sm,
        storage_root,
        owner["id"],
        "s.pdf",
        status="staged",
        with_object=False,
        scan_status="pending",
    )
    deleted = _file(
        rw,
        sm,
        storage_root,
        owner["id"],
        "d.pdf",
        status="deleted",
        with_object=False,
        deleted_at=datetime.now(UTC),
    )
    before_other = {
        item["id"]: _state(rw, str(item["id"])) for item in (quarantined, staged, deleted)
    }
    events_before_failures = len(_events(rw))
    audit_before_failures = len(_audit(rw))
    for item in (quarantined, staged):
        resp = _request(mutations_app, "POST", f"/api/v1/files/{item['id']}/trash", token=token)
        assert resp.status_code == 409 and resp.json()["error"]["code"] == "conflict"
        assert _state(rw, str(item["id"])) == before_other[item["id"]]
    resp = _request(mutations_app, "POST", f"/api/v1/files/{deleted['id']}/trash", token=token)
    assert resp.status_code == 410 and resp.json()["error"]["code"] == "gone"
    assert _state(rw, str(deleted["id"])) == before_other[deleted["id"]]
    assert len(_events(rw)) == events_before_failures
    assert len(_audit(rw)) == audit_before_failures
    assert events_before == 0 and audit_before == 0


def test_restore_success_idempotence_parent_object_and_name_conflict(
    mutations_app: object,
    sm: object,
    storage_root: Path,
    rw: psycopg.Connection,
    jwt_secret: str,
) -> None:
    owner = _user(rw)
    token = _mint(jwt_secret, owner["id"])
    folder = _folder(rw, owner["id"], "active-parent")
    item = _file(rw, sm, storage_root, owner["id"], "restore.pdf", folder_id=folder)
    trashed = _request(mutations_app, "POST", f"/api/v1/files/{item['id']}/trash", token=token)
    assert trashed.status_code == 200
    trashed_row = rw.execute(
        "SELECT trash_batch_id, trashed_at FROM files WHERE id = %s", (item["id"],)
    ).fetchone()
    assert trashed_row is not None
    batch_id = str(trashed_row[0])

    resp = _request(mutations_app, "POST", f"/api/v1/files/{item['id']}/restore", token=token)
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ready" and body["folder_id"] == folder
    row = rw.execute(
        "SELECT status, trashed_at, trash_batch_id, object_id, infected_at, scan_history_verified "
        "FROM files WHERE id = %s",
        (item["id"],),
    ).fetchone()
    assert row is not None
    assert row[0] == "ready" and row[1] is None and row[2] is None
    assert str(row[3]) == str(item["object_id"])
    assert row[4] is None and row[5] is True
    assert _ref_count(rw, str(item["object_id"])) == 1
    assert _events(rw, type="file.restored")[-1][3] == {
        "folder_id": folder,
        "trash_batch_id": batch_id,
    }
    assert len(_events(rw, type="file.restored")) == 1
    assert len(_audit(rw, "file.restore")) == 1
    assert _audit(rw, "file.restore")[-1][4]["trash_batch_id"] == batch_id

    before_repeat = _state(rw, str(item["id"]))
    events_after_restore = len(_events(rw))
    audit_after_restore = len(_audit(rw))
    resp = _request(mutations_app, "POST", f"/api/v1/files/{item['id']}/restore", token=token)
    assert resp.status_code == 200 and resp.json()["status"] == "ready"
    assert _state(rw, str(item["id"])) == before_repeat
    assert len(_events(rw)) == events_after_restore
    assert len(_audit(rw)) == audit_after_restore

    # Already-ready blocked file: restore is an idempotent no-op, markers stay.
    blocked_ready = _file(
        rw,
        sm,
        storage_root,
        owner["id"],
        "blocked-ready.pdf",
        scan_history_verified=False,
        infected_at=datetime.now(UTC),
    )
    before_blocked_ready = _state(rw, str(blocked_ready["id"]))
    events_snapshot, audit_snapshot = len(_events(rw)), len(_audit(rw))
    resp = _request(
        mutations_app,
        "POST",
        f"/api/v1/files/{blocked_ready['id']}/restore",
        token=token,
    )
    assert resp.status_code == 200 and resp.json()["status"] == "ready"
    assert _state(rw, str(blocked_ready["id"])) == before_blocked_ready
    assert len(_events(rw)) == events_snapshot and len(_audit(rw)) == audit_snapshot

    # Deleted restore -> 410; quarantined/staged restore -> 409.
    deleted = _file(
        rw,
        sm,
        storage_root,
        owner["id"],
        "deleted.pdf",
        status="deleted",
        with_object=False,
        deleted_at=datetime.now(UTC),
    )
    quarantined = _file(
        rw,
        sm,
        storage_root,
        owner["id"],
        "q.pdf",
        status="quarantined",
        with_object=False,
    )
    staged = _file(
        rw,
        sm,
        storage_root,
        owner["id"],
        "s.pdf",
        status="staged",
        with_object=False,
    )
    resp = _request(mutations_app, "POST", f"/api/v1/files/{deleted['id']}/restore", token=token)
    assert resp.status_code == 410 and resp.json()["error"]["code"] == "gone"
    for item2 in (quarantined, staged):
        resp = _request(mutations_app, "POST", f"/api/v1/files/{item2['id']}/restore", token=token)
        assert resp.status_code == 409 and resp.json()["error"]["code"] == "conflict"

    # Trashed parent -> 409 conflict reason parent_trashed; unchanged.
    trashed_parent = _folder(rw, owner["id"], "trashed-parent", trashed_at=datetime.now(UTC))
    in_trashed = _file(
        rw,
        sm,
        storage_root,
        owner["id"],
        "child.pdf",
        status="trashed",
        folder_id=trashed_parent,
        trashed_at=datetime.now(UTC),
    )
    before_parent = _state(rw, str(in_trashed["id"]))
    events_snapshot, audit_snapshot = len(_events(rw)), len(_audit(rw))
    resp = _request(mutations_app, "POST", f"/api/v1/files/{in_trashed['id']}/restore", token=token)
    assert resp.status_code == 409 and resp.json()["error"]["code"] == "conflict"
    assert resp.json()["error"]["details"] == {"reason": "parent_trashed"}
    assert _state(rw, str(in_trashed["id"])) == before_parent
    assert len(_events(rw)) == events_snapshot and len(_audit(rw)) == audit_snapshot

    # Object row missing (object_id NULL) -> 410 gone; unchanged.
    no_object = _file(
        rw,
        sm,
        storage_root,
        owner["id"],
        "no-object.pdf",
        status="trashed",
        with_object=False,
        trashed_at=datetime.now(UTC),
    )
    before_no_object = _state(rw, str(no_object["id"]))
    events_snapshot, audit_snapshot = len(_events(rw)), len(_audit(rw))
    resp = _request(mutations_app, "POST", f"/api/v1/files/{no_object['id']}/restore", token=token)
    assert resp.status_code == 410 and resp.json()["error"]["code"] == "gone"
    assert _state(rw, str(no_object["id"])) == before_no_object
    assert len(_events(rw)) == events_snapshot and len(_audit(rw)) == audit_snapshot

    # Physical object missing -> 410 gone; unchanged.
    gone_object = _file(
        rw,
        sm,
        storage_root,
        owner["id"],
        "gone-object.pdf",
        status="trashed",
        trashed_at=datetime.now(UTC),
    )
    object_path = storage_root / object_relpath(str(gone_object["sha"]))
    object_path.parent.chmod(0o755)
    object_path.unlink(missing_ok=True)
    before_gone = _state(rw, str(gone_object["id"]))
    refs_before = _ref_count(rw, str(gone_object["object_id"]))
    events_snapshot, audit_snapshot = len(_events(rw)), len(_audit(rw))
    resp = _request(
        mutations_app, "POST", f"/api/v1/files/{gone_object['id']}/restore", token=token
    )
    assert resp.status_code == 410 and resp.json()["error"]["code"] == "gone"
    assert _state(rw, str(gone_object["id"])) == before_gone
    assert _ref_count(rw, str(gone_object["object_id"])) == refs_before
    assert len(_events(rw)) == events_snapshot and len(_audit(rw)) == audit_snapshot

    # Name conflict with a ready file in target folder -> 409 name_conflict; unchanged.
    _file(rw, sm, storage_root, owner["id"], "clash.pdf")
    clash = _file(
        rw,
        sm,
        storage_root,
        owner["id"],
        "clash.pdf",
        status="trashed",
        trashed_at=datetime.now(UTC),
    )
    before_clash = _state(rw, str(clash["id"]))
    events_snapshot, audit_snapshot = len(_events(rw)), len(_audit(rw))
    resp = _request(mutations_app, "POST", f"/api/v1/files/{clash['id']}/restore", token=token)
    assert resp.status_code == 409 and resp.json()["error"]["code"] == "name_conflict"
    assert _state(rw, str(clash["id"])) == before_clash
    assert len(_events(rw)) == events_snapshot and len(_audit(rw)) == audit_snapshot


def test_restore_release_gate_blocked_legacy_and_infected(
    mutations_app: object,
    sm: object,
    storage_root: Path,
    rw: psycopg.Connection,
    jwt_secret: str,
) -> None:
    owner = _user(rw)
    token = _mint(jwt_secret, owner["id"])
    infected_at = datetime(2026, 2, 3, 4, 5, 6, tzinfo=UTC)
    legacy_clean = _file(
        rw,
        sm,
        storage_root,
        owner["id"],
        "legacy-clean.pdf",
        status="trashed",
        scan_status="clean",
        scan_history_verified=False,
        trashed_at=datetime.now(UTC),
    )
    ever_infected = _file(
        rw,
        sm,
        storage_root,
        owner["id"],
        "ever-infected.pdf",
        status="trashed",
        scan_status="clean",
        scan_history_verified=False,
        infected_at=infected_at,
        trashed_at=datetime.now(UTC),
    )
    before_legacy = _state(rw, str(legacy_clean["id"]))
    before_infected = _state(rw, str(ever_infected["id"]))
    events_before, audit_before = len(_events(rw)), len(_audit(rw))

    for _attempt in range(2):
        resp = _request(
            mutations_app,
            "POST",
            f"/api/v1/files/{legacy_clean['id']}/restore",
            token=token,
        )
        assert resp.status_code == 409
        body = resp.json()["error"]
        assert body["code"] == "release_blocked"
        assert body["details"] == {"reason": "legacy_unverified"}
        assert _state(rw, str(legacy_clean["id"])) == before_legacy
        assert _state(rw, str(legacy_clean["id"]))[0] == "trashed"

        resp = _request(
            mutations_app,
            "POST",
            f"/api/v1/files/{ever_infected['id']}/restore",
            token=token,
        )
        assert resp.status_code == 409
        body = resp.json()["error"]
        assert body["code"] == "release_blocked"
        assert body["details"] == {"reason": "ever_infected"}
        assert _state(rw, str(ever_infected["id"])) == before_infected
        assert _state(rw, str(ever_infected["id"]))[0] == "trashed"

    assert _state(rw, str(legacy_clean["id"]))[11] is None
    assert _state(rw, str(legacy_clean["id"]))[12] is False
    assert _state(rw, str(ever_infected["id"]))[11] == infected_at
    assert _state(rw, str(ever_infected["id"]))[12] is False
    assert len(_events(rw)) == events_before and len(_audit(rw)) == audit_before

    # Infected marker wins even when scan_history_verified=true.
    infected_verified = _file(
        rw,
        sm,
        storage_root,
        owner["id"],
        "infected-verified.pdf",
        status="trashed",
        scan_history_verified=True,
        infected_at=infected_at,
        trashed_at=datetime.now(UTC),
    )
    before_iv = _state(rw, str(infected_verified["id"]))
    resp = _request(
        mutations_app,
        "POST",
        f"/api/v1/files/{infected_verified['id']}/restore",
        token=token,
    )
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "release_blocked"
    assert resp.json()["error"]["details"] == {"reason": "ever_infected"}
    assert _state(rw, str(infected_verified["id"])) == before_iv


def test_purge_refcount_history_markers_idempotence_and_status_matrix(
    mutations_app: object,
    sm: object,
    storage_root: Path,
    rw: psycopg.Connection,
    jwt_secret: str,
) -> None:
    owner = _user(rw)
    token = _mint(jwt_secret, owner["id"])
    folder = _folder(rw, owner["id"], "history-folder")
    infected_at = datetime(2026, 2, 3, 4, 5, 6, tzinfo=UTC)
    item = _file(
        rw,
        sm,
        storage_root,
        owner["id"],
        "purge-me.pdf",
        folder_id=folder,
        ref_count=2,
        infected_at=infected_at,
        scan_history_verified=False,
        origin_job_id=None,
    )
    trash = _request(mutations_app, "POST", f"/api/v1/files/{item['id']}/trash", token=token)
    assert trash.status_code == 200
    trashed_state = _state(rw, str(item["id"]))
    trash_batch_id = trashed_state[10]
    events_before = len(_events(rw))
    audit_before = len(_audit(rw))

    resp = _request(mutations_app, "DELETE", f"/api/v1/files/{item['id']}", token=token)
    assert resp.status_code == 204 and resp.content == b""
    after = _state(rw, str(item["id"]))
    assert after[0] == "deleted"
    assert after[3] is None  # object_id
    assert after[4] == item["sha"] and after[5] == item["size"]
    assert after[6] == "application/pdf" and after[1] == "purge-me.pdf"
    assert str(after[2]) == folder
    assert after[8] == trashed_state[8]  # trashed_at preserved
    assert after[9] is not None  # deleted_at
    assert after[10] == trash_batch_id
    assert after[11] == infected_at and after[12] is False
    assert _ref_count(rw, str(item["object_id"])) == 1
    assert (storage_root / object_relpath(str(item["sha"]))).is_file()
    assert _events(rw, type="file.purged")[-1][3] == {
        "name": "purge-me.pdf",
        "trash_batch_id": str(trash_batch_id),
        "root_id": str(item["id"]),
    }
    assert len(_events(rw, type="file.purged")) == 1
    assert len(_audit(rw, "file.purge")) == 1
    assert _audit(rw, "file.purge")[-1][4]["trash_batch_id"] == str(trash_batch_id)

    before_repeat = _state(rw, str(item["id"]))
    events_after_purge = len(_events(rw))
    audit_after_purge = len(_audit(rw))
    resp = _request(mutations_app, "DELETE", f"/api/v1/files/{item['id']}", token=token)
    assert resp.status_code == 204
    assert _state(rw, str(item["id"])) == before_repeat
    assert _ref_count(rw, str(item["object_id"])) == 1
    assert len(_events(rw)) == events_after_purge
    assert len(_audit(rw)) == audit_after_purge

    # Non-trashed statuses cannot be purged.
    other_files = {
        "ready": _file(rw, sm, storage_root, owner["id"], "ready.pdf"),
        "quarantined": _file(
            rw,
            sm,
            storage_root,
            owner["id"],
            "q.pdf",
            status="quarantined",
            with_object=False,
        ),
        "staged": _file(
            rw,
            sm,
            storage_root,
            owner["id"],
            "s.pdf",
            status="staged",
            with_object=False,
        ),
    }
    before_other = {k: _state(rw, str(v["id"])) for k, v in other_files.items()}
    events_snapshot, audit_snapshot = len(_events(rw)), len(_audit(rw))
    for item2 in other_files.values():
        resp = _request(mutations_app, "DELETE", f"/api/v1/files/{item2['id']}", token=token)
        assert resp.status_code == 409 and resp.json()["error"]["code"] == "conflict"
    for name, item2 in other_files.items():
        assert _state(rw, str(item2["id"])) == before_other[name]
    assert len(_events(rw)) == events_snapshot and len(_audit(rw)) == audit_snapshot
    assert events_before >= 1 and audit_before >= 1


@pytest.mark.parametrize(
    ("operation", "failure_target"),
    [
        ("trash", "audit"),
        ("trash", "outbox"),
        ("restore", "audit"),
        ("restore", "outbox"),
        ("purge", "audit"),
        ("purge", "outbox"),
    ],
)
def test_mutation_audit_outbox_failure_rolls_back(
    mutations_app: object,
    sm: object,
    storage_root: Path,
    rw: psycopg.Connection,
    jwt_secret: str,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
    failure_target: str,
) -> None:
    owner = _user(rw)
    token = _mint(jwt_secret, owner["id"])
    if operation == "trash":
        item = _file(rw, sm, storage_root, owner["id"], "rollback.pdf", ref_count=2)
        method, path, body = "POST", f"/api/v1/files/{item['id']}/trash", _UNSET
    elif operation == "restore":
        item = _file(
            rw,
            sm,
            storage_root,
            owner["id"],
            "rollback.pdf",
            status="trashed",
            trashed_at=datetime.now(UTC),
            ref_count=2,
        )
        method, path, body = "POST", f"/api/v1/files/{item['id']}/restore", _UNSET
    else:
        item = _file(
            rw,
            sm,
            storage_root,
            owner["id"],
            "rollback.pdf",
            status="trashed",
            trashed_at=datetime.now(UTC),
            ref_count=2,
        )
        method, path, body = "DELETE", f"/api/v1/files/{item['id']}", _UNSET
    before = _state(rw, str(item["id"]))
    refs_before = _ref_count(rw, str(item["object_id"]))
    batches_before = rw.execute("SELECT count(*) FROM trash_batches").fetchone()[0]
    events_before = len(_events(rw))
    audit_before = len(_audit(rw))

    def boom(*args: Any, **kwargs: Any) -> Any:
        raise SQLAlchemyError("simulated audit/outbox write failure")

    with monkeypatch.context() as ctx:
        if failure_target == "audit":
            ctx.setattr("app.storage.trash.recorder.record", boom)
        else:
            ctx.setattr("app.storage.trash.outbox.emit", boom)
        resp = _request(mutations_app, method, path, token=token, json_body=body)
    assert resp.status_code == 503, (operation, failure_target)
    assert resp.json()["error"]["code"] == "service_unavailable"
    assert _state(rw, str(item["id"])) == before
    assert _ref_count(rw, str(item["object_id"])) == refs_before
    assert rw.execute("SELECT count(*) FROM trash_batches").fetchone()[0] == batches_before
    assert len(_events(rw)) == events_before
    assert len(_audit(rw)) == audit_before


def test_patch_audit_outbox_failure_rolls_back(
    mutations_app: object,
    sm: object,
    storage_root: Path,
    rw: psycopg.Connection,
    jwt_secret: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = _user(rw)
    token = _mint(jwt_secret, owner["id"])
    folder = _folder(rw, owner["id"], "target")
    item = _file(rw, sm, storage_root, owner["id"], "before.pdf")
    before = _state(rw, str(item["id"]))
    events_before = len(_events(rw))
    audit_before = len(_audit(rw))

    def boom(*args: Any, **kwargs: Any) -> Any:
        raise SQLAlchemyError("simulated audit write failure")

    with monkeypatch.context() as ctx:
        ctx.setattr("app.files.service.recorder.record", boom)
        resp = _request(
            mutations_app,
            "PATCH",
            f"/api/v1/files/{item['id']}",
            token=token,
            json_body={"name": "after.pdf", "folder_id": folder},
        )
    assert resp.status_code == 503
    assert _state(rw, str(item["id"])) == before
    assert len(_events(rw)) == events_before
    assert len(_audit(rw)) == audit_before


def _principal(user: dict[str, str], *, role: str = "user") -> Principal:
    return Principal(user_id=uuid.UUID(user["id"]), role=role, kind="jwt")


def _run_concurrent(
    factory: Any,
    jobs: list[Any],
) -> list[Any]:
    barrier = threading.Barrier(len(jobs))

    def run_job(index: int, job: Any) -> Any:
        try:
            barrier.wait(timeout=10)
            with factory() as session:
                result = job(session)
                session.commit()
                return ("ok", result)
        except FilesError as exc:
            return ("error", exc.status, exc.code)
        except Exception as exc:  # pragma: no cover - diagnostic assertion below
            return ("exception", type(exc).__name__, str(exc))

    results: list[Any] = [None] * len(jobs)
    threads = [
        threading.Thread(target=lambda i=i, j=job: results.__setitem__(i, run_job(i, j)))
        for i, job in enumerate(jobs)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    for thread in threads:
        assert not thread.is_alive(), "concurrent worker deadlocked/timed out"
    return results


def test_concurrent_trash_trash_restore_restore_and_purge_purge(
    mutations_app: object,
    sm: object,
    storage_root: Path,
    rw: psycopg.Connection,
) -> None:
    owner = _user(rw)
    principal = _principal(owner)
    factory = mutations_app.state.sync_session_factory  # type: ignore[attr-defined]

    trash_item = _file(rw, sm, storage_root, owner["id"], "concurrent-trash.pdf")
    results = _run_concurrent(
        factory,
        [
            lambda s, fid=trash_item["id"]: trash_owned_file(s, principal, fid),
            lambda s, fid=trash_item["id"]: trash_owned_file(s, principal, fid),
        ],
    )
    assert all(r[0] == "ok" for r in results), results
    assert (
        rw.execute(
            "SELECT count(*) FROM trash_batches WHERE root_id = %s", (trash_item["id"],)
        ).fetchone()[0]
        == 1
    )
    assert len(_events(rw, type="file.trashed")) == 1
    assert len(_audit(rw, "file.trash")) == 1

    restore_item = _file(
        rw,
        sm,
        storage_root,
        owner["id"],
        "concurrent-restore.pdf",
        status="trashed",
        trashed_at=datetime.now(UTC),
    )
    results = _run_concurrent(
        factory,
        [
            lambda s, fid=restore_item["id"]: restore_owned_file(s, principal, fid, sm.store),
            lambda s, fid=restore_item["id"]: restore_owned_file(s, principal, fid, sm.store),
        ],
    )
    assert all(r[0] == "ok" for r in results), results
    assert _state(rw, str(restore_item["id"]))[0] == "ready"
    assert _ref_count(rw, str(restore_item["object_id"])) == 1
    assert len(_events(rw, type="file.restored")) == 1
    assert len(_audit(rw, "file.restore")) == 1

    purge_item = _file(
        rw,
        sm,
        storage_root,
        owner["id"],
        "concurrent-purge.pdf",
        status="trashed",
        trashed_at=datetime.now(UTC),
    )
    results = _run_concurrent(
        factory,
        [
            lambda s, fid=purge_item["id"]: purge_owned_file(s, principal, fid),
            lambda s, fid=purge_item["id"]: purge_owned_file(s, principal, fid),
        ],
    )
    assert all(r[0] == "ok" for r in results), results
    assert _state(rw, str(purge_item["id"]))[0] == "deleted"
    assert _ref_count(rw, str(purge_item["object_id"])) == 0
    assert len(_events(rw, type="file.purged")) == 1
    assert len(_audit(rw, "file.purge")) == 1


def test_concurrent_restore_vs_purge_and_trash_vs_purge(
    mutations_app: object,
    sm: object,
    storage_root: Path,
    rw: psycopg.Connection,
) -> None:
    owner = _user(rw)
    principal = _principal(owner)
    factory = mutations_app.state.sync_session_factory  # type: ignore[attr-defined]

    restore_purge = _file(
        rw,
        sm,
        storage_root,
        owner["id"],
        "restore-vs-purge.pdf",
        status="trashed",
        trashed_at=datetime.now(UTC),
    )
    results = _run_concurrent(
        factory,
        [
            lambda s, fid=restore_purge["id"]: restore_owned_file(s, principal, fid, sm.store),
            lambda s, fid=restore_purge["id"]: purge_owned_file(s, principal, fid),
        ],
    )
    assert all(r[0] in {"ok", "error"} for r in results), results
    state = _state(rw, str(restore_purge["id"]))
    refs = _ref_count(rw, str(restore_purge["object_id"]))
    if state[0] == "ready":
        assert results[0][0] == "ok"
        assert results[1] == ("error", 409, "conflict")
        assert refs == 1 and state[3] is not None
        assert len(_events(rw, type="file.restored", aggregate_id=str(restore_purge["id"]))) == 1
        assert len(_events(rw, type="file.purged", aggregate_id=str(restore_purge["id"]))) == 0
    else:
        assert state[0] == "deleted"
        assert results[1][0] == "ok"
        assert results[0] == ("error", 410, "gone")
        assert refs == 0 and state[3] is None
        assert len(_events(rw, type="file.purged", aggregate_id=str(restore_purge["id"]))) == 1
        assert len(_events(rw, type="file.restored", aggregate_id=str(restore_purge["id"]))) == 0

    trash_purge = _file(rw, sm, storage_root, owner["id"], "trash-vs-purge.pdf")
    results = _run_concurrent(
        factory,
        [
            lambda s, fid=trash_purge["id"]: trash_owned_file(s, principal, fid),
            lambda s, fid=trash_purge["id"]: purge_owned_file(s, principal, fid),
        ],
    )
    assert all(r[0] in {"ok", "error"} for r in results), results
    state = _state(rw, str(trash_purge["id"]))
    refs = _ref_count(rw, str(trash_purge["object_id"]))
    if state[0] == "deleted":
        assert results[1][0] == "ok"
        assert results[0][0] in {"ok", "error"}
        assert refs == 0 and state[3] is None
        assert len(_events(rw, type="file.trashed", aggregate_id=str(trash_purge["id"]))) == 1
        assert len(_events(rw, type="file.purged", aggregate_id=str(trash_purge["id"]))) == 1
    else:
        assert state[0] == "trashed"
        assert results[1] == ("error", 409, "conflict")
        assert results[0][0] == "ok"
        assert refs == 1 and state[3] is not None
        assert len(_events(rw, type="file.trashed", aggregate_id=str(trash_purge["id"]))) == 1
        assert len(_events(rw, type="file.purged", aggregate_id=str(trash_purge["id"]))) == 0


def test_concurrent_rename_name_conflict_under_locks(
    mutations_app: object,
    sm: object,
    storage_root: Path,
    rw: psycopg.Connection,
) -> None:
    owner = _user(rw)
    principal = _principal(owner)
    factory = mutations_app.state.sync_session_factory  # type: ignore[attr-defined]
    first = _file(rw, sm, storage_root, owner["id"], "alpha.pdf")
    second = _file(rw, sm, storage_root, owner["id"], "beta.pdf")

    results = _run_concurrent(
        factory,
        [
            lambda s, fid=first["id"]: patch_owned_file(
                s, principal, fid, FileUpdateRequest(name="same.pdf")
            ),
            lambda s, fid=second["id"]: patch_owned_file(
                s, principal, fid, FileUpdateRequest(name="same.pdf")
            ),
        ],
    )
    assert sum(1 for r in results if r[0] == "ok") == 1, results
    assert sum(1 for r in results if r == ("error", 409, "name_conflict")) == 1, results
    names = {r[0] for r in rw.execute("SELECT name FROM files WHERE status = 'ready'").fetchall()}
    assert names in ({"same.pdf", "beta.pdf"}, {"alpha.pdf", "same.pdf"})
    assert len(_events(rw, type="file.updated")) == 1
    assert len(_audit(rw, "file.rename")) == 1


def test_concurrent_move_name_conflict_under_locks(
    mutations_app: object,
    sm: object,
    storage_root: Path,
    rw: psycopg.Connection,
) -> None:
    owner = _user(rw)
    principal = _principal(owner)
    factory = mutations_app.state.sync_session_factory  # type: ignore[attr-defined]
    folder1 = _folder(rw, owner["id"], "move-source-1")
    folder2 = _folder(rw, owner["id"], "move-source-2")
    target = _folder(rw, owner["id"], "move-target")
    first = _file(rw, sm, storage_root, owner["id"], "same-name.pdf", folder_id=folder1)
    second = _file(rw, sm, storage_root, owner["id"], "same-name.pdf", folder_id=folder2)

    results = _run_concurrent(
        factory,
        [
            lambda s, fid=first["id"]: patch_owned_file(
                s, principal, fid, FileUpdateRequest(folder_id=uuid.UUID(target))
            ),
            lambda s, fid=second["id"]: patch_owned_file(
                s, principal, fid, FileUpdateRequest(folder_id=uuid.UUID(target))
            ),
        ],
    )
    assert sum(1 for r in results if r[0] == "ok") == 1, results
    assert sum(1 for r in results if r == ("error", 409, "name_conflict")) == 1, results
    in_target = rw.execute(
        "SELECT count(*) FROM files WHERE status = 'ready' AND folder_id = %s "
        "AND name = 'same-name.pdf'",
        (target,),
    ).fetchone()[0]
    assert in_target == 1
    assert len(_events(rw, type="file.moved")) == 1
    assert len(_audit(rw, "file.move")) == 1


def test_restore_rejects_foreign_parent_folder_without_side_effects(
    mutations_app: object,
    sm: object,
    storage_root: Path,
    rw: psycopg.Connection,
    jwt_secret: str,
) -> None:
    owner = _user(rw)
    other = _user(rw)
    token = _mint(jwt_secret, owner["id"])
    foreign_folder = _folder(rw, other["id"], "foreign-parent")
    item = _file(rw, sm, storage_root, owner["id"], "legacy-foreign-parent.pdf")
    trash = _request(mutations_app, "POST", f"/api/v1/files/{item['id']}/trash", token=token)
    assert trash.status_code == 200

    # Simulate inconsistent/legacy data pointing the trashed file at another
    # owner's folder; ownership is not representable through the API itself.
    rw.execute(
        "UPDATE files SET folder_id = %s WHERE id = %s",
        (foreign_folder, item["id"]),
    )
    before_state = _state(rw, str(item["id"]))
    refs_before = _ref_count(rw, str(item["object_id"]))
    events_before = _events(rw)
    audit_before = _audit(rw)
    batches_before = rw.execute(
        "SELECT id, owner_id, root_type, root_id, actor_id, created_at "
        "FROM trash_batches ORDER BY id"
    ).fetchall()

    resp = _request(
        mutations_app,
        "POST",
        f"/api/v1/files/{item['id']}/restore",
        token=token,
        json_body=_UNSET,
    )
    assert resp.status_code == 404
    body = resp.json()["error"]
    assert body["code"] == "not_found"
    assert body["message"] == "Parent folder not found"
    assert _state(rw, str(item["id"])) == before_state
    assert _state(rw, str(item["id"]))[0] == "trashed"
    assert str(_state(rw, str(item["id"]))[2]) == foreign_folder
    assert _ref_count(rw, str(item["object_id"])) == refs_before
    assert _events(rw) == events_before
    assert _audit(rw) == audit_before
    assert (
        rw.execute(
            "SELECT id, owner_id, root_type, root_id, actor_id, created_at "
            "FROM trash_batches ORDER BY id"
        ).fetchall()
        == batches_before
    )
