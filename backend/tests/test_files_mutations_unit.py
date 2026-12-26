from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.files.schemas import FileUpdateRequest
from app.files.service import (
    FilesError,
    restore_block_reason,
    validate_restore_parent,
)
from app.storage.errors import StorageConflict, StorageGone
from app.storage.trash import _validate_parent_folder


def test_file_update_request_strict_schema() -> None:
    folder_id = uuid4()
    req = FileUpdateRequest.model_validate({"name": " report.pdf ", "folder_id": str(folder_id)})
    assert req.name == " report.pdf " and req.folder_id == folder_id
    assert req.model_fields_set == {"name", "folder_id"}

    root = FileUpdateRequest.model_validate({"folder_id": None})
    assert root.folder_id is None and "folder_id" in root.model_fields_set

    for bad in (
        {},
        {"status": "deleted"},
        {"name": "x.pdf", "owner_id": str(uuid4())},
        {"name": None},
        {"name": 123},
        {"folder_id": "not-a-uuid"},
    ):
        with pytest.raises(ValidationError):
            FileUpdateRequest.model_validate(bad)


def test_restore_block_reason_priority() -> None:
    infected = SimpleNamespace(infected_at=datetime.now(UTC), scan_history_verified=False)
    assert restore_block_reason(infected) == "ever_infected"  # type: ignore[arg-type]
    legacy = SimpleNamespace(infected_at=None, scan_history_verified=False)
    assert restore_block_reason(legacy) == "legacy_unverified"  # type: ignore[arg-type]
    allowed = SimpleNamespace(infected_at=None, scan_history_verified=True)
    assert restore_block_reason(allowed) is None  # type: ignore[arg-type]


def test_validate_restore_parent_states() -> None:
    now = datetime.now(UTC)
    active = SimpleNamespace(trashed_at=None, deleted_at=None)
    validate_restore_parent(active)  # type: ignore[arg-type]

    with pytest.raises(FilesError) as exc:
        validate_restore_parent(None)
    assert exc.value.status == 410 and exc.value.code == "gone"

    deleted = SimpleNamespace(trashed_at=now, deleted_at=now)
    with pytest.raises(FilesError) as exc:
        validate_restore_parent(deleted)  # type: ignore[arg-type]
    assert exc.value.status == 410 and exc.value.code == "gone"

    trashed = SimpleNamespace(trashed_at=now, deleted_at=None)
    with pytest.raises(FilesError) as exc:
        validate_restore_parent(trashed)  # type: ignore[arg-type]
    assert exc.value.status == 409 and exc.value.code == "conflict"
    assert exc.value.details == {"reason": "parent_trashed"}


def test_validate_restore_parent_rejects_foreign_owner_idor_safe() -> None:
    now = datetime.now(UTC)
    owner_id = uuid4()
    other_id = uuid4()
    active = SimpleNamespace(owner_id=owner_id, trashed_at=None, deleted_at=None)
    validate_restore_parent(active, owner_id=owner_id)  # type: ignore[arg-type]

    foreign = SimpleNamespace(owner_id=other_id, trashed_at=None, deleted_at=None)
    with pytest.raises(FilesError) as exc:
        validate_restore_parent(foreign, owner_id=owner_id)  # type: ignore[arg-type]
    assert exc.value.status == 404 and exc.value.code == "not_found"
    assert exc.value.message == "Parent folder not found"

    # A foreign folder's trashed/deleted state must not leak through a different error.
    foreign_trashed = SimpleNamespace(owner_id=other_id, trashed_at=now, deleted_at=now)
    with pytest.raises(FilesError) as exc:
        validate_restore_parent(foreign_trashed, owner_id=owner_id)  # type: ignore[arg-type]
    assert exc.value.status == 404 and exc.value.code == "not_found"


def test_storage_validate_parent_folder_rejects_foreign_owner() -> None:
    now = datetime.now(UTC)
    owner_id = uuid4()
    other_id = uuid4()
    active = SimpleNamespace(owner_id=owner_id, trashed_at=None, deleted_at=None)
    _validate_parent_folder(active, owner_id=owner_id)  # type: ignore[arg-type]

    foreign = SimpleNamespace(owner_id=other_id, trashed_at=None, deleted_at=None)
    with pytest.raises(StorageConflict):
        _validate_parent_folder(foreign, owner_id=owner_id)  # type: ignore[arg-type]

    # Normal storage-level semantics preserved for matching-owner parents.
    with pytest.raises(StorageGone):
        _validate_parent_folder(None, owner_id=owner_id)
    deleted = SimpleNamespace(owner_id=owner_id, trashed_at=now, deleted_at=now)
    with pytest.raises(StorageGone):
        _validate_parent_folder(deleted, owner_id=owner_id)  # type: ignore[arg-type]
    trashed = SimpleNamespace(owner_id=owner_id, trashed_at=now, deleted_at=None)
    with pytest.raises(StorageConflict):
        _validate_parent_folder(trashed, owner_id=owner_id)  # type: ignore[arg-type]
