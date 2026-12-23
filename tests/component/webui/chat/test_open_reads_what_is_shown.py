"""The first page of a conversation costs the shown turns and the tree, whatever the other texts weigh."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from openprogram.interfaces.server.websocket_actions import session as ws_session
from openprogram.state.store import SessionStore
from openprogram.state.store.session.files import node_index, session_log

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
    read: list[int] = []
    original = node_index._records_at
    monkeypatch.setattr(node_index, "_records_at", lambda handle, span: (
        read.append(span[2] - span[1]), original(handle, span))[1])
    return read


def test_what_the_first_page_reads_does_not_grow_with_the_conversation(tmp_path, monkeypatch, opened, texts_read):
    monkeypatch.setattr(session_log, "CHECKPOINT_MIN_BYTES", 1)
    read, folded = {}, []
    for name, turns, text in (("short", 30, TEXT), ("long", 240, TEXT), ("heavy", 30, TEXT * 40)):
        _write(tmp_path / name, turns, text)
        opened(tmp_path / name)  # Makes the index.
        original = session_log.apply_record
        monkeypatch.setattr(session_log, "apply_record",
                            lambda state, record: (folded.append(1), original(state, record))[1])
        folded.clear()
        texts_read.clear()
        page = opened(tmp_path / name)
        assert page["turns"]
        read[name] = (len(texts_read), sum(texts_read))
        monkeypatch.setattr(session_log, "apply_record", original)
        # The records applied are those of the texts read, not those of the log.
        assert len(folded) <= 2 * len(texts_read)
    assert len({lines for lines, _size in read.values()}) == 1, read
    sizes = [size for _lines, size in read.values()]
    assert max(sizes) - min(sizes) < 100, read  # The order numbers in the lines have more digits.


@pytest.mark.parametrize("protocol", [3, 0])
def test_a_page_is_the_same_whether_its_texts_were_in_memory_or_in_the_log(tmp_path, monkeypatch, opened, protocol):
    """Branches, a compaction, a sub-agent and a failed reply included."""
    root = tmp_path / "c"
    _write(root, 14, rich=True)
    monkeypatch.setattr(session_log, "CHECKPOINT_MIN_BYTES", 1 << 40)
    from_the_log = opened(root, protocol)
    assert not list(root.rglob("nodes.json"))
    monkeypatch.setattr(session_log, "CHECKPOINT_MIN_BYTES", 1)
    opened(root, protocol)
    assert list(root.rglob("nodes.json"))
    from_the_index = opened(root, protocol)
    for page in (from_the_log, from_the_index):
        page.pop("run_seq", None)
        (page.get("window") or {}).pop("revision", None)  # Counts the views of this process.
    assert from_the_index == from_the_log
