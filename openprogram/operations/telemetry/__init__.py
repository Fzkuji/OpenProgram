"""OpenTelemetry export: traces of turns, model calls and tool calls, and their metrics.

Off by default. ``telemetry.otel.enabled`` (or ``OPENPROGRAM_ENABLE_TELEMETRY=1``)
turns it on when the worker starts; the data goes over OTLP to the configured
collector and nowhere else.

  install_telemetry()   read the configuration, subscribe, start exporting
  shutdown_telemetry()  end open spans, flush within a bounded wait, stop

``config.py`` resolves settings and environment, ``exporters.py`` builds the
SDK providers (the optional ``telemetry`` extra), ``recorder.py`` maps events
and usage to spans and metrics, and ``metrics_export.py`` provides the
in-memory Prometheus metrics registry, W3C ``traceparent`` helpers, and
trace-correlated JSON logging. Design:
docs/reference/design/runtime/operations/opentelemetry-export.html.
"""
from __future__ import annotations

import logging
import threading
import time

from openprogram.operations.telemetry.config import TelemetryConfig, from_settings, resolve
from openprogram.operations.telemetry.exporters import Providers, TelemetryUnavailable, build
from openprogram.operations.telemetry.metrics_export import (
    MetricsBusCollector,
    iter_usage_observers,
    register_usage_observer,
    unregister_usage_observer,
)
from openprogram.operations.telemetry.recorder import TelemetryRecorder
from openprogram.operations.telemetry.trace_store import (
    PromptVersionRegistry,
    TraceAnalyticsStore,
    get_trace_analytics_store,
    reset_trace_analytics_store,
)

_log = logging.getLogger(__name__)

#: How long the worker waits for the last export when it stops.
SHUTDOWN_WAIT_S = 1.5

_state: dict = {}
_metrics_state: dict = {}
_trace_state: dict = {}
_lock = threading.Lock()
_usage_hook_registered = False


def _forward_usage(event) -> None:
    """The one usage hook, registered once: the ledger has no unregister."""
    recorder = _state.get("recorder")
    if recorder is not None:
        recorder.on_usage(event)
    trace_rec = _trace_state.get("recorder")
    if trace_rec is not None:
        trace_rec.on_usage(event)
    collector = _metrics_state.get("collector")
    if collector is not None:
        collector.on_usage(event)
    for observer in iter_usage_observers():
        try:
            observer(event)
        except Exception:
            _log.debug("usage observer failed", exc_info=True)
    try:
        from openprogram.models.providers.streaming.budget import forward_usage_to_spend_breaker

        forward_usage_to_spend_breaker(event)
    except Exception:
        _log.debug("spend circuit breaker usage hook failed", exc_info=True)


def _ensure_usage_hook_registered() -> None:
    global _usage_hook_registered
    if not _usage_hook_registered:
        from openprogram.models.usage import register_usage_hook

        register_usage_hook(_forward_usage)
        _usage_hook_registered = True


def install_runtime_metrics(*, bus=None) -> bool:
    """Start in-process Prometheus bus/usage metrics collection (always safe, idempotent)."""
    with _lock:
        if _metrics_state:
            return True
        try:
            collector = MetricsBusCollector()
            if bus is None:
                from openprogram.runtime.events import get_event_bus

                bus = get_event_bus()
            unsubscribe = collector.attach(bus)
            _ensure_usage_hook_registered()
            _metrics_state.update(collector=collector, unsubscribe=unsubscribe)
            return True
        except Exception:
            _log.debug("in-process runtime metrics collector did not start", exc_info=True)
            return False


def shutdown_runtime_metrics() -> None:
    """Detach the in-process runtime metrics collector (mainly for isolated tests)."""
    with _lock:
        if not _metrics_state:
            return
        state = dict(_metrics_state)
        _metrics_state.clear()
    try:
        state["unsubscribe"]()
    except Exception:
        _log.debug("runtime metrics unsubscribe failed", exc_info=True)


