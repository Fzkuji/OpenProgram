"""Prometheus metrics registry, W3C traceparent helpers, and structured JSON logging."""
from __future__ import annotations

from collections import OrderedDict, deque
import json
import logging
import math
import re
import threading
import time
from typing import Any, Callable, Mapping

from openprogram.state.secrets.removal import redact_pii_and_secrets
from openprogram.state.trace_context import (
    bind_trace_context,
    current_trace_context,
    current_traceparent,
    format_traceparent,
    new_child_span,
    parse_traceparent,
)


class TraceJsonFormatter(logging.Formatter):
    """Structured single-line JSON log formatter enriched with active trace context & PII redaction."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": round(record.created, 6),
            "level": record.levelname,
            "logger": record.name,
            "message": redact_pii_and_secrets(record.getMessage()),
        }
        ctx = current_trace_context()
        for key in ("trace_id", "span_id", "tenant_id", "workspace_id"):
            if key in ctx:
                payload[key] = ctx[key]
        if record.exc_info:
            payload["exception"] = redact_pii_and_secrets(self.formatException(record.exc_info))
        return json.dumps(payload, ensure_ascii=False, default=str)


_METRIC_INVALID_RE = re.compile(r"[^a-zA-Z0-9_:]")
_LABEL_INVALID_RE = re.compile(r"[^a-zA-Z0-9_]")

DEFAULT_HISTOGRAM_BUCKETS: tuple[float, ...] = (
    5.0,
    10.0,
    25.0,
    50.0,
    100.0,
    250.0,
    500.0,
    1000.0,
    2500.0,
    5000.0,
    10_000.0,
)


def _sanitize_metric_name(name: str) -> str:
    clean = _METRIC_INVALID_RE.sub("_", str(name).strip())
    if not clean:
        raise ValueError("metric name must not be empty")
    if clean[0].isdigit():
        clean = f"_{clean}"
    return clean


def _sanitize_label_key(
    key: str,
    *,
    forbid_quantile: bool = False,
    forbid_le: bool = False,
) -> str:
    clean = _LABEL_INVALID_RE.sub("_", str(key).strip())
    if not clean:
        raise ValueError("label key must not be empty")
    if clean[0].isdigit():
        clean = f"_{clean}"
    if clean.startswith("__"):
        clean = f"label{clean}"
    if forbid_quantile and clean == "quantile":
        raise ValueError("label key 'quantile' is reserved on summary/histogram metrics")
    if forbid_le and clean == "le":
        raise ValueError("label key 'le' is reserved on histogram metrics")
    return clean


def _normalize_labels(
    labels: Mapping[str, Any] | None,
    *,
    forbid_quantile: bool = False,
    forbid_le: bool = False,
) -> tuple[tuple[str, str], ...]:
    if not labels:
        return ()
    return tuple(
        sorted(
            (
                _sanitize_label_key(str(k), forbid_quantile=forbid_quantile, forbid_le=forbid_le),
                str(v),
            )
            for k, v in labels.items()
        )
    )


def _format_labels(pairs: tuple[tuple[str, str], ...]) -> str:
    if not pairs:
        return ""
    escaped = []
    for k, v in pairs:
        safe_v = (
            v.replace("\\", "\\\\")
            .replace('"', '\\"')
            .replace("\n", "\\n")
            .replace("\r", "\\r")
        )
        escaped.append(f'{k}="{safe_v}"')
    return "{" + ",".join(escaped) + "}"


def _quantile(sorted_vals: list[float], q: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    pos = max(0.0, min(1.0, q)) * (len(sorted_vals) - 1)
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return sorted_vals[lo]
    frac = pos - lo
    return sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac


class RuntimeMetricsRegistry:
    """Thread-safe in-memory counters, gauges, and bounded-reservoir histograms."""

    def __init__(self, *, max_samples: int = 1024, max_series: int = 10_000) -> None:
        self._max_samples = max(8, int(max_samples))
        self._max_series = max(16, int(max_series))
        self._lock = threading.Lock()
        self._metric_types: dict[str, str] = {}
        self._counters: dict[tuple[str, tuple[tuple[str, str], ...]], float] = {}
        self._gauges: dict[tuple[str, tuple[tuple[str, str], ...]], float] = {}
        self._hist_samples: dict[tuple[str, tuple[tuple[str, str], ...]], deque[float]] = {}
        self._hist_totals: dict[tuple[str, tuple[tuple[str, str], ...]], tuple[int, float]] = {}
        self._prom_hist_buckets: dict[tuple[str, tuple[tuple[str, str], ...]], tuple[tuple[float, ...], list[int], int, float]] = {}
        self._series_order: OrderedDict[tuple[str, tuple[str, tuple[tuple[str, str], ...]]], None] = OrderedDict()

    def _register_type(self, name: str, metric_type: str) -> None:
        existing = self._metric_types.get(name)
        if existing is not None and existing != metric_type:
            raise ValueError(
                f"metric {name!r} already registered as {existing!r}, cannot use as {metric_type!r}"
            )
        self._metric_types[name] = metric_type

    def _touch_series(self, kind: str, key: tuple[str, tuple[tuple[str, str], ...]]) -> None:
        token = (kind, key)
        if token in self._series_order:
            self._series_order.move_to_end(token)
            return
        while len(self._series_order) >= self._max_series:
            evict_kind, evict_key = self._series_order.popitem(last=False)[0]
            if evict_kind == "counter":
                self._counters.pop(evict_key, None)
            elif evict_kind == "gauge":
                self._gauges.pop(evict_key, None)
            elif evict_kind == "summary":
                self._hist_samples.pop(evict_key, None)
                self._hist_totals.pop(evict_key, None)
            elif evict_kind == "histogram":
                self._prom_hist_buckets.pop(evict_key, None)
            evict_name = evict_key[0]
            if not any(skey[0] == evict_name for _skind, skey in self._series_order):
                self._metric_types.pop(evict_name, None)
        self._series_order[token] = None

    def inc(
        self,
        name: str,
        value: float = 1.0,
        labels: Mapping[str, Any] | None = None,
    ) -> float:
        delta = float(value)
        if delta < 0.0:
            raise ValueError("counter increment value must be non-negative")
        clean_name = _sanitize_metric_name(name)
        key = (clean_name, _normalize_labels(labels))
        with self._lock:
            self._register_type(clean_name, "counter")
            self._touch_series("counter", key)
            nxt = self._counters.get(key, 0.0) + delta
            self._counters[key] = nxt
            return nxt

    def set_gauge(
        self,
        name: str,
        value: float,
        labels: Mapping[str, Any] | None = None,
    ) -> None:
        clean_name = _sanitize_metric_name(name)
        key = (clean_name, _normalize_labels(labels))
        with self._lock:
            self._register_type(clean_name, "gauge")
            self._touch_series("gauge", key)
            self._gauges[key] = float(value)

    def observe(
        self,
        name: str,
        value: float,
        labels: Mapping[str, Any] | None = None,
    ) -> None:
        val = float(value)
        clean_name = _sanitize_metric_name(name)
        key = (clean_name, _normalize_labels(labels, forbid_quantile=True))
        with self._lock:
            self._register_type(clean_name, "summary")
            self._touch_series("summary", key)
            buf = self._hist_samples.get(key)
            if buf is None:
                buf = deque(maxlen=self._max_samples)
                self._hist_samples[key] = buf
            buf.append(val)
            cnt, total = self._hist_totals.get(key, (0, 0.0))
            self._hist_totals[key] = (cnt + 1, total + val)

    def observe_histogram(
        self,
        name: str,
        value: float,
        labels: Mapping[str, Any] | None = None,
        *,
        buckets: tuple[float, ...] = DEFAULT_HISTOGRAM_BUCKETS,
    ) -> None:
        """Record an observation in a true cumulative Prometheus histogram with ``le`` buckets."""
        val = float(value)
        clean_name = _sanitize_metric_name(name)
        sorted_buckets = tuple(sorted(float(b) for b in buckets))
        key = (clean_name, _normalize_labels(labels, forbid_quantile=True, forbid_le=True))
        with self._lock:
            self._register_type(clean_name, "histogram")
            self._touch_series("histogram", key)
            entry = self._prom_hist_buckets.get(key)
            if entry is None:
                entry = (sorted_buckets, [0] * (len(sorted_buckets) + 1), 0, 0.0)
            elif entry[0] != sorted_buckets:
                raise ValueError(
                    f"histogram {clean_name!r} buckets mismatch: expected {entry[0]}, got {sorted_buckets}"
                )
            b_bounds, counts, cnt, total = entry
            for idx, bound in enumerate(b_bounds):
                if val <= bound:
                    counts[idx] += 1
            counts[-1] += 1
            self._prom_hist_buckets[key] = (b_bounds, counts, cnt + 1, total + val)

    def summary(
        self,
        name: str,
        labels: Mapping[str, Any] | None = None,
    ) -> dict[str, float | int]:
        clean_name = _sanitize_metric_name(name)
        key = (clean_name, _normalize_labels(labels, forbid_quantile=True))
        with self._lock:
            samples = sorted(self._hist_samples.get(key, ()))
            cnt, total = self._hist_totals.get(key, (0, 0.0))
        return {
            "count": cnt,
            "sum": total,
            "p50": _quantile(samples, 0.50),
            "p95": _quantile(samples, 0.95),
            "p99": _quantile(samples, 0.99),
        }

    def render_prometheus(self) -> str:
        """Render all registered series in Prometheus text exposition v0.0.4 format."""
        lines: list[str] = []
        with self._lock:
            counters = dict(self._counters)
            gauges = dict(self._gauges)
            hist_samples = {k: sorted(v) for k, v in self._hist_samples.items()}
            hist_totals = dict(self._hist_totals)
            prom_hists = {
                k: (bounds, list(counts), cnt, total)
                for k, (bounds, counts, cnt, total) in self._prom_hist_buckets.items()
            }

        seen_types: set[str] = set()
        for (name, labels), val in sorted(counters.items()):
            if name not in seen_types:
                lines.append(f"# TYPE {name} counter")
                seen_types.add(name)
            lines.append(f"{name}{_format_labels(labels)} {val:g}")

        for (name, labels), val in sorted(gauges.items()):
            if name not in seen_types:
                lines.append(f"# TYPE {name} gauge")
                seen_types.add(name)
            lines.append(f"{name}{_format_labels(labels)} {val:g}")

        for (name, labels), samples in sorted(hist_samples.items()):
            if name not in seen_types:
                lines.append(f"# TYPE {name} summary")
                seen_types.add(name)
            cnt, total = hist_totals.get((name, labels), (0, 0.0))
            for q_lbl, q_val in (("0.5", _quantile(samples, 0.5)), ("0.95", _quantile(samples, 0.95)), ("0.99", _quantile(samples, 0.99))):
                ql = tuple(sorted((*labels, ("quantile", q_lbl))))
                lines.append(f"{name}{_format_labels(ql)} {q_val:g}")
            lbl_s = _format_labels(labels)
            lines.append(f"{name}_sum{lbl_s} {total:g}")
            lines.append(f"{name}_count{lbl_s} {cnt}")

        for (name, labels), (bounds, counts, cnt, total) in sorted(prom_hists.items()):
            if name not in seen_types:
                lines.append(f"# TYPE {name} histogram")
                seen_types.add(name)
            for idx, bound in enumerate(bounds):
                bl = tuple(sorted((*labels, ("le", f"{bound:g}"))))
                lines.append(f"{name}_bucket{_format_labels(bl)} {counts[idx]}")
            inf_l = tuple(sorted((*labels, ("le", "+Inf"))))
            lines.append(f"{name}_bucket{_format_labels(inf_l)} {counts[-1]}")
            lbl_s = _format_labels(labels)
            lines.append(f"{name}_sum{lbl_s} {total:g}")
            lines.append(f"{name}_count{lbl_s} {cnt}")

        lines.append("openprogram_process_uptime_probe 1")
        return "\n".join(lines) + "\n"


_default_registry = RuntimeMetricsRegistry()


def get_metrics_registry() -> RuntimeMetricsRegistry:
    """Return the process-wide metrics registry."""
    return _default_registry


def reset_metrics_registry() -> None:
    """Reset the process-wide metrics registry (for isolated tests)."""
    global _default_registry
    _default_registry = RuntimeMetricsRegistry()


_observer_lock = threading.Lock()
_usage_observers: list[Callable[[Any], None]] = []
_METRICS_LOG = logging.getLogger(__name__)


def register_usage_observer(fn: Callable[[Any], None]) -> None:
    """Subscribe an extra fail-open usage callback without coupling lower layers."""
    with _observer_lock:
        if fn not in _usage_observers:
            _usage_observers.append(fn)


def unregister_usage_observer(fn: Callable[[Any], None]) -> None:
    """Remove a previously registered usage observer."""
    with _observer_lock:
        try:
            _usage_observers.remove(fn)
        except ValueError:
            pass


def iter_usage_observers() -> tuple[Callable[[Any], None], ...]:
    with _observer_lock:
        return tuple(_usage_observers)


def ran_between(payload: Mapping[str, Any], before: float, after: float) -> tuple[float, float]:
    """When the tool of a ``tool.after`` ran: as the event says for a read that
    started before its turn, else from its ``tool.before`` to this event."""
    ran = payload.get("ran_early")
    if not isinstance(ran, Mapping):
        return before, after
    return float(ran["started_at"]), float(ran["ended_at"])


class MetricsBusCollector:
    """Lightweight in-process bus & usage collector feeding :class:`RuntimeMetricsRegistry`."""

    EVENT_TYPES = frozenset({
        "session.start",
        "turn.start",
        "turn.end",
        "turn.failed",
        "tool.before",
        "tool.after",
    })

    def __init__(self, *, max_open: int = 512) -> None:
        self._max_open = max(16, int(max_open))
        self._lock = threading.Lock()
        self._turns: OrderedDict[str, float] = OrderedDict()
        self._tools: OrderedDict[str, tuple[str, float]] = OrderedDict()

    def attach(self, bus: Any) -> Callable[[], None]:
        return bus.subscribe(self._on_event, types=self.EVENT_TYPES, passive=True)

    def _remember(self, table: OrderedDict, key: str, value: Any) -> None:
        table[key] = value
        table.move_to_end(key)
        while len(table) > self._max_open:
            table.popitem(last=False)

    def _on_event(self, event: Any) -> None:
        try:
            reg = get_metrics_registry()
            kind = getattr(event, "type", "") or getattr(event, "kind", "")
            payload = getattr(event, "payload", None) or {}
            ts = float(getattr(event, "ts", 0.0) or time.time())
            if kind == "session.start":
                reg.inc("openprogram_sessions_started_total")
                return
            if kind == "turn.start":
                key = str(payload.get("assistant_msg_id") or payload.get("session_id") or "")
                if key:
                    with self._lock:
                        if key not in self._turns:
                            self._remember(self._turns, key, ts)
                return
            if kind in ("turn.end", "turn.failed"):
                outcome = "failed" if kind == "turn.failed" else "completed"
                key = str(payload.get("assistant_msg_id") or payload.get("session_id") or "")
                started_at: float | None = None
                if key:
                    with self._lock:
                        started_at = self._turns.pop(key, None)
                reg.inc("openprogram_turns_total", 1.0, labels={"status": outcome})
                if started_at is not None:
                    duration_ms = max(0.0, (ts - started_at) * 1000.0)
                    reg.observe(
                        "openprogram_turn_duration_ms",
                        duration_ms,
                        labels={"status": outcome},
                    )
                    reg.observe_histogram(
                        "openprogram_turn_duration_histogram_ms",
                        duration_ms,
                        labels={"status": outcome},
                    )
                return
            if kind == "tool.before":
                call_id = str(payload.get("tool_call_id") or "")
                tool_name = str(payload.get("tool") or "unknown")
                if call_id:
                    with self._lock:
                        self._remember(self._tools, call_id, (tool_name, ts))
                return
            if kind == "tool.after":
                call_id = str(payload.get("tool_call_id") or "")
                entry: tuple[str, float] | None = None
                if call_id:
                    with self._lock:
                        entry = self._tools.pop(call_id, None)
                tool_name = str(payload.get("tool") or (entry[0] if entry else "unknown"))
                status = "error" if bool(payload.get("is_error")) else "ok"
                reg.inc("openprogram_tool_calls_total", 1.0, labels={"tool": tool_name, "status": status})
                if entry is not None:
                    began, ended = ran_between(payload, entry[1], ts)
                    tool_duration_ms = max(0.0, (ended - began) * 1000.0)
                    reg.observe(
                        "openprogram_tool_duration_ms",
                        tool_duration_ms,
                        labels={"tool": tool_name},
                    )
                    reg.observe_histogram(
                        "openprogram_tool_duration_histogram_ms",
                        tool_duration_ms,
                        labels={"tool": tool_name},
                    )
        except Exception:
            _METRICS_LOG.debug("metrics collector event error", exc_info=True)

    def on_usage(self, usage: Any) -> None:
        try:
            reg = get_metrics_registry()
            provider = str(getattr(usage, "provider", None) or "")
            model = str(getattr(usage, "model_id", None) or "")
            labels = {"provider": provider, "model": model}
            reg.inc("openprogram_model_requests_total", 1.0, labels=labels)
            for direction, attr in (
                ("in", "input_tokens"),
                ("out", "output_tokens"),
                ("cache_read", "cache_read_tokens"),
                ("cache_write", "cache_write_tokens"),
            ):
                cnt = int(getattr(usage, attr, 0) or 0)
                if cnt > 0:
                    reg.inc("openprogram_tokens_total", float(cnt), labels={"direction": direction})
            cost = float(getattr(usage, "cost_total", 0.0) or 0.0)
            if cost > 0:
                reg.inc("openprogram_cost_usd_total", cost, labels=labels)
        except Exception:
            _METRICS_LOG.debug("metrics collector usage error", exc_info=True)


__all__ = [
    "DEFAULT_HISTOGRAM_BUCKETS",
    "MetricsBusCollector",
    "RuntimeMetricsRegistry",
    "TraceJsonFormatter",
    "bind_trace_context",
    "current_trace_context",
    "current_traceparent",
    "format_traceparent",
    "get_metrics_registry",
    "iter_usage_observers",
    "new_child_span",
    "parse_traceparent",
    "ran_between",
    "register_usage_observer",
    "reset_metrics_registry",
    "unregister_usage_observer",
]
