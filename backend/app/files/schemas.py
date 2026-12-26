"""Files read/download API schemas (Stage 5.4.1, architecture §11.1)."""

from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import BaseModel


class FileMetadata(BaseModel):
    id: uuid.UUID
    name: str
    size: int
    sha256: str
    mime_type: str
    status: str
    scan_status: str
    folder_id: uuid.UUID | None
    created_at: datetime
    origin_job_id: uuid.UUID | None
    preview_available: bool


class FileListResponse(BaseModel):
    items: list[FileMetadata]
    next_cursor: str | None = None