def install_trace_analytics(*, bus=None, trace_store=None) -> bool:
    """Start local WAL SQLite trace analytics decoupled from OpenTelemetry export."""
    with _lock:
        if _trace_state:
            return True
        try:
            resolved_trace_store = (
                trace_store if trace_store is not None else get_trace_analytics_store()
            )
            otel_rec = _state.get("recorder")
            if otel_rec is not None and otel_rec._trace_store is resolved_trace_store:
                otel_rec._trace_store = None
            recorder = TelemetryRecorder(None, None, trace_store=resolved_trace_store)
            if bus is None:
                from openprogram.runtime.events import get_event_bus

                bus = get_event_bus()
            unsubscribe = recorder.attach(bus)
            _ensure_usage_hook_registered()
            _trace_state.update(
                recorder=recorder,
                unsubscribe=unsubscribe,
                trace_store=resolved_trace_store,
            )
            return True
        except Exception:
            _log.debug("local trace analytics collector did not start", exc_info=True)
            return False


def trace_analytics_running() -> bool:
    return bool(_trace_state)


def shutdown_trace_analytics() -> None:
    """Detach and flush the local trace analytics collector."""
    with _lock:
        if not _trace_state:
            return
        state = dict(_trace_state)
        _trace_state.clear()
    try:
        state["unsubscribe"]()
        state["recorder"].end_all(time.time())
    except Exception:
        _log.debug("local trace analytics collector did not stop cleanly", exc_info=True)


def install_telemetry(config: TelemetryConfig | None = None, *, bus=None,
                      span_exporter=None, metric_reader=None,
                      trace_store=None) -> bool:
    """Start exporting when ``config`` (the stored settings by default) says so.

    Returns whether export is running. Never raises: a missing package or a
    bad configuration is logged and export stays off. ``span_exporter`` and
    ``metric_reader`` replace OTLP (an in-memory exporter in tests).
    """
    with _lock:
        if _state:
            return True
        try:
            config = config or from_settings()
            if not config.enabled or not (config.traces or config.metrics):
                return False
            providers = build(config, span_exporter_override=span_exporter,
                              metric_reader_override=metric_reader)
            if trace_store is None:
                resolved_trace_store = None if _trace_state else get_trace_analytics_store()
            elif _trace_state and _trace_state.get("trace_store") is trace_store:
                resolved_trace_store = None
            else:
                resolved_trace_store = trace_store
            recorder = TelemetryRecorder(
                providers.tracer(), providers.meter(),
                log_user_prompts=config.log_user_prompts,
                log_tool_details=config.log_tool_details,
                trace_store=resolved_trace_store,
            )
            if bus is None:
                from openprogram.runtime.events import get_event_bus
                bus = get_event_bus()
            unsubscribe = recorder.attach(bus)
            _ensure_usage_hook_registered()
        except TelemetryUnavailable as exc:
            _log.warning("%s", exc)
            return False
        except Exception:
            _log.warning("OpenTelemetry export did not start", exc_info=True)
            return False
        _state.update(providers=providers, recorder=recorder, unsubscribe=unsubscribe, config=config)
        return True


def telemetry_running() -> bool:
    return bool(_state)


def shutdown_telemetry(wait_s: float = SHUTDOWN_WAIT_S) -> None:
    """End open spans, flush and stop, waiting at most ``wait_s`` for the collector."""
    with _lock:
        if not _state:
            return
        state = dict(_state)
        _state.clear()
    try:
        state["unsubscribe"]()
        state["recorder"].end_all(time.time())
    except Exception:
        _log.debug("telemetry recorder did not stop cleanly", exc_info=True)
    providers: Providers = state["providers"]
    stopper = threading.Thread(target=providers.shutdown, name="telemetry-shutdown", daemon=True)
    stopper.start()
    stopper.join(timeout=wait_s)


__all__ = [
    "PromptVersionRegistry", "TelemetryConfig", "TelemetryRecorder", "TelemetryUnavailable",
    "TraceAnalyticsStore", "from_settings", "get_trace_analytics_store",
    "install_runtime_metrics", "install_telemetry", "install_trace_analytics",
    "register_usage_observer", "reset_trace_analytics_store", "resolve",
    "shutdown_runtime_metrics", "shutdown_telemetry", "shutdown_trace_analytics",
    "telemetry_running", "trace_analytics_running", "unregister_usage_observer",
]
