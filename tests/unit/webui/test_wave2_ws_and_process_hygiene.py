"""Wave 2D unit tests: single-parse WS fan-out, sender send timeout, ProcessStore single-query, and harness pipe closing."""
from __future__ import annotations

import asyncio
import io
import json
from types import SimpleNamespace

import pytest
from starlette.websockets import WebSocketDisconnect

from openprogram.host.processes.store import ProcessStore
from openprogram.interfaces.server import server
from openprogram.interfaces.server.server_runtime.broadcasts import _broadcast
from openprogram.interfaces.server.ws_delivery import QueuedWebSocket
from openprogram.runtime.harnesses.claude_code.client import ClaudeProcess
from openprogram.runtime.harnesses.codex.client import AppServer
from tests.support.owner_client import OWNER_SCOPE


def test_broadcast_parses_json_once_across_multiple_sockets(monkeypatch):
    from openprogram.interfaces.server import ws_delivery

    parse_calls = {"n": 0}
    real_loads = ws_delivery._json_loads

    def spy_loads(raw):
        parse_calls["n"] += 1
        return real_loads(raw)

    class _DummyWS:
        scope = OWNER_SCOPE

        def __init__(self, loop):
            self.sent = []
            self.managed = QueuedWebSocket(self, loop)

        async def send_text(self, payload: str) -> None:
            self.sent.append(payload)

        async def close(self, code: int = 1000, reason: str = "") -> None:
            return None

    async def _run():
        loop = asyncio.get_running_loop()
        monkeypatch.setattr(server, "_loop", loop)
        sockets = [_DummyWS(loop) for _ in range(5)]
        for s in sockets:
            s.managed.start()
        monkeypatch.setattr(server, "_ws_connections", [s.managed for s in sockets])
        monkeypatch.setattr(ws_delivery, "_json_loads", spy_loads)
        payload = json.dumps({"type": "context_stats", "data": {"session_id": "s1", "msg_id": "m1"}})
        _broadcast(payload)
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        for s in sockets:
            await s.managed.stop()
        return sockets

    sockets = asyncio.run(_run())
    assert parse_calls["n"] == 1
    assert all(len(s.sent) == 1 for s in sockets)


def test_queued_websocket_sender_enforces_send_timeout():
    class _HangingTransport:
        def __init__(self):
            self.closed = None

        async def send_text(self, _payload: str) -> None:
            await asyncio.Future()

        async def close(self, code: int, reason: str) -> None:
            self.closed = (code, reason)

    async def _run():
        raw = _HangingTransport()
        ws = QueuedWebSocket(raw, asyncio.get_running_loop(), send_timeout_s=0.005)
        ws.start()
        with pytest.raises(WebSocketDisconnect) as exc_info:
            await ws.send_text(json.dumps({"type": "chat_ack", "data": {"session_id": "s", "msg_id": "m"}}))
        await ws.stop()
        return exc_info.value.code, ws.delivery_metrics, raw.closed

    code, metrics, closed = asyncio.run(_run())
    assert code == 1011
    assert metrics["send_failures"] == 1
    assert metrics["recovery_mode"] == "state_recovery_required"
    assert closed == (1011, "state_recovery_required")


def test_process_store_list_avoids_n_plus_1_connections(tmp_path, monkeypatch):
    store = ProcessStore(tmp_path / "proc.db")
    for i in range(4):
        store.create(
            session_id="s1",
            execution_id=f"e-{i}",
            tool_call_id=f"t-{i}",
            command="echo hi",
            cwd=str(tmp_path),
            backend_id="local",
        )
    conn_calls = {"n": 0}
    orig_connect = store.connect

    def spy_connect():
        conn_calls["n"] += 1
        return orig_connect()

    monkeypatch.setattr(store, "connect", spy_connect)
    rows = store.list(session_id="s1")
    assert len(rows) == 4
    assert conn_calls["n"] == 1


def test_claude_and_codex_processes_close_stdio_pipes_on_close():
    class _FakePipe(io.BytesIO):
        pass

    c_stdin, c_stdout, c_stderr = _FakePipe(), _FakePipe(), _FakePipe()
    c_proc = ClaudeProcess(["claude"])
    c_proc._process = SimpleNamespace(
        pid=12345,
        stdin=c_stdin,
        stdout=c_stdout,
        stderr=c_stderr,
        poll=lambda: 0,
        wait=lambda timeout=None: 0,
    )
    c_proc.close()
    assert c_stdin.closed and c_stdout.closed and c_stderr.closed

    x_stdin, x_stdout, x_stderr = _FakePipe(), _FakePipe(), _FakePipe()
    x_proc = AppServer(["codex"])
    x_proc._process = SimpleNamespace(
        pid=12346,
        stdin=x_stdin,
        stdout=x_stdout,
        stderr=x_stderr,
        poll=lambda: 0,
        wait=lambda timeout=None: 0,
    )
    x_proc.close()
    assert x_stdin.closed and x_stdout.closed and x_stderr.closed
