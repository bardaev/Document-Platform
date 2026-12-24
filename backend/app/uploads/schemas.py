"""tusd v2 HTTP-hook protocol models (field names exactly as tusd marshals them).

Request:  {"Type": "<event>", "Event": {"Upload": {...}, "HTTPRequest": {...}}}
Response: {"HTTPResponse": {...}, "RejectUpload": bool,
           "ChangeFileInfo": {"ID": ..., "MetaData": ...}, "StopUpload": bool}

Semantics (tusd v2.5.0, D-044):
- RejectUpload / ChangeFileInfo are honored for pre-create only.
- HTTPResponse overrides the client response for pre-create/pre-finish and
  the stop response for post-receive (StopUpload).
- post-finish/post-terminate are asynchronous notifications.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import BaseModel, Field


class TusFileInfo(BaseModel):
    ID: str = ""
    Size: int | None = None
    SizeIsDeferred: bool = False
    Offset: int = 0
    MetaData: dict[str, str] = Field(default_factory=dict)
    IsPartial: bool = False
    IsFinal: bool = False
    PartialUploads: list[str] | None = None
    Storage: dict[str, str] | None = None


class TusHTTPRequest(BaseModel):
    Method: str = ""
    URI: str = ""
    RemoteAddr: str = ""
    Header: dict[str, list[str]] = Field(default_factory=dict)

    def header(self, name: str) -> str | None:
        for key, values in self.Header.items():
            if key.lower() == name.lower() and values:
                return values[0]
        return None


class TusHookEvent(BaseModel):
    Upload: TusFileInfo = Field(default_factory=TusFileInfo)
    HTTPRequest: TusHTTPRequest = Field(default_factory=TusHTTPRequest)


class TusHookRequest(BaseModel):
    Type: str
    Event: TusHookEvent = Field(default_factory=TusHookEvent)


class TusHTTPResponse(BaseModel):
    StatusCode: int = 200
    Header: dict[str, str] = Field(default_factory=dict)
    Body: str = ""


class TusFileInfoChanges(BaseModel):
    ID: str | None = None
    MetaData: dict[str, str] | None = None


class TusHookResponse(BaseModel):
    HTTPResponse: TusHTTPResponse | None = None
    RejectUpload: bool = False
    ChangeFileInfo: TusFileInfoChanges | None = None
    StopUpload: bool = False


class UploadStatusResponse(BaseModel):
    """GET /api/v1/uploads/{id} (API_SPECIFICATION.md §4.5)."""

    id: uuid.UUID
    status: str
    offset: int
    declared_size: int | None = None
    file_id: uuid.UUID | None = None
    scan_status: str | None = None
    sha256: str | None = None
    created_at: datetime | None = None
    expires_at: datetime | None = None
    finished_at: datetime | None = None
