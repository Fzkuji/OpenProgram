"""Unit tests for Wave 5C: Commercial Python SDK v2."""
from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from pydantic import BaseModel

import openprogram
from openprogram.interfaces.sdk import (
    AsyncOpenProgram,
    AsyncSession,
    AsyncTurn,
    ConnectionLost,
    OpenProgram,
    RequestError,
    SDKMiddleware,
    TurnResult,
)
from openprogram.interfaces.sdk.connection import Connection, Endpoint
from openprogram.interfaces.sdk.middleware import response_format_payload
from openprogram.state.follow_up_session import Session as StateSession


class _FakeWebSocket:
    def __init__(self, frames: list[dict | BaseException], *, hold_open: bool = False) -> None:
        self._frames = list(frames)
        self._hold_open = hold_open
        self._closed_evt = asyncio.Event()
        self.sent: list[dict] = []
        self.closed = False

    def __aiter__(self):
        return self

    async def __anext__(self) -> str:
        await asyncio.sleep(0)
        if not self._frames:
            if self._hold_open and not self.closed:
                await self._closed_evt.wait()
            raise StopAsyncIteration
        item = self._frames.pop(0)
        if isinstance(item, BaseException):
            raise item
        return json.dumps(item)

    async def send(self, text: str) -> None:
        self.sent.append(json.loads(text))

    async def close(self) -> None:
        self.closed = True
        self._closed_evt.set()


class _OutputSchema(BaseModel):
    answer: int
    summary: str


class _RecordingMiddleware(SDKMiddleware):
    def __init__(self) -> None:
        self.calls: list[str] = []

    def on_turn_start(self, session_id: str, command: dict[str, Any]) -> dict[str, Any]:
        self.calls.append(f"start:{session_id}")
        updated = dict(command)
        updated["injected_mw"] = True
        return updated

    async def on_event(self, event: Any) -> Any:
        self.calls.append(f"event:{type(event).__name__}")
        return event

    async def on_tool_call(self, call: Any) -> None:
        self.calls.append(f"tool_call:{call.name}")

    def on_turn_end(self, result: TurnResult) -> TurnResult:
        self.calls.append(f"end:{result.status}")
        return result


def test_top_level_lazy_exports_preserve_internal_session():
    assert openprogram.OpenProgram is OpenProgram
    assert openprogram.AsyncOpenProgram is AsyncOpenProgram
    assert openprogram.AsyncSession is AsyncSession
    assert openprogram.SDKMiddleware is SDKMiddleware
    with pytest.warns(DeprecationWarning, match='follow_up_session'):
        assert openprogram.Session is StateSession
    assert 'Session' not in openprogram.__all__


def test_response_format_payload_supports_pydantic_model():
    wire, cls = response_format_payload(_OutputSchema)
    assert cls is _OutputSchema
    assert wire["type"] == "json_schema"
    assert wire["name"] == "_OutputSchema"
    assert "answer" in wire["schema"]["properties"]


