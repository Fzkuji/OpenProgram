"""The remote client's resource namespaces, their blocking twins and the deprecated flat names."""
from __future__ import annotations

import asyncio
import contextvars
import inspect
import warnings
from typing import Any

import httpx
import pytest

from openprogram.interfaces.sdk import AsyncOpenProgram, OpenProgram, SDKMiddleware
from openprogram.interfaces.sdk import _flat_names
from openprogram.interfaces.sdk._flat_names import FLAT_NAMES
from openprogram.interfaces.sdk._loop import _Loop
from openprogram.interfaces.sdk.connection import Connection, Endpoint, _EventStreamParser
from openprogram.interfaces.sdk.events import TextDelta
from openprogram.interfaces.sdk.middleware import MiddlewareChain
from openprogram.interfaces.sdk.resources import NAMESPACES, Resource, ResourceNamespaces
from openprogram.interfaces.sdk.sync_resources import BlockingNamespaces
from scripts.generators.generate_sdk_sync import TARGET, render


class _Recorder:
    """A connection that records HTTP requests and answers each with ``answer``."""

    def __init__(self, answer: Any = None) -> None:
        self.requests: list[tuple[str, str, Any]] = []
        self.answer = answer

    async def http(self, method: str, path: str, body: Any = None) -> Any:
        self.requests.append((method, path, body))
        return self.answer if self.answer is not None else {"ok": True}

    async def replay_execution(self, execution_id: str, **options: Any) -> dict:
        self.requests.append(("GET", f"events:{execution_id}", options))
        return {"events": []}


def _client(recorder: _Recorder) -> AsyncOpenProgram:
    client = AsyncOpenProgram(url="http://127.0.0.1:9", token="t", start=False)
    client._connected = lambda: asyncio.sleep(0, result=recorder)
    return client


def _walk(namespace: Any, prefix: str):
    for name, member in inspect.getmembers(type(namespace)):
        if not name.startswith("_") and inspect.isfunction(member):
            yield f"{prefix}.{name}", member
    for name, child in vars(namespace).items():
        if isinstance(child, Resource) or type(child).__module__.endswith("sync_resources"):
            if not name.startswith("_"):
                yield from _walk(child, f"{prefix}.{name}")


def _methods(client: Any) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for name in NAMESPACES:
        out.update(_walk(getattr(client, name), name))
    return out


def test_the_blocking_namespaces_are_generated_from_the_async_ones():
    assert TARGET.read_text(encoding="utf-8") == render(), "run python -m scripts.generators.generate_sdk_sync"


def test_both_clients_offer_the_same_methods_with_the_same_signatures():
    async_client = AsyncOpenProgram(url="http://127.0.0.1:9", token="t", start=False)
    blocking = OpenProgram(url="http://127.0.0.1:9", token="t", start=False)
    try:
        async_methods, blocking_methods = _methods(async_client), _methods(blocking)
    finally:
        blocking.close()
    assert set(async_methods) == set(blocking_methods)
    assert len(async_methods) > 280
    for path, method in async_methods.items():
        mine, theirs = inspect.signature(method), inspect.signature(blocking_methods[path])
        assert list(mine.parameters) == list(theirs.parameters), path
        assert [p.default for p in mine.parameters.values()] == [p.default for p in theirs.parameters.values()], path
        assert inspect.getdoc(method), f"{path} has no docstring"


def test_every_flat_name_is_a_deprecated_alias_of_its_namespace_method():
    async_client = AsyncOpenProgram(url="http://127.0.0.1:9", token="t", start=False)
    targets = _methods(async_client)
    assert set(FLAT_NAMES.values()) <= set(targets)
    for old, path in FLAT_NAMES.items():
        for cls in (AsyncOpenProgram, OpenProgram):
            alias = getattr(cls, old)
            assert f"op.{path}()" in alias.__doc__
            assert list(inspect.signature(alias).parameters)[1:] == list(inspect.signature(targets[path]).parameters)[1:]


def test_a_flat_name_warns_once_and_forwards(monkeypatch):
    monkeypatch.setattr(_flat_names, "_warned", set())
    recorder = _Recorder()
    client = _client(recorder)
    with pytest.warns(DeprecationWarning, match=r"create_sandbox\(\) is deprecated; use op\.sandboxes\.create\(\)"):
        asyncio.run(client.create_sandbox(image="python:3.12"))
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        asyncio.run(client.create_sandbox(image="python:3.12"))
    assert [r[:2] for r in recorder.requests] == [("POST", "/api/sandboxes")] * 2


def test_a_flat_stream_name_still_streams(monkeypatch):
    monkeypatch.setattr(_flat_names, "_warned", set())
    client = AsyncOpenProgram(url="http://127.0.0.1:9", token="t", start=False)

    async def fake_stream(text: str, **_options: Any):
        yield {"text": text}

    monkeypatch.setattr(client.a2a, "stream", fake_stream)

    async def collect():
        return [item async for item in client.stream_a2a_message("hi")]

    with pytest.warns(DeprecationWarning, match="a2a.stream"):
        assert asyncio.run(collect()) == [{"text": "hi"}]


