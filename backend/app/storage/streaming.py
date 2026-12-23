"""Streaming file IO: atomic writes, chunked reads, verified cross-FS copies.

All operations use fixed 8 MiB chunks; no whole-file reads, no BytesIO buffers.
Atomic publication: write temp in the destination directory -> fsync ->
os.replace -> fsync directory. Cross-filesystem moves fall back to
copy -> verify -> fsync -> atomic rename (EXDEV-safe).
"""

from __future__ import annotations

import errno
import os
import shutil
import tempfile
from collections.abc import Iterator
from pathlib import Path

from app.storage.errors import InvalidRange, ObjectNotFound, StorageError
from app.storage.hashing import CHUNK_SIZE, stream_sha256_file


def fsync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def atomic_write_from_stream(
    target: Path,
    source: Iterator[bytes] | Path,
    *,
    mode: int = 0o640,
) -> int:
    """Atomically publish `target` from a chunk iterator or a source file.

    Returns bytes written. On any failure the partial temp file is removed and
    the target is never left partially written.
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=".tmp-")
    tmp = Path(tmp_name)
    size = 0
    try:
        with os.fdopen(fd, "wb") as out:
            if isinstance(source, Path):
                with open(source, "rb") as inp:
                    while True:
                        chunk = inp.read(CHUNK_SIZE)
                        if not chunk:
                            break
                        out.write(chunk)
                        size += len(chunk)
            else:
                for chunk in source:
                    out.write(chunk)
                    size += len(chunk)
            out.flush()
            os.fsync(out.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, target)
        fsync_directory(target.parent)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return size


def move_into_place(source: Path, target: Path, *, mode: int = 0o444) -> None:
    """Move source to target atomically; EXDEV falls back to copy+verify+rename.

    The source is consumed (renamed or copied+removed). Target must not exist:
    callers guarantee immutability (no overwrite of sealed objects).
    """
    if target.exists():
        raise StorageError("target already exists; objects are never overwritten")
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.rename(source, target)
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
        expected_sha, expected_size = stream_sha256_file(source)
        fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=".tmp-")
        tmp = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as out, open(source, "rb") as inp:
                while True:
                    chunk = inp.read(CHUNK_SIZE)
                    if not chunk:
                        break
                    out.write(chunk)
                out.flush()
                os.fsync(out.fileno())
            actual_sha, actual_size = stream_sha256_file(tmp)
            if actual_sha != expected_sha or actual_size != expected_size:
                raise StorageError("cross-device copy verification failed")
            os.chmod(tmp, mode)
            os.replace(tmp, target)
            fsync_directory(target.parent)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        source.unlink()
    os.chmod(target, mode)
    fsync_directory(target.parent)


def iter_file_chunks(path: Path, start: int = 0, end: int | None = None) -> Iterator[bytes]:
    """Yield chunks of [start, end) (end exclusive); validates the range.

    `end=None` means EOF. Raises InvalidRange for unsatisfiable ranges and
    ObjectNotFound for missing files. File descriptor is always closed.
    """
    if not path.is_file():
        raise ObjectNotFound(f"object file missing: {path.name}")
    size = path.stat().st_size
    if start < 0 or (end is not None and (end < start or end > size)) or start > size:
        raise InvalidRange(f"range {start}-{end} not satisfiable for size {size}")
    remaining = (size if end is None else end) - start
    with open(path, "rb") as handle:
        handle.seek(start)
        while remaining > 0:
            chunk = handle.read(min(CHUNK_SIZE, remaining))
            if not chunk:
                break
            remaining -= len(chunk)
            yield chunk


def copy_stream_verified(source: Path, target: Path) -> tuple[str, int]:
    """Copy source to target (atomic publish) and verify SHA256/size.

    Returns (sha256, size) of the copied content. Used for workdir input copies
    and any cross-FS transfer requiring integrity proof.
    """
    expected_sha, expected_size = stream_sha256_file(source)
    atomic_write_from_stream(target, source, mode=0o640)
    actual_sha, actual_size = stream_sha256_file(target)
    if actual_sha != expected_sha or actual_size != expected_size:
        target.unlink(missing_ok=True)
        raise StorageError("copy verification failed")
    return actual_sha, actual_size


def disk_usage(path: Path) -> tuple[int, int, int]:
    """(total, used, free) bytes for the filesystem holding path."""
    usage = shutil.disk_usage(path)
    return usage.total, usage.used, usage.free
