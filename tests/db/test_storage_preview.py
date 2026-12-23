"""Preview/thumbnail generation with REAL pinned tools inside the api image."""

from __future__ import annotations

import shutil
import uuid
from pathlib import Path

import psycopg
import pytest

from .test_storage_promote import _png_bytes, _stage

pytestmark = pytest.mark.skipif(
    shutil.which("mutool") is None or shutil.which("vips") is None,
    reason="mutool/vips not available in this environment",
)


def _valid_pdf() -> bytes:
    """Structurally correct one-page PDF (valid xref offsets) renderable by MuPDF."""
    stream = b"BT /F1 24 Tf 72 720 Td (Hello) Tj ET"
    objs = [
        b"<</Type/Catalog/Pages 2 0 R>>",
        b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
        b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]"
        b"/Resources<</Font<</F1 4 0 R>>>>/Contents 5 0 R>>",
        b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>",
        b"<</Length " + str(len(stream)).encode() + b">>stream\n" + stream + b"\nendstream",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, body in enumerate(objs, start=1):
        offsets.append(len(out))
        out += f"{i} 0 obj".encode() + body + b"endobj\n"
    xref_pos = len(out)
    out += f"xref\n0 {len(objs) + 1}\n".encode()
    out += b"0000000000 65535 f \n"
    for off in offsets:
        out += f"{off:010d} 00000 n \n".encode()
    out += f"trailer<</Size {len(objs) + 1}/Root 1 0 R>>\nstartxref\n{xref_pos}\n%%EOF\n".encode()
    return bytes(out)


def test_pdf_preview_and_thumbnail_real_tools(
    sm: object, rw: psycopg.Connection, user_id: str, clamav_mode: object
) -> None:
    from app.storage.service import StorageManager

    manager: StorageManager = sm  # type: ignore[assignment]
    source = manager.staging_uploads / str(uuid.uuid4())
    source.write_bytes(_valid_pdf())
    with manager.session_factory() as session:
        result = manager.promote(
            session, source=source, owner_id=uuid.UUID(user_id), name="doc.pdf", declared_ext="pdf"
        )
    assert not result.quarantined
    preview = manager.generate_preview(result.sha256, "pdf")
    assert preview.status == "generated", preview.detail
    assert all(Path(p).is_file() and Path(p).stat().st_size > 0 for p in preview.paths)
    again = manager.generate_preview(result.sha256, "pdf")
    assert again.status == "exists"
    thumb = manager.generate_thumbnail(result.sha256, "pdf")
    assert thumb.status == "generated", thumb.detail
    assert manager.store.exists(result.sha256)  # source object untouched


def test_corrupt_pdf_preview_fails_no_publish(
    sm: object, rw: psycopg.Connection, user_id: str, clamav_mode: object
) -> None:
    from app.storage.service import StorageManager

    manager: StorageManager = sm  # type: ignore[assignment]
    source = manager.staging_uploads / str(uuid.uuid4())
    source.write_bytes(b"%PDF-1.4\nbroken beyond repair")
    sha, size = __import__("hashlib").sha256(source.read_bytes()).hexdigest(), source.stat().st_size
    manager.store.seal_from(source, sha, size)
    preview = manager.generate_preview(sha, "pdf")
    assert preview.status == "failed"
    assert not preview.paths
    assert not list((manager.root / "metadata" / "previews" / sha).glob("page-*.webp"))


def test_png_preview_real_tools(sm: object, user_id: str, clamav_mode: object) -> None:
    from app.storage.service import StorageManager

    manager: StorageManager = sm  # type: ignore[assignment]
    with manager.session_factory() as session:
        result = manager.promote(
            session,
            source=_stage(manager, _png_bytes(16, 16)),
            owner_id=uuid.UUID(user_id),
            name="p.png",
        )
    preview = manager.generate_preview(result.sha256, "png")
    assert preview.status == "generated", preview.detail
    thumb = manager.generate_thumbnail(result.sha256, "png")
    assert thumb.status == "generated", thumb.detail
