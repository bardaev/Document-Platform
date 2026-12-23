"""Service primitives without DB: store_stream, disk admission, hashing handle."""

from __future__ import annotations

import hashlib
import io
from pathlib import Path

import pytest
from sqlalchemy.orm import sessionmaker

from app.storage.errors import StorageConflict
from app.storage.hashing import stream_sha256_handle
from app.storage.service import StorageManager


@pytest.fixture
def manager(tmp_path: Path) -> StorageManager:
    return StorageManager(tmp_path, sessionmaker())


def test_store_stream_from_iterator(manager: StorageManager) -> None:
    sha, size, path = manager.store_stream(iter([b"abc", b"def"]))
    assert sha == hashlib.sha256(b"abcdef").hexdigest()
    assert size == 6
    assert path.is_file() and path.parent == manager.staging_uploads


def test_store_stream_from_file_and_expected_sha(manager: StorageManager, tmp_path: Path) -> None:
    source = tmp_path / "src.bin"
    source.write_bytes(b"payload" * 100)
    expected = hashlib.sha256(b"payload" * 100).hexdigest()
    sha, size, path = manager.store_stream(source, expected_sha256=expected)
    assert sha == expected and size == 700
    with pytest.raises(StorageConflict):
        manager.store_stream(source, expected_sha256="0" * 64)


def test_disk_admission(manager: StorageManager) -> None:
    ok, free, required = manager.disk_admission()
    assert required >= 20 * 1024**3
    assert free >= 0
    assert isinstance(ok, bool)


def test_stream_sha256_handle() -> None:
    handle = io.BytesIO(b"handle hashing" * 1000)
    sha, size = stream_sha256_handle(handle)
    assert sha == hashlib.sha256(b"handle hashing" * 1000).hexdigest()
    assert size == 14000


def test_open_range_validates(manager: StorageManager) -> None:
    from app.storage.errors import InvalidRange

    payload = b"range test" * 100
    sha, _, _ = manager.store_stream(iter([payload]))
    staged = next(manager.staging_uploads.iterdir())
    manager.store.seal_from(staged, sha, len(payload))
    data = b"".join(manager.open_range(sha, 10, 30))
    assert data == payload[10:30]
    with pytest.raises(InvalidRange):
        list(manager.open_range(sha, -5, 10))
