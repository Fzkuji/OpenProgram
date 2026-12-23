"""Opening a conversation whose replies streamed for hours paints at once.

Such a conversation had a 731 MB log: every streamed delta had rewritten its
reply's whole trace, and a worker's first open read all of that three times,
about 8 s on its own. In a record a piece of a reply is written once, so what
it weighs is what was said. The conversation here has the measured shape: 280
turns, 13 replies that were written to 11,013 times, 208 state documents and
105 run rows.
"""
from __future__ import annotations

import asyncio
import json
import threading
import time

import pytest

from openprogram.interfaces.server.websocket_actions import session as ws_session
from openprogram.state.store import SessionStore
from tests.support.run_rows import write_run_rows
from tests.support.store_costs import opened

SID = "long-chat"
REPLIES = 13
TURNS = 280
WRITES = 11_013
PIECE = "a piece of a streamed reply, about as long as one delta of a model. " * 2


def _write_streamed(root) -> int:
    """The conversation, written as a running turn writes it; how many characters it holds."""
    store = SessionStore(root)
    store.create_session(SID, "main")
    previous = None
    for turn in range(TURNS):
        user, reply = f"u{turn}", f"u{turn}_reply"
        store.append_message(SID, {"id": user, "role": "user", "content": f"question {turn}", "predecessor": previous})
        store.append_message(SID, {"id": reply, "role": "assistant", "content": f"answer {turn}", "predecessor": user})
        previous = reply
    for turn in range(208):
        store.state_file(SID, "todos.json").write_text(json.dumps([{"content": f"todo {turn}"}]))
    for turn in range(105):
        write_run_rows(store, SID, [("executions", {"execution_id": f"e{turn}", "status": "completed"})])
    for number in range(REPLIES):
        reply = f"u{TURNS - REPLIES + number}_reply"
        store.update_stream_progress(SID, reply, change={
            "from": 0, "blocks": [{"type": "text", "text": PIECE}], "stream_seq": 0})
        for frame in range(1, WRITES // REPLIES):
            store.update_stream_progress(SID, reply, change={"text": (0, PIECE), "stream_seq": frame})
        store.update_node(SID, reply, metadata={"status": "done"})
    store.close()
    return WRITES * len(PIECE)


class _WS:
    _history_protocol = 3

    def __init__(self) -> None:
        self.loaded_at = None
        self.frames: list[str] = []

    async def send_text(self, text: str) -> None:
        kind = json.loads(text)["type"]
        self.frames.append(kind)
        if kind == "session_loaded" and self.loaded_at is None:
            self.loaded_at = time.perf_counter()


def _open_cold(root, monkeypatch) -> tuple[float, _WS]:
    """A worker's first open: a new store and nothing of the session cached."""
    from openprogram.interfaces.server import server
    from openprogram.interfaces.server.transcript import publisher

    ws = _WS()
    with opened(root, monkeypatch):
        started = time.perf_counter()
        try:
            asyncio.run(ws_session.handle_load_session(ws, {
                "action": "load_session", "session_id": SID, "request_id": "r", "history_version": 3}))
        finally:
            publisher.release(ws)
            with server._sessions_lock:
                server._sessions.pop(SID, None)
    assert ws.loaded_at is not None, ws.frames
    return ws.loaded_at - started, ws


@pytest.mark.slow
def test_a_long_conversation_opens_in_well_under_a_second(tmp_path, monkeypatch):
    from openprogram.interfaces.server import server
    monkeypatch.setattr(server, "_get_provider_info", lambda _sid=None: {})
    monkeypatch.setattr(server, "refresh_context_stats", lambda _sid: None)
    said = _write_streamed(tmp_path / "projects")
    record = next(tmp_path.rglob("record.sqlite"))
    first, _ = _open_cold(tmp_path / "projects", monkeypatch)
    # Every delta rewrote the whole trace before; now the file is no larger than what was said.
    assert record.stat().st_size < 2 * said, (record.stat().st_size, said)
    took, ws = _open_cold(tmp_path / "projects", monkeypatch)
    assert took < 1.0, f"session_loaded after {took:.2f}s (first open {first:.2f}s)"
    assert ws.frames.index("session_loaded") == 0


def test_reading_a_conversation_for_the_first_time_holds_no_other_lookup(monkeypatch):
    """The first read of a long conversation ran under the lock every
    conversation lookup takes."""
    from openprogram.interfaces.server import server
    release = threading.Event()
    reading = threading.Event()

    class SlowStore:
        def get_branch_outline(self, session_id):
            if session_id == "slow-chat":
                reading.set()
                release.wait(5)
            return []

        def get_session(self, session_id):
            return {"agent_id": "main"}

    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: SlowStore())
    with server._sessions_lock:
        server._sessions["open-chat"] = {"id": "open-chat"}
    worker = threading.Thread(target=server._get_or_create_session, args=("slow-chat",))
    worker.start()
    try:
        assert reading.wait(5)
        started = time.perf_counter()
        assert server._get_or_create_session("open-chat") == {"id": "open-chat"}
        assert time.perf_counter() - started < 1.0
    finally:
        release.set()
        worker.join(5)
        with server._sessions_lock:
            server._sessions.pop("open-chat", None)
            server._sessions.pop("slow-chat", None)
    assert not worker.is_alive()
