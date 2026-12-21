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
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.config import Settings, get_settings
from app.core.db import create_async_engine_from_settings
from app.core.errors import register_error_handlers
from app.core.logging import setup_logging
from app.core.secrets import SecretError
from app.core.telemetry import setup_telemetry, shutdown_telemetry
from app.gateway.health import build_health_router
from app.gateway.middleware import CorrelatedFastAPI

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
        app.state.ready = True
        yield
        app.state.ready = False
        if engine is not None:
            await engine.dispose()
        shutdown_telemetry(provider)

    app = CorrelatedFastAPI(
        title=resolved.app_name,
        version=resolved.version,
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.ready = False
    app.state.telemetry_provider = None
    app.state.db_engine = None
    register_error_handlers(app)
    app.include_router(build_health_router(resolved))
    return app


app = create_app()
