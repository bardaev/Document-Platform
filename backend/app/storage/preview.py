"""Previews and thumbnails: metadata/previews/<sha>/, metadata/thumbnails/<sha>/.

Real tools only (MuPDF mutool for PDF rendering, libvips for image conversion
and thumbnails — pinned project toolset). Derivatives are regenerable, never
the source of truth (D-019); source objects are never modified. Publication
is atomic (temp + rename); incomplete/corrupt results are never published.
Missing tools yield an honest diagnostic result, never a fake image.
"""

from __future__ import annotations

import os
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
        render_tmp: Path | None = None
        if format_key == "pdf":
            rendered = self._render_pdf_pages(source, sha256, pages=1)
            if rendered.status != "generated":
                return rendered
            render_tmp = Path(rendered.paths[0]).parent
            source = Path(rendered.paths[0])
        elif format_key not in _IMAGE_FORMATS:
            return PreviewResult(
                status="unsupported", sha256=sha256, detail=f"no thumbnail for {format_key}"
            )
        try:
            vips = shutil.which("vipsthumbnail")
            if vips is None:
                return PreviewResult(
                    status="tool_unavailable",
                    sha256=sha256,
                    detail="vipsthumbnail (libvips) missing",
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
                    stderr = proc.stderr.decode(errors="replace")[:200]
                    return PreviewResult(
                        status="failed",
                        sha256=sha256,
                        detail=f"vipsthumbnail failed: {stderr}",
                    )
                tmp_out.replace(thumb)
            return PreviewResult(status="generated", sha256=sha256, paths=[str(thumb)])
        finally:
            if render_tmp is not None:
                shutil.rmtree(render_tmp, ignore_errors=True)

    def _pdf_preview(self, source: Path, sha256: str, target_dir: Path) -> PreviewResult:
        # A preview is complete ONLY with the .complete marker: a partial set
        # left by a failed conversion is never reported as "exists".
        if (target_dir / ".complete").is_file():
            existing = sorted(target_dir.glob("page-*.webp"))
            if existing:
                return PreviewResult(
                    status="exists", sha256=sha256, paths=[str(p) for p in existing]
                )
        rendered = self._render_pdf_pages(source, sha256, pages=self.max_pages)
        if rendered.status != "generated":
            return rendered
        render_tmp = Path(rendered.paths[0]).parent
        try:
            vips = shutil.which("vips")
            if vips is None:
                return PreviewResult(
                    status="tool_unavailable", sha256=sha256, detail="vips (libvips) missing"
                )
            render_root = self.root / "metadata" / "previews"
            publish_tmp = Path(tempfile.mkdtemp(prefix="dp-preview-publish-", dir=render_root))
            rename_done = False
            try:
                for index, png in enumerate(rendered.paths, start=1):
                    tmp_out = publish_tmp / f"page-{index:04d}.webp"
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
                (publish_tmp / ".complete").write_text(str(len(rendered.paths)))
                # Atomic publication of the FULL set (same-FS directory rename);
                # any earlier partial directory is discarded, never merged.
                if target_dir.exists():
                    shutil.rmtree(target_dir)
                os.rename(publish_tmp, target_dir)
                rename_done = True
            finally:
                if not rename_done:
                    shutil.rmtree(publish_tmp, ignore_errors=True)
            published = sorted(target_dir.glob("page-*.webp"))
            return PreviewResult(
                status="generated", sha256=sha256, paths=[str(p) for p in published]
            )
        finally:
            shutil.rmtree(render_tmp, ignore_errors=True)

    def _render_pdf_pages(self, source: Path, sha256: str, *, pages: int) -> PreviewResult:
        """Render PNGs into a fresh temp dir; the CALLER owns its cleanup.

        Nothing is published into the final preview directory here.
        """
        mutool = shutil.which("mutool")
        if mutool is None:
            return PreviewResult(
                status="tool_unavailable", sha256=sha256, detail="mutool (MuPDF) missing"
            )
        # Render on the destination filesystem: /tmp may be a different device
        # (EXDEV) than the metadata bind mount; rename must stay same-FS.
        render_root = self.root / "metadata" / "previews"
        render_root.mkdir(parents=True, exist_ok=True)
        tmp = Path(tempfile.mkdtemp(prefix="dp-preview-", dir=render_root))
        try:
            pattern = str(tmp / "page-%04d.png")
            proc = subprocess.run(
                [mutool, "draw", "-r", str(self.dpi), "-o", pattern, str(source), f"1-{pages}"],
                capture_output=True,
                timeout=TOOL_TIMEOUT_S,
                check=False,
            )
            produced = sorted(tmp.glob("page-*.png"))
            if proc.returncode != 0 or not produced:
                shutil.rmtree(tmp, ignore_errors=True)
                return PreviewResult(
                    status="failed",
                    sha256=sha256,
                    detail=f"mutool render failed: {proc.stderr.decode(errors='replace')[:200]}",
                )
            return PreviewResult(
                status="generated", sha256=sha256, paths=[str(p) for p in produced]
            )
        except BaseException:
            shutil.rmtree(tmp, ignore_errors=True)
            raise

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
