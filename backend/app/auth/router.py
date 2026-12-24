"""Authentication REST API (stage 5.1, D-045; API_SPECIFICATION.md §4.1).

Endpoints: login, refresh, logout, me, password, sessions, ws-ticket.
Refresh token lives ONLY in the HttpOnly `dp_refresh` cookie (Path=/api/v1/auth,
SameSite=Strict, Secure per DP_COOKIE_SECURE). CSRF (SECURITY §12): refresh/
logout/password require `X-Requested-With: dp` + Origin/Referer match; login
requires JSON content-type + Origin check. Sync DB work runs in the threadpool
(the same pattern as the uploads router); tokens are committed by the flows
before any response is built.
"""

from __future__ import annotations

import ipaddress
import uuid
from typing import Any
from urllib.parse import urlsplit

from fastapi import APIRouter, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, Response
from sqlalchemy.orm import Session, sessionmaker

from app.auth import flows
from app.auth.models import User
from app.auth.schemas import (
    LoginRequest,
    LoginResponse,
    MeResponse,
    PasswordChangeRequest,
    RefreshResponse,
    SessionItem,
    SessionsResponse,
    UserPublic,
    WsTicketResponse,
)
from app.auth.service import AuthError, JwtKeyring, Principal, authenticate
from app.auth.ws_ticket import WsTicketStore, WsTicketUnavailable
from app.core.config import Settings
from app.core.errors import _envelope
from app.core.request_context import get_request_id
from app.core.settings_repo import get_setting

COOKIE_NAME = "dp_refresh"
COOKIE_PATH = "/api/v1/auth"
CSRF_HEADER = "X-Requested-With"
CSRF_VALUE = "dp"


def _client_meta(request: Request) -> flows.RequestMeta:
    forwarded = request.headers.get("x-forwarded-for", "")
    candidate = forwarded.split(",")[0].strip()
    if not candidate and request.client is not None:
        candidate = request.client.host
    ip: str | None = None
    if candidate:
        try:
            ip = str(ipaddress.ip_address(candidate))
        except ValueError:
            ip = None
    user_agent = (request.headers.get("user-agent") or "")[:512] or None
    request_id: uuid.UUID | None = None
    raw_request_id = get_request_id()
    if raw_request_id:
        try:
            request_id = uuid.UUID(raw_request_id)
        except ValueError:
            request_id = None
    return flows.RequestMeta(ip=ip, user_agent=user_agent, request_id=request_id)


def _origin_allowed(request: Request, session: Session) -> bool:
    origin = request.headers.get("origin") or request.headers.get("referer")
    if not origin:
        # Non-browser clients: CSRF header requirement still applies where
        # mandated; there is no ambient cookie authority to abuse here.
        return True
    try:
        parsed = urlsplit(origin)
    except ValueError:
        return False
    if not parsed.hostname:
        return False
    host_header = (request.headers.get("host") or "").strip().lower()
    same_origin_host = host_header.split(":")[0]
    if parsed.hostname.lower() == same_origin_host:
        return True
    allowed = get_setting(session, "security.cors.allowed_origins", []) or []
    for entry in allowed:
        try:
            allowed_host = urlsplit(str(entry)).hostname
        except ValueError:
            continue
        if allowed_host and allowed_host.lower() == parsed.hostname.lower():
            return True
    return False


def _csrf_error(request: Request, session: Session, *, require_header: bool) -> JSONResponse | None:
    if require_header and (request.headers.get(CSRF_HEADER) or "").strip() != CSRF_VALUE:
        return _envelope(403, "forbidden", "Missing or invalid CSRF header")
    if not _origin_allowed(request, session):
        return _envelope(403, "forbidden", "Origin not allowed")
    return None


def _error_response(exc: flows.AuthFlowError) -> JSONResponse:
    response = _envelope(exc.status, exc.code, exc.message, exc.details)
    if exc.retry_after is not None:
        response.headers["Retry-After"] = str(exc.retry_after)
    return response


