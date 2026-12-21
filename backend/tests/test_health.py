from __future__ import annotations

import shutil

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.config import Settings


def test_healthz_ok(client: TestClient) -> None:
    response = client.get("/healthz")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["service"] == "Document Platform"
    assert body["version"]


def test_readyz_checks_include_real_postgresql_and_filesystem(client: TestClient) -> None:
    body = client.get("/readyz").json()
    assert set(body["checks"]) == {"config", "startup", "postgresql", "filesystem"}
    assert body["checks"]["config"] == "ok"
    assert body["checks"]["startup"] == "ok"
    assert body["checks"]["filesystem"] == "ok"


def test_readyz_honest_when_db_unconfigured(client: TestClient) -> None:
    # Unit environment has no database secret configured: readiness must report
    # the PostgreSQL problem honestly (503), never claim success.
    response = client.get("/readyz")
    assert response.status_code == 503
    body = response.json()
    assert body["status"] == "error"
    assert body["checks"]["postgresql"] == "error"


def test_readyz_reports_pending_dependencies_not_success(client: TestClient) -> None:
    body = client.get("/readyz").json()
    assert set(body["pending_checks"]) == {"redis", "clamd"}
    for dependency in body["pending_checks"]:
        assert dependency not in body["checks"]


def test_readyz_503_before_startup(app: FastAPI) -> None:
    # TestClient without context manager does not run lifespan: startup flag is False.
    client = TestClient(app)
    response = client.get("/readyz")
    assert response.status_code == 503
    body = response.json()
    assert body["status"] == "error"
    assert body["checks"]["startup"] == "error"


def test_readyz_filesystem_error_when_dirs_missing(app: FastAPI, settings: Settings) -> None:
    shutil.rmtree(settings.storage_root / "objects")
    with TestClient(app) as client:
        body = client.get("/readyz").json()
    assert body["checks"]["filesystem"] == "error"
