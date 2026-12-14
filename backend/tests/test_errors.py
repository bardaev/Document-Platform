from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.main import create_app


def test_404_envelope(client: TestClient) -> None:
    response = client.get("/no-such-route")
    assert response.status_code == 404
    body = response.json()
    assert body["error"]["code"] == "not_found"
    assert body["error"]["request_id"] == response.headers["X-Request-ID"]


def test_500_envelope_hides_internal_details(settings: Settings) -> None:
    app = create_app(settings)

    @app.get("/boom")
    async def boom() -> None:
        raise RuntimeError("secret internal detail")

    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get("/boom")
    assert response.status_code == 500
    body = response.json()
    assert body["error"]["code"] == "internal_error"
    assert body["error"]["message"] == "Internal server error"
    assert "secret internal detail" not in response.text
    assert body["error"]["request_id"] == response.headers["X-Request-ID"]


def test_validation_envelope(settings: Settings) -> None:
    app = create_app(settings)

    @app.get("/typed")
    async def typed(count: int) -> dict[str, int]:
        return {"count": count}

    with TestClient(app) as client:
        response = client.get("/typed", params={"count": "abc"})
    assert response.status_code == 422
    body = response.json()
    assert body["error"]["code"] == "validation_error"
    assert body["error"]["details"] is not None


def test_envelope_shape(client: TestClient) -> None:
    body = client.get("/no-such-route").json()
    assert set(body.keys()) == {"error"}
    assert set(body["error"].keys()) == {"code", "message", "details", "request_id"}


def test_health_endpoints_not_exposed_via_api_prefix(client: TestClient) -> None:
    # /healthz and /readyz are internal-only; Caddy must not route them (stage 1 infra).
    assert client.get("/api/v1/healthz").status_code == 404


def _collect_paths(routes: object) -> set[str]:
    paths: set[str] = set()
    for route in routes:  # type: ignore[attr-defined]
        path = getattr(route, "path", None)
        if isinstance(path, str):
            paths.add(path)
        for attr in ("routes", "original_router"):
            nested = getattr(route, attr, None)
            if nested is not None:
                nested_routes = getattr(nested, "routes", nested)
                paths |= _collect_paths(nested_routes)
    return paths


def test_app_factory_isolated(settings: Settings) -> None:
    first: FastAPI = create_app(settings)
    second: FastAPI = create_app(settings)
    first_paths = _collect_paths(first.routes)
    second_paths = _collect_paths(second.routes)
    assert first_paths == second_paths
    assert "/healthz" in first_paths
    assert "/readyz" in first_paths