def _set_refresh_cookie(response: JSONResponse, raw_token: str, settings: Settings) -> None:
    response.set_cookie(
        COOKIE_NAME,
        raw_token,
        max_age=settings.auth_refresh_ttl_days * 86400,
        path=COOKIE_PATH,
        secure=settings.cookie_secure,
        httponly=True,
        samesite="strict",
    )


def _clear_refresh_cookie(response: Response, settings: Settings) -> None:
    response.delete_cookie(
        COOKIE_NAME,
        path=COOKIE_PATH,
        secure=settings.cookie_secure,
        httponly=True,
        samesite="strict",
    )


def _authenticate_jwt(
    session: Session, request: Request, keyring: JwtKeyring
) -> tuple[Principal | None, JSONResponse | None]:
    try:
        principal = authenticate(session, request.headers.get("Authorization"), keyring=keyring)
    except AuthError as exc:
        code = "unauthorized" if exc.status == 401 else "forbidden"
        return None, _envelope(exc.status, code, str(exc))
    if principal.kind != "jwt":
        return None, _envelope(
            403, "forbidden", "API keys are not accepted for auth management endpoints"
        )
    return principal, None


def _state(request: Request) -> tuple[Any, Any, Any, Any]:
    state = request.app.state
    keyring: JwtKeyring | None = getattr(state, "jwt_keyring", None)
    factory: sessionmaker[Session] | None = getattr(state, "sync_session_factory", None)
    settings: Settings | None = getattr(state, "settings", None)
    store: WsTicketStore | None = getattr(state, "ws_ticket_store", None)
    return keyring, factory, settings, store


