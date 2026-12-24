"""Cookie attributes (Secure flag) and OpenAPI contract for /api/v1/auth."""

from __future__ import annotations

from fastapi.responses import JSONResponse

from app.auth import router as auth_router
from app.core.config import Settings


def test_refresh_cookie_secure_attributes() -> None:
    settings = Settings(cookie_secure=True)
    response = JSONResponse(content={})
    auth_router._set_refresh_cookie(response, "RAWTOKEN", settings)
    header = response.headers["set-cookie"]
    assert header.startswith("dp_refresh=RAWTOKEN;")
    assert "HttpOnly" in header
    assert "Secure" in header
    assert "samesite=strict" in header.lower()
    assert "Path=/api/v1/auth" in header
    assert "Max-Age=2592000" in header


def test_refresh_cookie_insecure_for_local_http() -> None:
    settings = Settings(cookie_secure=False)
    response = JSONResponse(content={})
    auth_router._set_refresh_cookie(response, "RAWTOKEN", settings)
    header = response.headers["set-cookie"]
    assert "Secure" not in header
    assert "HttpOnly" in header


def test_clear_cookie_expires_it() -> None:
    settings = Settings(cookie_secure=True)
    response = JSONResponse(content={})
    auth_router._clear_refresh_cookie(response, settings)
    header = response.headers["set-cookie"]
    assert header.startswith("dp_refresh=")
    assert "Max-Age=0" in header
    assert "Path=/api/v1/auth" in header


def test_openapi_lists_auth_endpoints() -> None:
    from app.main import create_app

    app = create_app(Settings())
    schema = app.openapi()
    paths = schema["paths"]
    expected = {
        "/api/v1/auth/login": "post",
        "/api/v1/auth/refresh": "post",
        "/api/v1/auth/logout": "post",
        "/api/v1/auth/me": "get",
        "/api/v1/auth/password": "post",
        "/api/v1/auth/sessions": "get",
        "/api/v1/auth/sessions/{family_id}": "delete",
        "/api/v1/auth/ws-ticket": "post",
        "/api/v1/auth/api-keys": "get",
        "/api/v1/auth/api-keys/{key_id}": "delete",
    }
    for path, method in expected.items():
        assert path in paths, path
        assert method in paths[path], (path, method)
    # Login documents the JSON request body (manual parsing keeps OpenAPI shape).
    login = paths["/api/v1/auth/login"]["post"]
    assert "requestBody" in login
    assert "LoginResponse" in str(login["responses"]["200"])
    # 204 endpoints declare no response body schema.
    logout = paths["/api/v1/auth/logout"]["post"]
    assert "204" in logout["responses"]
    assert "post" in paths["/api/v1/auth/api-keys"]
    assert "201" in paths["/api/v1/auth/api-keys"]["post"]["responses"]
