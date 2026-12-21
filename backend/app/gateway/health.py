"""Internal health endpoints (not routed through Caddy; SECURITY.md §2).

/healthz — liveness: the application process is running.
/readyz  — readiness: implemented checks pass. Stage 2 adds real PostgreSQL
(SELECT 1) and storage-directory checks. Redis and clamd checks are NOT
implemented yet and are reported explicitly as pending — never as successful.
"""

from __future__ import annotations

import logging
from typing import Literal

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app.core.config import Settings
from app.core.storage_check import API_REQUIRED_DIRS, check_storage_dirs

logger = logging.getLogger(__name__)

PENDING_DEPENDENCY_CHECKS = ["redis", "clamd"]


class LivenessResponse(BaseModel):
    status: Literal["ok"]
    service: str
    version: str


class ReadinessResponse(BaseModel):
    status: Literal["ok", "error"]
    checks: dict[str, Literal["ok", "error"]]
    pending_checks: list[str]


async def _check_postgresql(request: Request) -> Literal["ok", "error"]:
    engine = getattr(request.app.state, "db_engine", None)
    if engine is None:
        return "error"
    try:
        async with engine.connect() as connection:
            await connection.execute(text("SELECT 1"))
    except (SQLAlchemyError, OSError):
        logger.warning("readiness: postgresql check failed")
        return "error"
    return "ok"


def build_health_router(settings: Settings) -> APIRouter:
    router = APIRouter(tags=["health"])

    @router.get("/healthz", response_model=LivenessResponse)
    async def healthz() -> LivenessResponse:
        return LivenessResponse(status="ok", service=settings.app_name, version=settings.version)

    @router.get("/readyz", response_model=ReadinessResponse)
    async def readyz(request: Request, response: Response) -> ReadinessResponse:
        startup_ok = bool(getattr(request.app.state, "ready", False))
        storage_problems = check_storage_dirs(settings.storage_root, API_REQUIRED_DIRS)
        if storage_problems:
            logger.warning("readiness: storage problems: %s", storage_problems)
        checks: dict[str, Literal["ok", "error"]] = {
            "config": "ok",
            "startup": "ok" if startup_ok else "error",
            "postgresql": await _check_postgresql(request),
            "filesystem": "ok" if not storage_problems else "error",
        }
        status: Literal["ok", "error"] = (
            "ok" if all(value == "ok" for value in checks.values()) else "error"
        )
        if status == "error":
            response.status_code = 503
        return ReadinessResponse(
            status=status, checks=checks, pending_checks=PENDING_DEPENDENCY_CHECKS
        )

    return router
