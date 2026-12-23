"""Safe path construction and name sanitization (FILE_SECURITY.md §2).

User-supplied names NEVER become filesystem paths: objects are addressed by
SHA256, workdirs by validated UUID. Every resolved path is checked to stay
inside the storage root (symlink escapes rejected).
"""

from __future__ import annotations

import re
import unicodedata
from pathlib import Path
from uuid import UUID

from app.storage.errors import InvalidPath

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_RESERVED_NAMES = {
    "con",
    "prn",
    "aux",
    "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
}
MAX_NAME_LENGTH = 255


def sanitize_name(name: str) -> str:
    """Sanitize a user-visible file name (never used as an FS path)."""
    normalized = unicodedata.normalize("NFC", name)
    cleaned = _CONTROL_RE.sub("", normalized)
    cleaned = cleaned.replace("/", "").replace("\\", "")
    cleaned = cleaned.strip().strip(".").strip()
    if not cleaned:
        raise InvalidPath("file name is empty after sanitization")
    if len(cleaned) > MAX_NAME_LENGTH:
        raise InvalidPath(f"file name exceeds {MAX_NAME_LENGTH} characters")
    if cleaned.lower() in _RESERVED_NAMES:
        raise InvalidPath("reserved file name")
    return cleaned


def is_valid_sha256(value: str) -> bool:
    return bool(_SHA256_RE.match(value))


def object_relpath(sha256: str) -> str:
    """Deterministic content-addressed path: objects/ab/cd/<sha256>."""
    if not is_valid_sha256(sha256):
        raise InvalidPath("invalid sha256")
    return f"objects/{sha256[:2]}/{sha256[2:4]}/{sha256}"


def resolve_inside(root: Path, relative: str | Path) -> Path:
    """Resolve a relative path strictly inside root; reject traversal/symlink escape.

    The target need not exist yet; its nearest existing ancestor is resolved and
    checked, so symlinked parents cannot redirect writes outside the root.
    """
    root_resolved = root.resolve(strict=True)
    candidate = Path(relative)
    if candidate.is_absolute():
        raise InvalidPath("absolute paths are not allowed")
    joined = root_resolved / candidate
    resolved = joined.resolve(strict=False)
    if not resolved.is_relative_to(root_resolved):
        raise InvalidPath("path escapes storage root")
    return resolved


def validate_job_id(job_id: str) -> str:
    """Workdirs are addressed by UUID only (no user strings in paths)."""
    try:
        return str(UUID(job_id))
    except (ValueError, AttributeError, TypeError) as exc:
        raise InvalidPath("job_id must be a UUID") from exc
