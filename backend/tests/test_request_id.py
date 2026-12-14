from __future__ import annotations

import json
import logging
import re
from uuid import UUID

import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.core.logging import setup_logging
from app.main import create_app

UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


def test_response_has_request_id_header(client: TestClient) -> None:
    response = client.get("/healthz")
    request_id = response.headers["X-Request-ID"]
    assert UUID_RE.match(request_id)
    UUID(request_id)


def test_request_ids_are_unique_per_request(client: TestClient) -> None:
    first = client.get("/healthz").headers["X-Request-ID"]
    second = client.get("/healthz").headers["X-Request-ID"]
    assert first != second


def test_request_id_in_json_logs(settings: Settings, capsys: pytest.CaptureFixture[str]) -> None:
    # The log must be emitted inside the request handler: TestClient runs the
    # ASGI app in a separate thread, so contextvars are not visible outside it.
    app = create_app(settings)

    @app.get("/log-probe")
    async def log_probe() -> dict[str, bool]:
        logging.getLogger("test.correlation").info("correlated message")
        return {"ok": True}

    setup_logging(settings)
    with TestClient(app) as client:
        response = client.get("/log-probe")
    request_id = response.headers["X-Request-ID"]
    captured = capsys.readouterr()
    lines = [line for line in captured.out.splitlines() if line.strip()]
    assert lines, "expected JSON log lines on stdout"
    records = [json.loads(line) for line in lines]
    correlated = [r for r in records if r.get("message") == "correlated message"]
    assert correlated, "log record not found"
    assert correlated[0]["request_id"] == request_id


def test_request_id_absent_outside_request(
    settings: Settings, capsys: pytest.CaptureFixture[str]
) -> None:
    setup_logging(settings)
    logging.getLogger("test.correlation").info("outside request")
    captured = capsys.readouterr()
    records = [json.loads(line) for line in captured.out.splitlines() if line.strip()]
    correlated = [r for r in records if r.get("message") == "outside request"]
    assert correlated
    assert correlated[0]["request_id"] is None
