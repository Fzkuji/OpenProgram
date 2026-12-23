"""What a turn does with the stored conversation before its first request."""
from __future__ import annotations

from collections import Counter

import pytest

from openprogram.models.providers.shared.message_history import MESSAGES
from openprogram.models.providers.types import TextContent
from openprogram.runtime.context.session_dag import render
from openprogram.state.store.session.session_store import shared
from tests.support.request_bytes import call, install_bench, lookup_tool, reply

TURNS = 4


@pytest.fixture
def bench(monkeypatch, tmp_path):
    bench = install_bench(monkeypatch, tmp_path, "anthropic", [lookup_tool()])
    for turn in range(TURNS):
        bench.turn(f"question {turn}", call(bench.model, turn, key=f"k{turn}"),
                   reply(bench.model, TextContent(text=f"answer {turn}")))
    return bench


@pytest.mark.parametrize("stored_before", [False, True])
def test_stored_history_is_read_and_rendered_once(bench, monkeypatch, stored_before):
    rows, renders, requests = Counter(), [], len(bench.contexts)
    to_row, to_messages = shared._node_to_msg, render.render_dag_messages
    earlier = {row["id"] for row in bench.db.get_branch("c1")}
    request = {}
    if stored_before:
        bench.db.append_message("c1", {"id": "asked", "role": "user", "content": "one more",
                                       "predecessor": bench.db.get_session("c1")["head_id"]})
        request = {"user_msg_id": "asked", "user_already_persisted": True}

    def count_row(node, *rest, **options):
        rows[node.id] += len(bench.contexts) == requests
        return to_row(node, *rest, **options)

    def count_render(graph, read_ids, *rest, **options):
        if len(bench.contexts) == requests:
            renders.append(len(read_ids))
        return to_messages(graph, read_ids, *rest, **options)

    monkeypatch.setattr(shared, "_node_to_msg", count_row)
    monkeypatch.setattr(render, "render_dag_messages", count_render)
    bench.turn("one more", reply(bench.model, TextContent(text="done")), **request)
    assert len(bench.contexts) == requests + 1 and len(renders) == 1
    # Besides, the reply the message follows is looked at for how it ended.
    assert sum(rows[name] for name in earlier) <= len(earlier) + 1, rows


def test_a_turn_sends_the_messages_of_the_turns_before_it(bench):
    """The objects themselves, so nothing about them is worked out again."""
    with MESSAGES._lock:
        held = {id(message) for kept in MESSAGES._order.values() for message in kept.items}
    before = len(bench.contexts)
    bench.turn("one more", reply(bench.model, TextContent(text="done")))
    again = bench.contexts[before].messages
    # New are the question and the last turn's four, read back from the store.
    assert sum(id(message) in held for message in again) == len(again) - 5