def test_turn_with_middleware_pydantic_parsed_and_options(monkeypatch):
    async def scenario() -> None:
        sent_commands: list[dict] = []

        class _StubConn:
            capabilities = frozenset({"cancel_by_request"})

            def __init__(self) -> None:
                self._queue: asyncio.Queue = asyncio.Queue()

            def listen(self, wants, *, bound=False):
                return wants

            def unlisten(self, listener):
                return None

            async def send(self, command: dict) -> None:
                sent_commands.append(command)
                req_id = command["client_request_id"]
                for frame in [
                    {
                        "type": "chat_ack",
                        "data": {
                            "client_request_id": req_id,
                            "session_id": "s1",
                            "msg_id": "m1",
                            "execution_id": "exec-1",
                            "status_version": 1,
                        },
                    },
                    {
                        "type": "chat_response",
                        "data": {
                            "session_id": "s1",
                            "msg_id": "m1",
                            "type": "stream_event",
                            "event": {
                                "type": "tool_use",
                                "tool_call_id": "tc1",
                                "tool": "read_file",
                                "input": {"path": "a.py"},
                            },
                        },
                    },
                    {
                        "type": "chat_response",
                        "data": {
                            "session_id": "s1",
                            "msg_id": "m1",
                            "type": "result",
                            "content": '{"answer": 42, "summary": "ok"}',
                            "structured_output": {"answer": 42, "summary": "ok"},
                        },
                    },
                ]:
                    await self._queue.put(frame)

            async def next(self, _listener, *, timeout=None):
                return await self._queue.get()

        mw = _RecordingMiddleware()
        conn = _StubConn()
        client = AsyncOpenProgram(middlewares=[mw])
        monkeypatch.setattr(client, "_connected", lambda: asyncio.sleep(0, result=conn))

        session = client.session("s1")
        turn = await session.send(
            "analyze",
            response_format=_OutputSchema,
            attachments=[{"type": "file", "path": "a.py"}],
            max_iterations=4,
            idempotency_key="idem-1",
        )
        seen = [ev async for ev in turn]
        res = await turn.result()

        assert sent_commands[0]["injected_mw"] is True
        assert sent_commands[0]["attachments"] == [{"type": "file", "path": "a.py"}]
        assert sent_commands[0]["max_iterations"] == 4
        assert sent_commands[0]["client_request_id"] == turn.request_id == "idem-1"
        assert "idempotency_key" not in sent_commands[0]
        assert sent_commands[0]["response_format"]["name"] == "_OutputSchema"
        assert isinstance(res.parsed, _OutputSchema)
        assert res.parsed.answer == 42
        assert res.parsed.summary == "ok"
        assert any(type(e).__name__ == "ToolCall" for e in seen)
        assert "start:s1" in mw.calls
        assert "tool_call:read_file" in mw.calls
        assert "end:completed" in mw.calls

    asyncio.run(scenario())


def test_turn_timeout_raises_request_error():
    async def scenario() -> None:
        class _IdleConn:
            capabilities = frozenset()

            def listen(self, wants, *, bound=False):
                return wants

            def unlisten(self, listener):
                return None

            async def send(self, command: dict) -> None:
                return None

            async def next(self, _listener, *, timeout=None):
                await asyncio.Event().wait()

        conn = _IdleConn()
        turn = AsyncTurn(conn, "s1", {"action": "chat", "session_id": "s1", "client_request_id": "r1"},
                         timeout=0.01)
        await turn._start()
        try:
            with pytest.raises(RequestError) as exc_info:
                await turn.result()
            assert exc_info.value.code == "timeout"
        finally:
            if turn._task is not None:
                turn._task.cancel()
                await asyncio.gather(turn._task, return_exceptions=True)

    asyncio.run(scenario())


