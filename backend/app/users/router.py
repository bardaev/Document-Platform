"""Users Admin API (stage 5.3, API_SPECIFICATION.md §4.2, D-046 AdminPrincipal)."""

from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, Response
from pydantic import ValidationError

from app.auth.authorization import AdminPrincipal
from app.auth.flows import AuthFlowError
from app.auth.models import User
from app.auth.router import client_meta, error_response
from app.core.errors import _envelope
from app.users import service
from app.users.schemas import (
    UserCard,
    UserCreateRequest,
    UserListResponse,
    UserUpdateRequest,
)

DEFAULT_LIMIT = 50
MAX_LIMIT = 200


def _body_error(exc: ValidationError) -> JSONResponse:
    field = "body"
    errors = exc.errors()
    if errors:
        loc = errors[0].get("loc") or ()
        if loc and isinstance(loc[-1], str):
            field = loc[-1]
    # Never echo submitted values (password/hash could appear in input).
    return _envelope(
        400,
        "validation_error",
        "Request validation failed",
        {"field": field},
    )


def _parse_body_exc(exc: Exception) -> JSONResponse:
    if isinstance(exc, ValidationError):
        return _body_error(exc)
    return _envelope(400, "validation_error", "Request validation failed")


def _first_state(request: Request) -> tuple[Any, Any]:
    state = request.app.state
    return getattr(state, "sync_session_factory", None), getattr(state, "settings", None)


def build_users_router() -> APIRouter:
    router = APIRouter()

    @router.get("/api/v1/users", response_model=UserListResponse, tags=["users"])
    async def list_users(
        request: Request,
        principal: AdminPrincipal,
    ) -> JSONResponse:
        factory, _settings = _first_state(request)
        if factory is None:
            return _envelope(503, "service_unavailable", "Authentication is not configured")
        limit = DEFAULT_LIMIT
        limit_raw = request.query_params.get("limit")
        if limit_raw is not None:
            try:
                limit = int(limit_raw)
            except ValueError:
                return _envelope(400, "validation_error", "Invalid limit", {"field": "limit"})
            if limit < 1 or limit > MAX_LIMIT:
                return _envelope(400, "validation_error", "Invalid limit", {"field": "limit"})
        cursor = request.query_params.get("cursor")

        def work() -> JSONResponse:
            with factory() as session:
                try:
                    items, next_cursor = service.list_users(session, limit=limit, cursor=cursor)
                except AuthFlowError as exc:
                    return error_response(exc)
                payload = UserListResponse(items=items, next_cursor=next_cursor)
                return JSONResponse(status_code=200, content=payload.model_dump(mode="json"))

        return await run_in_threadpool(work)

    @router.post(
        "/api/v1/users",
        response_model=UserCard,
        status_code=201,
        tags=["users"],
    )
    async def create_user(request: Request, principal: AdminPrincipal) -> JSONResponse:
        factory, _settings = _first_state(request)
        if factory is None:
            return _envelope(503, "service_unavailable", "Authentication is not configured")
        try:
            body = UserCreateRequest.model_validate_json(await request.body())
        except (ValidationError, ValueError, TypeError) as exc:
            return _parse_body_exc(exc)
        meta = client_meta(request)

        def work() -> JSONResponse:
            with factory() as session:
                try:
                    user = service.create_user(
                        session,
                        admin=principal,
                        username=body.username,
                        role=body.role,
                        password=body.password,
                        meta=meta,
                    )
                except AuthFlowError as exc:
                    return error_response(exc)
                card = service.get_user_card(session, user)
                return JSONResponse(status_code=201, content=card.model_dump(mode="json"))

        return await run_in_threadpool(work)

    @router.get("/api/v1/users/{user_id}", response_model=UserCard, tags=["users"])
    async def get_user(
        request: Request,
        user_id: uuid.UUID,
        principal: AdminPrincipal,
    ) -> JSONResponse:
        factory, _settings = _first_state(request)
        if factory is None:
            return _envelope(503, "service_unavailable", "Authentication is not configured")

        def work() -> JSONResponse:
            with factory() as session:
                user = session.get(User, user_id)
                if user is None:
                    return _envelope(404, "not_found", "User not found")
                card = service.get_user_card(session, user)
                return JSONResponse(status_code=200, content=card.model_dump(mode="json"))

        return await run_in_threadpool(work)

    @router.patch("/api/v1/users/{user_id}", response_model=UserCard, tags=["users"])
    async def update_user(
        request: Request,
        user_id: uuid.UUID,
        principal: AdminPrincipal,
    ) -> JSONResponse:
        factory, _settings = _first_state(request)
        if factory is None:
            return _envelope(503, "service_unavailable", "Authentication is not configured")
        try:
            body = UserUpdateRequest.model_validate_json(await request.body())
        except (ValidationError, ValueError, TypeError) as exc:
            return _parse_body_exc(exc)
        meta = client_meta(request)

        def work() -> JSONResponse:
            with factory() as session:
                try:
                    user = service.update_user(
                        session,
                        admin=principal,
                        user_id=user_id,
                        changes=body,
                        meta=meta,
                    )
                except AuthFlowError as exc:
                    return error_response(exc)
                card = service.get_user_card(session, user)
                return JSONResponse(status_code=200, content=card.model_dump(mode="json"))

        return await run_in_threadpool(work)

    @router.post(
        "/api/v1/users/{user_id}/unlock", status_code=204, response_model=None, tags=["users"]
    )
    async def unlock_user(
        request: Request,
        user_id: uuid.UUID,
        principal: AdminPrincipal,
    ) -> Response:
        factory, _settings = _first_state(request)
        if factory is None:
            return _envelope(503, "service_unavailable", "Authentication is not configured")
        meta = client_meta(request)

        def work() -> Response:
            with factory() as session:
                try:
                    service.unlock_user(session, admin=principal, user_id=user_id, meta=meta)
                except AuthFlowError as exc:
                    return error_response(exc)
                return Response(status_code=204)

        return await run_in_threadpool(work)

    @router.delete("/api/v1/users/{user_id}", status_code=204, response_model=None, tags=["users"])
    async def deactivate_user(
        request: Request,
        user_id: uuid.UUID,
        principal: AdminPrincipal,
    ) -> Response:
        factory, _settings = _first_state(request)
        if factory is None:
            return _envelope(503, "service_unavailable", "Authentication is not configured")
        meta = client_meta(request)

        def work() -> Response:
            with factory() as session:
                try:
                    service.deactivate_user(session, admin=principal, user_id=user_id, meta=meta)
                except AuthFlowError as exc:
                    return error_response(exc)
                return Response(status_code=204)

        return await run_in_threadpool(work)

    return router
