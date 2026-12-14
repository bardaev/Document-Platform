from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from app.core import telemetry
from app.core.config import Settings
from app.main import create_app


def test_disabled_by_default(settings: Settings) -> None:
    app = create_app(settings)
    assert telemetry.setup_telemetry(settings, app) is None


def test_enabled_requires_endpoint(settings: Settings) -> None:
    app = create_app(settings)
    enabled = settings.model_copy(update={"otel_enabled": True})
    with pytest.raises(ValueError, match="DP_OTEL_EXPORTER_OTLP_ENDPOINT"):
        telemetry.setup_telemetry(enabled, app)


def test_enabled_instruments_requests(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    exporter = InMemorySpanExporter()
    monkeypatch.setattr(
        telemetry,
        "OTLPSpanExporter",
        lambda endpoint: exporter,  # noqa: ARG005
    )
    enabled = settings.model_copy(
        update={
            "otel_enabled": True,
            "otel_exporter_otlp_endpoint": "http://collector:4318/v1/traces",
        }
    )
    app = create_app(enabled)
    with TestClient(app) as client:
        provider = app.state.telemetry_provider
        assert provider is not None
        response = client.get("/healthz")
        assert response.status_code == 200
        provider.shutdown()
    spans = exporter.get_finished_spans()
    assert spans, "expected at least one HTTP server span"
    assert any(span.name == "GET /healthz" for span in spans)
