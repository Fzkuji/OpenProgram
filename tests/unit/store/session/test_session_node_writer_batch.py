"""Many nodes written at once make the conversation that writing them one by one makes."""
from __future__ import annotations

import copy
import json
import os
import random
from pathlib import Path

import pytest

from openprogram.host._platform import changes
from openprogram.state.store import SessionNodeWriter, SessionStore
from openprogram.state.store.session import session_node_writer
from openprogram.state.store.session.files import session_lock, session_log
from openprogram.state.store.session.files.session_log import SessionLog
from openprogram.state.store.session.nodes import Call
from openprogram.state.store.session.session_store.shared import PredecessorMissingError

SID = "s1"


@pytest.fixture
def make_store(tmp_path):
    made = []

    def make(name: str) -> SessionStore:
        store = SessionStore(tmp_path / name)
        made.append(store)
        return store

    yield make
    for store in made:
        store.close()


def _folded(store: SessionStore, session_id: str = SID) -> dict:
    """What a fresh process reads from the log, and what this one holds of it."""
    log = SessionLog(store._session_dir(session_id))
    index = store._open(session_id)[1]
    state = {
        "nodes": log.list_history(),
        "meta": {key: value for key, value in log.read_meta().items() if key not in ("created_at", "updated_at")},
        "seqs": [(node.id, node.seq) for node in index.nodes_by_seq],
        "edges": [index.children_by_predecessor, index.children_by_caller],
        "head": index.head_id,
        "next_seq": index.next_seq,
        "preview": (store._index.get(session_id) or {}).get("preview"),
        "damaged": log.skipped_lines,
    }
    text = json.dumps(state, sort_keys=True)
    root = json.dumps(str(store.root_path))[1:-1]  # as a path stands inside JSON, on Windows too
    for written in (json.dumps(root)[1:-1], root):  # an attachment's path is in JSON inside JSON
        text = text.replace(written, "<root>")
    return json.loads(text)


def _random_nodes(rng: random.Random) -> list[Call]:
    """A conversation with calls, notices, a summary, given seqs, repeated ids and large results."""
    nodes = [Call(id="ROOT", created_at=1.0, role="user", output="", metadata={"display": "root"})]
    tips = ["ROOT"]
    for i in range(rng.randrange(5, 60)):
        kind = rng.random()
        call = Call(id=f"n{i}", created_at=2.0 + i, output=rng.choice(["", "text", "长" * 50, "x" * 40_000, None]))
        if kind < 0.35:
            call.role, call.predecessor = "user", rng.choice(tips[-3:])
            call.caller = rng.choice(["ROOT", ""])
            tips.append(call.id)
        elif kind < 0.7:
            call.role, call.name, call.predecessor = "llm", "m", rng.choice(tips[-2:])
            call.metadata = {"structural": True} if rng.random() < 0.1 else {"extra": json.dumps({"blocks": [i]})}
            tips.append(call.id)
        else:
            call.role, call.name, call.input = "code", "Bash", {"command": "ls", "n": i}
            if rng.random() < 0.5:
                call.caller = rng.choice(tips)
            else:
                call.metadata = {"caller": rng.choice(tips)}
        if rng.random() < 0.05:
            call.seq = 200 + i
        nodes.append(call)
        if rng.random() < 0.05:
            nodes.append(copy.deepcopy(rng.choice(nodes)))
    return nodes


@pytest.mark.parametrize("advance_head", [False, True])
def test_any_nodes_in_any_batches_equal_one_by_one(make_store, monkeypatch, advance_head):
    for seed in range(12):
        rng = random.Random(seed)
        nodes = _random_nodes(rng)
        monkeypatch.setattr(session_node_writer, "BATCH_NODES", rng.choice([2, 7, 200]))
        monkeypatch.setattr(session_node_writer, "BATCH_BYTES", rng.choice([2_000, 512 * 1024]))
        batched, single = make_store(f"batched-{seed}"), make_store(f"single-{seed}")
        for store in (batched, single):
            store.create_session(SID, "main", title="t")
        SessionNodeWriter(batched, SID, advance_head=advance_head).append_many(copy.deepcopy(nodes))
        one = SessionNodeWriter(single, SID, advance_head=advance_head)
        for node in copy.deepcopy(nodes):
            one.append(node)
        assert _folded(batched) == _folded(single), seed


