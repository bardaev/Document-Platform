#!/usr/bin/env python3
"""Worker tooling self-check.

Prints a JSON manifest of installed conversion tools and apt package versions.
Exits non-zero if any required tool is missing or fails to report its version.
Used as the stage-1 image default command and by infra tests; the baked manifest
lives at /opt/worker-tools/manifest.json.
"""

from __future__ import annotations

import json
import subprocess
import sys

TOOLS: dict[str, list[str]] = {
    "libreoffice": ["soffice", "--version"],
    "pandoc": ["pandoc", "--version"],
    "qpdf": ["qpdf", "--version"],
    "poppler": ["pdfinfo", "-v"],
    "mupdf": ["mutool", "-v"],
    "ocrmypdf": ["ocrmypdf", "--version"],
    "tesseract": ["tesseract", "--version"],
    "libvips": ["vips", "--version"],
    "imagemagick": ["magick", "--version"],
    "verapdf": ["verapdf", "--version"],
    "restic": ["restic", "version"],
    "java": ["java", "-version"],
    "ghostscript": ["gs", "--version"],
}


def first_line(command: list[str], timeout: int = 120) -> str:
    result = subprocess.run(
        command, capture_output=True, text=True, timeout=timeout, check=False
    )
    output = (result.stdout or "") + (result.stderr or "")
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    if result.returncode != 0 or not lines:
        raise RuntimeError(f"{' '.join(command)} failed (exit {result.returncode})")
    return lines[0]


def apt_versions() -> dict[str, str]:
    result = subprocess.run(
        ["dpkg-query", "-W", "-f=${Package}=${Version}\n"],
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    packages: dict[str, str] = {}
    for line in result.stdout.splitlines():
        if "=" in line:
            name, version = line.split("=", 1)
            packages[name] = version
    return packages


def main() -> int:
    tools: dict[str, str] = {}
    failures: list[str] = []
    for name, command in TOOLS.items():
        try:
            tools[name] = first_line(command)
        except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
            failures.append(f"{name}: {exc}")
    if failures:
        for failure in failures:
            print(f"MISSING/FAILED: {failure}", file=sys.stderr)
        return 1
    manifest = {"tools": tools, "apt": apt_versions()}
    print(json.dumps(manifest, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
