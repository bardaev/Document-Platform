"""Previews and thumbnails: metadata/previews/<sha>/, metadata/thumbnails/<sha>/.

Real tools only (MuPDF mutool for PDF rendering, libvips for image conversion
and thumbnails — pinned project toolset). Derivatives are regenerable, never
the source of truth (D-019); source objects are never modified. Publication
is atomic (temp + rename); incomplete/corrupt results are never published.
Missing tools yield an honest diagnostic result, never a fake image.
"""

from __future__ import annotations

import shutil
import subprocess
import tempfile
from pathlib import Path

from app.storage.errors import ObjectNotFound
from app.storage.objects import ObjectStore
from app.storage.results import PreviewResult

TOOL_TIMEOUT_S = 120
MAX_INPUT_BYTES = 512 * 1024 * 1024
_IMAGE_FORMATS = {"png", "jpeg", "gif", "tiff", "webp", "bmp"}


class PreviewGenerator:
    def __init__(
        self,
        root: Path,
        store: ObjectStore,
        *,
        dpi: int = 150,
        max_pages: int = 5,
        thumb_size: int = 320,
    ) -> None:
        self.root = root
        self.store = store
        self.dpi = dpi
        self.max_pages = max_pages
        self.thumb_size = thumb_size

    def _publish_dir(self, kind: str, sha256: str) -> Path:
        return self.root / "metadata" / kind / sha256

    def generate_preview(self, sha256: str, format_key: str) -> PreviewResult:
        source = self.store.object_path(sha256)
        if not source.is_file():
            raise ObjectNotFound(f"object file missing: {sha256[:12]}…")
        if source.stat().st_size > MAX_INPUT_BYTES:
            return PreviewResult(
                status="failed", sha256=sha256, detail="input exceeds preview size cap"
            )
        target_dir = self._publish_dir("previews", sha256)
        if format_key == "pdf":
            return self._pdf_preview(source, sha256, target_dir)
        if format_key in _IMAGE_FORMATS:
            return self._image_preview(source, sha256, target_dir)
        return PreviewResult(
            status="unsupported", sha256=sha256, detail=f"no preview for {format_key}"
        )

    def generate_thumbnail(self, sha256: str, format_key: str) -> PreviewResult:
        source = self.store.object_path(sha256)
        if not source.is_file():
            raise ObjectNotFound(f"object file missing: {sha256[:12]}…")
        target_dir = self._publish_dir("thumbnails", sha256)
        thumb = target_dir / f"thumb-{self.thumb_size}.webp"
        if thumb.exists():
            return PreviewResult(status="exists", sha256=sha256, paths=[str(thumb)])
        if format_key == "pdf":
            rendered = self._render_pdf_pages(source, sha256, pages=1)
            if rendered.status != "generated":
                return rendered
            source = Path(rendered.paths[0])
        elif format_key not in _IMAGE_FORMATS:
            return PreviewResult(
                status="unsupported", sha256=sha256, detail=f"no thumbnail for {format_key}"
            )
        vips = shutil.which("vipsthumbnail")
        if vips is None:
            return PreviewResult(
                status="tool_unavailable", sha256=sha256, detail="vipsthumbnail (libvips) missing"
            )
        target_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=target_dir) as tmp:
            tmp_out = Path(tmp) / "thumb.webp"
            proc = subprocess.run(
                [
                    vips,
                    str(source),
                    "--size",
                    f"{self.thumb_size}x{self.thumb_size}",
                    "-o",
                    str(tmp_out),
                ],
                capture_output=True,
                timeout=TOOL_TIMEOUT_S,
                check=False,
            )
            if proc.returncode != 0 or not tmp_out.is_file() or tmp_out.stat().st_size == 0:
                return PreviewResult(
                    status="failed",
                    sha256=sha256,
                    detail=f"vipsthumbnail failed: {proc.stderr.decode(errors='replace')[:200]}",
                )
            tmp_out.replace(thumb)
        return PreviewResult(status="generated", sha256=sha256, paths=[str(thumb)])

    def _pdf_preview(self, source: Path, sha256: str, target_dir: Path) -> PreviewResult:
        existing = sorted(target_dir.glob("page-*.webp")) if target_dir.is_dir() else []
        if existing:
            return PreviewResult(status="exists", sha256=sha256, paths=[str(p) for p in existing])
        rendered = self._render_pdf_pages(source, sha256, pages=self.max_pages)
        if rendered.status != "generated":
            return rendered
        vips = shutil.which("vips")
        if vips is None:
            return PreviewResult(
                status="tool_unavailable", sha256=sha256, detail="vips (libvips) missing"
            )
        target_dir.mkdir(parents=True, exist_ok=True)
        published: list[str] = []
        with tempfile.TemporaryDirectory(dir=target_dir) as tmp:
            for index, png in enumerate(rendered.paths, start=1):
                tmp_out = Path(tmp) / f"page-{index:04d}.webp"
                proc = subprocess.run(
                    [vips, "copy", png, str(tmp_out)],
                    capture_output=True,
                    timeout=TOOL_TIMEOUT_S,
                    check=False,
                )
                if proc.returncode != 0 or not tmp_out.is_file() or tmp_out.stat().st_size == 0:
                    return PreviewResult(
                        status="failed", sha256=sha256, detail="vips webp conversion failed"
                    )
                final = target_dir / tmp_out.name
                tmp_out.replace(final)
                published.append(str(final))
        return PreviewResult(status="generated", sha256=sha256, paths=published)

    def _render_pdf_pages(self, source: Path, sha256: str, *, pages: int) -> PreviewResult:
        mutool = shutil.which("mutool")
        if mutool is None:
            return PreviewResult(
                status="tool_unavailable", sha256=sha256, detail="mutool (MuPDF) missing"
            )
        # Render on the destination filesystem: /tmp may be a different device
        # (EXDEV) than the metadata bind mount; rename must stay same-FS.
        render_root = self.root / "metadata" / "previews"
        render_root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="dp-preview-", dir=render_root) as tmp:
            pattern = str(Path(tmp) / "page-%04d.png")
            proc = subprocess.run(
                [mutool, "draw", "-r", str(self.dpi), "-o", pattern, str(source), f"1-{pages}"],
                capture_output=True,
                timeout=TOOL_TIMEOUT_S,
                check=False,
            )
            produced = sorted(Path(tmp).glob("page-*.png"))
            if proc.returncode != 0 or not produced:
                return PreviewResult(
                    status="failed",
                    sha256=sha256,
                    detail=f"mutool render failed: {proc.stderr.decode(errors='replace')[:200]}",
                )
            staged_dir = self._publish_dir("previews", sha256) / ".rendered"
            staged_dir.mkdir(parents=True, exist_ok=True)
            staged: list[str] = []
            for png in produced:
                target = staged_dir / png.name
                png.replace(target)
                staged.append(str(target))
        return PreviewResult(status="generated", sha256=sha256, paths=staged)

    def _image_preview(self, source: Path, sha256: str, target_dir: Path) -> PreviewResult:
        vips = shutil.which("vips")
        if vips is None:
            return PreviewResult(
                status="tool_unavailable", sha256=sha256, detail="vips (libvips) missing"
            )
        target_dir.mkdir(parents=True, exist_ok=True)
        final = target_dir / "image.webp"
        if final.exists():
            return PreviewResult(status="exists", sha256=sha256, paths=[str(final)])
        with tempfile.TemporaryDirectory(dir=target_dir) as tmp:
            tmp_out = Path(tmp) / "image.webp"
            proc = subprocess.run(
                [vips, "copy", str(source), str(tmp_out)],
                capture_output=True,
                timeout=TOOL_TIMEOUT_S,
                check=False,
            )
            if proc.returncode != 0 or not tmp_out.is_file() or tmp_out.stat().st_size == 0:
                return PreviewResult(
                    status="failed",
                    sha256=sha256,
                    detail=f"vips copy failed: {proc.stderr.decode(errors='replace')[:200]}",
                )
            tmp_out.replace(final)
        return PreviewResult(status="generated", sha256=sha256, paths=[str(final)])
