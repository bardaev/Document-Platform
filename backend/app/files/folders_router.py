"""Folders CRUD/tree endpoints (Stage 5.4.3, architecture §12)."""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, Response
from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError

from app.auth.authorization import FilesReadPrincipal, FilesWritePrincipal
from app.auth.router import client_meta
from app.core.errors import _envelope
from app.files.folders_schemas import (
    FolderCreateRequest,
    FolderDetail,
    FolderUpdateRequest,
)
from app.files.folders_service import (
    create_folder,
    get_folder_detail,
    list_folders,
    patch_folder,
)
from app.files.router import _body_error, _error_response, _factory
from app.files.service import FilesError

logger = logging.getLogger(__name__)


def _folder_storage_unavailable() -> JSONResponse:
    return _envelope(503, "service_unavailable", "Database is unavailable")


def build_folders_router() -> APIRouter:
    router = APIRouter()

    @router.get(
        "/api/v1/folders",
        response_model=None,
        tags=["folders"],
        operation_id="list_folders",
    )
    async def folders_list(
        request: Request,
        principal: FilesReadPrincipal,
        parent_id: str | None = Query(default=None),
        status: str | None = Query(default=None),
        q: str | None = Query(default=None),
        sort: str | None = Query(default=None),
        cursor: str | None = Query(default=None),
        limit: str | None = Query(default=None),
        tree: str | None = Query(default=None),
        owner_id: str | None = Query(default=None),
    ) -> Response:
        factory = _factory(request.app.state)
        if factory is None:
            return _folder_storage_unavailable()

        def work() -> Any:
            with factory() as session:
                return list_folders(
                    session,
                    principal,
                    parent_id=parent_id,
                    status=status,
                    q=q,
                    sort=sort,
                    cursor=cursor,
                    limit=limit,
                    tree=tree,
                    owner_id=owner_id,
                )

        try:
            result = await run_in_threadpool(work)
        except FilesError as exc:
            return _error_response(exc)
        except SQLAlchemyError:
            logger.exception("folders list failed")
            return _envelope(503, "service_unavailable", "Folder operation failed")
        return JSONResponse(content=result.model_dump(mode="json"))

    @router.post(
        "/api/v1/folders",
        status_code=201,
        response_model=FolderDetail,
        tags=["folders"],
        operation_id="create_folder",
    )
    async def folders_create(
        request: Request,
        principal: FilesWritePrincipal,
    ) -> Response:
        factory = _factory(request.app.state)
        if factory is None:
            return _folder_storage_unavailable()
        try:
            payload = FolderCreateRequest.model_validate_json(await request.body())
        except (ValidationError, ValueError, TypeError) as exc:
            return _body_error(exc)
        meta = client_meta(request)

        def work() -> FolderDetail:
            with factory() as session:
                result = create_folder(
                    session,
                    principal,
                    payload,
                    request_id=meta.request_id,
                    ip=meta.ip,
                    user_agent=meta.user_agent,
                )
                session.commit()
                return result

        try:
            result = await run_in_threadpool(work)
        except FilesError as exc:
            return _error_response(exc)
        except SQLAlchemyError:
            logger.exception("folder create failed")
            return _envelope(503, "service_unavailable", "Folder operation failed")
        return JSONResponse(status_code=201, content=result.model_dump(mode="json"))

    @router.get(
        "/api/v1/folders/{folder_id}",
        response_model=FolderDetail,
        tags=["folders"],
        operation_id="get_folder",
    )
    async def folders_get(
        request: Request,
        folder_id: str,
        principal: FilesReadPrincipal,
    ) -> Response:
        factory = _factory(request.app.state)
        if factory is None:
            return _folder_storage_unavailable()

        def work() -> FolderDetail:
            with factory() as session:
                return get_folder_detail(session, principal, folder_id)

        try:
            result = await run_in_threadpool(work)
        except FilesError as exc:
            return _error_response(exc)
        except SQLAlchemyError:
            logger.exception("folder metadata failed")
            return _envelope(503, "service_unavailable", "Folder operation failed")
        return JSONResponse(content=result.model_dump(mode="json"))

    @router.patch(
        "/api/v1/folders/{folder_id}",
        response_model=FolderDetail,
        tags=["folders"],
        operation_id="update_folder",
    )
    async def folders_patch(
        request: Request,
        folder_id: str,
        principal: FilesWritePrincipal,
    ) -> Response:
        factory = _factory(request.app.state)
        if factory is None:
            return _folder_storage_unavailable()
        try:
            payload = FolderUpdateRequest.model_validate_json(await request.body())
        except (ValidationError, ValueError, TypeError) as exc:
            return _body_error(exc)
        meta = client_meta(request)

        def work() -> FolderDetail:
            with factory() as session:
                result = patch_folder(
                    session,
                    principal,
                    folder_id,
                    payload,
                    request_id=meta.request_id,
                    ip=meta.ip,
                    user_agent=meta.user_agent,
                )
                session.commit()
                return result

        try:
            result = await run_in_threadpool(work)
        except FilesError as exc:
            return _error_response(exc)
        except SQLAlchemyError:
            logger.exception("folder patch failed")
            return _envelope(503, "service_unavailable", "Folder operation failed")
        return JSONResponse(content=result.model_dump(mode="json"))

    return router
