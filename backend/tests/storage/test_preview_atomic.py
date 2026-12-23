"""Atomic full-set PDF preview publication (audit regression, fake tools).

A failed conversion of ANY page must publish nothing; a partial directory
(e.g. left by an older code path) must never be reported as status=exists.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from app.storage.hashing import stream_sha256_file
from app.storage.objects import ObjectStore
from app.storage.preview import PreviewGenerator
from tests.storage import fixtures


@pytest.fixture
def store(tmp_path: Path) -> ObjectStore:
    (tmp_path / "metadata" / "locks").mkdir(parents=True)
    return ObjectStore(tmp_path)


@pytest.fixture
def pdf_object(tmp_path: Path, store: ObjectStore) -> str:
    source = tmp_path / "doc.pdf"
    source.write_bytes(fixtures.MINIMAL_PDF)
    sha, size = stream_sha256_file(source)
    store.seal_from(source, sha, size)
    return sha


class _FakeTools:
    """mutool renders 3 pages; vips fails on the configured page index."""

    def __init__(self, fail_index: int | None) -> None:
        self.fail_index = fail_index
        self.vips_calls = 0

    def which(self, name: str) -> str:
        return f"/fake/bin/{name}"

    def run(self, cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        tool = Path(cmd[0]).name
        if tool == "mutool":
            pattern = cmd[cmd.index("-o") + 1]
            for index in (1, 2, 3):
                Path(pattern.replace("%04d", f"{index:04d}")).write_bytes(b"png-data")
            return subprocess.CompletedProcess(cmd, 0, b"", b"")
        if tool == "vips":
            self.vips_calls += 1
            out = Path(cmd[-1])
            if self.fail_index is not None and out.name == f"page-{self.fail_index:04d}.webp":
                return subprocess.CompletedProcess(cmd, 1, b"", b"conversion boom")
            out.write_bytes(b"webp-data")
            return subprocess.CompletedProcess(cmd, 0, b"", b"")
        raise AssertionError(f"unexpected tool invocation: {cmd}")


def _install(monkeypatch: pytest.MonkeyPatch, tools: _FakeTools) -> None:
    monkeypatch.setattr(shutil, "which", tools.which)
    monkeypatch.setattr(subprocess, "run", tools.run)


def test_page_conversion_failure_publishes_nothing(
    tmp_path: Path, store: ObjectStore, pdf_object: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    tools = _FakeTools(fail_index=2)
    _install(monkeypatch, tools)
    gen = PreviewGenerator(tmp_path, store)
    result = gen.generate_preview(pdf_object, "pdf")
    assert result.status == "failed"
    assert not result.paths
    target = tmp_path / "metadata" / "previews" / pdf_object
    assert not target.exists()  # nothing published, not even a partial directory
    render_root = tmp_path / "metadata" / "previews"
    assert not list(render_root.glob("dp-preview-*"))  # temp dirs cleaned

    # Retry with all conversions succeeding: full set published atomically.
    tools.fail_index = None
    generated = gen.generate_preview(pdf_object, "pdf")
    assert generated.status == "generated"
    assert len(generated.paths) == 3
    assert (target / ".complete").is_file()
    again = gen.generate_preview(pdf_object, "pdf")
    assert again.status == "exists"
    assert len(again.paths) == 3


def test_partial_legacy_directory_is_not_exists(
    tmp_path: Path, store: ObjectStore, pdf_object: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "metadata" / "previews" / pdf_object
    target.mkdir(parents=True)
    (target / "page-0001.webp").write_bytes(b"partial legacy page")  # no .complete marker
    tools = _FakeTools(fail_index=None)
    _install(monkeypatch, tools)
    gen = PreviewGenerator(tmp_path, store)
    result = gen.generate_preview(pdf_object, "pdf")
    assert result.status == "generated"  # regenerated, NOT "exists"
    assert len(result.paths) == 3
    assert (target / ".complete").is_file()


def test_render_failure_leaves_no_staging(
    tmp_path: Path, store: ObjectStore, pdf_object: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(shutil, "which", lambda name: f"/fake/bin/{name}")

    def failing_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        return subprocess.CompletedProcess(cmd, 1, b"", b"render boom")

    monkeypatch.setattr(subprocess, "run", failing_run)
    gen = PreviewGenerator(tmp_path, store)
    result = gen.generate_preview(pdf_object, "pdf")
    assert result.status == "failed"
    render_root = tmp_path / "metadata" / "previews"
    assert not list(render_root.glob("dp-preview-*"))
    assert not (render_root / pdf_object).exists()
