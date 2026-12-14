"""Internal health endpoints (not routed through Caddy; SECURITY.md §2).

/healthz — liveness: the application process is running.
/readyz  — readiness: implemented startup checks pass. Dependency checks
(PostgreSQL, Redis, filesystem, clamd) are NOT implemented at stage 1 and are
reported explicitly as pending — never as successful.
"""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel

from app.core.config import Settings

PENDING_DEPENDENCY_CHECKS = ["postgresql", "redis", "filesystem", "clamd"]


class LivenessResponse(BaseModel):
    status: Literal["ok"]
    service: str
    version: str


class ReadinessResponse(BaseModel):
    status: Literal["ok", "error"]
    checks: dict[str, Literal["ok", "error"]]
    pending_checks: list[str]


def build_health_router(settings: Settings) -> APIRouter:
    router = APIRouter(tags=["health"])

    @router.get("/healthz", response_model=LivenessResponse)
    async def healthz() -> LivenessResponse:
        return LivenessResponse(status="ok", service=settings.app_name, version=settings.version)

    @router.get("/readyz", response_model=ReadinessResponse)
    async def readyz(request: Request, response: Response) -> ReadinessResponse:
        startup_ok = bool(getattr(request.app.state, "ready", False))
        checks: dict[str, Literal["ok", "error"]] = {
            "config": "ok",
            "startup": "ok" if startup_ok else "error",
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
