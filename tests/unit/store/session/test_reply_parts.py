"""What ``reading/parts.py`` answers for a reply, a call and a card, however they are stored."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from openprogram.state.store.session._message_adapter import _node_to_msg
from openprogram.state.store.session.nodes import MODEL_CALL, Call
from openprogram.state.store.session.reading import parts
from tests.support.reply_corpus import CALL_NODES, ROUND, REPLIES, call, reply, stored_forms, text, thinking


@pytest.mark.parametrize("name", sorted(REPLIES))
def test_a_reply_answers_the_same_however_it_is_stored(name):
    first, *others = [parts.parts_of(node) for node in stored_forms(REPLIES[name])]
    assert all(other == first for other in others)
    assert parts.parts_of(_node_to_msg(reply(REPLIES[name]), "s")) == first


@pytest.mark.parametrize("name", sorted(REPLIES))
def test_a_part_gives_back_the_block_a_frame_carries(name):
    node = reply(REPLIES[name])
    unmarked = [{key: value for key, value in block.items() if key != "round_start"} for block in REPLIES[name]]
    assert [parts.block_of(part) for part in parts.parts_of(node) if part.type != "round"] == unmarked
    assert parts.blocks_of(node) == REPLIES[name]


def test_a_round_ends_before_what_the_user_said_and_after_its_calls():
    assert [part.type for part in parts.parts_of(reply(REPLIES["rounds"]))] == [
        "thinking", "text", "call", "call", "round", "steer", "text", "call", "round", "text", "round", "steer"]
    assert [[part.type for part in response] for response in parts.responses_of(reply(REPLIES["rounds"]))] == [
        ["thinking", "text", "call", "call"], ["steer", "text", "call"], ["text"]]


def test_a_reply_that_did_not_mark_its_responses_has_no_rounds():
    for name in ("unmarked", "first unmarked"):
        assert all(part.type != "round" for part in parts.parts_of(reply(REPLIES[name])))
        assert parts.responses_of(reply(REPLIES[name])) is None


@pytest.mark.parametrize(("facts", "status", "error"), [
    ({"result": "out"}, "done", False),
    ({"result": None}, "running", False),
    ({"result": None, "provider_executed": True}, "done", False),
    ({"result": "no", "is_error": True}, "failed", True),
    ({"result": None, "outcome": "cancelled"}, "stopped", False),
    ({"result": "cut", "is_error": True, "outcome": "cancelled"}, "stopped", True),
    ({"result": "not run", "is_error": True, "outcome": "not_started"}, "stopped", True),
    ({"result": "cut", "is_error": True, "outcome": "interrupted"}, "interrupted", True),
])
def test_the_status_of_a_recorded_call(facts, status, error):
    [view] = parts.calls_of(reply([{**call("c1"), **facts}]))
    assert (view.id, view.name, view.status, view.error) == ("c1", "bash", status, error)


def test_a_call_node_tells_what_the_tool_did_and_what_the_model_saw():
    plain, program, unread, running = (parts.call_of(CALL_NODES[name]) for name in (
        "plain", "program", "unread", "running"))
    assert (plain.input, plain.output) == (plain.seen_input, plain.seen_output) == ('{"command": "ls"}', "out")
    assert (program.input, program.output) == ({"count": 3, "default": True}, {"rows": [1, 2]})
    assert (program.name, program.seen_input, program.seen_output) == ("report", '{"count": 3}', "two rows")
    assert (unread.output, unread.seen_output) == ({"rows": []}, None)
    assert (running.output, running.seen_output, running.status) == (None, None, "running")
    # The row made from a node is the call as the model saw it.
    row = parts.call_of(_node_to_msg(CALL_NODES["program"], "s"))
    assert (row.id, row.name, row.seen_input, row.seen_output) == (
        program.id, program.name, program.seen_input, program.seen_output)


@pytest.mark.parametrize(("stored", "status"), [
    ("pending", "running"), ("streaming", "running"), ("paused", "running"), ("cancelling", "running"),
    ("reconciliation_required", "running"), ("completed", "done"), (None, "done"), ("error", "failed"),
    ("cancelled", "stopped"), ("interrupted", "interrupted"),
])
def test_the_status_of_a_call_node(stored, status):
    node = Call(role="code", name="report", metadata={"tool_call_id": "c1", "status": stored})
    assert parts.call_of(node).status == status


def test_a_reply_with_only_a_list_of_calls_still_names_them():
    node = Call(id="a", role="llm", metadata={"extra": json.dumps({"tool_calls": [call("c1"), "damaged"]})})
    assert [view.id for view in parts.calls_of(node)] == ["c1"]


def test_damaged_content_is_left_out_and_the_rest_is_read():
    node = reply([text("kept"), "not a block", None, call("c1")])
    assert [part.type for part in parts.parts_of(node)] == ["text", "call"]
    for extra in ('{"blocks": [', "[]", "null", '{"blocks": {"0": 1}}', None, 7):
        damaged = Call(id="a", role="llm", metadata={"extra": extra})
        assert (parts.parts_of(damaged), parts.calls_of(damaged), parts.attach_of(damaged)) == ([], [], None)


def test_an_unknown_part_is_kept_with_its_text():
    [part] = parts.parts_of(reply([{"type": "x.note", "text": "shown", "color": 1}]))
    assert (part.type, part.text, part.attrs) == ("x.note", "shown", {"color": 1})


def test_what_a_message_is_written_again_with_is_newer_than_what_it_was_appended_with():
    node = Call(id="a", role="llm", metadata={"blocks": [text("old")], "extra": json.dumps({"blocks": [text("new")]})})
    assert [part.text for part in parts.parts_of(node)] == ["new"]


def test_a_card_is_read_from_where_it_is_and_the_node_s_own_facts_win():
    assert parts.attach_of(Call(role="llm", metadata={"extra": '{"attach": {"label": "a"}}'})) == {"label": "a"}
    assert parts.attach_of({"attach": {"label": "b"}, "extra": '{"attach": {"label": "a"}}'}) == {"label": "b"}
    assert parts.attach_of({"extra": '{"blocks": []}'}) is None


def _count_parses(monkeypatch) -> list[str]:
    parsed: list[str] = []
    real = json.loads
    monkeypatch.setattr(parts, "json", SimpleNamespace(
        dumps=json.dumps, loads=lambda value: (parsed.append(value), real(value))[1]))
    return parsed


def test_a_reply_is_parsed_once_whatever_is_asked_of_it(monkeypatch):
    parsed = _count_parses(monkeypatch)
    node = reply(REPLIES["rounds"])
    with parts.parsed_once():
        for _ in range(3):
            assert parts.parts_of(node) and parts.calls_of(node) and parts.responses_of(node)
            assert parts.blocks_of(node) and parts.fact_of(node, "stream_seq") == 7
    assert parsed == [node.metadata["extra"]]


def test_asking_for_responses_does_not_parse_a_reply_without_marks(monkeypatch):
    parsed = _count_parses(monkeypatch)
    assert parts.responses_of(reply([text("plain"), thinking("x"), call("c1", result="y" * 10_000)])) is None
    assert parsed == []


def test_a_long_reply_is_read_in_a_time_that_grows_with_its_length():
    """1000 calls with 2 KB each: 2 MB of JSON, about 15 ms on a fast machine."""
    import time

    node = reply([call(f"c{at}", result="r" * 2000, **(ROUND if at % 3 == 0 else {})) for at in range(1000)])
    spent = []
    for _ in range(3):
        start = time.thread_time()
        assert len(parts.parts_of(node)) == 1334
        spent.append(time.thread_time() - start)
    assert min(spent) < 0.25


def test_a_call_with_no_model_has_no_id():
    view = parts.call_of(Call(role="code", name="nightly", input={"a": 1}, output=3, metadata={}))
    assert (view.id, view.name, view.output, view.seen_output, view.status) == (None, "nightly", 3, 3, "done")
    assert MODEL_CALL not in CALL_NODES["plain"].metadata


def test_a_response_that_failed_and_was_asked_again_is_in_no_request(monkeypatch):
    """The record keeps what such a response had already shown, and marks its round."""
    held = [parts.Part("text", "cut"), parts.Part("round", attrs={"failed": True}), parts.Part("text", "whole"), parts.Part("round")]
    monkeypatch.setattr(parts, "parts_of", lambda _node: held)
    assert parts.responses_of(reply(REPLIES["rounds"])) == [[parts.Part("text", "whole")]]


def test_what_the_user_said_before_a_failed_response_goes_with_the_next_one(monkeypatch):
    said = parts.Part("steer", "also this")
    held = [parts.Part("text", "first"), parts.Part("round"), said, parts.Part("text", "cut"),
            parts.Part("round", attrs={"failed": True}), parts.Part("text", "whole"), parts.Part("round")]
    monkeypatch.setattr(parts, "parts_of", lambda _node: held)
    assert parts.responses_of(reply(REPLIES["rounds"])) == [
        [parts.Part("text", "first")], [said, parts.Part("text", "whole")]]


def test_asking_for_a_fact_a_reply_does_not_hold_does_not_parse_it(monkeypatch):
    parsed = _count_parses(monkeypatch)
    node = reply([text("plain"), call("c1", result="y" * 10_000)])
    assert parts.fact_of(node, "tools_available") is None and parts.attach_of(node) is None
    assert parsed == []
    assert parts.fact_of(node, "stream_seq") == 7 and len(parsed) == 1
