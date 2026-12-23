"""What another process writes is added to the open conversation; the whole log is not read again."""
from __future__ import annotations

import json
import os
import random
from contextlib import contextmanager
from pathlib import Path

import pytest

from openprogram.state.store.session.files import session_log as log_module
from openprogram.state.store.session.files.session_log import SessionLog, encode_record
from openprogram.state.store.session.memory_index import SessionMemoryIndex
from openprogram.state.store.session.session_store import SessionStore

SID = "s"


@contextmanager
def _process(name: str):
    """Writes go to the log file that process would write: the Worker's is ``main.jsonl``."""
    kept = log_module._agent_log_name, log_module._main_writer_pid
    log_module._agent_log_name = (os.getpid(), f"{name}.jsonl")
    log_module._main_writer_pid = os.getpid() if name == "worker" else None
    try:
        yield
    finally:
        log_module._agent_log_name, log_module._main_writer_pid = kept


@pytest.fixture
def stores(tmp_path: Path):
    with _process("worker"):
        worker = SessionStore(tmp_path / "sessions")
        worker.create_session(SID, "main")
        worker.append_message(SID, {"id": "m0", "role": "user", "content": "hello", "predecessor": "ROOT"})
        worker.get_messages(SID)
    program = SessionStore(tmp_path / "sessions")
    yield worker, program
    worker.close()
    program.close()


@pytest.fixture
def folds(monkeypatch):
    """The logs that were read whole, while the test runs."""
    seen: list[SessionLog] = []
    fold = SessionLog._fold
    monkeypatch.setattr(SessionLog, "_fold", lambda self: seen.append(self) or fold(self))
    return seen


def _state(store: SessionStore) -> dict:
    index = store.read_index(SID, lambda found: found)
    return json.loads(json.dumps({
        "nodes": [node.to_dict() for node in index.nodes_by_seq], "ids": sorted(index.nodes_by_id),
        "predecessors": index.children_by_predecessor, "callers": index.children_by_caller,
        "meta": index.meta, "head": index.head_id,
    }, default=str))


def _reloaded(store: SessionStore) -> dict:
    fresh = SessionStore(store.root_path)
    try:
        return _state(fresh)
    finally:
        fresh.close()


def _some_write(store: SessionStore, rng: random.Random, number: int, name: str) -> None:
    ids = [node.id for node in store.get_nodes(SID)]
    replies = [node.id for node in store.get_nodes(SID) if node.role == "llm"]
    line = [node.id for node in store.get_nodes(SID) if node.role != "code"]
    what = rng.choice(["message", "call", "reply", "metadata", "output", "stream", "stream", "trace", "fields",
                       "journal", "head", "delete", "move"])
    if what in ("message", "reply"):
        store.append_after_head(SID, {"id": f"{name}{number}", "role": "user" if what == "message" else "assistant",
                                      "content": f"{name} says {number}"})
    elif what == "call":
        store.append_message(SID, {"id": f"{name}{number}", "role": "tool", "content": "out", "name": "probe",
                                   "caller": rng.choice(ids)}, advance_head=False)
    elif what == "metadata":
        store.merge_node_metadata(SID, rng.choice(ids), {"k": number, "nested": {"by": name}})
    elif what == "output":
        store.update_node(SID, rng.choice(ids), output=f"changed by {name} {number}")
    elif what == "trace" and replies:
        store.update_node(SID, rng.choice(replies), metadata={"extra": json.dumps(
            {"blocks": [{"type": "text", "text": f"{number}" * rng.choice([1, 9000])}]})})
    elif what == "stream" and replies:
        reply = store.get_node(SID, rng.choice(replies))
        if not (reply.metadata or {}).get("extra"):
            change = {"from": 0, "blocks": [{"type": "text", "text": f"[{number}]"}], "output": f"[{number}]"}
            text = f"[{number}]"
        else:
            change = {"text": [0, f"[{number}]"], "output_tail": f"[{number}]", "stream_seq": number}
            text = str(reply.output or "") + f"[{number}]"
        store.update_stream_progress(SID, reply.id, change=change, output=text)
    elif what == "fields":
        store.update_session(SID, title=f"{name} {number}")
    elif what == "journal":
        store._sessions[SID][0].append_turn_record("turn.note", {"execution_id": "e", "n": number})
    elif what == "head":
        store.set_head(SID, rng.choice(line))
    elif what == "delete" and rng.random() < 0.3 and len(ids) > 3:
        store.drop_message(SID, ids[-1])
    elif what == "move" and rng.random() < 0.3 and len(line) > 3:
        store.update_node(SID, line[-1], predecessor=line[0])


