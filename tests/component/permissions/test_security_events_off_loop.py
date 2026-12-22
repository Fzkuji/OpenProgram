"""The security policy page's event list is read off the event loop, line by line.

The read goes through the event logs of up to 40 conversations. Made on the
event loop, it stopped every window's text for up to 6.5 s.
"""
from __future__ import annotations

import asyncio
import json
import os
import threading
import tracemalloc
import uuid
from pathlib import Path

import pytest
from starlette.websockets import WebSocketDisconnect

from openprogram.interfaces.server import server
from openprogram.interfaces.server.server_runtime import websocket_dispatch
from openprogram.runtime.permissions import audit
from openprogram.runtime.permissions.authority import owner_authority
from openprogram.state import paths


def _event(ts: float, session_id: str, kind: str = "security.permission_denied", **payload) -> dict:
    return {"id": f"e{ts}", "ts": ts, "type": kind, "origin": "system",
            "payload": {"session_id": session_id, "tool": "bash", **payload},
            "metadata": {"session": session_id}}


@pytest.fixture
def state(tmp_path, monkeypatch) -> Path:
    root = tmp_path / "state"
    (root / "logs").mkdir(parents=True)
    monkeypatch.setattr(paths, "get_state_dir", lambda: root)
    return root


def _write_log(state: Path, session_id: str | None, lines: list[str], *, mtime: float = 0) -> Path:
    if session_id is None:
        path = state / "logs" / "events.jsonl"
    else:
        folder = state / "projects" / "default" / "chats" / session_id
        folder.mkdir(parents=True)
        (folder / "main.jsonl").write_text("{}\n")
        path = folder / "events.jsonl"
    path.write_text("".join(f"{line}\n" for line in lines))
    if mtime:
        os.utime(path, (mtime, mtime))
    return path


def test_the_list_holds_the_shared_log_and_the_40_newest_conversation_logs(state):
    _write_log(state, None, [
        json.dumps(_event(5000, "s49", "security.path_violation", reason="outside", path="/SECRET")),
        "",
        '{"type": "security.permission_denied", "ts": 1',
        '["security.permission_denied"]',
        json.dumps({"type": "tool.after", "ts": 6000, "payload": {"text": "security.permission_denied"}}),
    ])
    for number in range(50):
        _write_log(state, f"s{number}", [
            json.dumps(_event(1000 + number, f"s{number}", layer="rule", reason_code="RULE_DENY",
                              args={"command": "SECRET"})),
            json.dumps({"type": "message.delta", "ts": 9000, "payload": {"text": "x"}}),
            json.dumps(_event(2000 + number, f"s{number}", "sandbox.violation")),
        ], mtime=1_700_000_000 + number)

    sandbox = [{"ts": 2000.0 + n, "type": "sandbox.violation", "session_id": f"s{n}", "tool": "bash",
                "reason_code": "SANDBOX_VIOLATION", "layer": "sandbox"} for n in range(49, 9, -1)]
    denied = [{"ts": 1000.0 + n, "type": "security.permission_denied", "session_id": f"s{n}", "tool": "bash",
               "layer": "rule", "reason_code": "RULE_DENY"} for n in range(49, 9, -1)]
    shared = {"ts": 5000.0, "type": "security.path_violation", "session_id": "s49", "tool": "bash",
              "reason": "outside"}
    expected = [shared, *sandbox, *denied]

    assert audit.read_security_audit_events(limit=200) == expected
    assert audit.read_security_audit_events(limit=25) == expected[:25]
    assert audit.read_security_audit_events(session_id="s49") == [shared, sandbox[0], denied[0]]


def test_a_large_log_is_not_held_in_memory(state):
    line = json.dumps({"type": "message.delta", "ts": 1, "payload": {"text": "x" * 900}})
    path = _write_log(state, "s1", [line] * 8000 + [json.dumps(_event(2, "s1"))])
    audit.read_security_audit_events()  # Imports are not part of the measurement.
    tracemalloc.start()
    try:
        assert len(audit.read_security_audit_events()) == 1
        _now, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < path.stat().st_size / 10


class _Socket:
    def __init__(self, frames: list, until: asyncio.Event):
        self.frames = frames
        self.until = until
        self.sent: list[dict] = []
        self.pong = asyncio.Event()
        self.scope = {"state": {"authority": owner_authority("owner/install/0123456789abcdef")}}

    async def accept(self):
        pass

    async def send_text(self, text):
        frame = json.loads(text)
        self.sent.append(frame)
        if frame["type"] == "pong":
            self.pong.set()
        if frame["type"] == "security_audit_events":
            self.until.set()

    async def receive_text(self):
        if self.frames:
            frame = self.frames.pop(0)
            return frame if isinstance(frame, str) else json.dumps(frame)
        await asyncio.wait_for(self.until.wait(), 20)
        raise WebSocketDisconnect(1000)


def test_a_chat_a_stop_and_a_ping_are_handled_while_the_events_are_read(state, monkeypatch):
    monkeypatch.setattr(server, "_ws_connections", [])
    monkeypatch.setattr(server, "_discover_functions", lambda: [])
    monkeypatch.setattr(server, "_get_provider_info", lambda: {})
    monkeypatch.setattr(
        "openprogram.operations.self_update.verification.ui_checks.permits_ws_command", lambda ws, cmd: True)
    _write_log(state, "s1", [json.dumps(_event(1, "s1"))])
    reading, others_handled = threading.Event(), threading.Event()
    handled: list[str] = []
    waited: list[bool] = []
    read = audit.read_security_audit_events

    def held_read(**kwargs):
        reading.set()
        waited.append(others_handled.wait(10))
        return read(**kwargs)

    monkeypatch.setattr(audit, "read_security_audit_events", held_read)

    async def exercise():
        async def ordered(ws, cmd):
            assert await asyncio.to_thread(reading.wait, 10)
            handled.append(cmd["action"])

        monkeypatch.setitem(server.WS_ACTIONS, "chat", ordered)
        monkeypatch.setitem(server.WS_ACTIONS, "execution.cancel", ordered)
        ws = _Socket([
            {"action": "list_security_audit_events", "limit": 25, "request_id": str(uuid.uuid4())},
            {"action": "chat", "session_id": "s1"},
            {"action": "execution.cancel", "session_id": "s1"},
            "ping",
        ], asyncio.Event())

        async def release():
            await ws.pong.wait()
            others_handled.set()

        releasing = asyncio.create_task(release())
        await asyncio.wait_for(websocket_dispatch._websocket_handler(ws), 30)
        await releasing
        return ws.sent

    sent = asyncio.run(exercise())
    assert waited == [True]
    assert handled == ["chat", "execution.cancel"]
    kinds = [frame["type"] for frame in sent]
    assert kinds.index("pong") < kinds.index("security_audit_events")
    assert [event["session_id"] for event in sent[-1]["data"]["events"]] == ["s1"]
