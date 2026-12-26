"""FastAPI application factory (ARCHITECTURE.md §8).

Stages 1–2: infrastructure skeleton — health endpoints, structured logging,
request_id correlation, optional telemetry, async DB engine lifecycle.
Schema is managed ONLY by Alembic (explicit CLI), never create_all at startup.
Business modules arrive in later stages and register their routers here.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from opentelemetry.sdk.trace import TracerProvider
from redis.asyncio import Redis
from sqlalchemy.engine import Engine
from sqlalchemy.ext.asyncio import AsyncEngine

from app.auth.authorization import (
    ApiKeyUsageTracker,
    register_authorization_error_handlers,
)
from app.auth.router import build_auth_router
from app.auth.service import load_jwt_keyring
from app.auth.ws_ticket import WsTicketStore
from app.core.config import Settings, get_settings
from app.core.db import (
    create_async_engine_from_settings,
    create_sync_engine_from_settings,
    sync_session_factory,
)
from app.core.errors import register_error_handlers
from app.core.logging import setup_logging
from app.core.secrets import SecretError, read_secret_file
from app.core.telemetry import setup_telemetry, shutdown_telemetry
from app.files.folders_router import build_folders_router
from app.files.router import build_files_router
from app.gateway.health import build_health_router
from app.gateway.middleware import CorrelatedFastAPI
from app.storage.scan.clamav import ClamdInstreamClient, ClamdUnavailable
from app.storage.service import StorageManager
from app.uploads.router import build_uploads_router
from app.uploads.service import UploadService
from app.users.router import build_users_router

logger = logging.getLogger(__name__)


def create_app(settings: Settings | None = None) -> CorrelatedFastAPI:
    resolved = settings if settings is not None else get_settings()
    setup_logging(resolved)

    @asynccontextmanager
    async def lifespan(app: CorrelatedFastAPI) -> AsyncIterator[None]:
        provider: TracerProvider | None = setup_telemetry(resolved, app)
        app.state.telemetry_provider = provider
        engine: AsyncEngine | None = None
        try:
            engine = create_async_engine_from_settings(resolved)
        except SecretError as exc:
            # Start degraded: liveness ok, readiness honestly reports DB error.
            logger.warning("database engine not created: %s", exc)
        app.state.db_engine = engine

        # Stage 4 (D-044): sync engine + StorageManager for tus hooks/uploads.
        # Missing secrets/config => uploads fail closed (503), never anonymous.
        sync_engine: Engine | None = None
        try:
            sync_engine = create_sync_engine_from_settings(resolved)
        except SecretError as exc:
            logger.warning("sync database engine not created: %s", exc)
        factory = sync_session_factory(sync_engine) if sync_engine is not None else None
        app.state.sync_session_factory = factory
        app.state.storage_manager = None
        app.state.upload_service = None
        if factory is not None:
            scanner = (
                ClamdInstreamClient(resolved.clamav_host, resolved.clamav_port)
                if resolved.clamav_host
                else ClamdUnavailable()
            )
            storage = StorageManager(resolved.storage_root, factory, clamav_scanner=scanner)
            app.state.storage_manager = storage
            app.state.upload_service = UploadService(storage, max_size=resolved.upload_max_size)
        app.state.jwt_keyring = None
        try:
            app.state.jwt_keyring = load_jwt_keyring(resolved)
        except SecretError as exc:
            logger.warning("jwt keyring not loaded: %s", exc)
        app.state.internal_hook_token = None
        if resolved.internal_hook_token_file is not None:
            try:
                app.state.internal_hook_token = read_secret_file(resolved.internal_hook_token_file)
            except SecretError as exc:
                logger.warning("internal hook token not loaded: %s", exc)

        # Stage 5.1 (D-045): WS-ticket store — Redis used ONLY for one-time
        # tickets. Missing secret/config => store is None => fail-closed 503.
        app.state.ws_ticket_store = None
        redis_client: Redis | None = None
        if resolved.redis_password_file is not None:
            try:
                redis_password = read_secret_file(resolved.redis_password_file)
                redis_client = Redis(
                    host=resolved.redis_host,
                    port=resolved.redis_port,
                    password=redis_password,
                    decode_responses=True,
                    socket_timeout=resolved.redis_timeout_s,
                    socket_connect_timeout=resolved.redis_timeout_s,
                )
                app.state.ws_ticket_store = WsTicketStore(
                    redis_client, ttl_s=resolved.auth_ws_ticket_ttl_s
                )
            except SecretError as exc:
                logger.warning("redis secret not loaded: %s", exc)

        app.state.ready = True
        yield
        app.state.ready = False
        if redis_client is not None:
            try:
                await redis_client.aclose()
            except Exception:  # noqa: BLE001 — shutdown best effort
                logger.warning("redis client close failed")
        sync_redis_client = getattr(app.state, "sync_redis_client", None)
        if sync_redis_client is not None:
            try:
                sync_redis_client.close()
            except Exception:  # noqa: BLE001 — shutdown best effort
                logger.warning("sync redis client close failed")
        if engine is not None:
            await engine.dispose()
        if sync_engine is not None:
            sync_engine.dispose()
        shutdown_telemetry(provider)

    app = CorrelatedFastAPI(
        title=resolved.app_name,
        version=resolved.version,
        lifespan=lifespan,
        docs_url="/api/v1/docs",
        redoc_url=None,
        openapi_url="/api/v1/openapi.json",
    )
    app.state.ready = False
    app.state.telemetry_provider = None
    app.state.db_engine = None
    app.state.sync_session_factory = None
    app.state.storage_manager = None
    app.state.upload_service = None
    app.state.download_limiter = None
    app.state.download_limiter_checked = False
    app.state.sync_redis_client = None
    app.state.jwt_keyring = None
    app.state.internal_hook_token = None
    app.state.ws_ticket_store = None
    app.state.api_key_usage_tracker = ApiKeyUsageTracker()
    app.state.settings = resolved
    register_error_handlers(app)
    register_authorization_error_handlers(app)
    app.include_router(build_health_router(resolved))
    app.include_router(build_files_router())
    app.include_router(build_folders_router())
    app.include_router(build_uploads_router())
    app.include_router(build_auth_router())
    app.include_router(build_users_router())
    return app


app = create_app()