def test_namespaces_call_the_routes_they_name():
    recorder = _Recorder()
    client = _client(recorder)
    asyncio.run(client.mesh.tunnels.close("tun 1"))
    asyncio.run(client.workflows.runs.signal("run-1", "approved", payload={"by": "me"}))
    asyncio.run(client.executions.signal("exec-1", "approved"))
    asyncio.run(client.sandboxes.volumes.list())
    assert recorder.requests[0][:2] == ("DELETE", "/api/mesh/tunnels/tun%201")
    assert recorder.requests[1] == ("POST", "/api/workflows/runs/run-1/signal",
                                    {"signal_key": "approved", "payload": {"by": "me"}})
    assert recorder.requests[2][:2] == ("POST", "/api/execution/exec-1/signal")
    assert recorder.requests[3][1].startswith("/api/sandboxes/volumes")


def test_the_run_client_calls_now_live_on_the_client():
    recorder = _Recorder({"status": "running", "execution_id": "e1"})
    client = _client(recorder)
    asyncio.run(client.executions.start("summarize", {"path": "a.md"}, session_id="s1"))
    asyncio.run(client.executions.get("e1", conversation_session_id="s1"))
    asyncio.run(client.executions.cancel("e1", command_id="c1"))
    asyncio.run(client.workflows.run("nightly", input_data={"n": 1}, workspace_id="ws"))
    assert recorder.requests[0] == ("POST", "/api/function/summarize", {"kwargs": {"path": "a.md"}, "session_id": "s1"})
    assert recorder.requests[1][:2] == ("GET", "/api/execution/e1?conversation_session_id=s1")
    assert recorder.requests[2][2]["command_id"] == "c1"
    assert recorder.requests[3][2]["workspace_id"] == "ws"


def test_wait_returns_once_the_execution_ends():
    answers = iter([{"status": "running"}, {"snapshot": {"status": "completed"}}])

    class Polled(_Recorder):
        async def http(self, method: str, path: str, body: Any = None) -> Any:
            return next(answers)

    client = _client(Polled())
    assert asyncio.run(client.executions.wait("e1", poll_interval_s=0)) == {"snapshot": {"status": "completed"}}


def test_without_the_socket_a_resource_call_opens_none(monkeypatch):
    from openprogram.interfaces.sdk import client as client_module

    monkeypatch.setattr(client_module, "resolve_endpoint",
                        lambda url, token, start: Endpoint(origin="http://127.0.0.1:9", token="t"))

    async def no_socket(self):
        raise AssertionError("a resource call opened the socket")

    seen: list[str] = []

    async def http(self, method, path, body=None):
        seen.append(path)
        return {"workflows": []}

    monkeypatch.setattr(Connection, "connect", no_socket)
    monkeypatch.setattr(Connection, "http", http)

    async def main():
        async with AsyncOpenProgram(socket=False) as op:
            return await op.workflows.list()

    assert asyncio.run(main()) == []
    assert seen == ["/api/workflows"]


def test_the_event_stream_parses_frames_and_resumes(monkeypatch):
    body = 'id: 7\nevent: status\ndata: {"a": 1}\n\n: keepalive\ndata: plain\n\n'
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, text=body, headers={"content-type": "text/event-stream"})

    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    connection = Connection(Endpoint(origin="http://worker.test", token="t"))

    async def main():
        from openprogram.state.trace_context import bind_trace_context

        with bind_trace_context(trace_id="1" * 32, span_id="2" * 16):
            return [frame async for frame in connection.stream("/api/events/stream", params=[("once", "true")],
                                                               last_event_id=6)]

    frames = asyncio.run(main())
    assert frames == [{"id": "7", "event": "status", "data": {"a": 1}},
                      {"id": None, "event": "message", "data": "plain"}]
    assert seen[0].headers["Last-Event-ID"] == "6"
    assert seen[0].headers["traceparent"] == f"00-{'1' * 32}-{'2' * 16}-01"
    assert seen[0].url.params["once"] == "true"


def test_an_oversized_event_is_refused():
    from openprogram.interfaces.sdk.errors import RequestError

    parser = _EventStreamParser(max_frame_bytes=1024)
    with pytest.raises(RequestError, match="max_frame_bytes"):
        parser.feed("data: " + "x" * 2000)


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


def test_the_run_client_is_a_deprecated_wrapper(monkeypatch):
    from openprogram.interfaces.sdk.run_client import AsyncRunClient

    with pytest.warns(DeprecationWarning, match=r"AsyncOpenProgram\(socket=False\)"):
        run_client = AsyncRunClient(url="http://127.0.0.1:9", token="t", start=False)
    recorder = _Recorder()
    run_client._op._connected = lambda: asyncio.sleep(0, result=recorder)
    run_client._op._socket = True  # route through the recorder
    asyncio.run(run_client.cancel_run("r1", workflow=True, reason="done"))
    asyncio.run(run_client.send_signal("e1", "go", payload=1))
    assert recorder.requests == [("POST", "/api/workflows/runs/r1/cancel", {"reason": "done"}),
                                 ("POST", "/api/execution/e1/signal", {"signal_key": "go", "payload": 1})]


def test_every_namespace_is_annotated_for_editors():
    import typing

    hints = typing.get_type_hints(ResourceNamespaces)
    assert set(hints) == set(NAMESPACES)
    assert set(typing.get_type_hints(BlockingNamespaces)) == set(NAMESPACES)