def build_auth_router() -> APIRouter:
    router = APIRouter()

    @router.post(
        "/api/v1/auth/login",
        response_model=LoginResponse,
        tags=["auth"],
        openapi_extra={
            "requestBody": {
                "required": True,
                "content": {"application/json": {"schema": LoginRequest.model_json_schema()}},
            }
        },
    )
    async def login(request: Request) -> JSONResponse:
        keyring, factory, settings, _store = _state(request)
        if keyring is None or factory is None or settings is None:
            return _envelope(503, "service_unavailable", "Authentication is not configured")
        # Manual parsing: the JSON content-type requirement (login CSRF, 415)
        # must be enforced BEFORE body validation errors can surface.
        content_type = (request.headers.get("content-type") or "").split(";")[0].strip().lower()
        if content_type != "application/json":
            return _envelope(415, "unsupported_media_type", "Content-Type must be application/json")
        try:
            body = LoginRequest.model_validate_json(await request.body())
        except (ValueError, TypeError):
            return _envelope(400, "validation_error", "Request validation failed")
        meta = _client_meta(request)

        def work() -> JSONResponse:
            with factory() as session:
                csrf = _csrf_error(request, session, require_header=False)
                if csrf is not None:
                    return csrf
                try:
                    result = flows.login(
                        session,
                        username=body.username,
                        password=body.password,
                        meta=meta,
                        keyring=keyring,
                        access_ttl_minutes=settings.auth_access_ttl_minutes,
                        refresh_ttl_days=settings.auth_refresh_ttl_days,
                    )
                except flows.AuthFlowError as exc:
                    return _error_response(exc)
                payload = LoginResponse(
                    access_token=result.access_token,
                    expires_in=result.expires_in,
                    user=UserPublic(
                        id=result.user.id,
                        username=result.user.username,
                        role=result.user.role,
                        created_at=result.user.created_at,
                    ),
                )
                response = JSONResponse(status_code=200, content=payload.model_dump(mode="json"))
                _set_refresh_cookie(response, result.refresh_token, settings)
                return response

        return await run_in_threadpool(work)

    @router.post("/api/v1/auth/refresh", response_model=RefreshResponse, tags=["auth"])
    async def refresh(request: Request) -> JSONResponse:
        keyring, factory, settings, _store = _state(request)
        if keyring is None or factory is None or settings is None:
            return _envelope(503, "service_unavailable", "Authentication is not configured")
        meta = _client_meta(request)
        raw_cookie = request.cookies.get(COOKIE_NAME)

        def work() -> JSONResponse:
            with factory() as session:
                csrf = _csrf_error(request, session, require_header=True)
                if csrf is not None:
                    return csrf
                try:
                    result = flows.refresh(
                        session,
                        raw_token=raw_cookie,
                        meta=meta,
                        keyring=keyring,
                        access_ttl_minutes=settings.auth_access_ttl_minutes,
                        refresh_ttl_days=settings.auth_refresh_ttl_days,
                    )
                except flows.AuthFlowError as exc:
                    response = _error_response(exc)
                    if exc.status == 401:
                        _clear_refresh_cookie(response, settings)
                    return response
                payload = RefreshResponse(
                    access_token=result.access_token, expires_in=result.expires_in
                )
                response = JSONResponse(status_code=200, content=payload.model_dump(mode="json"))
                _set_refresh_cookie(response, result.refresh_token, settings)
                return response

        return await run_in_threadpool(work)

    @router.post("/api/v1/auth/logout", status_code=204, response_model=None, tags=["auth"])
    async def logout(request: Request) -> Response:
        keyring, factory, settings, _store = _state(request)
        if keyring is None or factory is None or settings is None:
            return _envelope(503, "service_unavailable", "Authentication is not configured")
        meta = _client_meta(request)
        raw_cookie = request.cookies.get(COOKIE_NAME)

        def work() -> JSONResponse | Response:
            with factory() as session:
                csrf = _csrf_error(request, session, require_header=True)
                if csrf is not None:
                    return csrf
                principal, error = _authenticate_jwt(session, request, keyring)
                if error is not None or principal is None:
                    return (
                        error
                        if error is not None
                        else _envelope(401, "unauthorized", "Authentication required")
                    )
                flows.logout(
                    session,
                    principal_user_id=principal.user_id,
                    raw_token=raw_cookie,
                    meta=meta,
                )
                response = Response(status_code=204)
                _clear_refresh_cookie(response, settings)
                return response

        return await run_in_threadpool(work)

    @router.get("/api/v1/auth/me", response_model=MeResponse, tags=["auth"])
    async def me(request: Request) -> JSONResponse:
        keyring, factory, _settings, _store = _state(request)
        if keyring is None or factory is None:
            return _envelope(503, "service_unavailable", "Authentication is not configured")

        def work() -> JSONResponse:
            with factory() as session:
                principal, error = _authenticate_jwt(session, request, keyring)
                if error is not None or principal is None:
                    return (
                        error
                        if error is not None
                        else _envelope(401, "unauthorized", "Authentication required")
                    )
                user = session.get(User, principal.user_id)
                if user is None or not user.is_active:
                    return _envelope(401, "unauthorized", "Invalid credentials")
                quota = get_setting(session, "quota.user_bytes", None)
                payload = MeResponse(
                    id=user.id,
                    username=user.username,
                    role=user.role,
                    created_at=user.created_at,
                    quota=int(quota) if quota is not None else None,
                )
                return JSONResponse(status_code=200, content=payload.model_dump(mode="json"))

        return await run_in_threadpool(work)

    @router.post("/api/v1/auth/password", status_code=204, response_model=None, tags=["auth"])
    async def change_password(request: Request, body: PasswordChangeRequest) -> Response:
        keyring, factory, settings, _store = _state(request)
        if keyring is None or factory is None or settings is None:
            return _envelope(503, "service_unavailable", "Authentication is not configured")
        meta = _client_meta(request)

        def work() -> Response:
            with factory() as session:
                csrf = _csrf_error(request, session, require_header=True)
                if csrf is not None:
                    return csrf
                principal, error = _authenticate_jwt(session, request, keyring)
                if error is not None or principal is None:
                    return (
                        error
                        if error is not None
                        else _envelope(401, "unauthorized", "Authentication required")
                    )
                try:
                    flows.change_password(
                        session,
                        principal_user_id=principal.user_id,
                        current_password=body.current_password,
                        new_password=body.new_password,
                        meta=meta,
                    )
                except flows.AuthFlowError as exc:
                    return _error_response(exc)
                response = Response(status_code=204)
                _clear_refresh_cookie(response, settings)
                return response

        return await run_in_threadpool(work)

    @router.get("/api/v1/auth/sessions", response_model=SessionsResponse, tags=["auth"])
    async def sessions(request: Request) -> JSONResponse:
        keyring, factory, _settings, _store = _state(request)
        if keyring is None or factory is None:
            return _envelope(503, "service_unavailable", "Authentication is not configured")
        raw_cookie = request.cookies.get(COOKIE_NAME)

        def work() -> JSONResponse:
            with factory() as session:
                principal, error = _authenticate_jwt(session, request, keyring)
                if error is not None or principal is None:
                    return (
                        error
                        if error is not None
                        else _envelope(401, "unauthorized", "Authentication required")
                    )
                infos = flows.list_sessions(
                    session,
                    principal_user_id=principal.user_id,
                    current_refresh_raw=raw_cookie,
                )
                payload = SessionsResponse(
                    items=[
                        SessionItem(
                            family_id=info.family_id,
                            created_at=info.created_at,
                            ip=info.ip,
                            user_agent=info.user_agent,
                            current=info.current,
                        )
                        for info in infos
                    ]
                )
                return JSONResponse(status_code=200, content=payload.model_dump(mode="json"))

        return await run_in_threadpool(work)

    @router.delete(
        "/api/v1/auth/sessions/{family_id}", status_code=204, response_model=None, tags=["auth"]
    )
    async def revoke_session(request: Request, family_id: uuid.UUID) -> Response:
        keyring, factory, settings, _store = _state(request)
        if keyring is None or factory is None or settings is None:
            return _envelope(503, "service_unavailable", "Authentication is not configured")
        meta = _client_meta(request)
        raw_cookie = request.cookies.get(COOKIE_NAME)

        def work() -> Response:
            with factory() as session:
                principal, error = _authenticate_jwt(session, request, keyring)
                if error is not None or principal is None:
                    return (
                        error
                        if error is not None
                        else _envelope(401, "unauthorized", "Authentication required")
                    )
                try:
                    was_current = flows.revoke_session(
                        session,
                        principal_user_id=principal.user_id,
                        family_id=family_id,
                        meta=meta,
                        current_refresh_raw=raw_cookie,
                    )
                except flows.AuthFlowError as exc:
                    return _error_response(exc)
                response = Response(status_code=204)
                if was_current:
                    _clear_refresh_cookie(response, settings)
                return response

        return await run_in_threadpool(work)

    @router.post("/api/v1/auth/ws-ticket", response_model=WsTicketResponse, tags=["auth"])
    async def ws_ticket(request: Request) -> JSONResponse:
        keyring, factory, settings, store = _state(request)
        if keyring is None or factory is None or settings is None:
            return _envelope(503, "service_unavailable", "Authentication is not configured")

        def authenticate_work() -> Principal | JSONResponse:
            with factory() as session:
                principal, error = _authenticate_jwt(session, request, keyring)
                if error is not None or principal is None:
                    return (
                        error
                        if error is not None
                        else _envelope(401, "unauthorized", "Authentication required")
                    )
                return principal

        principal = await run_in_threadpool(authenticate_work)
        if isinstance(principal, JSONResponse):
            return principal
        if store is None:
            return _envelope(503, "service_unavailable", "Ticket service is unavailable")
        try:
            ticket = await store.issue(principal.user_id, principal.role)
        except WsTicketUnavailable:
            return _envelope(503, "service_unavailable", "Ticket service is unavailable")
        payload = WsTicketResponse(ticket=ticket, expires_in=settings.auth_ws_ticket_ttl_s)
        return JSONResponse(status_code=200, content=payload.model_dump(mode="json"))

    return router
