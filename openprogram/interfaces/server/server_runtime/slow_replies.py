"""Log HTTP replies and WebSocket actions that take over 100 ms.

RAIL answers input within 100 ms; a reply slower than that is felt. An HTTP
reply is timed from the request to its headers (a streamed reply's body can
last as long as it likes), and is named by its route pattern, so
``/api/sessions/{id}`` counts as one route whatever the id. A WebSocket
action is timed by the dispatch (``websocket_dispatch``) and named by its
action. Both go to the performance log, never to the screen.
"""
from __future__ import annotations

import re
import time
from typing import Any, Callable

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

    async def __call__(self, scope, receive, send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        started = self._clock()
        answered = False

        async def timed(message) -> None:
            nonlocal answered
            if not answered and message.get("type") == "http.response.start":
                answered = True
                elapsed = self._clock() - started
                if elapsed >= self._threshold:
                    self._log(scope, elapsed, message.get("status"))
            await send(message)

        try:
            await self.app(scope, receive, timed)
        finally:
            if not answered:
                elapsed = self._clock() - started
                if elapsed >= self._threshold:
                    self._log(scope, elapsed, None)


def note_ws_action(action: str, elapsed: float, *, side: bool) -> None:
    """Log one WebSocket action that ran over the threshold."""
    if elapsed < SLOW_REPLY_SECONDS:
        return
    from openprogram.operations.diagnostics.performance_log import record

    record("ws", action=action, ms=round(elapsed * 1000), side=side)
