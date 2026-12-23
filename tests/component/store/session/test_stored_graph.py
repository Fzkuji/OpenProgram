"""The graph of a stored conversation answers as the graph of all its nodes does, and reads only what is asked."""
from __future__ import annotations

import random
from typing import Any

import pytest

from openprogram.state.store.session.nodes import Call, Graph
from openprogram.state.store.session.reading.visibility import render_context, render_path, render_spine
from openprogram.state.store.session.session_node_writer import SessionNodeWriter
from openprogram.state.store.session.session_store import SessionStore
from openprogram.state.store.session.session_store.branches import branch_ids, branch_nodes
from openprogram.state.store.session.stored_graph import StoredGraph
from tests.support.conversations import loose_conversation


def whole(graph: StoredGraph) -> Graph:
    """The same nodes in memory, where every rule goes through all of them."""
    found = Graph()
    found.nodes = dict(graph.nodes.items())
    found._next_seq, found.retracted = graph._next_seq, graph.retracted
    return found


def grown(seed: int) -> Any:
    """A conversation with branches, calls in calls, Agents that opened a branch, summaries, rewound and deleted messages."""
    chance, conversation = random.Random(seed), loose_conversation()
    messages: list[str] = []
    calls: list[str] = []
    conversation.add(Call(id="ROOT", role="user", metadata={"display": "root"}))
    tip = "ROOT"
    for at in range(chance.randint(8, 40)):
        what = chance.random()
        if messages and what < 0.45:
            caller = chance.choice(calls) if calls and chance.random() < 0.4 else chance.choice(messages)
            role = "code" if chance.random() < 0.8 else "llm"
            conversation.add(Call(id=f"c{at}", role=role, name="tool", input={"q": at}, output=f"result {at}", caller=caller,
                                  metadata={"expose": chance.choice(("io", "llm", "full"))}
                                  | ({"within_call": True} if chance.random() < 0.1 else {})))
            calls.append(f"c{at}")
            continue
        if len(messages) > 3 and what < 0.55:
            chain = [node.id for node in conversation.chain(chance.choice(messages)) if node.id != "ROOT"]
            first = chance.randrange(len(chain))
            covers = chain[first:chance.randint(first, len(chain) - 1) + 1]
            if chance.random() < 0.3:
                covers = [id for id in covers if chance.random() < 0.8] + (["elsewhere"] if chance.random() < 0.5 else [])
            conversation.add(Call(id=f"s{at}", role="llm", output=f"summary {at}", metadata={"covers_ids": covers},
                                  predecessor=conversation.nodes_by_id[chain[first]].predecessor))
            continue
        spawned = bool(calls) and what > 0.95
        if messages and chance.random() < 0.2:
            tip = chance.choice(messages)
        conversation.add(Call(id=f"m{at}", role=chance.choice(("user", "llm")), output=f"message {at}",
                              predecessor=None if spawned else tip, caller=chance.choice(calls) if spawned else "ROOT",
                              metadata={"spawn_branch_root": True, "source": "agent_spawn"} if spawned else {}))
        messages.append(f"m{at}")
        tip = messages[-1]
    if chance.random() < 0.4:
        conversation.show_line([conversation.nodes_by_id[id].seq for id in chance.sample(messages, min(2, len(messages)))], False)
    if chance.random() < 0.4:
        conversation.delete_nodes(chance.sample(messages, min(2, len(messages))))
    return conversation


