"""Folders API schemas (Stage 5.4.3, architecture §12.1)."""

from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, StrictStr, model_validator


class FolderSummary(BaseModel):
    id: uuid.UUID
    owner_id: uuid.UUID
    parent_id: uuid.UUID | None
    name: str
    created_at: datetime
    updated_at: datetime
    trashed_at: datetime | None


class FolderCountsDirect(BaseModel):
    files_direct: int
    folders_direct: int


class FolderCounts(BaseModel):
    active: FolderCountsDirect
    trash: FolderCountsDirect


class FolderDetail(FolderSummary):
    counts: FolderCounts


class FolderTreeNode(FolderSummary):
    children: list[FolderTreeNode] = Field(default_factory=list)


class FolderListResponse(BaseModel):
    items: list[FolderSummary]
    next_cursor: str | None = None


class FolderTreeResponse(BaseModel):
    items: list[FolderTreeNode]
    next_cursor: None = None


class FolderCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: StrictStr
    parent_id: uuid.UUID | None = None


class FolderUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: StrictStr | None = None
    parent_id: uuid.UUID | None = None

    @model_validator(mode="after")
    def require_change(self) -> FolderUpdateRequest:
        if not (self.model_fields_set & {"name", "parent_id"}):
            raise ValueError("At least one of name or parent_id is required")
        if "name" in self.model_fields_set and self.name is None:
            raise ValueError("name cannot be null")
        return self
