"""Streaming SHA256 and size computation (8 MiB chunks, STORAGE.md §10).

Never reads a whole file into RAM; memory use is bounded by CHUNK_SIZE.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import BinaryIO

CHUNK_SIZE = 8 * 1024 * 1024  # 8 MiB — project-wide streaming chunk


def stream_sha256_file(path: Path) -> tuple[str, int]:
    """Return (sha256_hex, size) reading the file in fixed-size chunks."""
    digest = hashlib.sha256()
    size = 0
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(CHUNK_SIZE)
            if not chunk:
                break
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def stream_sha256_handle(handle: BinaryIO) -> tuple[str, int]:
    """Hash an open binary handle from its current position to EOF."""
    digest = hashlib.sha256()
    size = 0
    while True:
        chunk = handle.read(CHUNK_SIZE)
        if not chunk:
            break
        digest.update(chunk)
        size += len(chunk)
    return digest.hexdigest(), size
