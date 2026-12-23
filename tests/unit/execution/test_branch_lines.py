"""A branch's messages are kept as it grows, and read like a fresh walk."""
from __future__ import annotations

import random

import pytest

from openprogram.runtime.execution.projections import branch_lines
from openprogram.runtime.execution.projections.branch_lines import branch_view
from openprogram.state.store.session.nodes import Call
from tests.support.conversations import loose_conversation


@pytest.fixture(autouse=True)
def nothing_kept():
    branch_lines._lines.clear()


class Asked:
    """Which executions each message asked for, with the changes told like the run tables tell them."""

    def __init__(self):
        self.by_message: dict[str, dict[str, str | None]] = {}
        self.changes: list[str] = []

    def put(self, message_id, execution_id, reply_id):
        self.by_message.setdefault(message_id, {})[execution_id] = reply_id
        self.changes.append(message_id)

    def asked_for_by(self, message_id):
        return list(self.by_message.get(message_id, {}).items())

    def anchored_since(self, mark):
        return len(self.changes), None if mark is None else self.changes[mark:]


def say(index, node_id, role, predecessor, at, **metadata):
    index.append(Call(id=node_id, role=role, created_at=at, predecessor=predecessor, output="x", metadata=metadata),
                 predecessor=predecessor, caller=None)


def talk(index, turns, *, start=0, after=None):
    for turn in range(start, start + turns):
        say(index, f"u{turn}", "user", after, 10.0 * turn)
        say(index, f"a{turn}", "llm", f"u{turn}", 10.0 * turn + 1)
        after = f"a{turn}"
    return after


def seen(view, anchors):
    return ([run.run_id for run in view.newest_runs(1000)], view.total, view.asks(), view.last_messages(3),
            sorted(view.beside(anchors)))


def test_a_reply_after_the_last_message_adds_one_message(monkeypatch):
    index = loose_conversation()
    branch_view(index, "s", talk(index, 50))
    read = []
    monkeypatch.setattr(index, "get", lambda key, real=index.get: read.append(key) or real(key))
    view = branch_view(index, "s", talk(index, 1, start=50, after="a49"))
    assert (view.total, view.newest_runs(1)[0].run_id) == (51, "a50")
    assert len(read) < 10


def test_a_branch_further_back_is_part_of_the_line_it_is_on():
    index = loose_conversation()
    branch_view(index, "s", talk(index, 20))
    view = branch_view(index, "s", "a4")
    assert (view.total, "a4" in view, "u5" in view) == (5, True, False)
    assert len(branch_lines._lines) == 1


def test_what_a_message_asked_for_is_beside_the_branch_until_its_reply_lands():
    index, asked = loose_conversation(), Asked()
    head = talk(index, 3)
    asked.put("u1", "retry", "a1_again")
    say(index, "u3", "user", head, 40.0)
    asked.put("u3", "now", "a3")
    assert sorted(branch_view(index, "s", "u3").beside(asked)) == ["now", "retry"]
    say(index, "a3", "llm", "u3", 41.0)
    assert branch_view(index, "s", "a3").beside(asked) == ["retry"]
    # Read again at the question, the answer is not on the branch.
    assert sorted(branch_view(index, "s", "u3").beside(asked)) == ["now", "retry"]
    assert branch_view(index, "s", "a0").beside(asked) == []


def change_something(rng, index, ids):
    """Now and then a message is moved, withdrawn, brought back, or only written on."""
    chosen, what = rng.choice(ids), rng.random()
    if what < 0.05 and (onto := rng.choice(ids)) != chosen and not index.leads_back(onto, chosen):
        index.change(chosen, {"predecessor": onto}, {})
    elif what < 0.1 and len(ids) > 5:
        index.delete_nodes([chosen])
        gone.append(chosen)
    elif what < 0.15 and gone:
        index.bring_back([gone.pop()])
    elif what < 0.4:
        index.change(chosen, {"output": "more"}, {})


gone: list[str] = []


def test_what_is_written_on_a_message_walks_no_line_again(monkeypatch):
    index = loose_conversation()
    head = talk(index, 50)
    branch_view(index, "s", head)
    walks = []
    monkeypatch.setattr(branch_lines, "_walk", lambda *args, real=branch_lines._walk: walks.append(args[1]) or real(*args))
    index.change("a10", {"output": "more"}, {"status": "completed"})
    assert branch_view(index, "s", head).total == 50 and walks == []
    index.change("a10", {"predecessor": "u9"}, {})
    branch_view(index, "s", head)
    assert walks == [head]


@pytest.mark.parametrize("seed", range(10))
def test_a_kept_line_reads_like_a_fresh_one(seed):
    """Branches, summaries, retries and rewrites in any order."""
    rng = random.Random(seed)
    index, asked, ids = loose_conversation(), Asked(), ["u0"]
    gone.clear()
    say(index, "u0", "user", None, 0.0)
    for step in range(1, 160):
        there = [node_id for node_id in ids if index.get(node_id) is not None]
        after = there[-1] if rng.random() < 0.7 else rng.choice(there)
        metadata = {}
        if rng.random() < 0.06:
            covered, cursor = [], after
            while index.get(cursor) is not None and len(covered) < 6:
                covered.append(cursor)
                cursor = index.get(cursor).predecessor
            metadata, after = {"covers_ids": covered[::-1]}, cursor
        node_id = f"m{step}"
        role = "llm" if metadata or index.get(after) is None or index.get(after).role == "user" else rng.choice(["user", "user", "llm"])
        say(index, node_id, role, after, rng.choice([0.0, step * 1.0, step * 1.0]), **metadata)
        ids.append(node_id)
        if rng.random() < 0.3:
            asked.put(rng.choice(ids), f"e{step}", rng.choice([None, rng.choice(ids), f"m{step + 1}"]))
        if rng.random() < 0.02:
            index.again += 1
        change_something(rng, index, [node_id for node_id in ids if index.get(node_id) is not None])
        for head in {ids[-1], rng.choice(ids)}:
            kept = seen(branch_view(index, "s", head), asked)
            lines = dict(branch_lines._lines)
            branch_lines._lines.clear()
            fresh = seen(branch_view(index, "s", head), asked)
            branch_lines._lines.clear()
            branch_lines._lines.update(lines)
            assert kept == fresh, (seed, step, head)
