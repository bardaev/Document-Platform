"""MIME detection by own signature table (D-016 — no python-magic/libmagic).

Extension is never proof of format; mismatches are reported, not trusted.
Only formats listed here are claimed as supported.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

HEADER_READ = 4096
TEXT_SAMPLE = 64 * 1024


@dataclass(frozen=True)
class SignatureMatch:
    mime: str
    format_key: str
    executable: bool = False


_SIGNATURES: tuple[tuple[bytes, str, str], ...] = (
    (b"%PDF-", "application/pdf", "pdf"),
    (b"\x89PNG\r\n\x1a\n", "image/png", "png"),
    (b"\xff\xd8\xff", "image/jpeg", "jpeg"),
    (b"GIF87a", "image/gif", "gif"),
    (b"GIF89a", "image/gif", "gif"),
    (b"II\x2a\x00", "image/tiff", "tiff"),
    (b"MM\x00\x2a", "image/tiff", "tiff"),
    (b"BM", "image/bmp", "bmp"),
    (b"PK\x03\x04", "application/zip", "zip"),
    (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1", "application/x-ole-storage", "ole"),
    (b"{\\rtf", "application/rtf", "rtf"),
    (b"\x7fELF", "application/x-elf", "elf"),
    (b"MZ", "application/x-dosexec", "pe"),
)


def detect_signature(path: Path) -> SignatureMatch | None:
    """Detect format from leading bytes; WebP/SVG/HTML/text need extra probing."""
    with open(path, "rb") as handle:
        header = handle.read(HEADER_READ)
    for magic, mime, key in _SIGNATURES:
        if header.startswith(magic):
            if key in ("elf", "pe"):
                return SignatureMatch(mime, key, executable=True)
            return SignatureMatch(mime, key)
    if header[:4] == b"RIFF" and header[8:12] == b"WEBP":
        return SignatureMatch("image/webp", "webp")
    text_probe = _text_probe(path)
    if text_probe is not None:
        lowered = text_probe.lstrip().lower()
        if "<svg" in lowered[:4096]:
            return SignatureMatch("image/svg+xml", "svg")
        if lowered.startswith("<?xml") or "<html" in lowered[:4096]:
            return SignatureMatch("text/html", "html")
        return SignatureMatch("text/plain", "text")
    return None


def _text_probe(path: Path) -> str | None:
    """Heuristic: valid UTF-8 with low control-char ratio => text."""
    with open(path, "rb") as handle:
        sample = handle.read(TEXT_SAMPLE)
    if not sample:
        return ""
    try:
        text = sample.decode("utf-8")
    except UnicodeDecodeError:
        return None
    control = sum(1 for ch in text if ord(ch) < 32 and ch not in "\t\n\r")
    if control / max(len(text), 1) > 0.01:
        return None
    return text


def zip_container_subtype(names: list[str]) -> str:
    """Distinguish OOXML/ODF/epub inside a ZIP container by entry names."""
    name_set = set(names)
    if "[Content_Types].xml" in name_set:
        if any(n.startswith("word/") for n in name_set):
            return "docx"
        if any(n.startswith("xl/") for n in name_set):
            return "xlsx"
        if any(n.startswith("ppt/") for n in name_set):
            return "pptx"
        return "ooxml"
    if "mimetype" in name_set:
        if "META-INF/container.xml" in name_set:
            return "epub"
        return "odf"
    return "zip"
