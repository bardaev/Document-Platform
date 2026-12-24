"""ClamAV INSTREAM client (FILE_SECURITY.md §6) — real protocol, streaming.

Stage 3 ships the client and mode semantics; the clamd container arrives with
the production security contour (stage 20f). Modes:
- off (dev/test only): scan_status=skipped, structural checks still mandatory;
- on/required: clamd must answer; unavailable/errored => fail-closed (the file
  stays quarantined, never ready).
"""

from __future__ import annotations

import socket
import struct
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from app.storage.hashing import CHUNK_SIZE

CLAMAV_TIMEOUT_S = 120


@dataclass
class ClamavResult:
    status: str  # clean | infected | error | skipped
    threat: str | None = None
    detail: str | None = None


class ClamavScanner(Protocol):
    def scan_file(self, path: Path) -> ClamavResult: ...

    def ping(self) -> bool: ...


class ClamdUnavailable(ClamavScanner):
    """Placeholder-free honest scanner: reports unavailability, never 'clean'."""

    def scan_file(self, path: Path) -> ClamavResult:
        return ClamavResult(status="error", detail="clamd not configured/unavailable")

    def ping(self) -> bool:
        return False


class ClamdInstreamClient:
    """clamd TCP INSTREAM: 4-byte BE chunk lengths, terminated by zero length."""

    def __init__(self, host: str, port: int = 3310, timeout: int = CLAMAV_TIMEOUT_S) -> None:
        self.host = host
        self.port = port
        self.timeout = timeout

    def ping(self) -> bool:
        """clamd zPING -> PONG (admission availability check, stage 4)."""
        try:
            with socket.create_connection((self.host, self.port), timeout=5) as sock:
                sock.sendall(b"zPING\0")
                return sock.recv(64).strip() == b"PONG"
        except OSError:
            return False

    def scan_file(self, path: Path) -> ClamavResult:
        try:
            with socket.create_connection((self.host, self.port), timeout=self.timeout) as sock:
                sock.sendall(b"zINSTREAM\0")
                with open(path, "rb") as handle:
                    while True:
                        chunk = handle.read(CHUNK_SIZE)
                        if not chunk:
                            break
                        sock.sendall(struct.pack(">I", len(chunk)) + chunk)
                sock.sendall(struct.pack(">I", 0))
                response = b""
                while True:
                    part = sock.recv(4096)
                    if not part:
                        break
                    response += part
                    if len(response) > 65536:
                        break
        except OSError as exc:
            return ClamavResult(status="error", detail=f"clamd connection failed: {exc.errno}")
        text = response.decode("utf-8", errors="replace").strip()
        if text.endswith("OK"):
            return ClamavResult(status="clean")
        if "FOUND" in text:
            threat = text.split(":", 1)[-1].replace("FOUND", "").strip()
            return ClamavResult(status="infected", threat=threat or "unknown")
        return ClamavResult(status="error", detail=f"unexpected clamd response: {text[:120]}")
