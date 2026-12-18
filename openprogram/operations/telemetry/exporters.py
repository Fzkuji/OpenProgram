"""OpenTelemetry exporters: zero-dependency OTLP/HTTP JSON plus optional OTel SDK.

The built-in :class:`OTLPHttpJsonExporter` speaks OTLP/HTTP JSON (``/v1/traces``
and ``/v1/metrics``) with no extra dependencies beyond ``httpx``. When the
optional ``telemetry`` / ``telemetry-grpc`` extras are installed, ``http/protobuf``
and ``grpc`` continue using the official OpenTelemetry SDK providers.
"""
from __future__ import annotations

import logging
import os
import secrets
import threading
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from openprogram.operations.telemetry.config import TelemetryConfig
from openprogram.host._platform.lean_imports import on_use

# Imported where first used: binding the Worker's port does not load an HTTP client.
httpx = on_use("httpx")

_log = logging.getLogger(__name__)

SERVICE_NAME = "openprogram"
_DEFAULT_ENDPOINTS = {
    "http/protobuf": "http://localhost:4318",
    "http/json": "http://localhost:4318",
    "grpc": "http://localhost:4317",
}
_LOOPBACK = {"localhost", "127.0.0.1", "::1"}


def _otlp_any_value(value: Any) -> dict[str, Any]:
    if isinstance(value, bool):
        return {"boolValue": value}
    if isinstance(value, int):
        return {"intValue": str(value)}
    if isinstance(value, float):
        return {"doubleValue": float(value)}
    return {"stringValue": str(value)}


def _otlp_attrs(mapping: dict[str, Any] | None) -> list[dict[str, Any]]:
    if not mapping:
        return []
    return [{"key": str(k), "value": _otlp_any_value(v)} for k, v in mapping.items() if v is not None]


def _normalize_trace_id(raw: Any | None) -> str:
    if isinstance(raw, str) and len(raw) == 32:
        try:
            int(raw, 16)
            return raw.lower()
        except ValueError:
            pass
    return secrets.token_hex(16)


@dataclass(frozen=True)
class OTLPJsonSpanContext:
    trace_id: str
    span_id: str


class OTLPJsonSpan:
    """In-memory span speaking OTLP/HTTP JSON without OpenTelemetry SDK dependencies."""

    def __init__(
        self,
        name: str,
        *,
        trace_id: str,
        span_id: str,
        parent_span_id: str | None = None,
        start_time_ns: int | None = None,
        attributes: dict[str, Any] | None = None,
        on_end: Any | None = None,
    ) -> None:
        self.name = str(name)
        self.context = OTLPJsonSpanContext(trace_id=trace_id, span_id=span_id)
        self.parent_span_id = parent_span_id
        self.start_time_ns = int(start_time_ns if start_time_ns is not None else time.time_ns())
        self.end_time_ns: int | None = None
        self.attributes: dict[str, Any] = dict(attributes or {})
        self.status_code = 1  # OTLP StatusCode OK
        self.status_message = ""
        self._on_end = on_end
        self._ended = False

    def get_span_context(self) -> OTLPJsonSpanContext:
        return self.context

    def set_attribute(self, key: str, value: Any) -> None:
        if not self._ended:
            self.attributes[str(key)] = value

    def set_attributes(self, attributes: dict[str, Any]) -> None:
        if not self._ended and attributes:
            for k, v in attributes.items():
                self.attributes[str(k)] = v

    def update_name(self, name: str) -> None:
        if not self._ended:
            self.name = str(name)

    def set_status(self, status: Any, description: str | None = None) -> None:
        if self._ended:
            return
        if isinstance(status, str):
            self.status_code = 2
            self.status_message = status
            return
        code_obj = getattr(status, "status_code", None)
        desc = getattr(status, "description", None) or description
        code_name = getattr(code_obj, "name", str(code_obj or "")).upper()
        if "ERROR" in code_name:
            self.status_code = 2
        elif "OK" in code_name:
            self.status_code = 1
        if desc:
            self.status_message = str(desc)

    def end(self, end_time: int | None = None) -> None:
        if self._ended:
            return
        self._ended = True
        self.end_time_ns = int(end_time if end_time is not None else time.time_ns())
        if callable(self._on_end):
            self._on_end(self)

    def to_otlp_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "traceId": self.context.trace_id,
            "spanId": self.context.span_id,
            "name": self.name,
            "kind": 1,
            "startTimeUnixNano": str(self.start_time_ns),
            "endTimeUnixNano": str(self.end_time_ns or self.start_time_ns),
            "attributes": _otlp_attrs(self.attributes),
            "status": {"code": self.status_code},
        }
        if self.status_message:
            payload["status"]["message"] = self.status_message
        if self.parent_span_id:
            payload["parentSpanId"] = self.parent_span_id
        return payload