@pytest.mark.parametrize("one_file", [False, True], ids=["two-processes", "two-stores-of-one-process"])
@pytest.mark.parametrize("seed", range(6))
def test_the_open_conversation_is_what_reading_its_log_gives(stores, monkeypatch, seed, one_file):
    worker, program = stores
    rng = random.Random(seed)
    added = []
    apply_records = SessionMemoryIndex.apply_records
    monkeypatch.setattr(SessionMemoryIndex, "apply_records", lambda self, *given: added.append(
        found := apply_records(self, *given)) or found)
    for number in range(70):
        store, name = rng.choice([(worker, "worker"), (program, "program")])
        with _process("worker" if one_file else name):
            _some_write(store, rng, number, name)
            if rng.random() < 0.5:
                expected = _reloaded(worker)
                assert _state(worker) == expected, number
                assert _state(program) == expected, number
    assert sum(found is not None for found in added) > 15


def test_a_line_of_another_process_reads_no_line_twice(stores, folds):
    worker, program = stores
    with _process("program"):
        program.append_message(SID, {"id": "call", "role": "tool", "content": "", "name": "program", "caller": "m0"},
                               advance_head=False)
        folds.clear()
        for number in range(5):
            program.merge_node_metadata(SID, "call", {"step": number})
            assert worker.get_node(SID, "call").metadata["step"] == number
            with _process("worker"):
                worker.merge_node_metadata(SID, "m0", {"seen": number})
    assert folds == []
    index = worker.read_index(SID, lambda found: found)
    assert [node.id for node in index.nodes_by_seq] == ["m0", "call"]
    assert index.children_by_caller == {"m0": ["call"]}


def test_a_journal_line_changes_no_message_and_is_told_to_nobody(stores, folds, monkeypatch):
    worker, program = stores
    program.get_messages(SID)
    worker.get_messages(SID)
    told = []
    monkeypatch.setattr(log_module, "_foreign_change_observer", told.append)
    folds.clear()
    with _process("program"):
        program._sessions[SID][0].append_turn_record("turn.note", {"execution_id": "e"})
    assert [row["id"] for row in worker.get_messages(SID)] == ["m0"]
    assert (folds, told) == ([], [])
    with _process("program"):
        program.merge_node_metadata(SID, "m0", {"k": 1})
    worker.get_messages(SID)
    assert told == [SID]


def test_the_end_of_a_program_call_reads_only_what_the_program_wrote(stores, folds):
    from openprogram.runtime.conversation.turn_runtime import call_records
    from openprogram.state.store.session.nodes import MODEL_CALL

    worker, program = stores
    with _process("program"):
        program.append_message(SID, {
            "id": "call", "role": "tool", "content": "", "name": "program", "caller": "m0",
            "metadata": {"tool_call_id": "t1", MODEL_CALL: {"name": "program"}}}, advance_head=False)
        program.merge_node_metadata(SID, "call", {"tool_call_id": "t1", MODEL_CALL: {"name": "program"}})
    folds.clear()
    assert call_records._own_record(worker, SID, "m0", "t1") == "call"
    assert call_records._own_record(worker, SID, "m0", "t1") == "call"
    assert folds == []


def _write_line(store: SessionStore, timestamp: int, record_type: str, data: dict) -> None:
    path = store._sessions[SID][0].agent_directory / "late.jsonl"
    path.parent.mkdir(exist_ok=True)
    with open(path, "ab") as handle:
        handle.write(encode_record(timestamp, record_type, data))


def test_a_line_older_than_what_its_message_holds_does_not_win(stores):
    worker, _program = stores
    earlier = log_module._next_timestamp()
    with _process("worker"):
        worker.merge_node_metadata(SID, "m0", {"status": "done"})
    _write_line(worker, earlier, "node.patch", {"id": "m0", "set": {}, "metadata": {"status": "running", "k": 1}})
    metadata = worker.get_node(SID, "m0").metadata
    assert (metadata["status"], metadata["k"]) == ("done", 1)
    assert _state(worker) == _reloaded(worker)


def test_what_could_not_be_added_is_read_again(stores, monkeypatch):
    worker, program = stores
    apply_records = SessionMemoryIndex.apply_records
    monkeypatch.setattr(SessionMemoryIndex, "apply_records",
                        lambda *_a: (_ for _ in ()).throw(MemoryError("half way")))
    with _process("program"):
        program.get_messages(SID)
        program.update_node(SID, "m0", output="new")
    with pytest.raises(MemoryError):
        worker.get_messages(SID)
    monkeypatch.setattr(SessionMemoryIndex, "apply_records", apply_records)
    assert worker.get_node(SID, "m0").output == "new"
    assert _state(worker) == _reloaded(worker)


def test_a_moved_conversation_takes_what_was_added_meanwhile(stores, tmp_path, folds):
    worker, program = stores
    with _process("program"):
        program.get_messages(SID)
        program.update_node(SID, "m0", output="new")
    session_log, _index = worker._sessions[SID]
    moved = tmp_path / "elsewhere"
    session_log.path.rename(moved)
    session_log.path = moved
    folds.clear()
    assert [record["type"] for record in session_log.read_added()] == ["node.patch"]
    assert folds == []
