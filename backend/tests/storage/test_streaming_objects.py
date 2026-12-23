from __future__ import annotations

import errno
import os
import threading
from pathlib import Path

import pytest

from app.storage.errors import InvalidRange, ObjectCorrupted, ObjectNotFound, StorageError
from app.storage.hashing import stream_sha256_file
from app.storage.objects import ObjectStore
from app.storage.streaming import (
    atomic_write_from_stream,
    iter_file_chunks,
    move_into_place,
)


@pytest.fixture
def store(tmp_path: Path) -> ObjectStore:
    (tmp_path / "metadata" / "locks").mkdir(parents=True)
    return ObjectStore(tmp_path)


def test_atomic_write_publishes_complete(tmp_path: Path) -> None:
    target = tmp_path / "out" / "file.bin"
    size = atomic_write_from_stream(target, iter([b"a" * 100, b"b" * 50]))
    assert size == 150
    assert target.read_bytes() == b"a" * 100 + b"b" * 50
    assert not list(target.parent.glob(".tmp-*"))


def test_atomic_write_failure_leaves_no_partial(tmp_path: Path) -> None:
    target = tmp_path / "file.bin"

    def failing() -> object:
        yield b"partial"
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        atomic_write_from_stream(target, failing())  # type: ignore[arg-type]
    assert not target.exists()
    assert not list(tmp_path.glob(".tmp-*"))


def test_move_exdev_fallback_verifies(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = tmp_path / "src.bin"
    source.write_bytes(b"cross-device payload" * 100)
    target = tmp_path / "dst" / "file.bin"
    target.parent.mkdir()

    real_rename = os.rename

    def fake_rename(src: str | Path, dst: str | Path) -> None:
        if Path(dst) == target:
            raise OSError(errno.EXDEV, "cross-device link")
        real_rename(src, dst)

    monkeypatch.setattr(os, "rename", fake_rename)
    move_into_place(source, target, mode=0o444)
    assert target.read_bytes() == b"cross-device payload" * 100
    assert not source.exists()
    assert target.stat().st_mode & 0o777 == 0o444


def test_iter_file_chunks_range(tmp_path: Path) -> None:
    target = tmp_path / "data"
    target.write_bytes(bytes(range(256)) * 40)
    data = b"".join(iter_file_chunks(target, 10, 30))
    assert data == target.read_bytes()[10:30]
    full = b"".join(iter_file_chunks(target))
    assert full == target.read_bytes()
    with pytest.raises(InvalidRange):
        list(iter_file_chunks(target, -1, 5))
    with pytest.raises(InvalidRange):
        list(iter_file_chunks(target, 0, 100_000))
    with pytest.raises(InvalidRange):
        list(iter_file_chunks(target, 5, 2))
    with pytest.raises(ObjectNotFound):
        list(iter_file_chunks(tmp_path / "absent"))


def test_seal_dedup_and_immutability(store: ObjectStore, tmp_path: Path) -> None:
    source = tmp_path / "src.bin"
    source.write_bytes(b"immutable content" * 1000)
    sha, size = stream_sha256_file(source)
    sealed = store.seal_from(source, sha, size)
    assert sealed.is_file()
    assert sealed.stat().st_mode & 0o777 == 0o444
    assert sealed.parent.stat().st_mode & 0o777 == 0o555
    assert not source.exists()
    before = sealed.read_bytes()
    second_source = tmp_path / "src2.bin"
    second_source.write_bytes(before)
    again = store.seal_from(second_source, sha, size)
    assert again == sealed
    assert sealed.read_bytes() == before
    with pytest.raises(StorageError):
        move_into_place(second_source, sealed)


def test_seal_size_mismatch_reports_corruption(store: ObjectStore, tmp_path: Path) -> None:
    source = tmp_path / "src.bin"
    source.write_bytes(b"content")
    sha, size = stream_sha256_file(source)
    store.seal_from(source, sha, size)
    other = tmp_path / "other.bin"
    other.write_bytes(b"different-size-content")
    with pytest.raises(ObjectCorrupted):
        store.seal_from(other, sha, size + 1)
    assert store.object_path(sha).read_bytes() == b"content"


def test_verify_detects_corruption(store: ObjectStore, tmp_path: Path) -> None:
    source = tmp_path / "src.bin"
    source.write_bytes(b"verify me" * 100)
    sha, size = stream_sha256_file(source)
    sealed = store.seal_from(source, sha, size)
    store.verify(sha, size)
    sealed.chmod(0o644)
    sealed.write_bytes(b"tampered!" * 100)
    sealed.chmod(0o444)
    with pytest.raises(ObjectCorrupted):
        store.verify(sha, size)


def test_concurrent_seal_same_sha_single_copy(store: ObjectStore, tmp_path: Path) -> None:
    payload = b"concurrent dedup" * 5000
    sha = __import__("hashlib").sha256(payload).hexdigest()
    sources = []
    for i in range(8):
        src = tmp_path / f"src{i}.bin"
        src.write_bytes(payload)
        sources.append(src)
    errors: list[Exception] = []

    def worker(src: Path) -> None:
        try:
            store.seal_from(src, sha, len(payload))
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(src,)) for src in sources]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    path = store.object_path(sha)
    assert path.read_bytes() == payload
    assert path.stat().st_mode & 0o777 == 0o444


def test_open_range_missing_object(store: ObjectStore) -> None:
    with pytest.raises(ObjectNotFound):
        list(store.open_range("f" * 64))


def test_seal_rejects_source_wrong_sha_same_size(store: ObjectStore, tmp_path: Path) -> None:
    payload = b"correct content" * 100
    original = tmp_path / "orig.bin"
    original.write_bytes(payload)
    sha, size = stream_sha256_file(original)
    evil = tmp_path / "evil.bin"
    evil.write_bytes(b"X" * size)  # same size, different bytes
    with pytest.raises(ObjectCorrupted):
        store.seal_from(evil, sha, size)
    assert not store.exists(sha)  # nothing placed
    assert evil.is_file()  # rejected source not consumed


def test_seal_dedup_rejects_corrupted_existing_same_size(
    store: ObjectStore, tmp_path: Path
) -> None:
    payload = b"dedup content" * 100
    source = tmp_path / "src.bin"
    source.write_bytes(payload)
    sha, size = stream_sha256_file(source)
    sealed = store.seal_from(source, sha, size)
    sealed.chmod(0o644)
    sealed.write_bytes(b"Y" * size)  # corruption keeps the size
    sealed.chmod(0o444)
    second = tmp_path / "src2.bin"
    second.write_bytes(payload)
    with pytest.raises(ObjectCorrupted):
        store.seal_from(second, sha, size)
    assert sealed.read_bytes() == b"Y" * size  # never overwritten
    assert second.is_file()  # dedup did not consume the source


def test_seal_verification_streams_large_source(store: ObjectStore, tmp_path: Path) -> None:
    from app.storage.hashing import CHUNK_SIZE

    size = CHUNK_SIZE + 4096  # forces multi-chunk hashing
    source = tmp_path / "large.bin"
    block = bytes(range(256)) * (CHUNK_SIZE // 256)
    with open(source, "wb") as out:
        written = 0
        while written < size:
            piece = block[: min(CHUNK_SIZE, size - written)]
            out.write(piece)
            written += len(piece)
    sha, actual_size = stream_sha256_file(source)
    assert actual_size == size
    with pytest.raises(ObjectCorrupted):
        store.seal_from(source, "0" * 64, size)
    assert not store.exists("0" * 64)
    sealed = store.seal_from(source, sha, size)
    assert sealed.is_file()
    assert store.verify(sha, size) == (sha, size)