@pytest.mark.parametrize("seed", range(30))
def test_every_question_has_the_answer_of_all_nodes(seed):
    conversation = grown(seed)
    truth = whole(StoredGraph(conversation))
    top = truth.last_seq()
    chance = random.Random(seed)
    for head in truth.nodes.keys() - {node.id for node in truth.summaries()}:       # no conversation goes on from a summary
        asked = StoredGraph(type(conversation)(conversation.record, "s"))
        assert render_spine(asked, head) == render_spine(truth, head)
        assert render_path(asked, head) == render_path(truth, head)
        for upto in (None, top, chance.randint(0, top)):
            for frame in (-1, truth.nodes[head].seq, chance.randint(0, top)):
                assert (render_context(asked, head_id=head, head_seq=upto, frame_entry_seq=frame)
                        == render_context(truth, head_id=head, head_seq=upto, frame_entry_seq=frame)), (head, upto, frame)
        assert [node.id for node in asked.called_by(head)] == [node.id for node in truth.called_by(head)]
    asked = StoredGraph(type(conversation)(conversation.record, "s"))
    for upto in range(-1, top + 1):
        found, wanted = asked.newest_message(upto), truth.newest_message(upto)
        assert (found and found.id) == (wanted and wanted.id)
        assert render_context(asked, head_seq=upto) == render_context(truth, head_seq=upto)
    assert asked.last().id == truth.last().id and asked.last_seq() >= truth.last_seq()
    assert [node.id for node in asked.summaries()] == [node.id for node in truth.summaries()]
    for upto in (None, top // 2):
        assert [node.id for node in asked.backwards(upto)] == [node.id for node in truth.backwards(upto)]
    for name in ("tool", "none"):
        assert [node.id for node in asked.named(name)] == [node.id for node in truth.named(name)]
    assert [node.id for node in asked.messages()] == [node.id for node in truth.messages()]
    assert [node.id for node in asked.running()] == [node.id for node in truth.running()]
    ids = sorted(truth.nodes.keys() - {node.id for node in truth.summaries()})
    for _ in range(40):
        start, end = chance.choice(ids), chance.choice(ids)
        assert asked.leads_back(start, end) == truth.leads_back(start, end), (start, end)


@pytest.mark.parametrize("seed", range(12))
def test_the_ids_of_a_branch_are_those_of_its_nodes(seed):
    conversation = grown(seed)
    for head in [None, *(node.id for node in conversation.nodes_by_seq)]:
        try:
            wanted = [node.id for node in branch_nodes(conversation, "s", head)]
        except ValueError as refused:
            with pytest.raises(type(refused)):
                branch_ids(conversation, "s", head)
            continue
        assert branch_ids(conversation, "s", head) == wanted, head


@pytest.mark.parametrize("seed", range(40))
def test_the_trunk_is_the_same_without_the_calls_nothing_hangs_from(seed, tmp_path, monkeypatch):
    """The branch list reads no call for it; the map with every call is the truth."""
    from openprogram.state.store.session.graph.branches import build_branches_payload

    store = SessionStore(tmp_path / "projects")
    store.create_session("s", "main")
    monkeypatch.setattr("openprogram.state.store.current.current_store", lambda: store)
    chance, tips, calls = random.Random(seed), ["ROOT"], []
    for at in range(chance.randint(4, 40)):
        what = chance.random()
        message = {"id": f"m{at}", "role": chance.choice(("user", "assistant")), "content": f"text {at}", "timestamp": 1000.0 + at}
        if len(tips) > 1 and what < 0.5:
            store.append_message("s", message | {"role": "tool", "function": "look", "caller": chance.choice(tips[1:] + calls)})
            calls.append(f"m{at}")
        elif calls and what > 0.9:
            store.append_message("s", message | {"role": "user", "caller": chance.choice(calls), "source": "agent_spawn",
                                                 "predecessor": None, "spawn_branch_root": True})
            tips.append(f"m{at}")
        else:
            store.append_message("s", message | {"predecessor": tips[-1] if chance.random() < 0.8 else chance.choice(tips)})
            tips.append(f"m{at}")
    whole, short = (build_branches_payload("s", include_graph=whole) for whole in (True, False))
    whole.pop("graph")
    assert short == whole and whole["trunk_head"]
    store.close()


@pytest.mark.parametrize("seed", range(12))
def test_a_node_added_to_a_graph_alone_counts_and_is_not_stored(seed):
    conversation = grown(seed)
    stored = StoredGraph(conversation)
    truth = whole(stored)
    chance = random.Random(seed)
    head = chance.choice([id for id in truth.nodes if id.startswith("m")])
    covers = [id for id in render_spine(truth, head) if id != "ROOT"]
    covers = covers[:chance.randint(1, len(covers))]
    candidate = dict(id="candidate", role="llm", output="shorter", metadata={"covers_ids": covers})
    with_it = stored.with_node(Call(**candidate))
    assert render_context(with_it, head_id=head) == render_context(truth.with_node(Call(**candidate)), head_id=head)
    assert "candidate" not in stored.nodes and conversation.nodes_by_id.get("candidate") is None


def test_a_request_reads_since_the_summary_and_nothing_a_summary_stands_for(tmp_path, monkeypatch):
    from openprogram.state.store.session.conversation import Conversation

    session_store = SessionStore(tmp_path / "projects")
    writer = SessionNodeWriter(session_store, "long")
    session_store.create_session("long", "main")
    nodes, before = [], None
    for turn in range(400):
        nodes.append(Call(id=f"u{turn}", role="user", output=f"question {turn}", predecessor=before))
        nodes.append(Call(id=f"a{turn}", role="llm", output=f"answer {turn}", predecessor=f"u{turn}"))
        nodes += [Call(id=f"t{turn}.{n}", role="code", name="read", output="x", caller=f"a{turn}") for n in range(5)]
        before = f"a{turn}"
    writer.append_many(nodes)
    session_store.append_message("long", {
        "id": "summary", "role": "llm", "content": "before", "predecessor": None,
        "extra": {"covers_ids": [id for turn in range(390) for id in (f"u{turn}", f"a{turn}")]}})
    made: list[str] = []
    original = Conversation._node
    monkeypatch.setattr(Conversation, "_node", lambda self, row: (made.append(row[1]), original(self, row))[1])
    graph = writer.load()
    ids = render_context(graph, head_id=before)
    assert ids[0] == "summary" and len(ids) == 1 + 10 * 7
    assert [graph.nodes[id].output for id in ids[:3]] == ["before", "question 390", "answer 390"]
    # The ten turns since, the summary, and nothing of the 2,730 nodes it stands for but its first message's place.
    assert len(made) <= len(ids) + 3, sorted(set(made) - set(ids))
