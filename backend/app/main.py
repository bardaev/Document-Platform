"""FastAPI application factory (ARCHITECTURE.md §8).

Stage 1: infrastructure skeleton only — health endpoints, structured logging,
request_id correlation, optional telemetry. Business modules arrive in later
stages and register their routers here.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from opentelemetry.sdk.trace import TracerProvider

from app.core.config import Settings, get_settings
from app.core.errors import register_error_handlers
from app.core.logging import setup_logging
from app.core.telemetry import setup_telemetry, shutdown_telemetry
from app.gateway.health import build_health_router
from app.gateway.middleware import CorrelatedFastAPI


def create_app(settings: Settings | None = None) -> CorrelatedFastAPI:
    resolved = settings if settings is not None else get_settings()
    setup_logging(resolved)

    @asynccontextmanager
    async def lifespan(app: CorrelatedFastAPI) -> AsyncIterator[None]:
        provider: TracerProvider | None = setup_telemetry(resolved, app)
        app.state.telemetry_provider = provider
        app.state.ready = True
        yield
        app.state.ready = False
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
    register_error_handlers(app)
    app.include_router(build_health_router(resolved))
    return app


app = create_app()
