"""The OpenTelemetry SDK objects for one :class:`TelemetryConfig`.

The SDK is the optional ``telemetry`` extra and is imported only here, when
export is on. The providers are this process's own, not the global ones, so
no library that happens to call ``opentelemetry.trace`` starts exporting.
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from openprogram.operations.telemetry.config import TelemetryConfig

_log = logging.getLogger(__name__)

SERVICE_NAME = "openprogram"
_DEFAULT_ENDPOINTS = {"http/protobuf": "http://localhost:4318", "grpc": "http://localhost:4317"}
_LOOPBACK = {"localhost", "127.0.0.1", "::1"}


class TelemetryUnavailable(RuntimeError):
    """The OpenTelemetry packages this configuration needs are not installed."""


@dataclass
class Providers:
    tracer_provider: Any | None
    meter_provider: Any | None

    def tracer(self):
        return None if self.tracer_provider is None else self.tracer_provider.get_tracer("openprogram")

    def meter(self):
        return None if self.meter_provider is None else self.meter_provider.get_meter("openprogram")

    def shutdown(self) -> None:
        for provider in (self.tracer_provider, self.meter_provider):
            if provider is None:
                continue
            try:
                provider.shutdown()
            except Exception:
                _log.debug("telemetry provider shutdown failed", exc_info=True)


def _version() -> str:
    try:
        from importlib.metadata import version
        return version("openprogram")
    except Exception:
        return "unknown"


def resource():
    from opentelemetry.sdk.resources import Resource

    attributes = {"service.version": _version()}
    # OTEL_SERVICE_NAME and OTEL_RESOURCE_ATTRIBUTES are read by the SDK; an
    # explicit service.name here would override them.
    if not os.environ.get("OTEL_SERVICE_NAME") and "service.name=" not in os.environ.get(
        "OTEL_RESOURCE_ATTRIBUTES", ""
    ):
        attributes["service.name"] = SERVICE_NAME
    return Resource.create(attributes)


def _effective_base(config: TelemetryConfig) -> str:
    return (
        config.endpoint
        or os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT", "").strip()
        or _DEFAULT_ENDPOINTS[config.protocol]
    )


def _http_session(config: TelemetryConfig):
    """A collector on this computer is reached directly, never through the
    user's HTTP(S)_PROXY (Claude Code made the same fix)."""
    import requests

    session = requests.Session()
    host = urlsplit(_effective_base(config)).hostname or ""
    if host in _LOOPBACK:
        session.trust_env = False
    return session


def _exporter_kwargs(config: TelemetryConfig, signal: str) -> dict:
    kwargs: dict = {}
    if config.headers:
        kwargs["headers"] = dict(config.headers)
    if config.endpoint:
        kwargs["endpoint"] = (
            f"{config.endpoint}/v1/{signal}" if config.protocol == "http/protobuf" else config.endpoint
        )
    if config.protocol == "http/protobuf":
        kwargs["session"] = _http_session(config)
    return kwargs


def span_exporter(config: TelemetryConfig):
    try:
        if config.protocol == "grpc":
            from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
        else:
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    except ImportError as exc:
        raise TelemetryUnavailable(_install_hint(config)) from exc
    return OTLPSpanExporter(**_exporter_kwargs(config, "traces"))


def metric_exporter(config: TelemetryConfig):
    try:
        if config.protocol == "grpc":
            from opentelemetry.exporter.otlp.proto.grpc.metric_exporter import OTLPMetricExporter
        else:
            from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
    except ImportError as exc:
        raise TelemetryUnavailable(_install_hint(config)) from exc
    return OTLPMetricExporter(**_exporter_kwargs(config, "metrics"))


def _install_hint(config: TelemetryConfig) -> str:
    extra = "telemetry-grpc" if config.protocol == "grpc" else "telemetry"
    return f"OpenTelemetry export is off: this installation lacks the {extra!r} extra"


def build(config: TelemetryConfig, *, span_exporter_override=None, metric_reader_override=None) -> Providers:
    """Tracer and meter providers that export as ``config`` says.

    The overrides take an in-memory exporter or reader in place of OTLP
    (tests, and a debugging session that wants to look at what would go out).
    """
    try:
        from opentelemetry.sdk.metrics import MeterProvider
        from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor, SimpleSpanProcessor
    except ImportError as exc:
        raise TelemetryUnavailable(_install_hint(config)) from exc

    res = resource()
    tracer_provider = None
    if config.traces:
        tracer_provider = TracerProvider(resource=res)
        if span_exporter_override is not None:
            tracer_provider.add_span_processor(SimpleSpanProcessor(span_exporter_override))
        else:
            tracer_provider.add_span_processor(BatchSpanProcessor(span_exporter(config)))
    meter_provider = None
    if config.metrics:
        reader = metric_reader_override or PeriodicExportingMetricReader(metric_exporter(config))
        meter_provider = MeterProvider(resource=res, metric_readers=[reader])
    return Providers(tracer_provider=tracer_provider, meter_provider=meter_provider)
