"""Job work directories: work/<job_id>/{input,output,tmp} (STORAGE.md §5).

UUID-only addressing, traversal/symlink protection, idempotent create/cleanup.
Inputs are hardlinked read-only (0444 shared inode) or copied when hardlinks
are impossible (EXDEV) or the format needs write-adjacent files. Source
objects are never modified through a workdir.
"""

from __future__ import annotations

import errno
import os
import shutil
from pathlib import Path

from app.storage.errors import InvalidPath, ObjectNotFound, WorkdirError
from app.storage.objects import ObjectStore
from app.storage.paths import resolve_inside, validate_job_id
from app.storage.results import WorkdirResult
from app.storage.streaming import copy_stream_verified

WORKDIR_MODE = 0o750


class WorkdirManager:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.work_root = root / "work"

    def job_dir(self, job_id: str) -> Path:
        validated = validate_job_id(job_id)
        if (self.work_root / validated).is_symlink():
            raise InvalidPath("workdir must not be a symlink")
        path = resolve_inside(self.root, f"work/{validated}")
        if path.is_symlink():
            raise InvalidPath("workdir must not be a symlink")
        return path

    def allocate(self, job_id: str) -> WorkdirResult:
        path = self.job_dir(job_id)
        created = False
        if not path.exists():
            path.mkdir(parents=True, mode=WORKDIR_MODE)
            created = True
        for sub in ("input", "output", "tmp"):
            sub_path = path / sub
            if not sub_path.exists():
                sub_path.mkdir(mode=WORKDIR_MODE)
        return WorkdirResult(job_id=validate_job_id(job_id), path=str(path), created=created)

    def link_input(self, job_id: str, sha256: str, store: ObjectStore) -> Path:
        """Hardlink a sealed object into input/ (read-only); EXDEV -> verified copy."""
        source = store.object_path(sha256)
        if not source.is_file():
            raise ObjectNotFound(f"object file missing: {sha256[:12]}…")
        target = self.job_dir(job_id) / "input" / sha256
        if target.exists():
            return target
        try:
            os.link(source, target)
        except OSError as exc:
            if exc.errno != errno.EXDEV:
                raise WorkdirError(f"hardlink failed: {exc.errno}") from exc
            copy_stream_verified(source, target)
            target.chmod(0o444)
        return target

    def copy_input(self, job_id: str, sha256: str, store: ObjectStore) -> Path:
        """Writable private copy for formats that write adjacent to the input."""
        source = store.object_path(sha256)
        if not source.is_file():
            raise ObjectNotFound(f"object file missing: {sha256[:12]}…")
        target = self.job_dir(job_id) / "input" / sha256
        if not target.exists():
            copy_stream_verified(source, target)
        return target

    def cleanup(self, job_id: str) -> bool:
        path = self.job_dir(job_id)
        if not path.exists():
            return False
        if not path.is_dir() or path.is_symlink():
            raise InvalidPath("workdir is not a regular directory")
        shutil.rmtree(path)
        return True

    def iter_job_dirs(self) -> list[Path]:
        if not self.work_root.is_dir():
            return []
        return sorted(p for p in self.work_root.iterdir() if p.is_dir() and not p.is_symlink())