def test_turn_and_session_lifecycle_helpers(monkeypatch):
    async def scenario() -> None:
        asked: list[dict] = []
        http_calls: list[tuple[str, str, dict | None]] = []

        class _CtrlConn:
            capabilities = frozenset()

            async def ask(self, command: dict, answers, *, timeout=None):
                asked.append(command)
                if command.get("action") == "delete_session":
                    return {"type": "session_deleted", "session_id": command["session_id"]}
                return {
                    "type": "execution.command.updated",
                    "command": {"command_id": command["command_id"], "status": "applied"},
                    "execution": {"execution_id": command["execution_id"], "status_version": 2, "status": "running"},
                }

            async def http(self, method: str, path: str, body: dict | None = None):
                http_calls.append((method, path, body))
                if path == "/healthz":
                    return {"status": "ok", "version": "1.6.1"}
                if path.startswith("/api/execution/"):
                    return {"execution_id": "exec-1", "snapshot": {"status": "running", "status_version": 3}, "events": []}
                return {"ok": True}

            async def replay_execution(self, execution_id: str, *, after_sequence: int = 0):
                return await self.http("GET", f"/api/execution/{execution_id}/events?after_sequence={after_sequence}")

            def listen(self, wants, *, bound=False):
                return wants

            def unlisten(self, listener):
                return None

            async def next(self, _listener, *, timeout=None):
                await asyncio.Event().wait()

        conn = _CtrlConn()
        client = AsyncOpenProgram()
        monkeypatch.setattr(client, "_connected", lambda: asyncio.sleep(0, result=conn))

        assert (await client.health())["version"] == "1.6.1"
        replay = await client.executions.list_events("exec-1", after_sequence=4)
        assert replay["execution_id"] == "exec-1"

        session = client.session("s1")
        await session.archive()
        await session.unarchive()
        await session.fork_at("m1")
        await session.retry_turn("m2")
        deleted = await session.delete()
        assert deleted["type"] == "session_deleted"

        turn = await client.attach_turn("s1", "exec-1")
        try:
            assert turn.execution_id == "exec-1"
            assert turn._version == 3
            await turn.steer("focus on tests")
            await turn.pause(reason="check")
            await turn.continue_turn()
            await turn.fork(manifest_id="man-1", checkpoint_id="chk-1", proof_hash="pf-1")
            await turn.retry()
        finally:
            if turn._task is not None:
                turn._task.cancel()
                await asyncio.gather(turn._task, return_exceptions=True)

        actions = [c.get("action") for c in asked]
        assert actions == [
            "delete_session",
            "execution.steer",
            "execution.pause",
            "execution.continue",
            "execution.fork",
            "execution.retry",
        ]
        assert asked[1]["payload"] == {"message": "focus on tests"}
        assert asked[2]["payload"] == {}
        assert asked[4]["payload"] == {"manifest_id": "man-1", "checkpoint_id": "chk-1", "proof_hash": "pf-1"}
        assert ("POST", "/api/sessions/archive", {"session_id": "s1"}) in http_calls
        assert ("POST", "/api/sessions/unarchive", {"session_id": "s1"}) in http_calls
        assert ("POST", "/api/chat/branch", {"session_id": "s1", "msg_id": "m1"}) in http_calls
        assert ("POST", "/api/chat/retry", {"session_id": "s1", "msg_id": "m2"}) in http_calls

    asyncio.run(scenario())


def test_sync_client_exposes_sdk_v2_methods():
    client = OpenProgram(start=False)
    try:
        sess = client.session("s-sync")
        for method_name in ("archive", "unarchive", "delete", "fork_at", "retry_turn"):
            assert callable(getattr(sess, method_name))
        for method_name in ("health", "replay_execution", "attach_turn"):
            assert callable(getattr(client, method_name))
    finally:
        client._loop.stop()


def test_connection_auto_reconnect_recovers_after_transient_drop(monkeypatch):
    from websockets.exceptions import ConnectionClosed

    async def scenario() -> None:
        endpoint = Endpoint(origin="http://127.0.0.1:18200", token="tok")
        first_ws = _FakeWebSocket([
            {"type": "worker_capabilities", "server": {"version": "1.6.1"}, "data": {}},
            ConnectionClosed(None, None),
        ])
        second_ws = _FakeWebSocket([
            {"type": "worker_capabilities", "server": {"version": "1.6.2"}, "data": {}},
            {"type": "ping", "data": {"ok": True}},
        ], hold_open=True)
        sockets = [first_ws, second_ws]
        sleeps: list[float] = []

        async def _no_sleep(delay: float) -> None:
            sleeps.append(delay)
            await asyncio.sleep(0)

        conn = Connection(endpoint, auto_reconnect=True, max_reconnect_attempts=2,
                          reconnect_base_delay_s=0.1, sleep_fn=_no_sleep)

        async def _fake_open_ws():
            return sockets.pop(0)

        monkeypatch.setattr(conn, "_open_ws", _fake_open_ws)

        await conn.connect()
        listener = conn.listen(lambda frame: frame.get("type") == "ping")
        frame = await conn.next(listener, timeout=1.0)
        await conn.close()

        assert frame == {"type": "ping", "data": {"ok": True}}
        assert conn.server == {"version": "1.6.2"}
        assert sleeps == [0.1]

    asyncio.run(scenario())