class OTLPHttpJsonExporter:
    """Zero-dependency OTLP/HTTP JSON exporter targeting ``/v1/traces`` and ``/v1/metrics``."""

    def __init__(
        self,
        endpoint: str,
        *,
        headers: dict[str, str] | None = None,
        service_name: str | None = None,
        timeout_s: float = 5.0,
        transport: Any | None = None,
    ) -> None:
        self.endpoint = str(endpoint or "http://localhost:4318").strip().rstrip("/")
        self.headers = {str(k): str(v) for k, v in (headers or {}).items()}
        self.service_name = str(service_name or SERVICE_NAME)
        self.timeout_s = max(0.5, float(timeout_s))
        self._transport = transport
        host = urlsplit(self.endpoint).hostname or ""
        self._trust_env = host not in _LOOPBACK
        self._client_lock = threading.Lock()
        self._client: httpx.Client | None = None

    def _get_client(self) -> httpx.Client:
        with self._client_lock:
            if self._client is None or self._client.is_closed:
                self._client = httpx.Client(
                    timeout=self.timeout_s,
                    trust_env=self._trust_env,
                    transport=self._transport,
                )
            return self._client

    def close(self) -> None:
        with self._client_lock:
            client = self._client
            self._client = None
        if client is not None:
            try:
                client.close()
            except Exception:
                _log.debug("OTLP HTTP JSON client close failed", exc_info=True)

    def _resource_attributes(self) -> list[dict[str, Any]]:
        return _otlp_attrs({
            "service.name": self.service_name,
            "service.version": _version(),
        })

    def build_traces_payload(self, spans: list[dict[str, Any]]) -> dict[str, Any]:
        return {
            "resourceSpans": [
                {
                    "resource": {"attributes": self._resource_attributes()},
                    "scopeSpans": [
                        {
                            "scope": {"name": "openprogram", "version": _version()},
                            "spans": list(spans),
                        }
                    ],
                }
            ]
        }

    def build_metrics_payload(self, metrics: list[dict[str, Any]]) -> dict[str, Any]:
        return {
            "resourceMetrics": [
                {
                    "resource": {"attributes": self._resource_attributes()},
                    "scopeMetrics": [
                        {
                            "scope": {"name": "openprogram", "version": _version()},
                            "metrics": list(metrics),
                        }
                    ],
                }
            ]
        }

    def _post_json(self, signal: str, payload: dict[str, Any]) -> bool:
        url = f"{self.endpoint}/v1/{signal}"
        headers = {"Content-Type": "application/json", **self.headers}
        try:
            client = self._get_client()
            resp = client.post(url, json=payload, headers=headers)
            return 200 <= int(resp.status_code) < 300
        except Exception:
            _log.debug("OTLP HTTP JSON export to %s failed", url, exc_info=True)
            return False

    def export_traces(self, spans: list[dict[str, Any]]) -> bool:
        if not spans:
            return True
        return self._post_json("traces", self.build_traces_payload(spans))

    def export_metrics(self, metrics: list[dict[str, Any]]) -> bool:
        if not metrics:
            return True
        return self._post_json("metrics", self.build_metrics_payload(metrics))


class OTLPJsonTracer:
    _is_otlp_json = True

    def __init__(self, provider: "OTLPJsonTracerProvider") -> None:
        self._provider = provider

    def start_span(
        self,
        name: str,
        *,
        context: Any = None,
        start_time: int | None = None,
        attributes: dict[str, Any] | None = None,
    ) -> OTLPJsonSpan:
        parent_span_id: str | None = None
        if isinstance(context, OTLPJsonSpan):
            trace_id = context.context.trace_id
            parent_span_id = context.context.span_id
        elif isinstance(context, OTLPJsonSpanContext):
            trace_id = context.trace_id
            parent_span_id = context.span_id
        else:
            raw_tid = (attributes or {}).get("openprogram.trace_id")
            trace_id = _normalize_trace_id(raw_tid)
        span_id = secrets.token_hex(8)
        return OTLPJsonSpan(
            name,
            trace_id=trace_id,
            span_id=span_id,
            parent_span_id=parent_span_id,
            start_time_ns=start_time,
            attributes=attributes,
            on_end=self._provider._record_ended_span,
        )


