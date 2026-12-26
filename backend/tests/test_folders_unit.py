from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.files.folders_schemas import FolderCreateRequest, FolderUpdateRequest
from app.files.folders_service import (
    MAX_TREE_DEPTH,
    MAX_TREE_NODES,
    _build_tree,
    _folder_cursor_scope,
    _folder_cursor_value,
    _normalize_folder_sort,
    _tree_too_large,
    _validate_folder_status,
)
from app.files.service import FilesError


def test_folder_request_schemas_strict() -> None:
    parent = uuid4()
    created = FolderCreateRequest.model_validate({"name": "Docs", "parent_id": str(parent)})
    assert created.name == "Docs" and created.parent_id == parent
    root = FolderCreateRequest.model_validate({"name": "Root"})
    assert root.parent_id is None

    for bad in (
        {},
        {"name": None},
        {"name": 123},
        {"name": "x", "owner_id": str(uuid4())},
        {"name": "x", "parent_id": "bad"},
    ):
        with pytest.raises(ValidationError):
            FolderCreateRequest.model_validate(bad)

    update = FolderUpdateRequest.model_validate({"parent_id": None})
    assert update.parent_id is None and "parent_id" in update.model_fields_set
    for bad_update in (
        {},
        {"name": None},
        {"name": 123},
        {"name": "x", "owner_id": str(uuid4())},
        {"parent_id": "bad"},
    ):
        with pytest.raises(ValidationError):
            FolderUpdateRequest.model_validate(bad_update)


def test_folder_validation_and_sort_helpers() -> None:
    assert _validate_folder_status(None) == "active"
    assert _validate_folder_status("trashed") == "trashed"
    with pytest.raises(FilesError) as exc:
        _validate_folder_status("deleted")
    assert exc.value.status == 400 and exc.value.details == {"field": "status"}

    assert _normalize_folder_sort(None) == ("name", False, "name")
    assert _normalize_folder_sort("-updated_at") == ("updated_at", True, "-updated_at")
    for bad in ("size", "-size", "", "-", "password"):
        with pytest.raises(FilesError) as exc2:
            _normalize_folder_sort(bad)
        assert exc2.value.status == 400 and exc2.value.details == {"field": "sort"}

    scope_a = _folder_cursor_scope(uuid4(), "root", "active", None)
    scope_b = _folder_cursor_scope(uuid4(), "root", "active", None)
    assert scope_a != scope_b
    now = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    folder = SimpleNamespace(name="docs", created_at=now, updated_at=now)
    assert _folder_cursor_value("name", folder) == "docs"  # type: ignore[arg-type]
    assert _folder_cursor_value("created_at", folder) == now.isoformat()  # type: ignore[arg-type]


def test_build_tree_nesting_and_order() -> None:
    owner = uuid4()
    now = datetime.now(UTC)

    def node(name: str, parent: object = None) -> SimpleNamespace:
        return SimpleNamespace(
            id=uuid4(),
            owner_id=owner,
            parent_id=parent,
            name=name,
            created_at=now,
            updated_at=now,
            trashed_at=None,
        )

    root_b = node("b")
    root_a = node("a")
    child_2 = node("child2", root_a.id)
    child_1 = node("child1", root_a.id)
    folders = [root_b, root_a, child_2, child_1]
    tree = _build_tree(folders, "name", False)  # type: ignore[arg-type]
    assert [n.name for n in tree] == ["a", "b"]
    assert [c.name for c in tree[0].children] == ["child1", "child2"]
    desc = _build_tree(folders, "name", True)  # type: ignore[arg-type]
    assert [n.name for n in desc] == ["b", "a"]
    assert [c.name for c in desc[1].children] == ["child2", "child1"]


def test_build_tree_handles_deep_chain_iteratively() -> None:
    owner = uuid4()
    now = datetime.now(UTC)
    folders = []
    parent_id = None
    for index in range(200):
        folder = SimpleNamespace(
            id=uuid4(),
            owner_id=owner,
            parent_id=parent_id,
            name=f"{index:04d}",
            created_at=now,
            updated_at=now,
            trashed_at=None,
        )
        folders.append(folder)
        parent_id = folder.id
    tree = _build_tree(folders, "name", False)  # type: ignore[arg-type]
    depth = 1
    node = tree[0]
    while node.children:
        node = node.children[0]
        depth += 1
    assert depth == 200 and node.name == "0199"


def test_tree_too_large_error_contract() -> None:
    exc = _tree_too_large()
    assert exc.status == 413
    assert exc.code == "tree_too_large"
    assert exc.details == {"max_nodes": MAX_TREE_NODES, "max_depth": MAX_TREE_DEPTH}
    assert str(MAX_TREE_NODES) in exc.message and str(MAX_TREE_DEPTH) in exc.message
