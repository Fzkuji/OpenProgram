"""A reply read from today's nodes and from the new record gives the same parts and calls.

The record answers ``parts_of`` and ``calls_of`` once it holds the
conversations; ``_view`` and ``_part`` below are how its rows map to them.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from openprogram.state.messages.call_state import state_of_call
from openprogram.state.store import record as store
from openprogram.state.store.record.nodes import Node
from openprogram.state.store.record.nodes import Part as Stored
from openprogram.state.store.record.schema import INPUT, OUTPUT, SEEN_INPUT, SEEN_OUTPUT
from openprogram.state.store.session.nodes import MODEL_CALL
from openprogram.state.store.session.reading.parts import CallView, Part, call_of, parts_of, responses_of
from tests.support.reply_corpus import CALL_NODES, REPLIES, reply


def _view(node: Node, reply_says: dict | None = None) -> CallView:
    said = reply_says or {}
    error = bool(said.get("is_error", node.attrs.get("is_error")))
    return CallView(
        node.attrs.get("tool_call_id"), said.get("tool", node.attrs.get("seen_name", node.name)), node.input, node.output,
        said.get("input", node.seen_input), said.get("result", node.seen_output),
        state_of_call(node.status, node.attrs.get("outcome"), error)["state"], error)


def _part(part: Stored) -> Part:
    said = {key: part.attrs.pop(key) for key in ("tool", "input", "result", "is_error") if key in part.attrs}
    if part.type == "steer":
        said_at = {"message_id": part.node.id, "timestamp": part.node.created / 1000}
        return Part("steer", part.text, None, {**said_at, **part.attrs})
    return Part(part.type, part.text, None if part.node is None else _view(part.node, said), part.attrs)


@pytest.fixture
def record(tmp_path: Path):
    opened = store.open_record("s", create=True, root=tmp_path)
    yield opened
    store.close_all()


@pytest.mark.parametrize("name", sorted(REPLIES))
def test_a_reply_has_the_same_parts_in_the_record(record, name):
    node = reply(REPLIES[name])
    today = parts_of(node)
    with record.write() as w:
        owner = w.node("a", "llm")
        for at, part in enumerate(today):
            if part.type == "steer":
                said = w.node(part.attrs["message_id"], "user", created=int(part.attrs["timestamp"] * 1000))
                w.part(said, "text", part.text)
                w.part(owner, "steer", ref=said)
                continue
            if part.call is None:
                w.part(owner, part.type, part.text, attrs=part.attrs)
                continue
            made = part.call
            called = w.node(f"n{at}", "code", caller=owner, name=made.name,
                            status="running" if made.status == "running" else "done",
                            attrs={"tool_call_id": made.id, "is_error": made.error, "outcome": part.attrs.get("outcome")})
            w.body(called, INPUT, made.input)
            if made.output is not None:
                w.body(called, OUTPUT, made.output)
            w.part(owner, "call", ref=called, attrs=part.attrs)
    kept = [_part(part) for part in record.parts("a", bodies=True)]
    assert kept == [Part(part.type, part.text, part.call, part.attrs) for part in today]
    assert ([p.type for p in kept].count("round") or None) == (len(responses_of(node) or []) or None)


@pytest.mark.parametrize("name", sorted(CALL_NODES))
def test_a_call_is_seen_the_same_in_the_record(record, name):
    node = CALL_NODES[name]
    seen = node.metadata.get(MODEL_CALL) or {}
    today = call_of(node)
    with record.write() as w:
        status = {"paused": "suspended", "running": "running"}.get(node.metadata["status"], "done")
        called = w.node(node.id, "code", name=node.name, status=status,
                        attrs={"tool_call_id": today.id})
        w.body(called, INPUT, node.input)
        if node.output is not None:
            w.body(called, OUTPUT, node.output)
        if "input" in seen:
            w.body(called, SEEN_INPUT, seen["input"])
        if MODEL_CALL in node.metadata:
            # What a Program returned and no model has read yet is seen as nothing.
            w.body(called, SEEN_OUTPUT, seen.get("result"))
    assert _view(record.node(node.id)) == today
