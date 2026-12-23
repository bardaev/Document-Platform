"""Content-addressed object store (filesystem layer, STORAGE.md §2).

Objects are immutable: files 0444, shard directories sealed 0555 at rest.
Promotion never overwrites an existing object; identical content deduplicates.
Sealed directories are temporarily unlocked under an exclusive flock (lock
files live in writable metadata/locks/) so concurrent promotes are serialized
per storage root and cannot observe a half-sealed tree.
"""

from __future__ import annotations

import fcntl
import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from app.storage.errors import (
    InvalidPath,
    ObjectCorrupted,
    ObjectNotFound,
)
from app.storage.hashing import stream_sha256_file
from app.storage.paths import object_relpath, resolve_inside
from app.storage.streaming import (
    fsync_directory,
    iter_file_chunks,
    move_into_place,
)

OBJECT_FILE_MODE = 0o444
SEALED_DIR_MODE = 0o555
OPEN_DIR_MODE = 0o755


class ObjectStore:
    """Filesystem operations on sealed content-addressed objects."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.objects_root = root / "objects"
        self.lock_dir = root / "metadata" / "locks"

    def object_path(self, sha256: str) -> Path:
        return resolve_inside(self.root, object_relpath(sha256))

    def exists(self, sha256: str) -> bool:
        return self.object_path(sha256).is_file()

    @contextmanager
    def _locked(self) -> Iterator[None]:
        self.lock_dir.mkdir(parents=True, exist_ok=True)
        lock_path = self.lock_dir / "objects.lock"
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o640)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def _unseal_parents(self, target: Path) -> list[Path]:
        """Temporarily make shard dirs writable; return ALL dirs to seal at rest.

        Includes dirs that do not exist yet (created during placement) so every
        shard directory ends sealed 0555, not only previously-sealed ones.
        """
        changed: list[Path] = []
        for parent in (target.parent, target.parent.parent, self.objects_root):
            if parent.exists() and parent.stat().st_mode & 0o200 == 0:
                parent.chmod(OPEN_DIR_MODE)
            changed.append(parent)
        return changed

    def _seal(self, target: Path, changed: list[Path]) -> None:
        target.chmod(OBJECT_FILE_MODE)
        for parent in changed:
            parent.chmod(SEALED_DIR_MODE)
        fsync_directory(target.parent)

    def seal_from(self, source: Path, sha256: str, size: int) -> Path:
        """Place verified content as an immutable object (idempotent dedup).

        The source is re-hashed here (streaming, fixed chunks): placement and
        dedup never trust caller-supplied sha256/size alone. An existing
        object is accepted as a dedup target only after its actual content
        matches sha256 AND size; a corrupted existing object raises
        ObjectCorrupted instead of being served as a dedup result. Mismatches
        never overwrite or place anything. Returns the object path; the
        source is consumed only when placed.
        """
        actual_sha, actual_size = stream_sha256_file(source)
        if actual_sha != sha256 or actual_size != size:
            raise ObjectCorrupted(
                f"source content does not match expected sha256/size for {sha256[:12]}…"
            )
        target = self.object_path(sha256)
        with self._locked():
            if target.exists():
                existing_sha, existing_size = stream_sha256_file(target)
                if existing_sha != sha256 or existing_size != size:
                    raise ObjectCorrupted(f"existing object content mismatch for {sha256[:12]}…")
                return target
            changed = self._unseal_parents(target)
            try:
                move_into_place(source, target, mode=OBJECT_FILE_MODE)
            except BaseException:
                for parent in changed:
                    if parent.exists():
                        parent.chmod(SEALED_DIR_MODE)
                raise
            self._seal(target, changed)
        return target

    def verify(self, sha256: str, expected_size: int | None = None) -> tuple[str, int]:
        """Streaming SHA256 + size check of a sealed object."""
        path = self.object_path(sha256)
        if not path.is_file():
            raise ObjectNotFound(f"object file missing: {sha256[:12]}…")
        actual_sha, actual_size = stream_sha256_file(path)
        if actual_sha != sha256:
            raise ObjectCorrupted(f"sha256 mismatch for {sha256[:12]}…")
        if expected_size is not None and actual_size != expected_size:
            raise ObjectCorrupted(f"size mismatch for {sha256[:12]}…")
        return actual_sha, actual_size

    def open_range(self, sha256: str, start: int = 0, end: int | None = None) -> Iterator[bytes]:
        """Chunked read of [start, end); low-level primitive for future HTTP Range."""
        return iter_file_chunks(self.object_path(sha256), start, end)

    def remove(self, sha256: str) -> bool:
        """Remove a sealed object file (GC only, under lock). Returns True if removed."""
        target = self.object_path(sha256)
        with self._locked():
            if not target.exists():
                return False
            changed = self._unseal_parents(target)
            try:
                target.unlink()
            finally:
                for parent in changed:
                    parent.chmod(SEALED_DIR_MODE)
            return True

    def walk_object_files(self) -> Iterator[Path]:
        """Iterate physical object files (integrity sweep / orphan detection)."""
        if not self.objects_root.is_dir():
            return
        for shard1 in sorted(self.objects_root.iterdir()):
            if not shard1.is_dir() or len(shard1.name) != 2:
                continue
            for shard2 in sorted(shard1.iterdir()):
                if not shard2.is_dir() or len(shard2.name) != 2:
                    continue
                for obj in sorted(shard2.iterdir()):
                    if obj.is_file() and not obj.is_symlink():
                        yield obj

    def quarantine_path(self, sha256: str) -> Path:
        if not object_relpath(sha256):  # validates sha format
            raise InvalidPath("invalid sha256")
        return resolve_inside(self.root, f"quarantine/{sha256}")