class OTLPJsonTracerProvider:
    def __init__(
        self,
        exporter: OTLPHttpJsonExporter,
        *,
        max_batch_size: int = 64,
        max_pending: int = 2048,
        flush_interval_s: float | None = None,
    ) -> None:
        self.exporter = exporter
        self.max_batch_size = max(1, int(max_batch_size))
        self.max_pending = max(self.max_batch_size, int(max_pending))
        self._lock = threading.Lock()
        self._pending: list[dict[str, Any]] = []
        self._tracer = OTLPJsonTracer(self)
        self._stop_ev = threading.Event()
        self._flush_thread: threading.Thread | None = None
        if flush_interval_s is not None and float(flush_interval_s) > 0:
            interval = max(0.25, float(flush_interval_s))
            t = threading.Thread(
                target=self._periodic_flush_loop,
                args=(interval,),
                daemon=True,
                name="openprogram-otlp-flush",
            )
            t.start()
            self._flush_thread = t

    def _periodic_flush_loop(self, interval_s: float) -> None:
        while not self._stop_ev.wait(interval_s):
            try:
                self.force_flush()
            except Exception:
                _log.debug("periodic OTLP flush failed", exc_info=True)

    def get_tracer(self, _name: str = "openprogram") -> OTLPJsonTracer:
        return self._tracer

    def _record_ended_span(self, span: OTLPJsonSpan) -> None:
        batch: list[dict[str, Any]] | None = None
        with self._lock:
            if len(self._pending) >= self.max_pending:
                overflow = (len(self._pending) - self.max_pending) + 1
                del self._pending[:overflow]
            self._pending.append(span.to_otlp_dict())
            if len(self._pending) >= self.max_batch_size:
                batch = self._pending
                self._pending = []
        if batch:
            self.exporter.export_traces(batch)

    def force_flush(self) -> bool:
        with self._lock:
            batch = self._pending
            self._pending = []
        return self.exporter.export_traces(batch)

    def shutdown(self) -> None:
        self._stop_ev.set()
        if self._flush_thread is not None and self._flush_thread.is_alive():
            self._flush_thread.join(timeout=2.0)
        self._flush_thread = None
        try:
            self.force_flush()
        finally:
            self.exporter.close()


_OVERFLOW_SERIES_KEY = (("__overflow__", "true"),)


class OTLPJsonCounter:
    def __init__(
        self,
        name: str,
        *,
        unit: str = "",
        description: str = "",
        max_series: int = 2048,
    ) -> None:
        self.name = name
        self.unit = unit
        self.description = description
        self._max_series = max(16, int(max_series))
        self._lock = threading.Lock()
        self._values: dict[tuple[tuple[str, str], ...], float] = {}
        self._start_ns = time.time_ns()

    def add(self, amount: int | float, attributes: dict[str, Any] | None = None) -> None:
        key = tuple(sorted((str(k), str(v)) for k, v in (attributes or {}).items()))
        with self._lock:
            if key not in self._values and len(self._values) >= self._max_series:
                key = _OVERFLOW_SERIES_KEY
            self._values[key] = self._values.get(key, 0.0) + float(amount)

    def snapshot_otlp(self, now_ns: int) -> dict[str, Any] | None:
        with self._lock:
            if not self._values:
                return None
            points = [
                {
                    "attributes": [{"key": k, "value": {"stringValue": v}} for k, v in key],
                    "startTimeUnixNano": str(self._start_ns),
                    "timeUnixNano": str(now_ns),
                    "asDouble": float(val),
                }
                for key, val in self._values.items()
            ]
        return {
            "name": self.name,
            "description": self.description,
            "unit": self.unit,
            "sum": {
                "dataPoints": points,
                "aggregationTemporality": 2,
                "isMonotonic": True,
            },
        }


class OTLPJsonHistogram:
    def __init__(
        self,
        name: str,
        *,
        unit: str = "",
        description: str = "",
        max_series: int = 2048,
    ) -> None:
        self.name = name
        self.unit = unit
        self.description = description
        self._max_series = max(16, int(max_series))
        self._lock = threading.Lock()
        self._stats: dict[tuple[tuple[str, str], ...], list[float]] = {}
        self._start_ns = time.time_ns()

    def record(self, value: int | float, attributes: dict[str, Any] | None = None) -> None:
        key = tuple(sorted((str(k), str(v)) for k, v in (attributes or {}).items()))
        val = float(value)
        with self._lock:
            if key not in self._stats and len(self._stats) >= self._max_series:
                key = _OVERFLOW_SERIES_KEY
            entry = self._stats.get(key)
            if entry is None:
                self._stats[key] = [1.0, val, val, val]  # count, sum, min, max
            else:
                entry[0] += 1.0
                entry[1] += val
                if val < entry[2]:
                    entry[2] = val
                if val > entry[3]:
                    entry[3] = val

    def snapshot_otlp(self, now_ns: int) -> dict[str, Any] | None:
        with self._lock:
            if not self._stats:
                return None
            points = [
                {
                    "attributes": [{"key": k, "value": {"stringValue": v}} for k, v in key],
                    "startTimeUnixNano": str(self._start_ns),
                    "timeUnixNano": str(now_ns),
                    "count": str(int(stats[0])),
                    "sum": float(stats[1]),
                    "min": float(stats[2]),
                    "max": float(stats[3]),
                    "bucketCounts": [str(int(stats[0]))],
                    "explicitBounds": [],
                }
                for key, stats in self._stats.items()
            ]
        return {
            "name": self.name,
            "description": self.description,
            "unit": self.unit,
            "histogram": {
                "dataPoints": points,
                "aggregationTemporality": 2,
            },
        }


