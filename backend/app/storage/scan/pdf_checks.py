"""PDF structural inspection via qpdf --json (FILE_SECURITY.md §4, no rendering).

qpdf is mandatory for PDF checks: if unavailable the scan cannot complete and
the file stays quarantined (fail-closed). JSON output is read with a size cap;
dangerous constructs are detected in the object graph, never executed.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from app.storage.errors import ToolUnavailable

MAX_PAGES = 20_000
MAX_JSON_BYTES = 64 * 1024 * 1024
QPDF_TIMEOUT_S = 120
_DANGEROUS_KEYS = {"/JavaScript", "/JS", "/OpenAction", "/AA", "/Launch", "/URI"}
_EMBEDDED_KEY = "/EmbeddedFiles"


@dataclass
class PdfVerdict:
    flags: list[str] = field(default_factory=list)
    block: bool = False
    suspicious: bool = False
    pages: int | None = None
    encrypted: bool = False
    method: str = "qpdf"


def _scan_keys(node: object, found: set[str], depth: int = 0) -> None:
    if depth > 32:
        return
    if isinstance(node, dict):
        for key, value in node.items():
            if key in _DANGEROUS_KEYS:
                found.add(key)
            if key == _EMBEDDED_KEY:
                found.add(_EMBEDDED_KEY)
            _scan_keys(value, found, depth + 1)
    elif isinstance(node, list):
        for item in node:
            _scan_keys(item, found, depth + 1)


def check_pdf(path: Path) -> PdfVerdict:
    qpdf = shutil.which("qpdf")
    if qpdf is None:
        raise ToolUnavailable("qpdf is required for PDF structural checks")
    verdict = PdfVerdict()
    proc = subprocess.Popen(
        [qpdf, "--json", str(path)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        assert proc.stdout is not None
        raw = proc.stdout.read(MAX_JSON_BYTES + 1)
        proc.wait(timeout=QPDF_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
        verdict.flags.append("qpdf_timeout")
        verdict.suspicious = True
        return verdict
    if len(raw) > MAX_JSON_BYTES:
        verdict.flags.append("pdf_too_complex")
        verdict.suspicious = True
        return verdict
    if proc.returncode == 2:
        verdict.flags.append("corrupt_pdf")
        verdict.suspicious = True
        return verdict
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        verdict.flags.append("qpdf_output_unparseable")
        verdict.suspicious = True
        return verdict
    pages = data.get("pages")
    if isinstance(pages, list):
        verdict.pages = len(pages)
        if verdict.pages > MAX_PAGES:
            verdict.flags.append("too_many_pages")
            verdict.suspicious = True
    if data.get("encrypt"):
        verdict.encrypted = True
        verdict.flags.append("encrypted")
    found: set[str] = set()
    for entry in data.get("qpdf", []):
        if isinstance(entry, dict):
            _scan_keys(entry, found)
    for key in sorted(found):
        if key == _EMBEDDED_KEY:
            verdict.flags.append("embedded_files")
        elif key in ("/JavaScript", "/JS", "/OpenAction", "/Launch"):
            verdict.flags.append(f"active_content:{key.lstrip('/')}")
            verdict.suspicious = True
        elif key == "/AA":
            verdict.flags.append("additional_actions")
            verdict.suspicious = True
        elif key == "/URI":
            verdict.flags.append("uri_actions")
    return verdict
