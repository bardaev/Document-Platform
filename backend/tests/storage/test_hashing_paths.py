from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from app.storage.errors import InvalidPath
from app.storage.hashing import CHUNK_SIZE, stream_sha256_file
from app.storage.paths import (
    object_relpath,
    resolve_inside,
    sanitize_name,
    validate_job_id,
)


def test_stream_sha256_matches_reference(tmp_path: Path) -> None:
    payload = bytes(range(256)) * (CHUNK_SIZE // 256 + 3)  # spans multiple chunks
    target = tmp_path / "data.bin"
    target.write_bytes(payload)
    sha, size = stream_sha256_file(target)
    assert sha == hashlib.sha256(payload).hexdigest()
    assert size == len(payload)


def test_stream_sha256_empty(tmp_path: Path) -> None:
    target = tmp_path / "empty"
    target.write_bytes(b"")
    sha, size = stream_sha256_file(target)
    assert sha == hashlib.sha256(b"").hexdigest()
    assert size == 0


def test_object_relpath_sharding() -> None:
    sha = "ab" + "cd" + "e" * 60
    assert object_relpath(sha) == f"objects/ab/cd/{sha}"
    with pytest.raises(InvalidPath):
        object_relpath("not-a-sha")
    with pytest.raises(InvalidPath):
        object_relpath("AB" + "e" * 62)


def test_sanitize_name_rules() -> None:
    assert sanitize_name("  report.pdf  ") == "report.pdf"
    assert sanitize_name("a/b\\c.txt") == "abc.txt"
    assert sanitize_name("naïve.txt") == "naïve.txt"
    with pytest.raises(InvalidPath):
        sanitize_name("...")
    with pytest.raises(InvalidPath):
        sanitize_name("\x00\x01")
    with pytest.raises(InvalidPath):
        sanitize_name("x" * 256)
    with pytest.raises(InvalidPath):
        sanitize_name("CON")


def test_resolve_inside_rejects_traversal(tmp_path: Path) -> None:
    with pytest.raises(InvalidPath):
        resolve_inside(tmp_path, "../escape")
    with pytest.raises(InvalidPath):
        resolve_inside(tmp_path, "/etc/passwd")
    ok = resolve_inside(tmp_path, "objects/ab/cd/file")
    assert ok.is_relative_to(tmp_path)


def test_resolve_inside_rejects_symlink_escape(tmp_path: Path) -> None:
    outside = tmp_path.parent / "outside-target"
    outside.mkdir(exist_ok=True)
    link = tmp_path / "link"
    link.symlink_to(outside, target_is_directory=True)
    with pytest.raises(InvalidPath):
        resolve_inside(tmp_path, "link/file")


def test_validate_job_id() -> None:
    import uuid

    value = str(uuid.uuid4())
    assert validate_job_id(value) == value
    with pytest.raises(InvalidPath):
        validate_job_id("../../etc")
    with pytest.raises(InvalidPath):
        validate_job_id("not-a-uuid")
