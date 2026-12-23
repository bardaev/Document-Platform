"""Structured operation results (machine-readable, no user content)."""

from __future__ import annotations

import uuid

from pydantic import BaseModel, Field


class PromoteResult(BaseModel):
    file_id: uuid.UUID
    object_id: uuid.UUID
    sha256: str
    size: int
    scan_status: str
    deduplicated: bool = False
    quarantined: bool = False


class GcReport(BaseModel):
    objects_removed: int = 0
    bytes_reclaimed: int = 0
    skipped_live: int = 0
    errors: list[str] = Field(default_factory=list)


class IntegrityReport(BaseModel):
    checked: int = 0
    ok: int = 0
    missing_files: list[str] = Field(default_factory=list)
    orphan_files: list[str] = Field(default_factory=list)
    sha_mismatches: list[str] = Field(default_factory=list)
    size_mismatches: list[str] = Field(default_factory=list)
    bad_paths: list[str] = Field(default_factory=list)
    refcount_drift: list[str] = Field(default_factory=list)
    orphans_removed: int = 0
    errors: list[str] = Field(default_factory=list)


class CleanupReport(BaseModel):
    removed: int = 0
    skipped: int = 0
    details: list[str] = Field(default_factory=list)
    errors: list[str] = Field(default_factory=list)


class PreviewResult(BaseModel):
    status: str  # generated | exists | tool_unavailable | failed | unsupported
    sha256: str
    paths: list[str] = Field(default_factory=list)
    detail: str | None = None


class WorkdirResult(BaseModel):
    job_id: str
    path: str
    created: bool
