"""Per-upload cross-process flock shared by upload finish and staging cleanup.

One lock file per upload session: metadata/locks/upload-<id>.lock. Used as a
context manager; flock auto-releases on process crash. It is held ACROSS
promote's intermediate commit (transaction-scoped DB locks release there), so:

- a concurrent/repeated pre-finish waits for the first synchronous scan and
  never confirms success early (UploadService.finish);
- cleanup_staging never deletes staging files (`.handoff` included) of an
  upload whose promote/recovery is still running: it takes the SAME lock
  before the session row lock and re-checks status/expires_at under both.

Global lock order (identical on every path): upload flock -> upload_sessions
row lock -> quota advisory -> storage SHA advisory -> objects row -> objects
flock. terminate()/post-receive take only the row lock and never need the
upload flock, so waiting on the flock cannot deadlock with them.
"""

from __future__ import annotations

import fcntl
import os
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def upload_lock(storage_root: Path, upload_id: uuid.UUID) -> Iterator[None]:
    lock_dir = storage_root / "metadata" / "locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock_dir / f"upload-{upload_id}.lock", os.O_CREAT | os.O_RDWR, 0o640)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