def test_a_node_that_may_not_be_written_stops_after_the_ones_before_it(make_store):
    store = make_store("sessions")
    store.create_session(SID, "main", title="t")
    nodes = [Call(id="u1", role="user", output="one"), Call(id="r1", role="llm", output="two", predecessor="u1"),
             Call(id="lost", role="user", output="three"), Call(id="after", role="llm", predecessor="r1")]
    with pytest.raises(PredecessorMissingError):
        SessionNodeWriter(store, SID).append_many(nodes)
    assert [node["id"] for node in _folded(store)["nodes"]] == ["u1", "r1"]
    assert nodes[2].seq == nodes[3].seq == -1


def test_a_node_no_line_can_hold_stops_after_the_ones_before_it(make_store):
    store = make_store("sessions")
    store.create_session(SID, "main", title="t")
    nodes = [Call(id=f"n{i}", role="code", name="x", caller="ROOT", output="o") for i in range(5)]

    class NoText:
        def __str__(self):
            raise TypeError("not a text")

    nodes[3].output = NoText()
    for _ in range(2):  # and the import that comes again finds them, and stops there again
        with pytest.raises(TypeError, match="not a text"):
            SessionNodeWriter(store, SID).append_many(nodes)
        assert [node["id"] for node in _folded(store)["nodes"]] == ["n0", "n1", "n2"]
    assert nodes[3].seq == nodes[4].seq == -1
    nodes[3].output = "whole"
    SessionNodeWriter(store, SID).append_many(nodes)
    assert [(node["id"], node["seq"]) for node in _folded(store)["nodes"]] == [(f"n{i}", i) for i in range(5)]


def test_half_a_surrogate_pair_is_stored_and_read_back_as_it_was(make_store):
    """Another app's transcript can hold one; the import used to stop at it and lose what follows."""
    half, extra = "half a pair \ud83d", json.dumps({"note": "\udc00" + "x" * 9000}, ensure_ascii=False)
    store = make_store("sessions")
    store.create_session(SID, "main", title="t")
    SessionNodeWriter(store, SID).append_many([
        Call(id="u1", role="user", output=half), Call(id="r1", role="llm", output="after", predecessor="u1")])
    store.update_node(SID, "r1", metadata={"extra": extra})
    cold = SessionStore(store.root_path)
    question, reply = cold.get_messages_by_id(SID, ["u1", "r1"])
    assert question["content"] == half and reply["content"] == "after"
    assert json.loads(cold.get_node(SID, "r1").metadata["extra"]) == json.loads(extra)
    assert [row["id"] for row in cold.list_sessions(limit=10)] == [SID]


def test_the_nodes_it_had_already_are_returned_and_left_alone(make_store):
    store = make_store("sessions")
    store.create_session(SID, "main", title="t")
    nodes = SessionNodeWriter(store, SID)
    nodes.append(Call(id="a", role="code", name="x", caller="ROOT", output="first"))
    again = Call(id="a", role="code", name="x", caller="ROOT", output="second")
    assert nodes.append_many([again, Call(id="b", role="code", name="x", caller="ROOT")]) == [again]
    assert [(node["id"], node["output"]) for node in _folded(store)["nodes"]] == [("a", "first"), ("b", None)]


# -- what a batch costs ------------------------------------------------------------


def test_a_batch_costs_what_one_node_does(make_store, monkeypatch):
    store = make_store("sessions")
    store.create_session(SID, "main", title="t")
    store._open(SID)
    seen: list = []
    real_write, real_sync, real_row = os.write, os.fsync, store._project_row
    monkeypatch.setattr(session_log.os, "write", lambda fd, data: (seen.append(("write", len(data))), real_write(fd, data))[1])
    monkeypatch.setattr(session_log.os, "fsync", lambda fd: (seen.append(("fsync",)), real_sync(fd))[1])
    monkeypatch.setattr(store, "_project_row", lambda *a, **kw: (seen.append(("row",)), real_row(*a, **kw))[1])
    monkeypatch.setattr(changes, "signal", lambda topic, *_keys: topic == session_log.RECORDS_TOPIC and seen.append(("signal",)))
    session_log.set_record_observer(lambda *args: seen.append((args[1], args[2])))
    try:
        SessionNodeWriter(store, SID, advance_head=False).append_many(
            [Call(id=f"n{i}", role="code", name="x", caller="ROOT", output="o" * 100) for i in range(150)])
    finally:
        session_log.set_record_observer(None)
    kinds = [entry[0] for entry in seen]
    # The nodes' lines, then the line with the session's changed fields (no fsync: only a moved head needs one).
    assert kinds == ["write", "fsync", "node.put", "signal", "write", "meta.patch", "signal", "row"]
    assert seen[2][1] == tuple(f"n{i}" for i in range(150))


