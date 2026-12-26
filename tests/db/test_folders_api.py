"""Folders CRUD/tree/counters/cycle API on real PostgreSQL 17 (Stage 5.4.3)."""

from __future__ import annotations

import threading
import urllib.parse
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import psycopg
import pytest
from sqlalchemy.exc import SQLAlchemyError

from app.auth.service import JwtKeyring, Principal
from app.core.config import get_settings
from app.core.db import create_sync_engine_from_settings, sync_session_factory
from app.files.folders_schemas import FolderUpdateRequest
from app.files.folders_service import patch_folder
from app.files.service import FilesError
from app.main import create_app
from app.storage.locking import NS_FOLDER_TREE

from .conftest import connect
from .test_files_mutations_api import _mint, _request, _user


@pytest.fixture(scope="session")
def jwt_secret() -> str:
    return Path("/run/secrets/jwt_secret").read_text().strip()


@pytest.fixture
def folders_app(storage_root: Path, sm: object, jwt_secret: str) -> Iterator[object]:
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


def _folder_row(
    rw: psycopg.Connection,
    owner_id: str,
    name: str,
    *,
    parent_id: str | None = None,
    trashed_at: datetime | None = None,
    deleted_at: datetime | None = None,
    created_at: datetime | None = None,
    updated_at: datetime | None = None,
) -> str:
    folder_id = str(uuid.uuid4())
    batch_id: str | None = None
    if trashed_at is not None:
        batch_id = str(uuid.uuid4())
        rw.execute(
            "INSERT INTO trash_batches (id, owner_id, root_type, root_id, actor_id, created_at) "
            "VALUES (%s, %s, 'folder', %s, NULL, %s)",
            (batch_id, owner_id, folder_id, trashed_at),
        )
    rw.execute(
        "INSERT INTO folders (id, owner_id, parent_id, name, created_at, updated_at, "
        "trashed_at, trash_batch_id, deleted_at) VALUES (%s, %s, %s, %s, "
        "COALESCE(%s, now()), COALESCE(%s, now()), %s, %s, %s)",
        (
            folder_id,
            owner_id,
            parent_id,
            name,
            created_at,
            updated_at,
            trashed_at,
            batch_id,
            deleted_at,
        ),
    )
    return folder_id


def _file_row(
    rw: psycopg.Connection,
    owner_id: str,
    folder_id: str,
    name: str,
    *,
    status: str = "ready",
) -> str:
    file_id = str(uuid.uuid4())
    batch_id: str | None = None
    trashed_at: datetime | None = None
    if status == "trashed":
        trashed_at = datetime.now(UTC)
        batch_id = str(uuid.uuid4())
        rw.execute(
            "INSERT INTO trash_batches (id, owner_id, root_type, root_id, actor_id, created_at) "
            "VALUES (%s, %s, 'file', %s, NULL, now())",
            (batch_id, owner_id, file_id),
        )
    rw.execute(
        "INSERT INTO files (id, owner_id, folder_id, trash_batch_id, name, size, sha256, "
        "mime_type, status, scan_history_verified, trashed_at) VALUES "
        "(%s, %s, %s, %s, %s, 1, %s, 'application/pdf', %s, true, %s)",
        (
            file_id,
            owner_id,
            folder_id,
            batch_id,
            name,
            uuid.uuid4().hex + uuid.uuid4().hex,
            status,
            trashed_at,
        ),
    )
    return file_id


def _events(
    rw: psycopg.Connection, *, type: str | None = None, aggregate_id: str | None = None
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
            "SELECT action, actor_id, target_id, payload FROM audit_log ORDER BY id"
        ).fetchall()
    return rw.execute(
        "SELECT action, actor_id, target_id, payload FROM audit_log WHERE action = %s ORDER BY id",
        (action,),
    ).fetchall()


