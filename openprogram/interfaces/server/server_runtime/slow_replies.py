"""Log HTTP replies and WebSocket actions that take over 100 ms.

RAIL answers input within 100 ms; a reply slower than that is felt. An HTTP
reply is timed from the request to its headers (a streamed reply's body can
last as long as it likes), and is named by its route pattern, so
``/api/sessions/{id}`` counts as one route whatever the id. A WebSocket
action is timed by the dispatch (``websocket_dispatch``) and named by its
action. Both go to the performance log, never to the screen.
"""
from __future__ import annotations

import logging
import random
import re
import time
from typing import Any, Callable

from openprogram.operations.telemetry.metrics_export import (
    bind_trace_context,
    format_traceparent,
    get_metrics_registry,
    parse_traceparent,
)

_log = logging.getLogger(__name__)

SLOW_REPLY_SECONDS = 0.1
# Path segments that are ids, not names: numbers, hex and uuid-like strings.
_ID_SEGMENT = re.compile(r"^(?:\d+|[0-9a-f]{12,}|[0-9a-f-]{20,}|[A-Za-z0-9_-]{24,})$", re.I)


def route_name(scope: dict) -> str:
    """The route pattern a request matched, or its path with ids folded."""
    route = scope.get("route")
    pattern = getattr(route, "path", None)
    if isinstance(pattern, str) and pattern:
        if pattern.startswith("/{full_path"):
            return "(frontend files)"
        return pattern
    path = str(scope.get("path") or "/")
    return "/".join(":id" if _ID_SEGMENT.match(part) else part for part in path.split("/"))


def _metric_route_name(scope: dict) -> str:
    """Low-cardinality Prometheus route label; unmatched 404 paths fold to ``(unmatched)``."""
    route = scope.get("route")
    pattern = getattr(route, "path", None)
    if isinstance(pattern, str) and pattern:
        if pattern.startswith("/{full_path"):
            return "(frontend files)"
        return pattern
    return "(unmatched)"


class SlowReplyMiddleware:
    """Time each HTTP request to its response headers."""

    def __init__(self, app, record: Callable[..., Any] | None = None,
                 threshold: float = SLOW_REPLY_SECONDS,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.app = app
        self._record = record
        self._threshold = threshold
        self._clock = clock

    def _log(self, scope: dict, elapsed: float, status: int | None) -> None:
        record = self._record
        if record is None:
            from openprogram.operations.diagnostics.performance_log import record
        record("http", route=route_name(scope), method=scope.get("method", ""),
               status=status, ms=round(elapsed * 1000))

    def _record_http_metrics(self, scope: dict, elapsed: float, status: int | None) -> None:
        try:
            reg = get_metrics_registry()
            route = _metric_route_name(scope)
            method = str(scope.get("method") or "GET").upper()
            code = str(status if status is not None else 500)
            reg.inc(
                "openprogram_http_requests_total",
                1.0,
                labels={"method": method, "route": route, "status": code},
            )
            reg.observe(
                "openprogram_http_request_duration_ms",
                max(0.0, elapsed * 1000.0),
                labels={"method": method, "route": route},
            )
        except Exception:
            _log.debug("failed to record HTTP Prometheus metrics", exc_info=True)

    async def __call__(self, scope, receive, send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        started = self._clock()
        answered = False

        raw_traceparent: str | None = None
        for k, v in scope.get("headers") or ():
            if isinstance(k, bytes) and k.lower() == b"traceparent" and isinstance(v, bytes):
                raw_traceparent = v.decode("ascii", errors="ignore")
                break
        parsed = parse_traceparent(raw_traceparent)
        trace_id = parsed[0] if parsed is not None else f"{random.getrandbits(128) or 1:032x}"
        span_id = f"{random.getrandbits(64) or 1:016x}"
        trace_flags = parsed[2] if parsed is not None else "01"
        trace_hdr_bytes = format_traceparent(trace_id, span_id, trace_flags).encode("ascii")

        tenant_id: str | None = None
        workspace_id: str | None = None
        state = scope.get("state")
        if isinstance(state, dict):
            authority = state.get("authority")
            if isinstance(authority, dict):
                if isinstance(authority.get("principal_id"), str):
                    tenant_id = authority["principal_id"]
                if isinstance(authority.get("workspace_id"), str) and authority["workspace_id"]:
                    workspace_id = authority["workspace_id"]

        async def timed(message) -> None:
            nonlocal answered
            if message.get("type") == "http.response.start":
                raw_hdrs = list(message.get("headers") or ())
                if not any(isinstance(hk, bytes) and hk.lower() == b"traceparent" for hk, _ in raw_hdrs):
                    raw_hdrs.append((b"traceparent", trace_hdr_bytes))
                    message = {**message, "headers": raw_hdrs}
                if not answered:
                    answered = True
                    elapsed = self._clock() - started
                    self._record_http_metrics(scope, elapsed, message.get("status"))
                    if elapsed >= self._threshold:
                        self._log(scope, elapsed, message.get("status"))
            await send(message)

        with bind_trace_context(
            trace_id=trace_id,
            span_id=span_id,
            tenant_id=tenant_id,
            workspace_id=workspace_id,
        ):
            try:
                await self.app(scope, receive, timed)
            finally:
                if not answered:
                    elapsed = self._clock() - started
                    self._record_http_metrics(scope, elapsed, None)
                    if elapsed >= self._threshold:
                        self._log(scope, elapsed, None)


def note_ws_action(action: str, elapsed: float, *, side: bool) -> None:
    """Record metrics for every WebSocket action and log slow actions past threshold."""
    try:
        reg = get_metrics_registry()
        action_name = str(action or "unknown")
        reg.inc(
            "openprogram_ws_actions_total",
            1.0,
            labels={"action": action_name, "side": "true" if side else "false"},
        )
        reg.observe(
            "openprogram_ws_action_duration_ms",
            max(0.0, elapsed * 1000.0),
            labels={"action": action_name},
        )
    except Exception:
        _log.debug("failed to record WS Prometheus metrics", exc_info=True)
    if elapsed < SLOW_REPLY_SECONDS:
        return
    from openprogram.operations.diagnostics.performance_log import record

    record("ws", action=action, ms=round(elapsed * 1000), side=side)
