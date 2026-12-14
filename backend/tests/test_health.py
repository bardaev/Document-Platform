from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient


def test_healthz_ok(client: TestClient) -> None:
    response = client.get("/healthz")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["service"] == "Document Platform"
    assert body["version"]


def test_readyz_ok_after_startup(client: TestClient) -> None:
    response = client.get("/readyz")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["checks"] == {"config": "ok", "startup": "ok"}


def test_readyz_reports_pending_dependencies_not_success(client: TestClient) -> None:
    body = client.get("/readyz").json()
    assert set(body["pending_checks"]) == {"postgresql", "redis", "filesystem", "clamd"}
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
