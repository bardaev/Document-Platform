from __future__ import annotations

import json
import logging

import pytest

from app.core.config import Settings
from app.core.logging import JsonFormatter, setup_logging


def test_json_formatter_fields() -> None:
    formatter = JsonFormatter("Document Platform", "test")
    record = logging.LogRecord(
        "test.logger", logging.INFO, __file__, 1, "hello %s", ("world",), None
    )
    payload = json.loads(formatter.format(record))
    assert payload["message"] == "hello world"
    assert payload["level"] == "INFO"
    assert payload["logger"] == "test.logger"
    assert payload["service"] == "Document Platform"
    assert payload["environment"] == "test"
    assert payload["request_id"] is None
    assert "ts" in payload


def test_extra_whitelist_fields() -> None:
    formatter = JsonFormatter("svc", "test")
    record = logging.LogRecord("test.logger", logging.INFO, __file__, 1, "job done", (), None)
    record.job_id = "job-123"
    payload = json.loads(formatter.format(record))
    assert payload["job_id"] == "job-123"


def test_setup_logging_does_not_emit_settings_values(
    settings: Settings, capsys: pytest.CaptureFixture[str]
) -> None:
    setup_logging(settings)
    logging.getLogger("test.secrets").info("plain message")
    captured = capsys.readouterr()
    assert str(settings.storage_root) not in captured.out
    records = [json.loads(line) for line in captured.out.splitlines() if line.strip()]
    assert records
    for record in records:
        assert set(record.keys()) <= {
            "ts",
            "level",
            "logger",
            "service",
            "environment",
            "message",
            "request_id",
            "exc_type",
            "job_id",
        }
