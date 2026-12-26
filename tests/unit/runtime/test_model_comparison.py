"""The rules of a comparison: which models, tools and estimate it takes."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from openprogram.runtime.conversation import comparison
from openprogram.runtime.conversation.comparison import Column, ComparisonError


@pytest.fixture(autouse=True)
def models(monkeypatch):
    known = {
        "p/one": SimpleNamespace(name="One", thinking_levels=[]),
        "p/two": SimpleNamespace(name="Two", thinking_levels=["low", "high"], default_thinking_level="low"),
    }
    monkeypatch.setattr(comparison, "_model", known.get)


def _code(raw):
    with pytest.raises(ComparisonError) as caught:
        comparison.read_columns(raw)
    return caught.value.code


def test_columns_carry_the_effort_of_their_model():
    assert comparison.read_columns(["p/one", {"model": " p/two "}, {"model": "p/two", "effort": "high"}]) == (
        Column("p/one"), Column("p/two", "low"), Column("p/two", "high"))
    assert Column("p/two", "high").label == "Two · high"


@pytest.mark.parametrize("raw, code", [
    (None, "compare_invalid"),
    (["p/one"], "compare_count"),
    (["p/one"] * 5, "compare_count"),
    (["p/one", "p/one"], "compare_duplicate"),
    (["p/two", {"model": "p/two", "effort": "low"}], "compare_duplicate"),
    (["p/one", "p/three"], "compare_unknown_model"),
    (["p/one", "two"], "compare_invalid"),
    (["p/one", 7], "compare_invalid"),
    (["p/one", {"model": "p/two", "effort": "max"}], "compare_effort"),
    (["p/one", "auto/auto"], "compare_auto"),
])
def test_what_cannot_be_compared_is_refused_with_its_reason(raw, code):
    assert _code(raw) == code


def test_the_tools_are_off_or_only_read():
    assert comparison.tools_override("none") == {"mode": "none", "web_search": False, "web": False}
    allowed = set(comparison.tools_override("read_only")["allowed"])
    assert "read" in allowed and not allowed & {"bash", "write", "edit", "apply_patch"}
    with pytest.raises(ComparisonError):
        comparison.read_comparison({"columns": ["p/one", "p/two"], "tools": "all"})


def test_the_estimate_counts_only_what_is_charged_with_a_known_price():
    offered = [{"model": "p/one", "price_in": 2.0, "price_out": 10.0, "included": False},
               {"model": "p/plan", "price_in": 2.0, "price_out": 10.0, "included": True},
               {"model": "p/two", "price_in": None, "price_out": None, "included": False}]
    found = comparison.estimate(offered, [{"model": row["model"]} for row in offered] + [{"model": "p/gone"}], 500_000)
    assert found == {"usd": pytest.approx(1.0 + comparison.REPLY_TOKENS * 10 / 1_000_000), "included": 1, "unknown": 2}


def test_the_newest_comparison_of_the_branch_shown_is_found():
    nodes = {
        "u1": SimpleNamespace(id="u1", predecessor="ROOT", metadata={"compare": {"id": "u1"}}),
        "a1": SimpleNamespace(id="a1", predecessor="u1", metadata=None),
        "u2": SimpleNamespace(id="u2", predecessor="a1", metadata={}),
    }
    db = SimpleNamespace(get_session=lambda _sid: {"head_id": "u2"}, get_node=lambda _sid, node: nodes.get(node))
    assert comparison.last_comparison(db, "s") == "u1"
    nodes["u1"].metadata = {}
    assert comparison.last_comparison(db, "s") is None


def test_a_message_tells_the_clients_which_comparison_it_belongs_to():
    from openprogram.interfaces.server.transcript.rows import _comparison

    first = {"id": "u1", "tools": "none", "taken": 1, "columns": [
        {"model": "p/one", "msg_id": "u1", "branch_id": "b1"}, {"model": "p/two", "effort": "high", "msg_id": "u2"}]}
    assert _comparison(first) == {
        "id": "u1", "taken": 1, "columns": [{"model": "p/one"}, {"model": "p/two", "effort": "high"}]}
    assert _comparison({"id": "u1", "tools": "none"}) == {"id": "u1"}
    assert _comparison(None) is None
