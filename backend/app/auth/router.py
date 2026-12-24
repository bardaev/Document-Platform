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
from pydantic import ValidationError
from sqlalchemy.orm import Session, sessionmaker

from app.auth import api_keys, flows
from app.auth.authorization import AuthManagementPrincipal
from app.auth.models import User
from app.auth.schemas import (
    ApiKeyCreatedResponse,
    ApiKeyCreateRequest,
    ApiKeyItem,
    ApiKeyListResponse,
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
from app.auth.service import JwtKeyring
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


Origin = tuple[str, str, int]  # (scheme, hostname, effective port)


def _normalize_origin(value: str) -> Origin | None:
    """Parse a URL/origin into (scheme, hostname, effective port) or None.

    Only http/https; effective port defaults to 443/80. Invalid URLs, empty
    hosts and non-numeric ports return None (fail-closed).
    """
    try:
        parsed = urlsplit(value)
        scheme = parsed.scheme.lower()
        if scheme not in ("http", "https"):
            return None
        hostname = parsed.hostname
        if not hostname:
            return None
        port = parsed.port
    except ValueError:
        return None
    if port is None:
        port = 443 if scheme == "https" else 80
    return scheme, hostname.lower(), port


def _request_origin(request: Request) -> Origin | None:
    """Origin of this request: forwarded scheme (Caddy) + Host header."""
    forwarded = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    scheme = forwarded if forwarded in ("http", "https") else request.url.scheme.lower()
    if scheme not in ("http", "https"):
        return None
    host_header = (request.headers.get("host") or "").strip()
    if not host_header or "/" in host_header or "@" in host_header:
        return None
    parsed = _normalize_origin(f"{scheme}://{host_header}")
    return parsed


def _allowed_origins(session: Session) -> list[str]:
    allowed = get_setting(session, "security.cors.allowed_origins", []) or []
    return [str(entry) for entry in allowed]


def _origin_allowed(request: Request, allowed_origins: list[str]) -> bool:
    """CSRF origin check (D-045, SECURITY §12) on FULL normalized origins.

    Compares scheme + hostname + effective port. When Origin/Referer is
    present it must equal this request's own origin or an exact allowlist
    origin (scheme+host+port); a different scheme or port never matches.
    Absent Origin+Referer is treated as a non-browser client (the CSRF
    header requirement still applies where mandated).
    """
    origin_header = request.headers.get("origin") or request.headers.get("referer")
    if not origin_header:
        return True
    origin = _normalize_origin(origin_header)
    if origin is None:
        return False
    request_origin = _request_origin(request)
    if request_origin is None:
        return False
    if origin == request_origin:
        return True
    return any(_normalize_origin(entry) == origin for entry in allowed_origins)


def _csrf_error(request: Request, session: Session, *, require_header: bool) -> JSONResponse | None:
    if require_header and (request.headers.get(CSRF_HEADER) or "").strip() != CSRF_VALUE:
        return _envelope(403, "forbidden", "Missing or invalid CSRF header")
    if not _origin_allowed(request, _allowed_origins(session)):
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
    async def logout(
        request: Request,
        principal: AuthManagementPrincipal,
    ) -> Response:
        _keyring, factory, settings, _store = _state(request)
        if factory is None or settings is None:
            return _envelope(503, "service_unavailable", "Authentication is not configured")
        meta = _client_meta(request)
        raw_cookie = request.cookies.get(COOKIE_NAME)

        def work() -> JSONResponse | Response:
            with factory() as session:
                csrf = _csrf_error(request, session, require_header=True)
                if csrf is not None:
                    return csrf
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
    async def me(
        request: Request,
        principal: AuthManagementPrincipal,
    ) -> JSONResponse:
        _keyring, factory, _settings, _store = _state(request)
        if factory is None:
            return _envelope(503, "service_unavailable", "Authentication is not configured")

        def work() -> JSONResponse:
            with factory() as session:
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
    async def change_password(
        request: Request,
        body: PasswordChangeRequest,
        principal: AuthManagementPrincipal,
    ) -> Response:
        _keyring, factory, settings, _store = _state(request)
        if factory is None or settings is None:
            return _envelope(503, "service_unavailable", "Authentication is not configured")
        meta = _client_meta(request)

        def work() -> Response:
            with factory() as session:
                csrf = _csrf_error(request, session, require_header=True)
                if csrf is not None:
                    return csrf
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
    async def sessions(
        request: Request,
        principal: AuthManagementPrincipal,
    ) -> JSONResponse:
        _keyring, factory, _settings, _store = _state(request)
        if factory is None:
            return _envelope(503, "service_unavailable", "Authentication is not configured")
        raw_cookie = request.cookies.get(COOKIE_NAME)

        def work() -> JSONResponse:
            with factory() as session:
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
    async def revoke_session(
        request: Request,
        family_id: uuid.UUID,
        principal: AuthManagementPrincipal,
    ) -> Response:
        _keyring, factory, settings, _store = _state(request)
        if factory is None or settings is None:
            return _envelope(503, "service_unavailable", "Authentication is not configured")
        meta = _client_meta(request)
        raw_cookie = request.cookies.get(COOKIE_NAME)

        def work() -> Response:
            with factory() as session:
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
    async def ws_ticket(
        request: Request,
        principal: AuthManagementPrincipal,
    ) -> JSONResponse:
        _keyring, _factory, settings, store = _state(request)
        if settings is None:
            return _envelope(503, "service_unavailable", "Authentication is not configured")
        if store is None:
            return _envelope(503, "service_unavailable", "Ticket service is unavailable")
        try:
            ticket = await store.issue(principal.user_id, principal.role)
        except WsTicketUnavailable:
            return _envelope(503, "service_unavailable", "Ticket service is unavailable")
        payload = WsTicketResponse(ticket=ticket, expires_in=settings.auth_ws_ticket_ttl_s)
        return JSONResponse(status_code=200, content=payload.model_dump(mode="json"))

    @router.get("/api/v1/auth/api-keys", response_model=ApiKeyListResponse, tags=["auth"])
    async def list_api_keys(
        request: Request,
        principal: AuthManagementPrincipal,
    ) -> JSONResponse:
        _keyring, factory, _settings, _store = _state(request)
        if factory is None:
            return _envelope(503, "service_unavailable", "Authentication is not configured")

        def work() -> JSONResponse:
            with factory() as session:
                rows = api_keys.list_api_keys(session, principal=principal)
                payload = ApiKeyListResponse(
                    items=[
                        ApiKeyItem(
                            id=row.id,
                            name=row.name,
                            key_prefix=row.key_prefix,
                            scopes=list(row.scopes),
                            expires_at=row.expires_at,
                            last_used_at=row.last_used_at,
                            created_at=row.created_at,
                        )
                        for row in rows
                    ]
                )
                return JSONResponse(status_code=200, content=payload.model_dump(mode="json"))

        return await run_in_threadpool(work)

    @router.post(
        "/api/v1/auth/api-keys",
        response_model=ApiKeyCreatedResponse,
        status_code=201,
        tags=["auth"],
    )
    async def create_api_key(
        request: Request,
        principal: AuthManagementPrincipal,
    ) -> JSONResponse:
        _keyring, factory, _settings, _store = _state(request)
        if factory is None:
            return _envelope(503, "service_unavailable", "Authentication is not configured")
        try:
            body = ApiKeyCreateRequest.model_validate_json(await request.body())
        except (ValidationError, ValueError, TypeError):
            return _envelope(400, "validation_error", "Request validation failed")
        meta = _client_meta(request)

        def work() -> JSONResponse:
            with factory() as session:
                try:
                    row, raw_secret = api_keys.create_api_key(
                        session,
                        principal=principal,
                        name=body.name,
                        scopes=body.scopes,
                        expires_at=body.expires_at,
                        meta=meta,
                    )
                except flows.AuthFlowError as exc:
                    return _error_response(exc)
                payload = ApiKeyCreatedResponse(
                    id=row.id,
                    name=row.name,
                    key_prefix=row.key_prefix,
                    scopes=list(row.scopes),
                    expires_at=row.expires_at,
                    last_used_at=row.last_used_at,
                    created_at=row.created_at,
                    secret=raw_secret,
                )
                return JSONResponse(status_code=201, content=payload.model_dump(mode="json"))

        return await run_in_threadpool(work)

    @router.delete(
        "/api/v1/auth/api-keys/{key_id}", status_code=204, response_model=None, tags=["auth"]
    )
    async def revoke_api_key(
        request: Request,
        key_id: uuid.UUID,
        principal: AuthManagementPrincipal,
    ) -> Response:
        _keyring, factory, _settings, _store = _state(request)
        if factory is None:
            return _envelope(503, "service_unavailable", "Authentication is not configured")
        meta = _client_meta(request)

        def work() -> Response:
            with factory() as session:
                try:
                    api_keys.revoke_api_key(session, principal=principal, key_id=key_id, meta=meta)
                except flows.AuthFlowError as exc:
                    return _error_response(exc)
                return Response(status_code=204)

        return await run_in_threadpool(work)

    return router
