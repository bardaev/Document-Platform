"""OpenTelemetry bootstrap (D-024), disabled by configuration by default.

Stage 1 provides the minimal wiring: traces with OTLP/HTTP export and FastAPI
instrumentation. Metrics/Prometheus endpoint and resource telemetry arrive with
the monitoring subsystem (stage 20). When disabled, nothing is initialized.
"""

from __future__ import annotations

import logging

from fastapi import FastAPI
from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

from app.core.config import Settings

logger = logging.getLogger(__name__)


def setup_telemetry(settings: Settings, app: FastAPI) -> TracerProvider | None:
    if not settings.otel_enabled:
        logger.info("telemetry disabled by configuration")
        return None
    if settings.otel_exporter_otlp_endpoint is None:
        raise ValueError("otel_enabled requires DP_OTEL_EXPORTER_OTLP_ENDPOINT to be set")
    provider = TracerProvider(
        resource=Resource.create({"service.name": settings.otel_service_name})
    )
    exporter = OTLPSpanExporter(endpoint=settings.otel_exporter_otlp_endpoint)
    provider.add_span_processor(BatchSpanProcessor(exporter))
    trace.set_tracer_provider(provider)
    FastAPIInstrumentor.instrument_app(app, tracer_provider=provider)
    logger.info("telemetry enabled (OTLP/HTTP)")
    return provider


def shutdown_telemetry(provider: TracerProvider | None) -> None:
    if provider is not None:
        provider.shutdown()