def test_no_hold_of_the_lock_writes_more_than_the_limits(make_store, monkeypatch):
    store = make_store("sessions")
    store.create_session(SID, "main", title="t")
    batches: list[tuple[int, int]] = []  # how many nodes, and the bytes of their lines
    real = SessionLog.append_records

    def counted(self, records, **kw):
        assert session_lock.conversation_lock(SID, store.root_path).held_by_current_thread()
        before = sum(self.stat_fingerprint())
        real(self, records, **kw)
        if records[0][0] == "node.put":
            batches.append((len(records), sum(self.stat_fingerprint()) - before))

    monkeypatch.setattr(SessionLog, "append_records", counted)
    free: list[bool] = []
    monkeypatch.setattr(session_node_writer.time, "sleep",
                        lambda _seconds: free.append(session_lock.session_lock_available(SID, root=store.root_path)))
    # Text outside ASCII and quotes are longer in the line than in memory.
    texts = ["o"] * 450 + ["长" * 20_000] * 30 + ['"' * 30_000] * 30 + ["big" * 300_000]
    SessionNodeWriter(store, SID).append_many(
        [Call(id=f"n{i}", role="code", name="x", caller="ROOT", output=text, metadata={"spilled": {}})
         for i, text in enumerate(texts)])
    assert max(count for count, _size in batches) == session_node_writer.BATCH_NODES
    envelope = 400  # a line's own fields around the content
    assert all(size <= session_node_writer.BATCH_BYTES + count * envelope for count, size in batches if count > 1)
    assert sum(count for count, _size in batches) == len(texts)
    assert free and all(free)


def test_a_write_that_fails_inside_a_batch_is_completed_by_the_next(make_store, monkeypatch):
    store = make_store("sessions")
    store.create_session(SID, "main", title="t")
    nodes = [Call(id=f"n{i}", created_at=1.0, role="code", name="x", caller="ROOT", output="o" * 50) for i in range(20)]
    real = os.write

    def full(descriptor, data):
        monkeypatch.setattr(session_log.os, "write", real)
        real(descriptor, data[:1500])
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(session_log.os, "write", full)
    writer_ = SessionNodeWriter(store, SID)
    with pytest.raises(OSError):
        writer_.append_many(nodes)
    assert all(node.seq == -1 for node in nodes)
    assert store._sessions[SID][1].nodes_by_id == {}  # The lines come first, then the index.
    writer_.append_many(nodes)
    assert [(node["id"], node["seq"]) for node in _folded(store)["nodes"]] == [(f"n{i}", i) for i in range(20)]


# -- a process that only reads -----------------------------------------------------


def test_a_process_that_forbids_writes_still_checkpoints_a_fold(make_store, monkeypatch):
    store = make_store("sessions")
    store.create_session(SID, "main", title="t")
    SessionNodeWriter(store, SID).append_many([Call(id=f"n{i}", role="code", name="x", caller="ROOT") for i in range(4)])
    folder = store._session_dir(SID)
    before = {path: path.read_bytes() for path in folder.rglob("*.jsonl")}
    monkeypatch.setattr(session_log, "_writes_forbidden", False)
    monkeypatch.setattr(session_log, "CHECKPOINT_MIN_BYTES", 1)
    assert not (folder / "checkpoint" / "nodes.json").exists()
    session_log.forbid_writes()
    log = SessionLog(folder)
    message = {"id": "m", "role": "user", "content": "x"}
    for write in (
        lambda: SessionNodeWriter(store, SID).append(Call(id="n", role="code", name="x", caller="ROOT")),
        lambda: store.append_message(SID, message),
        lambda: store.update_session(SID, title="other"),
        lambda: store.append_turn_record(SID, "turn.note", {}),
        lambda: store.write_state_line(folder, "a.json", "{}"),
        lambda: store.create_session("new", "main", title="t"),
        lambda: log.delete_nodes(["n0"]),
        lambda: log._ensure_init(),
    ):
        with pytest.raises(session_log.ConversationWriteForbidden):
            write()
    assert {path: path.read_bytes() for path in folder.rglob("*.jsonl")} == before
    assert [node["id"] for node in log.list_history()] == ["n0", "n1", "n2", "n3"]
    assert (folder / "checkpoint" / "nodes.json").exists()
    assert not store._session_dir("new").exists()
