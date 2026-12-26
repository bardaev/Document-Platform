"""Files read/download API schemas (Stage 5.4.1, architecture §11.1)."""

from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict, StrictStr, model_validator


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


class FileUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: StrictStr | None = None
    folder_id: uuid.UUID | None = None

    @model_validator(mode="after")
    def require_change(self) -> FileUpdateRequest:
        if not (self.model_fields_set & {"name", "folder_id"}):
            raise ValueError("At least one of name or folder_id is required")
        if "name" in self.model_fields_set and self.name is None:
            raise ValueError("name cannot be null")
        return self
