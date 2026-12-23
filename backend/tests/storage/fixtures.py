"""Safe synthetic fixtures for structural-scan and storage tests."""

from __future__ import annotations

import struct
import zipfile
from pathlib import Path

MINIMAL_PDF = (
    b"%PDF-1.4\n"
    b"1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n"
    b"2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj\n"
    b"3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]>>endobj\n"
    b"xref\n0 4\n0000000000 65535 f \n"
    b"trailer<</Size 4/Root 1 0 R>>\nstartxref\n9\n%%EOF\n"
)

PDF_WITH_JS = MINIMAL_PDF.replace(
    b"1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj",
    b"1 0 obj<</Type/Catalog/Pages 2 0 R/OpenAction 4 0 R>>endobj\n"
    b"4 0 obj<</Type/Action/S/JavaScript/JS(app.alert(1))>>endobj",
)


def write_png(path: Path, width: int = 8, height: int = 8) -> Path:
    """Valid minimal PNG (IHDR + IDAT + IEND), 8-bit RGB, solid color.

    For pixel-bomb tests only the header dimensions matter; keep width*height
    sane there or pass large dimensions with a tiny actual image (header-based
    checks read IHDR before any decoding).
    """
    import zlib

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + tag
            + data
            + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
        )

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    raw_rows = b"".join(b"\x00" + b"\x10\x20\x30" * width for _ in range(min(height, 16)))
    idat = zlib.compress(raw_rows)
    path.write_bytes(
        b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", idat) + chunk(b"IEND", b"")
    )
    return path


def write_zip(path: Path, entries: dict[str, bytes], compress: int = zipfile.ZIP_STORED) -> Path:
    with zipfile.ZipFile(path, "w", compression=compress) as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
    return path


def write_zip_slip(path: Path) -> Path:
    return write_zip(path, {"../../evil.txt": b"pwned"})


def write_zip_bomb(path: Path) -> Path:
    # Highly compressible payload: ratio far above 100:1.
    return write_zip(path, {"big.txt": b"A" * (20 * 1024 * 1024)}, compress=zipfile.ZIP_DEFLATED)


def write_docm(path: Path) -> Path:
    return write_zip(
        path,
        {
            "[Content_Types].xml": b"<Types/>",
            "word/document.xml": b"<document/>",
            "word/vbaProject.bin": b"\xd0\xcf\x11\xe0fake-vba",
        },
    )


def write_svg_script(path: Path) -> Path:
    path.write_text('<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>')
    return path


def write_svg_xxe(path: Path) -> Path:
    path.write_text(
        '<?xml version="1.0"?><!DOCTYPE svg [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
        '<svg xmlns="http://www.w3.org/2000/svg">&xxe;</svg>'
    )
    return path


def write_clean_svg(path: Path) -> Path:
    path.write_text('<svg xmlns="http://www.w3.org/2000/svg"><rect width="10" height="10"/></svg>')
    return path


def write_unknown(path: Path) -> Path:
    path.write_bytes(bytes(range(256)) * 4)
    return path


def write_text(path: Path, content: str = "hello world\n") -> Path:
    path.write_text(content)
    return path
