"""Messages that did not change are read once, and one that did is never shown as it was."""
from __future__ import annotations

import threading
from pathlib import Path

import pytest

from openprogram.state.store.record import close_all
from openprogram.state.store.session import kept_nodes
from openprogram.state.store.session.conversation import Conversation
from openprogram.state.store.session.session_store import SessionStore


@pytest.fixture
def store(tmp_path: Path, texts):
    found = SessionStore(tmp_path / "projects")
    found.create_session("s", "main")
    before = None
    for at in range(20):
        found.append_message("s", {"id": f"m{at}", "role": "user" if at % 2 == 0 else "assistant", "content": f"text {at}",
                                   "timestamp": float(at + 1), "predecessor": before})
        before = f"m{at}"
    texts.clear()  # Count reads after the fixture wrote its messages.
    yield found
    close_all()


@pytest.fixture
def texts(monkeypatch) -> list[str]:
    """The ids of the nodes whose text was read."""
    seen = []

    def track(cls):
        read = cls.was_read

        def observe(self, source, bodies, parts, began):
            seen.append(source.id)
            return read(self, source, bodies, parts, began)

        monkeypatch.setattr(cls, "was_read", observe)

    # Single and batch reads both report the text before it can be kept.
    track(kept_nodes.KeptNodes)
    track(Conversation)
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


def test_a_full_branch_reads_texts_in_batches(tmp_path, monkeypatch) -> None:
    from tests.support.store_costs import Work

    store = SessionStore(tmp_path / "projects")
    try:
        store.create_session("branch", "main")
        rows = [{"id": f"m{i}", "role": "assistant" if i % 2 else "user",
                 "content": f"item {i}", "timestamp": i + 1,
                 "predecessor": f"m{i - 1}" if i else None} for i in range(120)]
        store.append_messages("branch", rows)
        store.append_message("branch", {"id": "side", "role": "user", "content": "other branch",
                                        "timestamp": 121, "predecessor": "m2"})
        close_all()
        work = Work(monkeypatch)
        history = []
        _, statements, _ = work.of(lambda: history.extend(store.history_in_effect("branch", head_id="m119")))
        assert [message["content"] for message in history] == [row["content"] for row in rows]
        # Three batches of at most 50, including the cost of opening the record
        # and finding the branch. Even one statement per text would exceed this.
        assert statements < 100
    finally:
        store.close()


def test_sparse_messages_keep_order_and_duplicate_ids_without_reading_gaps(store, monkeypatch) -> None:
    from openprogram.state.store.record.files import Files

    read, value = [], Files.value

    def observe(files, form, data):
        result = value(files, form, data)
        if isinstance(result, str) and result.startswith("text "):
            read.append(result)
        return result

    close_all()
    monkeypatch.setattr(Files, "value", observe)
    result = store.get_messages_by_id("s", ["m18", "m1", "unknown", "m7", "m18"])
    assert [message["content"] for message in result] == ["text 18", "text 1", "text 7", "text 18"]
    assert set(read) == {"text 18", "text 1", "text 7"}


def test_a_repeated_tool_reference_reads_the_same_alone_and_in_history(store) -> None:
    tool = {"type": "tool", "tool": "test", "tool_call_id": "x", "input": {"x": 2}, "result": "result"}
    store.append_message("s", {"id": "reply", "predecessor": "m18", "role": "assistant", "content": "",
                               "blocks": [tool, {"type": "text", "text": "between"}, dict(tool)], "timestamp": 25})
    close_all()
    single, = store.get_messages_by_id("s", ["reply"])
    close_all()
    _, batched = store.get_messages_by_id("s", ["m18", "reply"])
    close_all()
    history = store.history_in_effect("s", head_id="reply")
    assert single["blocks"][-1]["result"] == "result"
    assert batched == history[-1] == single
