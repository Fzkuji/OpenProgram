"""Messages that did not change are read once, and one that did is never shown as it was."""
from __future__ import annotations

import threading
from pathlib import Path

import pytest

from openprogram.state.store.record import close_all
from openprogram.state.store.session import kept_nodes
from openprogram.state.store.session.record_form import RecordSource
from openprogram.state.store.session.session_store import SessionStore


@pytest.fixture
def store(tmp_path: Path):
    found = SessionStore(tmp_path / "projects")
    found.create_session("s", "main")
    before = None
    for at in range(20):
        found.append_message("s", {"id": f"m{at}", "role": "user" if at % 2 == 0 else "assistant", "content": f"text {at}",
                                   "timestamp": float(at + 1), "predecessor": before})
        before = f"m{at}"
    yield found
    close_all()


@pytest.fixture
def texts(monkeypatch) -> list[str]:
    """The ids of the nodes whose text was read."""
    seen, read = [], RecordSource.read
    monkeypatch.setattr(RecordSource, "read", lambda self, db: (seen.append(self.id), read(self, db))[1])
    return seen


def _said(store) -> list[str]:
    return [message["content"] for message in store.get_branch("s")]


def test_a_text_is_read_once_and_again_only_where_it_changed(store, texts) -> None:
    assert _said(store) == [f"text {at}" for at in range(20)] and len(texts) == 20
    assert _said(store) == [f"text {at}" for at in range(20)] and len(texts) == 20
    store.append_message("s", {"id": "m20", "role": "user", "content": "one more", "timestamp": 30.0, "predecessor": "m19"})
    texts.clear()
    assert _said(store)[-1] == "one more" and set(texts) <= {"m20"}
    store.merge_node_metadata("s", "m3", {"note": "seen"})
    texts.clear()
    _said(store)
    assert set(texts) <= {"m3"}
    assert store.get_node("s", "m3").metadata["note"] == "seen"


def test_a_write_that_was_taken_back_leaves_nothing(store) -> None:
    _said(store)
    with pytest.raises(RuntimeError), store._opened_for_write("s") as (log, _):
        log.change("m4", {}, {"note": "never"})
        assert log.get("m4").metadata["note"] == "never"
        assert [node.output for node in log.chain("m19")][:2] == ["text 0", "text 1"]
        raise RuntimeError
    assert "note" not in store.get_node("s", "m4").metadata and _said(store)[4] == "text 4"


def test_a_reply_follows_the_calls_it_shows(store) -> None:
    from openprogram.state.store.session.nodes import Call
    log = store._open("s")[0]
    log.add(Call(id="call", role="code", name="bash", input={"command": "ls"}, output="first", caller="m19",
                 metadata={"tool_call_id": "t1", "status": "completed"}))
    assert store.get_node("s", "call").output == "first"
    assert [node.output for node in log.called_from([log.get("m19").seq])] == ["first"]
    store.merge_node_metadata("s", "call", {"is_error": True})
    assert store.get_node("s", "call").metadata["is_error"] is True


def test_what_another_process_wrote_is_seen(store, tmp_path) -> None:
    """Another process has another object for the record; here it is one that shares nothing."""
    from openprogram.state.store.record.record import Record
    from openprogram.state.store.session.conversation import Conversation
    _said(store)
    other = Record(store._session_dir("s"))
    Conversation(other, "s").change("m5", {}, {"note": "from there"})
    other.close()
    assert store.get_node("s", "m5").metadata["note"] == "from there"


def test_they_go_when_the_record_rests_and_when_they_are_too_many(store, texts, monkeypatch) -> None:
    _said(store)
    record = store._open("s")[0].record
    assert record.kept is not None and record.rest() and record.kept is None
    texts.clear()
    assert len(_said(store)) == 20 and len(texts) == 20
    monkeypatch.setattr(kept_nodes, "MOST_CHARACTERS", 50)
    record.rest()
    for _ in range(3):
        assert _said(store) == [f"text {at}" for at in range(20)]
        assert record.kept._characters <= 50


def test_readers_and_a_writer_at_once_never_see_an_old_message(store) -> None:
    wrong, stop = [], threading.Event()

    def read() -> None:
        while not stop.is_set():
            low = done[0]
            found = store.get_node("s", "m7").metadata.get("count", 0)
            if found < low:
                wrong.append((low, found))
    done = [0]
    readers = [threading.Thread(target=read) for _ in range(4)]
    for reader in readers:
        reader.start()
    for count in range(1, 40):
        store.merge_node_metadata("s", "m7", {"count": count})
        done[0] = count
    stop.set()
    for reader in readers:
        reader.join()
    assert wrong == []
