"""Files read/download endpoints (Stage 5.4.1, architecture §11.2–§11.4)."""

from __future__ import annotations

import logging
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import ValidationError
from redis import Redis as SyncRedis
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker
from starlette.background import BackgroundTask

from app.audit import recorder
from app.auth.authorization import FilesReadPrincipal, FilesWritePrincipal
from app.auth.router import client_meta
from app.core.errors import _envelope
from app.core.secrets import SecretError, read_secret_file
from app.core.settings_repo import get_setting
from app.files.limiter import DownloadLimiter, DownloadLimitExceeded, Lease
from app.files.schemas import FileListResponse, FileMetadata, FileUpdateRequest
from app.files.service import (
    DownloadResolution,
    FilesError,
    get_file_metadata,
    list_files,
    patch_owned_file,
    prepare_download,
    purge_owned_file,
    restore_owned_file,
    trash_owned_file,
)
from app.storage.service import StorageManager

logger = logging.getLogger(__name__)


def _error_response(exc: FilesError) -> JSONResponse:
    response = _envelope(exc.status, exc.code, exc.message, exc.details)
    if exc.retry_after is not None:
        response.headers["Retry-After"] = str(exc.retry_after)
    for key, value in exc.headers.items():
        response.headers[key] = value
    return response


def _body_error(exc: ValidationError | ValueError | TypeError) -> JSONResponse:
    field = "body"
    if isinstance(exc, ValidationError):
        errors = exc.errors()
        if errors:
            loc = errors[0].get("loc") or ()
            if loc and isinstance(loc[-1], str):
                field = loc[-1]
    return _envelope(
        400,
        "validation_error",
        "Request validation failed",
        {"field": field},
    )


def _factory(state: Any) -> sessionmaker[Session] | None:
    factory: sessionmaker[Session] | None = getattr(state, "sync_session_factory", None)
    return factory


def _storage(state: Any) -> StorageManager | None:
    storage = getattr(state, "storage_manager", None)
    if storage is None:
        service = getattr(state, "upload_service", None)
        storage = getattr(service, "storage", None)
    if isinstance(storage, StorageManager):
        return storage
    return None


def _get_limiter(state: Any) -> DownloadLimiter | None:
    limiter = getattr(state, "download_limiter", None)
    if isinstance(limiter, DownloadLimiter):
        return limiter
    if getattr(state, "download_limiter_checked", False):
        return None
    state.download_limiter_checked = True
    settings = getattr(state, "settings", None)
    if settings is None:
        return None
    password_file = settings.redis_password_file
    if password_file is None:
        default_path = Path("/run/secrets/redis_password")
        if default_path.is_file():
            password_file = default_path
    if password_file is None:
        return None
    try:
        password = read_secret_file(password_file)
        client = SyncRedis(
            host=settings.redis_host,
            port=settings.redis_port,
            password=password,
            decode_responses=True,
            socket_timeout=settings.redis_timeout_s,
            socket_connect_timeout=settings.redis_timeout_s,
        )
        limiter = DownloadLimiter(client)
        state.sync_redis_client = client
        state.download_limiter = limiter
        return limiter
    except (SecretError, OSError, ValueError) as exc:
        logger.warning("download limiter is unavailable: %s", exc)
        return None


def _max_slots(session: Session) -> int:
    raw = get_setting(session, "rate_limit.download_concurrent", 4)
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return 4
    return value if value >= 1 else 4


def _iter_download(
    storage: StorageManager, resolution: DownloadResolution, lease: Lease | None
) -> Iterator[bytes]:
    iterator = storage.open_range(resolution.sha256, resolution.start, resolution.end_exclusive)
    try:
        for chunk in iterator:
            if lease is not None:
                lease.heartbeat()
            yield chunk
    finally:
        close = getattr(iterator, "close", None)
        if callable(close):
            close()
        if lease is not None:
            lease.release()


