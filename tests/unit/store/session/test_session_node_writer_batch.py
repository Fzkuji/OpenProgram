"""Many nodes written at once make the conversation that writing them one by one makes."""
from __future__ import annotations

import copy
import json
import random
import time
from types import SimpleNamespace

import pytest

from openprogram.host._platform import changes
from openprogram.state.store import SessionNodeWriter, SessionStore
from openprogram.state.store.record.write import Write
from openprogram.state.store.session import change_notices, session_node_writer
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


def _stored(store: SessionStore, session_id: str = SID) -> dict:
    """What the record holds of the conversation, and what the list says of it."""
    log = store._open(session_id)[1]
    nodes = [node.to_dict() for node in log.nodes_by_seq]
    row = store.listed_session(session_id)
    state = {
        "nodes": nodes,
        "meta": {key: value for key, value in log.read_meta().items() if key not in ("created_at", "updated_at")},
        "edges": [{id: held.get(id) for id in ["ROOT", *log.nodes_by_id]}
                  for held in (log.children_by_predecessor, log.children_by_caller)],
        "head": log.head_id,
        "row": {key: value for key, value in row.items() if key not in ("created_at", "updated_at")},
    }
    text = json.dumps(state, sort_keys=True, default=str)
    root = json.dumps(str(store.root_path))[1:-1]  # as a path stands inside JSON, on Windows too
    for written in (json.dumps(root)[1:-1], root):  # an attachment's path is in JSON inside JSON
        text = text.replace(written, "<root>")
    return json.loads(text)


def _random_nodes(rng: random.Random) -> list[Call]:
    """A conversation with calls, notices, repeated ids and large results."""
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
        assert _stored(batched) == _stored(single), seed


def test_a_node_that_may_not_be_written_stops_after_the_ones_before_it(make_store):
    store = make_store("sessions")
    store.create_session(SID, "main", title="t")
    nodes = [Call(id="u1", role="user", output="one"), Call(id="r1", role="llm", output="two", predecessor="u1"),
             Call(id="lost", role="user", output="three"), Call(id="after", role="llm", predecessor="r1")]
    with pytest.raises(PredecessorMissingError):
        SessionNodeWriter(store, SID).append_many(nodes)
    assert [node["id"] for node in _stored(store)["nodes"]] == ["u1", "r1"]


def test_half_a_surrogate_pair_is_kept_and_stops_nothing(make_store):
    store = make_store("sessions")
    store.create_session(SID, "main", title="t")
    nodes = [Call(id=f"n{i}", role="code", name="x", caller="ROOT", output="o") for i in range(5)]
    nodes[3].output = "half a pair \ud83d"
    SessionNodeWriter(store, SID).append_many(nodes)
    assert [node.output for node in store.get_nodes(SID)] == ["o", "o", "o", "half a pair \ud83d", "o"]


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
    assert [(node["id"], node["output"]) for node in _stored(store)["nodes"]] == [("a", "first"), ("b", None)]


# -- what a batch costs ------------------------------------------------------------


@pytest.fixture
def writes(monkeypatch) -> list[list[tuple[int, int]]]:
    """The writes of a conversation, one after another; of each, the nodes and the characters it took."""
    made: list[list[tuple[int, int]]] = []
    original, node = Write.__init__, session_node_writer.SessionNodeWriter._append_batch

    def begun(self, *args, **kwargs):
        made.append([])
        original(self, *args, **kwargs)

    def batch(self, log, idx, nodes):
        known = node(self, log, idx, nodes)
        made[-1] += [(len(nodes), sum(len(call.output or "") for call in nodes))]
        return known

    monkeypatch.setattr(Write, "__init__", begun)
    monkeypatch.setattr(session_node_writer.SessionNodeWriter, "_append_batch", batch)
    return made


