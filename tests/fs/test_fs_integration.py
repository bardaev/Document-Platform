"""Real filesystem semantics: rename atomicity, EXDEV, modes, recovery, symlinks."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from sqlalchemy.orm import sessionmaker

from app.storage.errors import InvalidPath, ObjectCorrupted
from app.storage.hashing import stream_sha256_file
from app.storage.objects import ObjectStore
from app.storage.service import StorageManager

CROSS_FS_CANDIDATES = (Path("/tmp"), Path("/var/tmp"))


def _different_fs(a: Path, b: Path) -> bool:
    try:
        return a.stat().st_dev != b.stat().st_dev
    except OSError:
        return False


@pytest.fixture
def store(tmp_path: Path) -> ObjectStore:
    (tmp_path / "metadata" / "locks").mkdir(parents=True)
    return ObjectStore(tmp_path)


def test_same_fs_rename_is_atomic_move(store: ObjectStore, tmp_path: Path) -> None:
    source = tmp_path / "src.bin"
    source.write_bytes(b"atomic rename" * 1000)
    sha, size = stream_sha256_file(source)
    inode_before = source.stat().st_ino
    sealed = store.seal_from(source, sha, size)
    assert sealed.stat().st_ino == inode_before  # rename, not copy
    assert not source.exists()


@pytest.mark.skipif(
    not _different_fs(*CROSS_FS_CANDIDATES),
    reason="/tmp and /var/tmp are on the same filesystem here",
)
def test_real_cross_fs_promote_copy_verify(tmp_path: Path) -> None:
    tmp_root = Path("/tmp") / f"dp-fs-test-{os.getpid()}"
    var_root = Path("/var/tmp") / f"dp-fs-test-{os.getpid()}"
    for root in (tmp_root, var_root):
        (root / "metadata" / "locks").mkdir(parents=True, exist_ok=True)
    try:
        store = ObjectStore(var_root)
        source = tmp_root / "src.bin"
        payload = b"cross-device payload" * 5000
        source.write_bytes(payload)
        sha, size = stream_sha256_file(source)
        sealed = store.seal_from(source, sha, size)
        assert sealed.read_bytes() == payload
        assert sealed.stat().st_dev != source.stat().st_dev if source.exists() else True
        assert not source.exists()
        assert sealed.stat().st_mode & 0o777 == 0o444
    finally:
        import shutil

        shutil.rmtree(tmp_root, ignore_errors=True)
        shutil.rmtree(var_root, ignore_errors=True)


def test_interrupted_seal_leaves_source_recoverable(
    store: ObjectStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "src.bin"
    source.write_bytes(b"recoverable" * 1000)
    sha, size = stream_sha256_file(source)

    def failing_rename(src: str | Path, dst: str | Path) -> None:
        raise OSError(5, "I/O error")

    monkeypatch.setattr(os, "rename", failing_rename)
    with pytest.raises(OSError):
        store.seal_from(source, sha, size)
    assert source.exists()  # source preserved for retry
    monkeypatch.undo()
    sealed = store.seal_from(source, sha, size)
    assert sealed.is_file()
    assert not source.exists()


def test_corrupted_object_detected_by_verify(store: ObjectStore, tmp_path: Path) -> None:
    source = tmp_path / "src.bin"
    source.write_bytes(b"integrity" * 1000)
    sha, size = stream_sha256_file(source)
    sealed = store.seal_from(source, sha, size)
    sealed.chmod(0o644)
    data = bytearray(sealed.read_bytes())
    data[100] ^= 0xFF
    sealed.write_bytes(bytes(data))
    sealed.chmod(0o444)
    with pytest.raises(ObjectCorrupted):
        store.verify(sha, size)


def test_promote_source_outside_allowed_roots_rejected(tmp_path: Path) -> None:
    manager = StorageManager(tmp_path, sessionmaker())
    outside = tmp_path.parent / "outside-file.bin"
    outside.write_bytes(b"outside")
    try:
        with pytest.raises(InvalidPath):
            manager._validate_source(outside)
    finally:
        outside.unlink(missing_ok=True)


def test_promote_symlink_source_rejected(tmp_path: Path) -> None:
    manager = StorageManager(tmp_path, sessionmaker())
    staging = tmp_path / "staging" / "uploads"
    staging.mkdir(parents=True)
    real = staging / "real.bin"
    real.write_bytes(b"data")
    link = staging / "link.bin"
    link.symlink_to(real)
    with pytest.raises(InvalidPath):
        manager._validate_source(link)


def test_sealed_tree_modes_at_rest(store: ObjectStore, tmp_path: Path) -> None:
    for i in range(3):
        source = tmp_path / f"src{i}.bin"
        source.write_bytes(f"content-{i}".encode() * 100)
        sha, size = stream_sha256_file(source)
        store.seal_from(source, sha, size)
    for shard1 in (tmp_path / "objects").iterdir():
        assert shard1.stat().st_mode & 0o777 == 0o555
        for shard2 in shard1.iterdir():
            assert shard2.stat().st_mode & 0o777 == 0o555
            for obj in shard2.iterdir():
                assert obj.stat().st_mode & 0o777 == 0o444
