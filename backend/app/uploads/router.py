"""Upload endpoints (stage 4, D-044).

POST /internal/tus — tusd HTTP hooks (ALL events to one endpoint, dispatched
by the JSON "Type" field). Protected by X-Internal-Token (constant-time) and
docker network isolation; Caddy never routes /internal/* (404). pre-create
additionally verifies the forwarded client Authorization before any bytes.

GET /api/v1/uploads/{id} — authenticated owner/admin upload status.

Sync StorageManager work runs in the threadpool with its own sync session;
the async engine stays for health/readiness.
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session, sessionmaker

from app.auth.service import AuthError, JwtKeyring, authenticate, verify_internal_token
from app.core.errors import _envelope
from app.uploads.schemas import TusHookRequest, TusHookResponse, UploadStatusResponse
from app.uploads.service import UploadNotFound, UploadService, _error_body, _fail


def build_uploads_router() -> APIRouter:
    router = APIRouter()

    @router.post("/internal/tus", include_in_schema=False)
    async def tus_hook(request: Request, req: TusHookRequest) -> JSONResponse:
        state = request.app.state
        expected: str | None = getattr(state, "internal_hook_token", None)
        if expected is None:
            return _envelope(503, "service_unavailable", "Upload hooks are not configured")
        if not verify_internal_token(request.headers.get("X-Internal-Token"), expected):
            return _envelope(401, "unauthorized", "Invalid internal token")
        service: UploadService | None = getattr(state, "upload_service", None)
        factory: sessionmaker[Session] | None = getattr(state, "sync_session_factory", None)
        if service is None or factory is None:
            return _envelope(503, "service_unavailable", "Upload service is unavailable")
        authorization = req.Event.HTTPRequest.header("Authorization")

        def work() -> TusHookResponse:
            with factory() as session:
                if req.Type == "pre-create":
                    keyring: JwtKeyring | None = getattr(state, "jwt_keyring", None)
                    if keyring is None:
                        return _fail(503, "service_unavailable", "Authentication is not configured")
                    try:
                        principal = authenticate(
                            session,
                            authorization,
                            keyring=keyring,
                            required_scope="files:write",
                        )
                    except AuthError as exc:
                        code = "unauthorized" if exc.status == 401 else "forbidden"
                        return TusHookResponse(
                            RejectUpload=True,
                            HTTPResponse=_error_body(exc.status, code, str(exc)),
                        )
                    return service.pre_create(session, req, principal)
                if req.Type == "post-receive":
                    return service.post_receive(session, req)
                if req.Type in ("pre-finish", "post-finish"):
                    return service.finish(session, req)
                if req.Type == "post-terminate":
                    return service.terminate(session, req)
                return _fail(400, "validation_error", "Unknown hook type")

        result = await run_in_threadpool(work)
        return JSONResponse(status_code=200, content=result.model_dump(exclude_none=True))

    @router.get(
        "/api/v1/uploads/{upload_id}",
        response_model=UploadStatusResponse,
        tags=["uploads"],
    )
    async def upload_status(
        request: Request, upload_id: uuid.UUID
    ) -> JSONResponse | UploadStatusResponse:
        state = request.app.state
        keyring: JwtKeyring | None = getattr(state, "jwt_keyring", None)
        service: UploadService | None = getattr(state, "upload_service", None)
        factory: sessionmaker[Session] | None = getattr(state, "sync_session_factory", None)
        if keyring is None or service is None or factory is None:
            return _envelope(503, "service_unavailable", "Upload service is unavailable")
        authorization = request.headers.get("Authorization")

        def work() -> JSONResponse | UploadStatusResponse:
            with factory() as session:
                try:
                    principal = authenticate(
                        session, authorization, keyring=keyring, required_scope="files:read"
                    )
                except AuthError as exc:
                    code = "unauthorized" if exc.status == 401 else "forbidden"
                    return _envelope(exc.status, code, str(exc))
                try:
                    return service.status(session, principal, upload_id)
                except UploadNotFound:
                    return _envelope(404, "not_found", "Upload session not found")

        return await run_in_threadpool(work)

    return router
