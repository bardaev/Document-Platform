"""Storage Manager error hierarchy.

Messages never contain user file content or secrets; paths are storage-relative
where possible so internal layout is not leaked to API consumers.
"""

from __future__ import annotations


class StorageError(Exception):
    """Base class for storage operations."""


class InvalidPath(StorageError):
    """Path traversal, symlink escape or invalid name/path."""


class ObjectNotFound(StorageError):
    """Object row or physical file is missing."""


class ObjectCorrupted(StorageError):
    """SHA256/size mismatch between physical object and metadata."""


class StorageConflict(StorageError):
    """Conflicting state (e.g. existing object with different size)."""


class InvalidRange(StorageError):
    """Requested byte range is not satisfiable."""


class ScanBlocked(StorageError):
    """Structural scan verdict blocks promotion (file stays quarantined)."""


class ScanFailed(StorageError):
    """Mandatory scan could not complete (fail-closed, retryable)."""


class ToolUnavailable(StorageError):
    """Required external tool is missing; operation cannot complete honestly."""


class StorageGone(StorageError):
    """Object was garbage-collected; restore impossible (410 semantics)."""


class WorkdirError(StorageError):
    """Invalid job id or workdir operation failure."""
