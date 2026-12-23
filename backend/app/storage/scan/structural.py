"""Structural scan orchestrator (FILE_SECURITY.md §1/§7).

Verdict mapping:
- structural block (zip-slip/bomb, executables, pixel bomb, active SVG, XXE,
  unknown signature) => scan_status=suspicious (blocked until admin review);
- mandatory check impossible (tool missing/timeout/corrupt container) =>
  scan_status=error (fail-closed, retryable);
- ClamAV modes: off (dev/test) => skipped with honest report; on/required =>
  clean/infected/error from clamd; unavailable in on/required => error.
A file becomes ready only with scan_status clean (or skipped in off mode).
Structural checks run regardless of antivirus availability.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from app.storage.errors import ToolUnavailable
from app.storage.scan import (
    image_checks,
    ole_checks,
    pdf_checks,
    signatures,
    xml_checks,
    zip_checks,
)
from app.storage.scan.clamav import ClamavResult, ClamavScanner

SUPPORTED_FORMATS = {
    "pdf",
    "png",
    "jpeg",
    "gif",
    "tiff",
    "webp",
    "bmp",
    "zip",
    "docx",
    "xlsx",
    "pptx",
    "ooxml",
    "odf",
    "epub",
    "ole",
    "rtf",
    "svg",
    "html",
    "text",
}


class ScanReport(BaseModel):
    structural_verdict: str  # pass | warn | block | error
    scan_status: str  # clean | suspicious | error | skipped | infected
    mime: str | None = None
    format_key: str | None = None
    declared_ext: str | None = None
    ext_mismatch: bool = False
    flags: list[str] = Field(default_factory=list)
    threats: list[str] = Field(default_factory=list)
    clamav: dict[str, Any] = Field(default_factory=dict)
    details: dict[str, Any] = Field(default_factory=dict)
    duration_ms: int = 0

    @property
    def ready_allowed(self) -> bool:
        return self.scan_status in ("clean", "skipped")


def scan_file(
    path: Path,
    *,
    declared_ext: str | None = None,
    clamav_mode: str = "off",
    scanner: ClamavScanner | None = None,
) -> ScanReport:
    started = time.monotonic()
    report = ScanReport(structural_verdict="pass", scan_status="error")
    report.declared_ext = declared_ext
    report.clamav = {"mode": clamav_mode, "status": "not_performed"}

    match = signatures.detect_signature(path)
    if match is None:
        report.structural_verdict = "block"
        report.scan_status = "suspicious"
        report.flags.append("unsupported_media_type")
        report.duration_ms = int((time.monotonic() - started) * 1000)
        return report
    report.mime = match.mime
    report.format_key = match.format_key
    if match.executable:
        report.structural_verdict = "block"
        report.flags.append("executable_outside_matrix")

    if declared_ext:
        expected = _EXT_FORMAT.get(declared_ext.lower().lstrip("."))
        actual_family = _format_family(match.format_key)
        if expected is not None and expected != actual_family:
            report.ext_mismatch = True
            report.flags.append("extension_mismatch")
            if report.structural_verdict == "pass":
                report.structural_verdict = "warn"

    try:
        _run_format_checks(path, match.format_key, report)
    except ToolUnavailable as exc:
        report.structural_verdict = "error"
        report.flags.append(f"tool_unavailable:{exc}")
        report.scan_status = "error"
        report.duration_ms = int((time.monotonic() - started) * 1000)
        return report

    if report.structural_verdict == "block":
        report.scan_status = "suspicious"
    elif report.structural_verdict == "error":
        report.scan_status = "error"
    else:
        _apply_clamav(path, clamav_mode, scanner, report)

    report.duration_ms = int((time.monotonic() - started) * 1000)
    return report


def _run_format_checks(path: Path, format_key: str, report: ScanReport) -> None:
    size = path.stat().st_size
    if format_key == "zip":
        zv = zip_checks.check_zip(path, size)
        report.format_key = zv.subtype if zv.subtype != "zip" else "zip"
        report.flags.extend(zv.flags)
        report.details["zip"] = {
            "entries": zv.entry_count,
            "total_uncompressed": zv.total_uncompressed,
            "subtype": zv.subtype,
        }
        if zv.block:
            report.structural_verdict = "block"
        elif zv.suspicious:
            report.structural_verdict = "block"
            report.flags.append("zip_suspicious")
    elif format_key == "pdf":
        pv = pdf_checks.check_pdf(path)
        report.flags.extend(pv.flags)
        report.details["pdf"] = {"pages": pv.pages, "encrypted": pv.encrypted, "method": pv.method}
        if pv.block:
            report.structural_verdict = "block"
        elif pv.suspicious:
            report.structural_verdict = "block"
            report.flags.append("pdf_suspicious")
    elif format_key in ("png", "jpeg", "gif", "tiff", "webp", "bmp"):
        iv = image_checks.check_image(path, format_key)
        report.flags.extend(iv.flags)
        report.details["image"] = {"width": iv.width, "height": iv.height}
        if iv.block:
            report.structural_verdict = "block"
        elif iv.suspicious:
            report.structural_verdict = "block"
            report.flags.append("image_suspicious")
    elif format_key == "ole":
        ov = ole_checks.check_ole(path)
        report.flags.extend(ov.flags)
        if ov.suspicious:
            report.structural_verdict = "block"
        elif ov.macro and report.structural_verdict == "pass":
            report.structural_verdict = "warn"
    elif format_key in ("svg", "html"):
        xv = xml_checks.check_xml(path, format_key)
        report.flags.extend(xv.flags)
        if xv.block:
            report.structural_verdict = "block"
        elif xv.suspicious and report.structural_verdict == "pass":
            report.structural_verdict = "warn" if format_key == "html" else "block"
    elif format_key in ("text", "rtf"):
        pass
    else:
        report.flags.append("unsupported_media_type")
        report.structural_verdict = "block"


def _apply_clamav(path: Path, mode: str, scanner: ClamavScanner | None, report: ScanReport) -> None:
    if mode == "off":
        report.clamav = {"mode": "off", "status": "skipped"}
        report.scan_status = "skipped"
        return
    if scanner is None:
        report.clamav = {"mode": mode, "status": "error", "detail": "no scanner configured"}
        report.scan_status = "error"
        return
    result: ClamavResult = scanner.scan_file(path)
    report.clamav = {"mode": mode, "status": result.status}
    if result.threat:
        report.clamav["threat"] = result.threat
        report.threats.append(result.threat)
    if result.detail:
        report.clamav["detail"] = result.detail
    if result.status == "clean":
        report.scan_status = "clean"
    elif result.status == "infected":
        report.scan_status = "infected"
        report.structural_verdict = "block"
    else:
        report.scan_status = "error"


_EXT_FORMAT = {
    "pdf": "pdf",
    "png": "image",
    "jpg": "image",
    "jpeg": "image",
    "gif": "image",
    "tif": "image",
    "tiff": "image",
    "webp": "image",
    "bmp": "image",
    "zip": "zip",
    "docx": "zip",
    "xlsx": "zip",
    "pptx": "zip",
    "odt": "zip",
    "ods": "zip",
    "odp": "zip",
    "epub": "zip",
    "doc": "ole",
    "xls": "ole",
    "ppt": "ole",
    "rtf": "rtf",
    "svg": "svg",
    "html": "html",
    "htm": "html",
    "txt": "text",
    "md": "text",
    "csv": "text",
    "rst": "text",
}


def _format_family(format_key: str) -> str:
    if format_key in ("png", "jpeg", "gif", "tiff", "webp", "bmp"):
        return "image"
    if format_key in ("docx", "xlsx", "pptx", "ooxml", "odf", "epub"):
        return "zip"
    return format_key
