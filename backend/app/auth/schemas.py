"""Request/response schemas for /api/v1/auth (API_SPECIFICATION.md §4.1)."""

from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import BaseModel, Field

from app.auth.passwords import MAX_PASSWORD_LEN


class LoginRequest(BaseModel):
    username: str = Field(min_length=3, max_length=64)
    password: str = Field(min_length=1, max_length=MAX_PASSWORD_LEN)


class UserPublic(BaseModel):
    id: uuid.UUID
    username: str
    role: str
    created_at: datetime


class LoginResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_in: int
    user: UserPublic


class RefreshResponse(BaseModel):
    access_token: str
    expires_in: int


class MeResponse(BaseModel):
    id: uuid.UUID
    username: str
    role: str
    created_at: datetime
    quota: int | None = None


class PasswordChangeRequest(BaseModel):
    current_password: str = Field(min_length=1, max_length=MAX_PASSWORD_LEN)
    new_password: str = Field(min_length=1, max_length=MAX_PASSWORD_LEN)


class SessionItem(BaseModel):
    family_id: uuid.UUID
    created_at: datetime
    ip: str | None = None
    user_agent: str | None = None
    current: bool


class SessionsResponse(BaseModel):
    items: list[SessionItem]


class WsTicketResponse(BaseModel):
    ticket: str
    expires_in: int


class ApiKeyCreateRequest(BaseModel):
    name: str
    scopes: list[str]
    expires_at: datetime | None = None


class ApiKeyItem(BaseModel):
    id: uuid.UUID
    name: str
    key_prefix: str
    scopes: list[str]
    expires_at: datetime | None = None
    last_used_at: datetime | None = None
    created_at: datetime


class ApiKeyCreatedResponse(ApiKeyItem):
    secret: str


class ApiKeyListResponse(BaseModel):
    items: list[ApiKeyItem]