def build_files_router() -> APIRouter:
    router = APIRouter()

    @router.get("/api/v1/files", response_model=FileListResponse, tags=["files"])
    async def files_list(
        request: Request,
        principal: FilesReadPrincipal,
        folder_id: str | None = Query(default=None),
        status: str | None = Query(default=None),
        q: str | None = Query(default=None),
        mime: str | None = Query(default=None),
        sort: str | None = Query(default=None),
        cursor: str | None = Query(default=None),
        limit: str | None = Query(default=None),
        owner_id: str | None = Query(default=None),
    ) -> Response:
        factory = _factory(request.app.state)
        if factory is None:
            return _envelope(503, "service_unavailable", "Database is unavailable")

        def work() -> FileListResponse:
            with factory() as session:
                return list_files(
                    session,
                    principal,
                    folder_id=folder_id,
                    status=status,
                    q=q,
                    mime=mime,
                    sort=sort,
                    cursor=cursor,
                    limit=limit,
                    owner_id=owner_id,
                )

        try:
            result = await run_in_threadpool(work)
        except FilesError as exc:
            return _error_response(exc)
        return JSONResponse(content=result.model_dump(mode="json"))

    async def _file_download_impl(
        request: Request,
        file_id: str,
        principal: FilesReadPrincipal,
    ) -> Response:
        factory = _factory(request.app.state)
        if factory is None:
            return _envelope(503, "service_unavailable", "Database is unavailable")
        storage = _storage(request.app.state)
        if storage is None:
            return _envelope(503, "service_unavailable", "Storage is unavailable")
        method = request.method.upper()
        meta = client_meta(request)
        range_header = request.headers.get("range")
        if_range = request.headers.get("if-range")
        if_none_match = request.headers.get("if-none-match")

        def work() -> tuple[DownloadResolution, Lease | None]:
            with factory() as session:
                resolution = prepare_download(
                    session,
                    storage,
                    principal,
                    file_id,
                    method=method,
                    range_header=range_header,
                    if_range=if_range,
                    if_none_match=if_none_match,
                )
                if resolution.not_modified or method == "HEAD":
                    return resolution, None

                lease: Lease | None = None
                limiter = _get_limiter(request.app.state)
                if limiter is not None:
                    try:
                        lease = limiter.acquire(str(principal.user_id), _max_slots(session))
                    except DownloadLimitExceeded as exc:
                        reset = int(time.time()) + exc.retry_after
                        raise FilesError(
                            429,
                            "rate_limited",
                            "Too many concurrent downloads",
                            headers={
                                "X-RateLimit-Limit": str(exc.limit),
                                "X-RateLimit-Remaining": "0",
                                "X-RateLimit-Reset": str(reset),
                            },
                            retry_after=exc.retry_after,
                        ) from None
                try:
                    recorder.record(
                        session,
                        actor_type="user",
                        actor_id=principal.user_id,
                        action="file.download",
                        target_type="file",
                        target_id=resolution.file_id,
                        result="success",
                        payload={
                            "file_id": str(resolution.file_id),
                            "name": resolution.name,
                            "range": resolution.range_payload,
                            "bytes_expected": resolution.bytes_expected,
                        },
                        request_id=meta.request_id,
                        ip=meta.ip,
                        user_agent=meta.user_agent,
                    )
                    session.commit()
                except SQLAlchemyError:
                    if lease is not None:
                        lease.release()
                    logger.exception("download audit write failed")
                    raise FilesError(
                        503, "service_unavailable", "Download audit is unavailable"
                    ) from None
                return resolution, lease

        try:
            resolution, lease = await run_in_threadpool(work)
        except FilesError as exc:
            return _error_response(exc)

        if resolution.not_modified:
            return Response(status_code=304, headers=resolution.headers)
        if method == "HEAD":
            return Response(status_code=resolution.status_code, headers=resolution.headers)
        background = BackgroundTask(lease.release) if lease is not None else None
        return StreamingResponse(
            _iter_download(storage, resolution, lease),
            status_code=resolution.status_code,
            headers=resolution.headers,
            background=background,
        )

    @router.get(
        "/api/v1/files/{file_id}/download",
        tags=["files"],
        operation_id="download_file",
        response_model=None,
    )
    async def file_download_get(
        request: Request,
        file_id: str,
        principal: FilesReadPrincipal,
    ) -> Response:
        return await _file_download_impl(request, file_id, principal)

    @router.head(
        "/api/v1/files/{file_id}/download",
        tags=["files"],
        operation_id="head_file_download",
        response_model=None,
    )
    async def file_download_head(
        request: Request,
        file_id: str,
        principal: FilesReadPrincipal,
    ) -> Response:
        return await _file_download_impl(request, file_id, principal)

    @router.get("/api/v1/files/{file_id}", response_model=FileMetadata, tags=["files"])
    async def file_get(
        request: Request,
        file_id: str,
        principal: FilesReadPrincipal,
    ) -> Response:
        factory = _factory(request.app.state)
        if factory is None:
            return _envelope(503, "service_unavailable", "Database is unavailable")

        def work() -> FileMetadata:
            with factory() as session:
                return get_file_metadata(session, principal, file_id)

        try:
            result = await run_in_threadpool(work)
        except FilesError as exc:
            return _error_response(exc)
        return JSONResponse(content=result.model_dump(mode="json"))

    @router.patch("/api/v1/files/{file_id}", response_model=FileMetadata, tags=["files"])
    async def file_patch(
        request: Request,
        file_id: str,
        principal: FilesWritePrincipal,
    ) -> Response:
        factory = _factory(request.app.state)
        if factory is None:
            return _envelope(503, "service_unavailable", "Database is unavailable")
        try:
            payload = FileUpdateRequest.model_validate_json(await request.body())
        except (ValidationError, ValueError, TypeError) as exc:
            return _body_error(exc)
        meta = client_meta(request)

        def work() -> FileMetadata:
            with factory() as session:
                result = patch_owned_file(
                    session,
                    principal,
                    file_id,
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
            logger.exception("file patch failed")
            return _envelope(503, "service_unavailable", "File operation failed")
        return JSONResponse(content=result.model_dump(mode="json"))

    @router.post(
        "/api/v1/files/{file_id}/trash",
        response_model=FileMetadata,
        tags=["files"],
    )
    async def file_trash(
        request: Request,
        file_id: str,
        principal: FilesWritePrincipal,
    ) -> Response:
        factory = _factory(request.app.state)
        if factory is None:
            return _envelope(503, "service_unavailable", "Database is unavailable")
        meta = client_meta(request)

        def work() -> FileMetadata:
            with factory() as session:
                result = trash_owned_file(
                    session,
                    principal,
                    file_id,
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
            logger.exception("file trash failed")
            return _envelope(503, "service_unavailable", "File operation failed")
        return JSONResponse(content=result.model_dump(mode="json"))

    @router.post(
        "/api/v1/files/{file_id}/restore",
        response_model=FileMetadata,
        tags=["files"],
    )
    async def file_restore(
        request: Request,
        file_id: str,
        principal: FilesWritePrincipal,
    ) -> Response:
        factory = _factory(request.app.state)
        if factory is None:
            return _envelope(503, "service_unavailable", "Database is unavailable")
        storage = _storage(request.app.state)
        if storage is None:
            return _envelope(503, "service_unavailable", "Storage is unavailable")
        meta = client_meta(request)

        def work() -> FileMetadata:
            with factory() as session:
                result = restore_owned_file(
                    session,
                    principal,
                    file_id,
                    storage.store,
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
            logger.exception("file restore failed")
            return _envelope(503, "service_unavailable", "File operation failed")
        return JSONResponse(content=result.model_dump(mode="json"))

    @router.delete(
        "/api/v1/files/{file_id}",
        status_code=204,
        response_model=None,
        tags=["files"],
    )
    async def file_delete(
        request: Request,
        file_id: str,
        principal: FilesWritePrincipal,
    ) -> Response:
        factory = _factory(request.app.state)
        if factory is None:
            return _envelope(503, "service_unavailable", "Database is unavailable")
        meta = client_meta(request)

        def work() -> None:
            with factory() as session:
                purge_owned_file(
                    session,
                    principal,
                    file_id,
                    request_id=meta.request_id,
                    ip=meta.ip,
                    user_agent=meta.user_agent,
                )
                session.commit()

        try:
            await run_in_threadpool(work)
        except FilesError as exc:
            return _error_response(exc)
        except SQLAlchemyError:
            logger.exception("file delete failed")
            return _envelope(503, "service_unavailable", "File operation failed")
        return Response(status_code=204)

    return router
