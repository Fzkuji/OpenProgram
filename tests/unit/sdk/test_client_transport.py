"""The remote client's HTTP requests, its blocking loop and its middleware."""
from __future__ import annotations

import asyncio
import contextvars
from typing import Any

from openprogram.interfaces.sdk import SDKMiddleware
from openprogram.interfaces.sdk._loop import _Loop
from openprogram.interfaces.sdk.connection import Connection, Endpoint
from openprogram.interfaces.sdk.events import TextDelta
from openprogram.interfaces.sdk.middleware import MiddlewareChain


def test_http_requests_carry_the_bound_trace(monkeypatch):
    connection = Connection(Endpoint(origin="http://worker.test", token="t"))
    sent: list[Any] = []
    monkeypatch.setattr(connection, "_http", lambda method, path, body, traceparent=None: sent.append(traceparent))

    async def main():
        from openprogram.state.trace_context import bind_trace_context

        await connection.http("GET", "/x")
        with bind_trace_context(trace_id="a" * 32, span_id="b" * 16):
            await connection.http("GET", "/x")

    asyncio.run(main())
    assert sent == [None, f"00-{'a' * 32}-{'b' * 16}-01"]


def test_a_blocking_call_runs_in_the_callers_context():
    marker = contextvars.ContextVar("marker", default=None)
    loop = _Loop()
    try:
        marker.set("caller")

        async def read():
            return marker.get()

        assert loop.call(read()) == "caller"
    finally:
        loop.stop()


def test_an_event_is_dropped_only_by_drop():
    class Observer(SDKMiddleware):
        def on_event(self, event):
            pass  # forgot to return it: the event is kept

    class Dropper(SDKMiddleware):
        def on_event(self, event):
            return SDKMiddleware.DROP

    event = TextDelta(session_id="s1", text="hi")
    assert asyncio.run(MiddlewareChain([Observer()]).run_event(event)) is event
    assert asyncio.run(MiddlewareChain([Dropper()]).run_event(event)) is None
