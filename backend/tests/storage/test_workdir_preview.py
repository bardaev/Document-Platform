from __future__ import annotations

import shutil
import uuid
from pathlib import Path

import pytest

from app.storage.errors import InvalidPath, ObjectNotFound
from app.storage.hashing import stream_sha256_file
from app.storage.objects import ObjectStore
from app.storage.preview import PreviewGenerator
from app.storage.workdir import WorkdirManager
from tests.storage import fixtures


@pytest.fixture
def store(tmp_path: Path) -> ObjectStore:
    (tmp_path / "metadata" / "locks").mkdir(parents=True)
    return ObjectStore(tmp_path)


def test_allocate_idempotent_and_isolated(tmp_path: Path) -> None:
    manager = WorkdirManager(tmp_path)
    job_a = str(uuid.uuid4())
    job_b = str(uuid.uuid4())
    first = manager.allocate(job_a)
    assert first.created
    again = manager.allocate(job_a)
    assert not again.created
    other = manager.allocate(job_b)
    assert other.path != first.path
    for sub in ("input", "output", "tmp"):
        assert (Path(first.path) / sub).is_dir()


def test_workdir_traversal_rejected(tmp_path: Path) -> None:
    manager = WorkdirManager(tmp_path)
    with pytest.raises(InvalidPath):
        manager.allocate("../../escape")
    with pytest.raises(InvalidPath):
        manager.cleanup("not-a-uuid")


def test_workdir_symlink_rejected(tmp_path: Path) -> None:
    manager = WorkdirManager(tmp_path)
    manager.work_root.mkdir(parents=True)
    job_id = str(uuid.uuid4())
    outside = tmp_path / "outside"
    outside.mkdir()
    (manager.work_root / job_id).symlink_to(outside, target_is_directory=True)
    with pytest.raises(InvalidPath):
        manager.allocate(job_id)


def test_link_input_hardlink_readonly(tmp_path: Path, store: ObjectStore) -> None:
    source = tmp_path / "obj.bin"
    source.write_bytes(b"input object" * 100)
    sha, size = stream_sha256_file(source)
    store.seal_from(source, sha, size)
    manager = WorkdirManager(tmp_path)
    job_id = str(uuid.uuid4())
    manager.allocate(job_id)
    linked = manager.link_input(job_id, sha, store)
    assert linked.read_bytes() == b"input object" * 100
    assert linked.stat().st_ino == store.object_path(sha).stat().st_ino
    assert linked.stat().st_mode & 0o222 == 0  # no write bits
    manager.cleanup(job_id)
    assert store.object_path(sha).is_file()  # source object untouched
    assert not Path(manager.job_dir(job_id)).exists()
    assert not manager.cleanup(job_id)  # idempotent


def test_copy_input_writable_private(tmp_path: Path, store: ObjectStore) -> None:
    source = tmp_path / "obj.bin"
    source.write_bytes(b"copy me" * 100)
    sha, size = stream_sha256_file(source)
    store.seal_from(source, sha, size)
    manager = WorkdirManager(tmp_path)
    job_id = str(uuid.uuid4())
    manager.allocate(job_id)
    copied = manager.copy_input(job_id, sha, store)
    assert copied.stat().st_ino != store.object_path(sha).stat().st_ino
    copied.chmod(0o644)
    copied.write_bytes(b"modified copy")
    assert store.object_path(sha).read_bytes() == b"copy me" * 100


def test_link_input_missing_object(tmp_path: Path, store: ObjectStore) -> None:
    manager = WorkdirManager(tmp_path)
    job_id = str(uuid.uuid4())
    manager.allocate(job_id)
    with pytest.raises(ObjectNotFound):
        manager.link_input(job_id, "a" * 64, store)


def test_preview_tool_unavailable_honest(
    tmp_path: Path, store: ObjectStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(shutil, "which", lambda name: None)
    source = tmp_path / "img.png"
    fixtures.write_png(source)
    sha, size = stream_sha256_file(source)
    store.seal_from(source, sha, size)
    gen = PreviewGenerator(tmp_path, store)
    result = gen.generate_preview(sha, "png")
    assert result.status == "tool_unavailable"
    assert not result.paths


def test_preview_unsupported_format(tmp_path: Path, store: ObjectStore) -> None:
    source = tmp_path / "data.bin"
    source.write_bytes(b"binary" * 100)
    sha, size = stream_sha256_file(source)
    store.seal_from(source, sha, size)
    gen = PreviewGenerator(tmp_path, store)
    result = gen.generate_preview(sha, "ole")
    assert result.status == "unsupported"


@pytest.mark.skipif(shutil.which("vips") is None, reason="vips (libvips) not installed on host")
def test_image_preview_real_tool(tmp_path: Path, store: ObjectStore) -> None:
    source = tmp_path / "img.png"
    fixtures.write_png(source, width=16, height=16)
    sha, size = stream_sha256_file(source)
    store.seal_from(source, sha, size)
    gen = PreviewGenerator(tmp_path, store)
    result = gen.generate_preview(sha, "png")
    assert result.status == "generated"
    assert Path(result.paths[0]).is_file()
    assert Path(result.paths[0]).stat().st_size > 0
    again = gen.generate_preview(sha, "png")
    assert again.status == "exists"
    thumb = gen.generate_thumbnail(sha, "png")
    assert thumb.status == "generated"