class OTLPJsonMeter:
    def __init__(self, provider: "OTLPJsonMeterProvider") -> None:
        self._provider = provider

    def create_counter(self, name: str, unit: str = "", description: str = "") -> OTLPJsonCounter:
        counter = OTLPJsonCounter(name, unit=unit, description=description)
        self._provider._register_instrument(counter)
        return counter

    def create_histogram(self, name: str, unit: str = "", description: str = "") -> OTLPJsonHistogram:
        hist = OTLPJsonHistogram(name, unit=unit, description=description)
        self._provider._register_instrument(hist)
        return hist


class OTLPJsonMeterProvider:
    def __init__(self, exporter: OTLPHttpJsonExporter) -> None:
        self.exporter = exporter
        self._lock = threading.Lock()
        self._instruments: list[Any] = []
        self._meter = OTLPJsonMeter(self)

    def get_meter(self, _name: str = "openprogram") -> OTLPJsonMeter:
        return self._meter

    def _register_instrument(self, inst: Any) -> None:
        with self._lock:
            self._instruments.append(inst)

    def force_flush(self) -> bool:
        now_ns = time.time_ns()
        with self._lock:
            instruments = list(self._instruments)
        metrics: list[dict[str, Any]] = []
        for inst in instruments:
            snap = inst.snapshot_otlp(now_ns)
            if snap is not None:
                metrics.append(snap)
        return self.exporter.export_metrics(metrics)

    def shutdown(self) -> None:
        try:
            self.force_flush()
        finally:
            self.exporter.close()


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

    def flush(self) -> bool:
        ok = True
        for provider in (self.tracer_provider, self.meter_provider):
            if provider is None:
                continue
            fn = getattr(provider, "force_flush", None)
            if callable(fn):
                try:
                    ok = bool(fn()) and ok
                except Exception:
                    _log.debug("telemetry provider flush failed", exc_info=True)
                    ok = False
        return ok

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


def _build_otlp_json_providers(
    config: TelemetryConfig,
    *,
    http_transport_override: Any | None = None,
) -> Providers:
    service_name = os.environ.get("OTEL_SERVICE_NAME", "").strip() or SERVICE_NAME
    exporter = OTLPHttpJsonExporter(
        _effective_base(config),
        headers=config.headers,
        service_name=service_name,
        transport=http_transport_override,
    )
    tracer_provider = OTLPJsonTracerProvider(exporter) if config.traces else None
    meter_provider = OTLPJsonMeterProvider(exporter) if config.metrics else None
    return Providers(tracer_provider=tracer_provider, meter_provider=meter_provider)


def build(
    config: TelemetryConfig,
    *,
    span_exporter_override=None,
    metric_reader_override=None,
    http_transport_override: Any | None = None,
) -> Providers:
    """Tracer and meter providers that export as ``config`` says.

    When ``protocol == "http/json"`` (or when ``opentelemetry-sdk`` is absent
    for ``http/protobuf``), uses the built-in zero-dependency OTLP/HTTP JSON
    exporter directly.
    """
    if (
        config.protocol == "http/json"
        and span_exporter_override is None
        and metric_reader_override is None
    ):
        return _build_otlp_json_providers(config, http_transport_override=http_transport_override)
    try:
        from opentelemetry.sdk.metrics import MeterProvider
        from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor, SimpleSpanProcessor
    except ImportError as exc:
        if (
            config.protocol in {"http/protobuf", "http/json"}
            and span_exporter_override is None
            and metric_reader_override is None
        ):
            return _build_otlp_json_providers(config, http_transport_override=http_transport_override)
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


__all__ = [
    "OTLPHttpJsonExporter",
    "OTLPJsonCounter",
    "OTLPJsonHistogram",
    "OTLPJsonMeter",
    "OTLPJsonMeterProvider",
    "OTLPJsonSpan",
    "OTLPJsonSpanContext",
    "OTLPJsonTracer",
    "OTLPJsonTracerProvider",
    "Providers",
    "SERVICE_NAME",
    "TelemetryUnavailable",
    "build",
    "metric_exporter",
    "resource",
    "span_exporter",
]
