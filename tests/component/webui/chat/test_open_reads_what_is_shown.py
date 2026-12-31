"""The first page of a conversation costs the shown turns and the tree, whatever the other texts weigh."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from openprogram.interfaces.server.websocket_actions import session as ws_session
from openprogram.state.store import SessionStore
from openprogram.state.store.record import files, reading
from openprogram.state.store.record.database import close_all

SID = "opened"
TEXT = "what was said, asked or answered here. " * 30


class _Socket:
    def __init__(self, protocol: int = 3) -> None:
        self._history_protocol = protocol
        self.frames: list[dict] = []

    async def send_text(self, text: str) -> None:
        self.frames.append(json.loads(text))


def _write(root: Path, turns: int, text: str = TEXT, *, rich: bool = False) -> None:
    store = SessionStore(root)
    store.create_session(SID, "main")
    before = None
    for turn in range(turns):
        # The last turns are the ones shown: the same in every conversation.
        said = TEXT if turn >= turns - 12 else text
        user, reply, call = f"u{turn:04d}", f"a{turn:04d}", f"t{turn:04d}"
        store.append_message(SID, {"id": user, "role": "user", "content": said, "predecessor": before,
                                   "timestamp": 1000.0 + turn})
        blocks = [{"type": "thinking", "text": said}, {"type": "tool", "tool": "bash", "tool_call_id": call,
                                                       "input": json.dumps({"command": said}), "result": said},
                  {"type": "text", "text": said}]
        store.append_message(SID, {"id": reply, "role": "assistant", "content": said, "predecessor": user,
                                   "extra": json.dumps({"blocks": blocks}), "timestamp": 1000.5 + turn})
        store.append_message(SID, {"id": call, "role": "tool", "function": "bash", "content": said, "caller": reply,
                                   "tool_call_id": call, "predecessor": None, "timestamp": 1000.6 + turn},
                             advance_head=False)
        before = reply
    store.update_session(SID, head_id=before)
    if rich:
        from openprogram.runtime.context.compaction.persistence import Persister, rendered_history
        # A second branch, a compaction, a sub-agent's branch and a reply that failed.
        store.append_message(SID, {"id": "u-side", "role": "user", "content": text, "predecessor": "a0002"})
        store.append_message(SID, {"id": "a-side", "role": "assistant", "content": text, "predecessor": "u-side"})
        store.set_head(SID, before)
        assert Persister().insert_summary_node(SID, summary_text=text, cut_idx=turns * 2 - 6,
                                               history=rendered_history(store, SID, before), db=store,
                                               facts={"trigger": "manual", "render_role": "user"})
        root_id = store.spawn_branch(SID, f"t{turns - 1:04d}", source="agent", name="helper", prompt=text)
        store.append_message(SID, {"id": "a-helper", "role": "assistant", "content": text, "predecessor": root_id},
                             advance_head=False)
        store.append_message(SID, {"id": "u-last", "role": "user", "content": text, "predecessor": before})
        store.append_message(SID, {"id": "a-last", "role": "assistant", "content": "", "predecessor": "u-last",
                                   "status": "error", "error": "the provider refused"})
        store.update_session(SID, head_id="a-last")
    store.close()


@pytest.fixture
def opened(monkeypatch):
    """Opens the conversation as a Worker that has just started does; answers its first page."""
    from openprogram.interfaces.server import server
    from openprogram.interfaces.server.transcript import publisher

    monkeypatch.setattr(server, "_get_provider_info", lambda _sid=None: {})
    monkeypatch.setattr(server, "refresh_context_stats", lambda _sid: None)

    def run(root: Path, protocol: int = 3) -> dict:
        close_all()     # with it goes what was read before
        store = SessionStore(root)
        monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: store)
        socket = _Socket(protocol)
        try:
            asyncio.run(ws_session.handle_load_session(socket, {
                "action": "load_session", "session_id": SID, "request_id": "r",
                **({"history_version": 3} if protocol == 3 else {})}))
        finally:
            publisher.release(socket)
            with server._sessions_lock:
                server._sessions.pop(SID, None)
            store.close()
        return next(frame["data"] for frame in socket.frames if frame["type"] == "session_loaded")

    return run


@pytest.fixture
def texts_read(monkeypatch) -> list[int]:
    """The length of every stored text and every JSON value that is unpacked."""
    read: list[int] = []
    unpack = reading.unpack

    def counted(cell):
        text = unpack(cell)
        read.append(len(text or ""))
        return text

    monkeypatch.setattr(reading, "unpack", counted)
    monkeypatch.setattr(files, "unpack", counted)
    return read


def test_what_the_first_page_reads_does_not_grow_with_the_conversation(tmp_path, opened, texts_read):
    read = {}
    for name, turns, text in (("short", 30, TEXT), ("long", 240, TEXT), ("heavy", 30, TEXT * 40)):
        _write(tmp_path / name, turns, text)
        opened(tmp_path / name)     # brings the catalog up to date
        texts_read.clear()
        page = opened(tmp_path / name)
        assert page["turns"]
        # The large ones are texts; the small ones are what the map is made from.
        read[name] = sorted(size for size in texts_read if size >= len(TEXT) // 2)
    assert read["short"], read
    assert read["long"] == read["short"] and read["heavy"] == read["short"], {name: len(sizes) for name, sizes in read.items()}


@pytest.mark.parametrize("protocol", [3, 0])
def test_a_page_is_the_same_whether_its_writer_is_open_or_gone(tmp_path, opened, protocol):
    """Branches, a compaction, a sub-agent and a failed reply included: read from the
    journal of the database, and from its file once the last connection folded it in."""
    root = tmp_path / "c"
    _write(root, 14, rich=True)
    pages = [opened(root, protocol)]
    store = SessionStore(root)
    store._open(SID)[0].record.rest()
    store.close()
    pages.append(opened(root, protocol))
    for page in pages:
        page.pop("run_seq", None)
        page.pop("waiting_messages")  # Its revision grows with each look.
        (page.get("window") or {}).pop("revision", None)  # Counts the views of this process.
    assert pages[0] == pages[1] and len(pages[0].get("turns") or pages[0]["messages"]) > 5
