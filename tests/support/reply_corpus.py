"""Replies with every kind of part, in each form a reply is stored."""
from __future__ import annotations

import json
from typing import Any

from openprogram.state.store.session._message_adapter import _msg_to_node
from openprogram.state.store.session.nodes import MODEL_CALL, Call

ROUND = {"round_start": True}


def text(value: str, **facts: Any) -> dict:
    return {"type": "text", "text": value, **facts}


def thinking(value: str, **facts: Any) -> dict:
    return {"type": "thinking", "text": value, **facts}


def call(call_id: str, tool: str = "bash", sent: Any = '{"command": "ls"}', result: Any = "out",
         is_error: bool = False, **facts: Any) -> dict:
    return {"type": "tool", "tool": tool, "tool_call_id": call_id, "input": sent, "result": result,
            "is_error": is_error, **facts}


def steer(message_id: str, value: str) -> dict:
    return {"type": "steering", "message_id": message_id, "text": value, "timestamp": 1_790_000_005.0}


REPLIES: dict[str, list[dict]] = {
    "rounds": [
        thinking("plan", signature="signed", **ROUND), text("first"), call("c1"),
        call("c2", "read", '{"path": "a.py"}', "x = 1\n" * 50),
        steer("m1", "also this"),
        text("second", signature="text-signed", **ROUND), call("c3", result="failed", is_error=True),
        text("done", citations=[{"url": "https://example.org", "title": "Example"}], **ROUND),
        steer("m2", "thanks"),
    ],
    "reasoning in its own field": [
        thinking("why", reasoning_field="reasoning_content", **ROUND), call("c1"), text("so", **ROUND)],
    "hidden reasoning": [thinking("", signature="sealed", redacted=True, **ROUND), text("so")],
    "unmarked": [text("a"), call("c1"), thinking("x"), text("b", partial=True)],
    "first unmarked": [text("a"), text("b", **ROUND), call("c1")],
    "a search of the provider": [
        call("s1", "web_search", {"query": "q"}, "found", provider_executed=True, **ROUND), text("cited")],
    "stopped": [
        text("working", **ROUND), call("c1", result=None, outcome="cancelled"),
        call("c2", result="not run", is_error=True, outcome="not_started"), call("c3", result=None)],
    "a task": [
        call("c1", "task_start", '{"title": "T"}', "ok", task="t1", step="s1", task_effect="started", **ROUND),
        call("c2", "show", "{}", "shown", mcp_app={"html": "<p>"}, full_output={"chars": 9}),
        text("told", task="t1", step="s1")],
    "nothing": [],
}

#: What a call's own node holds, beside its reply.
CALL_NODES: dict[str, Call] = {
    "plain": Call(id="n1", role="code", name="bash", input='{"command": "ls"}', output="out", caller="a",
                  metadata={"tool_call_id": "c1", "status": "completed"}),
    "program": Call(id="n2", role="code", name="report", input={"count": 3, "default": True}, output={"rows": [1, 2]},
                    caller="a", metadata={"tool_call_id": "c2", "status": "completed",
                                          MODEL_CALL: {"input": '{"count": 3}', "result": "two rows"}}),
    "unread": Call(id="n3", role="code", name="report", input={}, output={"rows": []}, caller="a",
                   metadata={"tool_call_id": "c3", "status": "completed", MODEL_CALL: {"input": "{}"}}),
    "running": Call(id="n4", role="code", name="bash", input="{}", output=None, caller="a",
                    metadata={"tool_call_id": "c4", "status": "running"}),
    "paused": Call(id="n5", role="code", name="report", input="{}", output=None, caller="a",
                   metadata={"tool_call_id": "c5", "status": "paused"}),
}


def reply(blocks: list, **metadata: Any) -> Call:
    """The reply as a turn stores it."""
    calls = [{key: value for key, value in block.items() if key != "mcp_app"}
             for block in blocks if isinstance(block, dict) and block.get("type") == "tool"]
    extra = json.dumps({"tool_calls": calls, "blocks": blocks, "stream_seq": 7})
    return Call(id="a", role="llm", name="model", output="", metadata={"extra": extra, **metadata})


def stored_forms(blocks: list) -> list[Call]:
    """The same reply as text, as an object, appended whole, and as a Program's run records it."""
    written = reply(blocks)
    held = json.loads(written.metadata["extra"])
    return [written, Call(id="a", role="llm", metadata={"extra": held}),
            _msg_to_node({"id": "a", "role": "assistant", "content": "", "extra": written.metadata["extra"]}),
            Call(id="a", role="llm", metadata={"blocks": held["blocks"]})]