def _create(
    app: object,
    token: str,
    name: str,
    *,
    parent_id: str | None = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {"name": name}
    if parent_id is not None:
        body["parent_id"] = parent_id
    resp = _request(app, "POST", "/api/v1/folders", token=token, json_body=body)
    assert resp.status_code == 201, resp.text
    return resp.json()


def test_create_folder_validation_conflicts_parent_checks_and_audit(
    folders_app: object,
    rw: psycopg.Connection,
    jwt_secret: str,
) -> None:
    owner = _user(rw)
    other = _user(rw)
    token = _mint(jwt_secret, owner["id"])
    other_token = _mint(jwt_secret, other["id"])

    resp = _request(
        folders_app,
        "POST",
        "/api/v1/folders",
        token=token,
        json_body={"name": "  Docs  "},
    )
    assert resp.status_code == 201, resp.text
    root = resp.json()
    assert root["name"] == "Docs" and root["parent_id"] is None
    assert root["owner_id"] == owner["id"] and root["trashed_at"] is None
    assert root["counts"] == {
        "active": {"files_direct": 0, "folders_direct": 0},
        "trash": {"files_direct": 0, "folders_direct": 0},
    }
    assert len(_audit(rw, "folder.create")) == 1
    assert _audit(rw, "folder.create")[-1][2] == uuid.UUID(root["id"])
    created_event = _events(rw, type="folder.created")
    assert len(created_event) == 1
    assert created_event[0][1] == uuid.UUID(root["id"])
    assert created_event[0][3] == {
        "owner_id": owner["id"],
        "parent_id": None,
        "name": "Docs",
    }

    nested = _create(folders_app, token, "Nested", parent_id=root["id"])
    assert nested["parent_id"] == root["id"]
    root_now = _request(folders_app, "GET", f"/api/v1/folders/{root['id']}", token=token).json()
    assert root_now["counts"]["active"]["folders_direct"] == 1

    # Duplicate active names conflict in the same parent; other parents are fine.
    for parent in (None, root["id"]):
        body: dict[str, Any] = {"name": "Docs" if parent is None else "Nested"}
        if parent is not None:
            body["parent_id"] = parent
        resp = _request(folders_app, "POST", "/api/v1/folders", token=token, json_body=body)
        assert resp.status_code == 409 and resp.json()["error"]["code"] == "name_conflict"
    assert _create(folders_app, token, "Nested", parent_id=None)["parent_id"] is None

    events_before = len(_events(rw))
    audit_before = len(_audit(rw))
    bad_bodies: list[Any] = [
        {},
        {"name": ""},
        {"name": "   "},
        {"name": "..."},
        {"name": "x" * 256},
        {"name": "CON"},
        {"name": "ok", "owner_id": owner["id"]},
        {"name": "ok", "status": "trashed"},
        {"name": "ok", "parent_id": "not-a-uuid"},
    ]
    for body in bad_bodies:
        resp = _request(folders_app, "POST", "/api/v1/folders", token=token, json_body=body)
        assert resp.status_code == 400, body
        assert resp.json()["error"]["code"] == "validation_error"
    raw = _request(folders_app, "POST", "/api/v1/folders", token=token, content=b"not-json")
    assert raw.status_code == 400 and raw.json()["error"]["code"] == "validation_error"

    trashed_parent = _folder_row(rw, owner["id"], "trashed-parent", trashed_at=datetime.now(UTC))
    deleted_parent = _folder_row(
        rw,
        owner["id"],
        "deleted-parent",
        trashed_at=datetime.now(UTC),
        deleted_at=datetime.now(UTC),
    )
    foreign_parent = _folder_row(rw, other["id"], "foreign-parent")
    for parent in (
        str(uuid.uuid4()),
        trashed_parent,
        deleted_parent,
        foreign_parent,
    ):
        resp = _request(
            folders_app,
            "POST",
            "/api/v1/folders",
            token=token,
            json_body={"name": "child", "parent_id": parent},
        )
        assert resp.status_code == 404 and resp.json()["error"]["code"] == "not_found"
    # Other owner cannot use our active parent either.
    resp = _request(
        folders_app,
        "POST",
        "/api/v1/folders",
        token=other_token,
        json_body={"name": "child", "parent_id": root["id"]},
    )
    assert resp.status_code == 404 and resp.json()["error"]["code"] == "not_found"
    assert len(_events(rw)) == events_before and len(_audit(rw)) == audit_before


def test_list_levels_trash_search_sort_cursor_limit_and_tree(
    folders_app: object,
    rw: psycopg.Connection,
    jwt_secret: str,
) -> None:
    owner = _user(rw)
    other = _user(rw)
    token = _mint(jwt_secret, owner["id"])
    base = datetime(2026, 1, 1, tzinfo=UTC)
    alpha = _folder_row(rw, owner["id"], "alpha", created_at=base, updated_at=base)
    beta = _folder_row(
        rw, owner["id"], "beta", created_at=base + timedelta(days=1), updated_at=base
    )
    _folder_row(rw, owner["id"], "gamma", created_at=base + timedelta(days=2), updated_at=base)
    _folder_row(
        rw,
        owner["id"],
        "100%_x",
        created_at=base - timedelta(days=1),
        updated_at=base,
    )
    child1 = _folder_row(rw, owner["id"], "child1", parent_id=alpha)
    _folder_row(rw, owner["id"], "child2", parent_id=alpha)
    _folder_row(rw, owner["id"], "grandchild", parent_id=child1)
    trash_root = _folder_row(rw, owner["id"], "trash-root", trashed_at=datetime.now(UTC))
    _folder_row(
        rw,
        owner["id"],
        "trash-child",
        parent_id=trash_root,
        trashed_at=datetime.now(UTC),
    )
    trashed_under_beta = _folder_row(
        rw, owner["id"], "beta-trashed", parent_id=beta, trashed_at=datetime.now(UTC)
    )
    deleted_root = _folder_row(
        rw,
        owner["id"],
        "deleted-root",
        trashed_at=datetime.now(UTC),
        deleted_at=datetime.now(UTC),
    )
    _folder_row(rw, other["id"], "foreign-root")

    resp = _request(folders_app, "GET", "/api/v1/folders", token=token)
    assert resp.status_code == 200
    body = resp.json()
    assert [i["name"] for i in body["items"]] == ["100%_x", "alpha", "beta", "gamma"]
    assert body["next_cursor"] is None
    assert all("counts" not in item for item in body["items"])

    resp = _request(
        folders_app,
        "GET",
        f"/api/v1/folders?parent_id={alpha}",
        token=token,
    )
    assert [i["name"] for i in resp.json()["items"]] == ["child1", "child2"]

    for bad_parent in ("", "null", trashed_under_beta, deleted_root, str(uuid.uuid4())):
        path = "/api/v1/folders"
        if bad_parent in ("", "null"):
            path += f"?parent_id={bad_parent}"
        else:
            path += f"?parent_id={bad_parent}"
        expected = 400 if bad_parent in ("", "null") else 404
        resp = _request(folders_app, "GET", path, token=token)
        assert resp.status_code == expected, (bad_parent, resp.text)

    # Trash mode: omitted parent = all trashed; root = root trashed only.
    resp = _request(folders_app, "GET", "/api/v1/folders?status=trashed", token=token)
    assert [i["name"] for i in resp.json()["items"]] == [
        "beta-trashed",
        "trash-child",
        "trash-root",
    ]
    assert all(i["trashed_at"] is not None for i in resp.json()["items"])
    resp = _request(
        folders_app, "GET", "/api/v1/folders?status=trashed&parent_id=root", token=token
    )
    assert [i["name"] for i in resp.json()["items"]] == ["trash-root"]
    resp = _request(
        folders_app,
        "GET",
        f"/api/v1/folders?status=trashed&parent_id={trash_root}",
        token=token,
    )
    assert [i["name"] for i in resp.json()["items"]] == ["trash-child"]
    resp = _request(
        folders_app,
        "GET",
        f"/api/v1/folders?status=trashed&parent_id={beta}",
        token=token,
    )
    assert [i["name"] for i in resp.json()["items"]] == ["beta-trashed"]
    for bad in (deleted_root, str(uuid.uuid4())):
        resp = _request(
            folders_app,
            "GET",
            f"/api/v1/folders?status=trashed&parent_id={bad}",
            token=token,
        )
        assert resp.status_code == 404

    # Search is case-insensitive and escapes LIKE wildcards.
    resp = _request(folders_app, "GET", f"/api/v1/folders?parent_id={alpha}&q=CHILD", token=token)
    assert [i["name"] for i in resp.json()["items"]] == ["child1", "child2"]
    resp = _request(
        folders_app,
        "GET",
        "/api/v1/folders?" + urllib.parse.urlencode({"q": "%"}),
        token=token,
    )
    assert [i["name"] for i in resp.json()["items"]] == ["100%_x"]
    resp = _request(
        folders_app,
        "GET",
        "/api/v1/folders?" + urllib.parse.urlencode({"q": "_"}),
        token=token,
    )
    assert [i["name"] for i in resp.json()["items"]] == ["100%_x"]
    for empty_q in ("", "   "):
        resp = _request(
            folders_app,
            "GET",
            "/api/v1/folders?" + urllib.parse.urlencode({"q": empty_q}),
            token=token,
        )
        assert resp.status_code == 400

    # Sorting whitelist and limit validation.
    resp = _request(folders_app, "GET", "/api/v1/folders?sort=-name", token=token)
    assert [i["name"] for i in resp.json()["items"]] == [
        "gamma",
        "beta",
        "alpha",
        "100%_x",
    ]
    resp = _request(folders_app, "GET", "/api/v1/folders?sort=created_at", token=token)
    assert [i["name"] for i in resp.json()["items"]] == [
        "100%_x",
        "alpha",
        "beta",
        "gamma",
    ]
    for bad_sort in ("size", "-size", "password", "-"):
        resp = _request(folders_app, "GET", f"/api/v1/folders?sort={bad_sort}", token=token)
        assert resp.status_code == 400

    # Cursor pagination and scope binding.
    page1 = _request(folders_app, "GET", "/api/v1/folders?sort=name&limit=2", token=token)
    assert page1.status_code == 200
    p1 = page1.json()
    assert len(p1["items"]) == 2 and p1["next_cursor"] is not None
    cursor = urllib.parse.quote(p1["next_cursor"])
    page2 = _request(
        folders_app,
        "GET",
        f"/api/v1/folders?sort=name&limit=2&cursor={cursor}",
        token=token,
    )
    p2 = page2.json()
    assert [i["name"] for i in p1["items"] + p2["items"]] == [
        "100%_x",
        "alpha",
        "beta",
        "gamma",
    ]
    assert p2["next_cursor"] is None
    for bad_limit in ("0", "201", "abc", "-1"):
        resp = _request(folders_app, "GET", f"/api/v1/folders?limit={bad_limit}", token=token)
        assert resp.status_code == 400
    tampered = _request(
        folders_app,
        "GET",
        f"/api/v1/folders?sort=-name&limit=2&cursor={cursor}",
        token=token,
    )
    assert tampered.status_code == 400
    bad_cursor = _request(folders_app, "GET", "/api/v1/folders?cursor=not-a-cursor", token=token)
    assert bad_cursor.status_code == 400

    # Legacy tree=1: full active nested snapshot, no counts, conflict matrix.
    tree = _request(folders_app, "GET", "/api/v1/folders?tree=1", token=token)
    assert tree.status_code == 200
    tree_body = tree.json()
    assert tree_body["next_cursor"] is None
    root_names = [i["name"] for i in tree_body["items"]]
    assert "alpha" in root_names and "trash-root" not in root_names
    assert "deleted-root" not in root_names
    alpha_node = next(i for i in tree_body["items"] if i["name"] == "alpha")
    assert [c["name"] for c in alpha_node["children"]] == ["child1", "child2"]
    assert alpha_node["children"][0]["children"][0]["name"] == "grandchild"
    assert all("counts" not in item for item in tree_body["items"])
    for conflict_path in (
        "/api/v1/folders?tree=1&parent_id=root",
        "/api/v1/folders?tree=1&status=trashed",
        "/api/v1/folders?tree=1&q=alpha",
        "/api/v1/folders?tree=1&limit=2",
        "/api/v1/folders?tree=1&cursor=abc",
        "/api/v1/folders?tree=2",
    ):
        resp = _request(folders_app, "GET", conflict_path, token=token)
        assert resp.status_code == 400, conflict_path

    # owner_id self works; foreign owner_id is 403 for user and admin.
    assert (
        _request(
            folders_app,
            "GET",
            f"/api/v1/folders?owner_id={owner['id']}",
            token=token,
        ).status_code
        == 200
    )
    admin = _user(rw, role="admin")
    admin_token = _mint(jwt_secret, admin["id"], "admin")
    for header_token in (token, admin_token):
        resp = _request(
            folders_app,
            "GET",
            f"/api/v1/folders?owner_id={other['id']}",
            token=header_token,
        )
        assert resp.status_code == 403 and resp.json()["error"]["code"] == "forbidden"
    invalid_owner = _request(folders_app, "GET", "/api/v1/folders?owner_id=bad", token=token)
    assert invalid_owner.status_code == 400


def test_folder_detail_counts_idor_and_admin(
    folders_app: object,
    rw: psycopg.Connection,
    jwt_secret: str,
) -> None:
    owner = _user(rw)
    other = _user(rw)
    admin = _user(rw, role="admin")
    owner_token = _mint(jwt_secret, owner["id"])
    admin_token = _mint(jwt_secret, admin["id"], "admin")
    other_token = _mint(jwt_secret, other["id"])
    now = datetime.now(UTC)
    folder_id = _folder_row(rw, owner["id"], "counted")
    _folder_row(rw, owner["id"], "active-child-1", parent_id=folder_id)
    _folder_row(rw, owner["id"], "active-child-2", parent_id=folder_id)
    _folder_row(rw, owner["id"], "trashed-child", parent_id=folder_id, trashed_at=now)
    _folder_row(
        rw,
        owner["id"],
        "deleted-child",
        parent_id=folder_id,
        trashed_at=now,
        deleted_at=now,
    )
    active_child = rw.execute(
        "SELECT id FROM folders WHERE parent_id = %s AND name = 'active-child-1'",
        (folder_id,),
    ).fetchone()[0]
    _folder_row(rw, owner["id"], "grandchild", parent_id=str(active_child))

    for status, count in (
        ("ready", 2),
        ("trashed", 1),
        ("deleted", 1),
        ("quarantined", 1),
        ("staged", 1),
    ):
        for index in range(count):
            _file_row(rw, owner["id"], folder_id, f"{status}-{index}.pdf", status=status)
    _file_row(rw, owner["id"], str(active_child), "nested-ready.pdf", status="ready")

    resp = _request(folders_app, "GET", f"/api/v1/folders/{folder_id}", token=owner_token)
    assert resp.status_code == 200
    detail = resp.json()
    assert detail["id"] == folder_id and detail["trashed_at"] is None
    assert detail["counts"] == {
        "active": {"files_direct": 2, "folders_direct": 2},
        "trash": {"files_direct": 1, "folders_direct": 1},
    }
    assert "children" not in detail

    trashed_id = _folder_row(rw, owner["id"], "trashed-detail", trashed_at=now)
    resp = _request(folders_app, "GET", f"/api/v1/folders/{trashed_id}", token=owner_token)
    assert resp.status_code == 200 and resp.json()["trashed_at"] is not None
    deleted_id = _folder_row(rw, owner["id"], "deleted-detail", trashed_at=now, deleted_at=now)
    assert (
        _request(folders_app, "GET", f"/api/v1/folders/{deleted_id}", token=owner_token).status_code
        == 410
    )
    foreign = _folder_row(rw, other["id"], "foreign")
    for target in (foreign, str(uuid.uuid4())):
        for token in (owner_token, admin_token):
            resp = _request(folders_app, "GET", f"/api/v1/folders/{target}", token=token)
            assert resp.status_code == 404 and resp.json()["error"]["code"] == "not_found"
    assert (
        _request(folders_app, "GET", f"/api/v1/folders/{foreign}", token=other_token).status_code
        == 200
    )
    admin_own = _folder_row(rw, admin["id"], "admin-own")
    resp = _request(folders_app, "GET", f"/api/v1/folders/{admin_own}", token=admin_token)
    assert resp.status_code == 200
    for token in (owner_token, admin_token):
        resp = _request(
            folders_app,
            "GET",
            f"/api/v1/folders?owner_id={other['id']}",
            token=token,
        )
        assert resp.status_code == 403


def test_patch_rename_move_noop_conflicts_cycles_and_idor(
    folders_app: object,
    rw: psycopg.Connection,
    jwt_secret: str,
) -> None:
    owner = _user(rw)
    other = _user(rw)
    admin = _user(rw, role="admin")
    token = _mint(jwt_secret, owner["id"])
    other_token = _mint(jwt_secret, other["id"])
    admin_token = _mint(jwt_secret, admin["id"], "admin")
    now = datetime.now(UTC)

    root_a = _create(folders_app, token, "A")
    root_b = _create(folders_app, token, "B")
    child_a1 = _create(folders_app, token, "A1", parent_id=root_a["id"])
    _create(folders_app, token, "A2", parent_id=root_a["id"])
    grandchild = _create(folders_app, token, "A1a", parent_id=child_a1["id"])
    child_c = _create(folders_app, token, "C", parent_id=root_a["id"])

    resp = _request(
        folders_app,
        "PATCH",
        f"/api/v1/folders/{root_a['id']}",
        token=token,
        json_body={"name": "  Alpha  "},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["name"] == "Alpha"
    rename_audit = _audit(rw, "folder.rename")
    assert len(rename_audit) == 1
    events = _events(rw, type="folder.updated", aggregate_id=root_a["id"])
    assert len(events) == 1
    assert events[0][3] == {"changed_fields": ["name"], "name": "Alpha"}
    audit_rename = _audit(rw, "folder.rename")[-1]
    assert audit_rename[2] == uuid.UUID(root_a["id"])

    resp = _request(
        folders_app,
        "PATCH",
        f"/api/v1/folders/{root_b['id']}",
        token=token,
        json_body={"parent_id": root_a["id"]},
    )
    assert resp.status_code == 200 and resp.json()["parent_id"] == root_a["id"]
    assert len(_events(rw, type="folder.moved", aggregate_id=root_b["id"])) == 1
    assert _events(rw, type="folder.moved", aggregate_id=root_b["id"])[0][3] == {
        "changed_fields": ["parent_id"],
        "parent_id": root_a["id"],
    }
    assert len(_audit(rw, "folder.move")) == 1

    resp = _request(
        folders_app,
        "PATCH",
        f"/api/v1/folders/{child_c['id']}",
        token=token,
        json_body={"name": "C-renamed", "parent_id": root_b["id"]},
    )
    assert resp.status_code == 200
    assert resp.json()["name"] == "C-renamed" and resp.json()["parent_id"] == root_b["id"]
    assert len(_events(rw, type="folder.updated", aggregate_id=child_c["id"])) == 1
    assert len(_events(rw, type="folder.moved", aggregate_id=child_c["id"])) == 1
    assert len(_audit(rw, "folder.rename")) == 2
    assert len(_audit(rw, "folder.move")) == 2

    resp = _request(
        folders_app,
        "PATCH",
        f"/api/v1/folders/{child_c['id']}",
        token=token,
        json_body={"parent_id": None},
    )
    assert resp.status_code == 200 and resp.json()["parent_id"] is None
    assert _events(rw, type="folder.moved", aggregate_id=child_c["id"])[-1][3] == {
        "changed_fields": ["parent_id"],
        "parent_id": None,
    }

    # No-op is 200 with no audit/outbox and no updated_at change.
    before_row = rw.execute(
        "SELECT name, parent_id, updated_at FROM folders WHERE id = %s",
        (root_b["id"],),
    ).fetchone()
    events_before, audit_before = len(_events(rw)), len(_audit(rw))
    resp = _request(
        folders_app,
        "PATCH",
        f"/api/v1/folders/{root_b['id']}",
        token=token,
        json_body={"name": "B", "parent_id": root_a["id"]},
    )
    assert resp.status_code == 200
    assert (
        rw.execute(
            "SELECT name, parent_id, updated_at FROM folders WHERE id = %s",
            (root_b["id"],),
        ).fetchone()
        == before_row
    )
    assert len(_events(rw)) == events_before and len(_audit(rw)) == audit_before

    # Name conflicts on rename and move.
    x = _create(folders_app, token, "x")
    y = _create(folders_app, token, "y")
    _create(folders_app, token, "dup", parent_id=root_a["id"])
    dup_b = _create(folders_app, token, "dup", parent_id=root_b["id"])
    conflict_cases = [
        (y["id"], {"name": "x"}),
        (dup_b["id"], {"parent_id": root_a["id"]}),
    ]
    for target, body in conflict_cases:
        events_before, audit_before = len(_events(rw)), len(_audit(rw))
        resp = _request(
            folders_app,
            "PATCH",
            f"/api/v1/folders/{target}",
            token=token,
            json_body=body,
        )
        assert resp.status_code == 409 and resp.json()["error"]["code"] == "name_conflict"
        assert len(_events(rw)) == events_before and len(_audit(rw)) == audit_before

    # Self/descendant cycles -> 409 conflict, unchanged, no audit/outbox.
    for target, body in [
        (root_a["id"], {"parent_id": root_a["id"]}),
        (root_a["id"], {"parent_id": grandchild["id"]}),
        (child_a1["id"], {"parent_id": child_a1["id"]}),
    ]:
        events_before, audit_before = len(_events(rw)), len(_audit(rw))
        resp = _request(
            folders_app,
            "PATCH",
            f"/api/v1/folders/{target}",
            token=token,
            json_body=body,
        )
        assert resp.status_code == 409 and resp.json()["error"]["code"] == "conflict"
        assert len(_events(rw)) == events_before and len(_audit(rw)) == audit_before

    # Invalid bodies.
    bad_bodies: list[Any] = [
        {},
        {"name": None},
        {"name": "..."},
        {"name": "x", "owner_id": owner["id"]},
        {"name": "x", "status": "trashed"},
        {"parent_id": "bad"},
    ]
    for body in bad_bodies:
        resp = _request(
            folders_app,
            "PATCH",
            f"/api/v1/folders/{x['id']}",
            token=token,
            json_body=body,
        )
        assert resp.status_code == 400, body
    raw = _request(
        folders_app,
        "PATCH",
        f"/api/v1/folders/{x['id']}",
        token=token,
        content=b"not-json",
    )
    assert raw.status_code == 400

    # Target parent unavailable/foreign/trashed/deleted -> 404.
    trashed_parent = _folder_row(rw, owner["id"], "trashed-parent2", trashed_at=now)
    deleted_parent = _folder_row(rw, owner["id"], "deleted-parent2", trashed_at=now, deleted_at=now)
    foreign_parent = _folder_row(rw, other["id"], "foreign-parent2")
    for target_parent in (
        str(uuid.uuid4()),
        trashed_parent,
        deleted_parent,
        foreign_parent,
    ):
        resp = _request(
            folders_app,
            "PATCH",
            f"/api/v1/folders/{x['id']}",
            token=token,
            json_body={"parent_id": target_parent},
        )
        assert resp.status_code == 404 and resp.json()["error"]["code"] == "not_found"

    # IDOR and state errors.
    trashed_folder = _folder_row(rw, owner["id"], "trashed-patch", trashed_at=now)
    deleted_folder = _folder_row(rw, owner["id"], "deleted-patch", trashed_at=now, deleted_at=now)
    assert (
        _request(
            folders_app,
            "PATCH",
            f"/api/v1/folders/{trashed_folder}",
            token=token,
            json_body={"name": "nope"},
        ).status_code
        == 409
    )
    assert (
        _request(
            folders_app,
            "PATCH",
            f"/api/v1/folders/{deleted_folder}",
            token=token,
            json_body={"name": "nope"},
        ).status_code
        == 410
    )
    for header_token in (other_token, admin_token):
        resp = _request(
            folders_app,
            "PATCH",
            f"/api/v1/folders/{x['id']}",
            token=header_token,
            json_body={"name": "hijack"},
        )
        assert resp.status_code == 404
    admin_own = _create(folders_app, admin_token, "admin-own-patch")
    resp = _request(
        folders_app,
        "PATCH",
        f"/api/v1/folders/{admin_own['id']}",
        token=admin_token,
        json_body={"name": "admin-renamed"},
    )
    assert resp.status_code == 200 and resp.json()["name"] == "admin-renamed"


@pytest.mark.parametrize("failure_target", ["audit", "outbox"])
def test_folder_create_and_patch_rollback_on_audit_outbox_failure(
    folders_app: object,
    rw: psycopg.Connection,
    jwt_secret: str,
    monkeypatch: pytest.MonkeyPatch,
    failure_target: str,
) -> None:
    owner = _user(rw)
    token = _mint(jwt_secret, owner["id"])
    folder = _create(folders_app, token, "before")
    before = rw.execute(
        "SELECT name, parent_id, updated_at FROM folders WHERE id = %s",
        (folder["id"],),
    ).fetchone()
    events_before, audit_before = len(_events(rw)), len(_audit(rw))

    def boom(*args: Any, **kwargs: Any) -> Any:
        raise SQLAlchemyError("simulated audit/outbox failure")

    with monkeypatch.context() as ctx:
        if failure_target == "audit":
            ctx.setattr("app.files.folders_service.recorder.record", boom)
            ctx.setattr("app.files.folders_service.outbox.emit", lambda *a, **k: None)
        else:
            ctx.setattr("app.files.folders_service.outbox.emit", boom)
        resp = _request(
            folders_app,
            "PATCH",
            f"/api/v1/folders/{folder['id']}",
            token=token,
            json_body={"name": "after"},
        )
    assert resp.status_code == 503
    assert (
        rw.execute(
            "SELECT name, parent_id, updated_at FROM folders WHERE id = %s",
            (folder["id"],),
        ).fetchone()
        == before
    )
    assert len(_events(rw)) == events_before and len(_audit(rw)) == audit_before

    # Create rollback: no folder row remains.
    folders_before = rw.execute("SELECT count(*) FROM folders").fetchone()[0]
    with monkeypatch.context() as ctx:
        if failure_target == "audit":
            ctx.setattr("app.files.folders_service.recorder.record", boom)
        else:
            ctx.setattr("app.files.folders_service.outbox.emit", boom)
        resp = _request(
            folders_app,
            "POST",
            "/api/v1/folders",
            token=token,
            json_body={"name": "rolled-back"},
        )
    assert resp.status_code == 503
    assert rw.execute("SELECT count(*) FROM folders").fetchone()[0] == folders_before
    assert rw.execute("SELECT count(*) FROM folders WHERE name = 'rolled-back'").fetchone()[0] == 0
    assert len(_events(rw)) == events_before and len(_audit(rw)) == audit_before


def _principal(user: dict[str, str]) -> Principal:
    return Principal(user_id=uuid.UUID(user["id"]), role="user", kind="jwt")


def _run_concurrent(factory: Any, jobs: list[Any]) -> list[Any]:
    barrier = threading.Barrier(len(jobs))

    def run_job(job: Any) -> Any:
        try:
            barrier.wait(timeout=10)
            with factory() as session:
                result = job(session)
                session.commit()
                return ("ok", result)
        except FilesError as exc:
            return ("error", exc.status, exc.code)
        except Exception as exc:  # pragma: no cover - diagnostic assertion
            return ("exception", type(exc).__name__, str(exc))

    results: list[Any] = [None] * len(jobs)
    threads = [
        threading.Thread(target=lambda i=i, j=job: results.__setitem__(i, run_job(j)))
        for i, job in enumerate(jobs)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    for thread in threads:
        assert not thread.is_alive(), "concurrent folder worker deadlocked/timed out"
    return results


def _has_cycle(rw: psycopg.Connection) -> bool:
    row = rw.execute(
        """
        WITH RECURSIVE walk AS (
            SELECT id AS start_id, parent_id AS cur_id,
                   ARRAY[id] AS visited, false AS cycle
            FROM folders WHERE parent_id IS NOT NULL
            UNION ALL
            SELECT w.start_id, f.parent_id, w.visited || f.id, f.id = ANY(w.visited)
            FROM walk w JOIN folders f ON f.id = w.cur_id
            WHERE NOT w.cycle
        )
        SELECT 1 FROM walk WHERE cycle LIMIT 1
        """
    ).fetchone()
    return row is not None


def test_folders_concurrent_moves_cycles_name_conflict_and_advisory_lock(
    folders_app: object,
    rw: psycopg.Connection,
    jwt_secret: str,
) -> None:
    owner = _user(rw)
    principal = _principal(owner)
    factory = folders_app.state.sync_session_factory  # type: ignore[attr-defined]

    a = _create(folders_app, _mint(jwt_secret, owner["id"]), "conc-a")
    b = _create(folders_app, _mint(jwt_secret, owner["id"]), "conc-b")
    results = _run_concurrent(
        factory,
        [
            lambda s, fid=a["id"]: patch_folder(
                s, principal, fid, FolderUpdateRequest(parent_id=uuid.UUID(b["id"]))
            ),
            lambda s, fid=b["id"]: patch_folder(
                s, principal, fid, FolderUpdateRequest(parent_id=uuid.UUID(a["id"]))
            ),
        ],
    )
    assert sum(1 for r in results if r[0] == "ok") == 1, results
    assert sum(1 for r in results if r == ("error", 409, "conflict")) == 1, results
    assert not _has_cycle(rw)
    assert len(_events(rw, type="folder.moved")) == 1
    assert len(_audit(rw, "folder.move")) == 1

    # 3-node cycle race: every operation is ok or 409; final tree is acyclic.
    c1 = _create(folders_app, _mint(jwt_secret, owner["id"]), "race-1")
    c2 = _create(folders_app, _mint(jwt_secret, owner["id"]), "race-2")
    c3 = _create(folders_app, _mint(jwt_secret, owner["id"]), "race-3")
    moved_events_before = len(_events(rw, type="folder.moved"))
    moved_audit_before = len(_audit(rw, "folder.move"))
    results = _run_concurrent(
        factory,
        [
            lambda s: patch_folder(
                s, principal, c1["id"], FolderUpdateRequest(parent_id=uuid.UUID(c2["id"]))
            ),
            lambda s: patch_folder(
                s, principal, c2["id"], FolderUpdateRequest(parent_id=uuid.UUID(c3["id"]))
            ),
            lambda s: patch_folder(
                s, principal, c3["id"], FolderUpdateRequest(parent_id=uuid.UUID(c1["id"]))
            ),
        ],
    )
    assert all(r[0] in {"ok", "error"} for r in results), results
    assert not _has_cycle(rw)
    ok_count = sum(1 for r in results if r[0] == "ok")
    assert ok_count >= 1
    assert len(_events(rw, type="folder.moved")) - moved_events_before == ok_count
    assert len(_audit(rw, "folder.move")) - moved_audit_before == ok_count

    # Concurrent moves with the same target name: one succeeds, one 409.
    target = _create(folders_app, _mint(jwt_secret, owner["id"]), "target")
    p1 = _create(folders_app, _mint(jwt_secret, owner["id"]), "parent1")
    p2 = _create(folders_app, _mint(jwt_secret, owner["id"]), "parent2")
    f1 = _create(folders_app, _mint(jwt_secret, owner["id"]), "dup", parent_id=p1["id"])
    f2 = _create(folders_app, _mint(jwt_secret, owner["id"]), "dup", parent_id=p2["id"])
    events_before = len(_events(rw, type="folder.moved"))
    audit_before = len(_audit(rw, "folder.move"))
    results = _run_concurrent(
        factory,
        [
            lambda s: patch_folder(
                s,
                principal,
                f1["id"],
                FolderUpdateRequest(parent_id=uuid.UUID(target["id"])),
            ),
            lambda s: patch_folder(
                s,
                principal,
                f2["id"],
                FolderUpdateRequest(parent_id=uuid.UUID(target["id"])),
            ),
        ],
    )
    assert sum(1 for r in results if r[0] == "ok") == 1, results
    assert sum(1 for r in results if r == ("error", 409, "name_conflict")) == 1, results
    assert (
        rw.execute(
            "SELECT count(*) FROM folders WHERE parent_id = %s AND name = 'dup'",
            (target["id"],),
        ).fetchone()[0]
        == 1
    )
    assert len(_events(rw, type="folder.moved")) - events_before == 1
    assert len(_audit(rw, "folder.move")) - audit_before == 1

    # F advisory lock is taken before any tree read/mutation.
    lock_owner = _user(rw)
    lock_token = _mint(jwt_secret, lock_owner["id"])
    locked = _create(folders_app, lock_token, "locked")
    blocker = connect("app_rw", autocommit=False)
    try:
        blocker.execute(
            "SELECT pg_advisory_xact_lock(%s, hashtext(%s))",
            (NS_FOLDER_TREE, lock_owner["id"]),
        )
        result_box: list[Any] = []
        error_box: list[BaseException] = []

        def worker() -> None:
            try:
                with factory() as session:
                    result_box.append(
                        patch_folder(
                            session,
                            _principal(lock_owner),
                            locked["id"],
                            FolderUpdateRequest(name="unlocked"),
                        )
                    )
                    session.commit()
            except BaseException as exc:  # pragma: no cover
                error_box.append(exc)

        thread = threading.Thread(target=worker, name="folder-f-lock-test")
        thread.start()
        thread.join(timeout=0.5)
        assert thread.is_alive(), "folder patch did not wait for the F advisory lock"
        waiting = rw.execute(
            "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted"
        ).fetchone()[0]
        assert waiting >= 1
        blocker.rollback()
        thread.join(timeout=10)
        assert not thread.is_alive()
        assert not error_box, error_box
        assert result_box and result_box[0].name == "unlocked"
    finally:
        blocker.close()


def test_tree_limit_nodes_boundary_error_and_level_list_unaffected(
    folders_app: object,
    rw: psycopg.Connection,
    jwt_secret: str,
) -> None:
    owner = _user(rw)
    token = _mint(jwt_secret, owner["id"])
    rw.execute(
        "INSERT INTO folders (owner_id, name) "
        "SELECT %s, 'node-' || lpad(g::text, 5, '0') "
        "FROM generate_series(1, 1000) AS g",
        (owner["id"],),
    )

    at_limit = _request(folders_app, "GET", "/api/v1/folders?tree=1", token=token)
    assert at_limit.status_code == 200, at_limit.text
    body = at_limit.json()
    assert body["next_cursor"] is None
    assert len(body["items"]) == 1000
    assert all(item["parent_id"] is None for item in body["items"])
    assert [item["name"] for item in body["items"][:2]] == [
        "node-00001",
        "node-00002",
    ]

    rw.execute(
        "INSERT INTO folders (owner_id, name) VALUES (%s, 'overflow-node')",
        (owner["id"],),
    )
    over_limit = _request(folders_app, "GET", "/api/v1/folders?tree=1", token=token)
    assert over_limit.status_code == 413, over_limit.text
    error_body = over_limit.json()
    assert set(error_body) == {"error"}
    error = error_body["error"]
    assert error["code"] == "tree_too_large"
    assert error["details"] == {"max_nodes": 1000, "max_depth": 32}
    assert "1000" in error["message"] and "32" in error["message"]
    assert "items" not in error_body and "children" not in over_limit.text

    # Ordinary level-by-level list + cursor pagination is not limited by tree=1.
    seen: list[str] = []
    cursor: str | None = None
    for _ in range(10):
        path = "/api/v1/folders?limit=200"
        if cursor is not None:
            path += "&cursor=" + urllib.parse.quote(cursor)
        page = _request(folders_app, "GET", path, token=token)
        assert page.status_code == 200, page.text
        page_body = page.json()
        assert len(page_body["items"]) <= 200
        seen.extend(item["id"] for item in page_body["items"])
        cursor = page_body["next_cursor"]
        if cursor is None:
            break
    assert cursor is None
    assert len(seen) == 1001 and len(set(seen)) == 1001


def test_tree_limit_depth_boundary_and_deep_chain_no_recursion(
    folders_app: object,
    rw: psycopg.Connection,
    jwt_secret: str,
) -> None:
    owner = _user(rw)
    token = _mint(jwt_secret, owner["id"])
    parent: str | None = None
    chain: list[str] = []
    for index in range(32):
        folder_id = str(uuid.uuid4())
        rw.execute(
            "INSERT INTO folders (id, owner_id, parent_id, name) VALUES (%s, %s, %s, %s)",
            (folder_id, owner["id"], parent, f"depth-{index:03d}"),
        )
        chain.append(folder_id)
        parent = folder_id

    at_depth_limit = _request(folders_app, "GET", "/api/v1/folders?tree=1", token=token)
    assert at_depth_limit.status_code == 200, at_depth_limit.text
    node = at_depth_limit.json()["items"][0]
    depth = 1
    while node["children"]:
        node = node["children"][0]
        depth += 1
    assert depth == 32 and node["id"] == chain[-1]

    child_33 = str(uuid.uuid4())
    rw.execute(
        "INSERT INTO folders (id, owner_id, parent_id, name) VALUES (%s, %s, %s, 'depth-032')",
        (child_33, owner["id"], parent),
    )
    over_depth = _request(folders_app, "GET", "/api/v1/folders?tree=1", token=token)
    assert over_depth.status_code == 413, over_depth.text
    error = over_depth.json()
    assert set(error) == {"error"}
    assert error["error"]["code"] == "tree_too_large"
    assert error["error"]["details"] == {"max_nodes": 1000, "max_depth": 32}
    assert "children" not in over_depth.text

    # A much deeper chain (still below node limit) is rejected early without
    # Python recursion or partial response.
    deep_owner = _user(rw)
    deep_token = _mint(jwt_secret, deep_owner["id"])
    deep_parent: str | None = None
    for index in range(200):
        folder_id = str(uuid.uuid4())
        rw.execute(
            "INSERT INTO folders (id, owner_id, parent_id, name) VALUES (%s, %s, %s, %s)",
            (folder_id, deep_owner["id"], deep_parent, f"deep-{index:03d}"),
        )
        deep_parent = folder_id
    deep_resp = _request(folders_app, "GET", "/api/v1/folders?tree=1", token=deep_token)
    assert deep_resp.status_code == 413, deep_resp.text
    deep_body = deep_resp.json()
    assert set(deep_body) == {"error"}
    assert deep_body["error"]["code"] == "tree_too_large"
    assert "items" not in deep_body and "children" not in deep_resp.text