def test_connection_without_auto_reconnect_raises_connection_lost(monkeypatch):
    from websockets.exceptions import ConnectionClosed

    async def scenario() -> None:
        endpoint = Endpoint(origin="http://127.0.0.1:18200", token="tok")
        first_ws = _FakeWebSocket([
            {"type": "worker_capabilities", "server": {"version": "1.6.1"}, "data": {}},
            ConnectionClosed(None, None),
        ])
        conn = Connection(endpoint)
        monkeypatch.setattr(conn, "_open_ws", lambda: asyncio.sleep(0, result=first_ws))

        await conn.connect()
        listener = conn.listen(lambda _f: True)
        with pytest.raises(ConnectionLost):
            await conn.next(listener, timeout=1.0)
        await conn.close()

    asyncio.run(scenario())


def test_attach_turn_already_terminal_finalizes_immediately(monkeypatch):
    async def scenario() -> None:
        from openprogram.interfaces.sdk import TurnFailed

        class _SnapConn:
            def listen(self, wants, *, bound=False):
                return wants

            def unlisten(self, listener):
                pass

            async def replay_execution(self, execution_id: str, *, after_sequence: int = 0):
                if execution_id == "exec-done":
                    return {
                        "execution_id": execution_id,
                        "snapshot": {"status": "completed", "status_version": 5, "content": "already finished"},
                        "events": [],
                    }
                return {
                    "execution_id": execution_id,
                    "snapshot": {"status": "failed", "status_version": 2, "reason_code": "boom"},
                    "events": [],
                }

        conn = _SnapConn()
        client = AsyncOpenProgram()
        monkeypatch.setattr(client, "_connected", lambda: asyncio.sleep(0, result=conn))

        done_turn = await client.attach_turn("s1", "exec-done")
        assert done_turn._task is None
        res = await done_turn.result()
        assert res.status == "completed"
        assert res.text == "already finished"

        failed_turn = await client.attach_turn("s1", "exec-fail")
        assert failed_turn._task is None
        with pytest.raises(TurnFailed) as exc_info:
            await failed_turn.result()
        assert exc_info.value.code == "boom"

    asyncio.run(scenario())


def test_attach_turn_receives_chat_response_without_execution_id_and_middleware_error(monkeypatch):
    async def scenario() -> None:
        class _BoomMiddleware(SDKMiddleware):
            def on_turn_end(self, result: TurnResult) -> TurnResult:
                raise RuntimeError("mw boom")

        class _LiveConn:
            capabilities = frozenset()

            def __init__(self) -> None:
                self._queue: asyncio.Queue = asyncio.Queue()

            def listen(self, wants, *, bound=False):
                self._wants = wants
                return wants

            def unlisten(self, _listener):
                return None

            async def replay_execution(self, execution_id: str, *, after_sequence: int = 0):
                return {
                    "execution_id": execution_id,
                    "snapshot": {"status": "running", "status_version": 1, "display": {"user_message_id": "m1"}},
                    "events": [],
                }

            async def next(self, _listener, *, timeout=None):
                return await self._queue.get()

        conn = _LiveConn()
        client = AsyncOpenProgram(middlewares=[_BoomMiddleware()])
        monkeypatch.setattr(client, "_connected", lambda: asyncio.sleep(0, result=conn))

        turn = await client.attach_turn("s1", "exec-live")
        # Simulate live chat_response result frame omitting execution_id.
        await conn._queue.put({
            "type": "chat_response",
            "data": {"session_id": "s1", "msg_id": "m1", "type": "result", "content": "done"},
        })
        with pytest.raises(RuntimeError, match="mw boom"):
            await turn.result()

    asyncio.run(scenario())
