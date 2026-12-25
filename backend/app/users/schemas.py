"""Request/response schemas for /api/v1/users (API_SPECIFICATION.md §4.2)."""

from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict


class UserSummary(BaseModel):
    id: uuid.UUID
    username: str
    role: str
    is_active: bool
    failed_attempts: int
    locked_until: datetime | None = None
    last_login_at: datetime | None = None
    created_at: datetime
    updated_at: datetime


class UserCard(UserSummary):
    quota: int | None = None
    quota_used_bytes: int


class UserListResponse(BaseModel):
    items: list[UserSummary]
    next_cursor: str | None = None


class UserCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    username: str
    role: str
    password: str


class UserUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    is_active: bool | None = None
    role: str | None = None
    quota: int | None = None
