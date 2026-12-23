"""Which summaries of a conversation a line of messages is under (``read_tracking._line_of``)."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from openprogram.state.store import current
from openprogram.state.store.session.nodes import Call
from openprogram.state.store.snapshot.read_tracking import _line_of
from tests.support.conversations import graph_of


def _store(monkeypatch, chain, nodes=()):
    store = SimpleNamespace(get_branch_ids=lambda _sid, _anchor: [row["id"] for row in chain], graph=lambda _sid: graph_of(nodes),
                            get_node=lambda _sid, id: next(row for row in chain if row["id"] == id))
    monkeypatch.setattr(current, "current_store", lambda: store)


@pytest.mark.parametrize("covers", [["gone"], ["u1"], []])
def test_a_summary_on_the_line_counts_and_names_what_it_covers(monkeypatch, covers):
    _store(monkeypatch, [{"id": "summary_1", "role": "assistant", "timestamp": 50.0, "covers_ids": covers},
                         {"id": "u2", "role": "user"}])
    assert _line_of("s", "u2") == ({"summary_1", "u2"}, 50.0, set(covers))


def test_a_summary_beside_the_line_counts_when_it_covers_part_of_it(monkeypatch):
    def summary(name, covers, predecessor=None, **facts):
        return Call(id=name, role="llm", created_at=60.0, predecessor=predecessor, metadata={"covers_ids": covers, **facts})

    beside = [summary("summary_1", ["u1", "r1"], compacted_at=70.0), summary("summary_2", ["other"], compacted_at=90.0),
              summary("summary_3", [], "u2"), summary("summary_4", [], "elsewhere", compacted_at=99.0)]
    _store(monkeypatch, [{"id": "u1", "role": "user"}, {"id": "u2", "role": "user"}], beside)
    assert _line_of("s", "u2") == ({"u1", "u2"}, 70.0, {"u1", "r1"})