def test_a_batch_is_one_write_that_is_told_once(make_store, monkeypatch, writes):
    store = make_store("sessions")
    store.create_session(SID, "main", title="t")
    writes.clear()
    told: list = []
    monkeypatch.setattr(changes, "signal", lambda topic, *_keys: topic == change_notices.RECORDS_TOPIC and told.append("signal"))
    change_notices.set_record_observer(lambda *args: told.append((args[1], args[2])))
    try:
        SessionNodeWriter(store, SID, advance_head=False).append_many(
            [Call(id=f"n{i}", role="code", name="x", caller="ROOT", output="o" * 100) for i in range(150)])
    finally:
        change_notices.set_record_observer(None)
    assert len(writes) == 1
    assert [entry[0] for entry in told if entry != "signal"][0] == "node.put" and told.count("signal") == 1
    assert sorted(id for kind, ids in told[:-1] if kind == "node.put" for id in ids) == sorted(f"n{i}" for i in range(150))


def test_no_write_takes_more_than_the_limits_and_others_get_between(make_store, monkeypatch, writes):
    store = make_store("sessions")
    store.create_session(SID, "main", title="t")
    writes.clear()
    between: list[bool] = []
    other = SessionStore(store.root_path)
    # The writer's own ``time``: another thread of this process that sleeps writes nothing here.
    monkeypatch.setattr(session_node_writer, "time", SimpleNamespace(
        time=time.time, sleep=lambda _seconds: between.append(other.update_session(SID, title=f"t{len(between)}") or True)))
    # Text outside ASCII and quotes are longer in the record than in memory.
    texts = ["o"] * 450 + ["长" * 20_000] * 30 + ['"' * 30_000] * 30 + ["big" * 300_000]
    SessionNodeWriter(store, SID).append_many(
        [Call(id=f"n{i}", role="code", name="x", caller="ROOT", output=text, metadata={"spilled": {}})
         for i, text in enumerate(texts)])
    batches = [batch for write in writes for batch in write]
    assert max(count for count, _size in batches) == session_node_writer.BATCH_NODES
    assert all(size <= session_node_writer.BATCH_BYTES for count, size in batches if count > 1)
    assert sum(count for count, _size in batches) == len(texts)
    assert len(between) == len(batches) - 1 and store.get_session(SID)["title"] == f"t{len(between) - 1}"


def test_a_write_that_fails_inside_a_batch_leaves_nothing_of_it(make_store, monkeypatch):
    store = make_store("sessions")
    store.create_session(SID, "main", title="t")
    nodes = [Call(id=f"n{i}", created_at=1.0, role="code", name="x", caller="ROOT", output="o" * 50) for i in range(20)]
    real, left = Write.node, [12]

    def full(self, *args, **kwargs):
        left[0] -= 1
        if left[0] == 0:
            raise OSError(28, "No space left on device")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Write, "node", full)
    writer_ = SessionNodeWriter(store, SID)
    with pytest.raises(OSError):
        writer_.append_many(nodes)
    assert store.get_nodes(SID) == []
    writer_.append_many(nodes)
    assert [node.id for node in store.get_nodes(SID)] == [f"n{i}" for i in range(20)]


# -- a process that only reads -----------------------------------------------------


def test_a_process_that_forbids_writes_writes_nothing(make_store, monkeypatch):
    store = make_store("sessions")
    store.create_session(SID, "main", title="t")
    SessionNodeWriter(store, SID).append_many([Call(id=f"n{i}", role="code", name="x", caller="ROOT") for i in range(4)])
    folder = store._session_dir(SID)
    stamp = store.stamp_of(SID)
    monkeypatch.setattr(change_notices, "_writes_forbidden", False)
    change_notices.forbid_writes()
    for write in (
        lambda: SessionNodeWriter(store, SID).append(Call(id="n", role="code", name="x", caller="ROOT")),
        lambda: store.append_message(SID, {"id": "m", "role": "user", "content": "x"}),
        lambda: store.update_session(SID, title="other"),
        lambda: store.write_turn(SID, "n0", lambda w, reply: w.set(reply, name="y")),
        lambda: store.write_state_line(folder, "a.json", "{}"),
        lambda: store.create_session("new", "main", title="t"),
        lambda: store._open(SID)[0].delete_nodes(["n0"]),
    ):
        with pytest.raises(change_notices.ConversationWriteForbidden):
            write()
    assert store.stamp_of(SID) == stamp
    assert [node.id for node in store.get_nodes(SID)] == ["n0", "n1", "n2", "n3"]
    assert store.get_session("new") is None
