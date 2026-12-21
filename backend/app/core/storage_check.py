"""Storage directory presence/accessibility check (infrastructure only).

Stage 2 verifies the directories prepared by deploy/scripts/prepare-storage.sh.
No Storage Manager logic: nothing is created, moved, deleted or re-owned here.
"""

from __future__ import annotations

import os
from pathlib import Path

REQUIRED_DIRS = (
    "staging/uploads",
    "objects",
    "quarantine",
    "trash",
    "metadata",
    "work",
    "backups",
    "logs",
)

# Directories the API service needs (STORAGE.md §1 access matrix): work and
# backups belong to Worker/Backup Manager and are not mounted into api.
API_REQUIRED_DIRS = (
    "staging/uploads",
    "objects",
    "quarantine",
    "trash",
    "metadata",
    "logs",
)


def check_storage_dirs(storage_root: Path, required: tuple[str, ...] = REQUIRED_DIRS) -> list[str]:
    """Return a list of problems (empty = required dirs exist and are accessible).

    Read/traverse access is required for every directory; write access only for
    the directories this service writes to at the current stage (logs). The
    per-service access matrix (STORAGE.md §1) is enforced by mount modes.
    """
    problems: list[str] = []
    if not storage_root.is_dir():
        return [f"storage root missing: {storage_root}"]
    for rel in required:
        path = storage_root / rel
        if not path.is_dir():
            problems.append(f"missing directory: {rel}")
            continue
        if not os.access(path, os.R_OK | os.X_OK):
            problems.append(f"directory not accessible (r-x): {rel}")
        if rel == "logs" and not os.access(path, os.W_OK):
            problems.append("directory not writable: logs")
    return problems
