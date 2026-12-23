"""An MCP tool's view survives a real turn: live, stored, and read back.

A turn runs through ``process_user_turn`` with a scripted model: it loads
the deferred MCP tool with ``tool_search``, calls it inside a task step, and
answers. The reply's stored blocks are written at the end of the turn from
the tool calls the turn tallied (``turn_runtime.persistence``), so the view
must reach that write as well as the live tool block; a reload projects the
stored row the way the chat reads it (``transcript.turns``).
"""
from __future__ import annotations

import json
import time
from types import SimpleNamespace
from unittest.mock import patch

from mcp.types import CallToolResult, TextContent, Tool

from openprogram.models.providers.types import (
    AssistantMessage,
    EventDone,
    EventStart,
    ToolCall,
    Usage,
)
from openprogram.runtime.conversation import turn_runtime as D

from .test_dispatcher_tools import (  # noqa: F401  (fixtures)
    _build_final_text,
    _build_partial,
    _owner_turn,
    _patched_run_loop,
    captured,
    collector,
    fresh_registry,
    stub_model_resolution,
    tmp_db,
)

import openprogram.programs.tools.planning.todo.task_start.task_start  # noqa: E402,F401
import openprogram.programs.tools.planning.todo.task_step.task_step  # noqa: E402,F401
from openprogram.programs._host import runtime as R  # noqa: E402

# The task tools, kept before each test clears the registry: offering
# ``task_start`` is what lets a call carry ``task_progress``.
TASK_TOOLS = {name: R._registry[name] for name in ("task_start", "task_step")}

VIEW = "<!doctype html><p>counter</p>"
TASK = {"task": "Show counter starting at 3", "steps": ["Load the tool", "Show the counter"], "step": 2,
        "result": "Tool loaded"}


class _Counter:
    """A connected MCP server with one tool that has a view."""

    def __init__(self):
        self.config = SimpleNamespace(name="counterdemo", always_load=False)
        self.tools = [Tool.model_validate({
            "name": "show_counter", "description": "Show a counter.",
            "inputSchema": {"type": "object", "properties": {"start": {"type": "integer"}}},
            "_meta": {"ui": {"resourceUri": "ui://counter/app.html"}},
        })]
        self.is_ready = True

    async def call_tool(self, name, args, *, on_progress=None):
        return CallToolResult(content=[TextContent(type="text", text='{"count": 3}')],
                              structuredContent={"count": args.get("start")})

    async def read_resource(self, uri):
        return [{"uri": uri, "mimeType": "text/html;profile=mcp-app", "text": VIEW}]


def _calling(call_id: str, name: str, args: dict) -> AssistantMessage:
    return AssistantMessage(
        content=[ToolCall(id=call_id, name=name, arguments=args)],
        api="completion", provider="openai", model="stub", usage=Usage(input=10, output=4),
        stop_reason="toolUse", timestamp=int(time.time() * 1000),
    )


def _script():
    replies = [
        _calling("call_search", "tool_search", {"select": "counterdemo__show_counter"}),
        _calling("call_show", "counterdemo__show_counter", {"start": 3, "task_progress": TASK}),
        _build_final_text("The counter shows 3."),
    ]

    async def _fn(model, context, options):
        message = replies.pop(0)
        yield EventStart(partial=_build_partial(""))
        yield EventDone(reason="toolUse" if message.stop_reason == "toolUse" else "stop", message=message)

    return _fn


def _read_back(db, session_id: str) -> list[dict]:
    """The reply rows as a reload projects them (transcript/turns.py)."""
    from openprogram.interfaces.server.persistence import aggregate_tool_messages
    from openprogram.interfaces.server.transcript.rows import project_rows
    from openprogram.interfaces.server.websocket_actions.session.tool_output import _truncate_tool_outputs_for_wire

    rows = aggregate_tool_messages([dict(row) for row in db.get_messages(session_id)])
    return project_rows(_truncate_tool_outputs_for_wire(rows), session_id=session_id, db=db)


def test_the_view_stays_on_its_block_after_the_turn_and_on_reload(
    tmp_db, captured, collector, fresh_registry, monkeypatch,
) -> None:
    from openprogram.extensions.mcp.adapter import register_remote_tool

    client = _Counter()
    R._registry.update(TASK_TOOLS)
    name = register_remote_tool(client, client.tools[0])
    assert name == "counterdemo__show_counter"
    monkeypatch.setattr(D, "_load_agent_profile", lambda agent_id: {
        "id": agent_id, "system_prompt": "you are helpful",
        "tools": ["tool_search", "task_start", "task_step", name],
    })

    with patch.object(D, "_run_loop_blocking", _patched_run_loop(_script())):
        result = D.process_user_turn(
            _owner_turn(session_id="c1", user_text="show a counter at 3", agent_id="main",
                        source="web", permission_mode="bypass"),
            on_event=collector,
        )
    assert result.failed is False

    # Live: the result frame carries the view.
    shown = [e["data"]["event"] for e in captured
             if e["type"] == "chat_response" and e["data"].get("event", {}).get("type") == "tool_result"
             and e["data"]["event"].get("tool") == name]
    assert shown and shown[-1]["mcp_app"]["html"] == VIEW

    # Stored: the reply's final blocks keep it, beside the task step stamps,
    # and the slim call list does not carry it a second time.
    reply = next(row for row in tmp_db.get_messages("c1") if row.get("role") == "assistant")
    extra = reply["extra"] if isinstance(reply["extra"], dict) else json.loads(reply["extra"])
    [stored] = [b for b in extra["blocks"] if b.get("tool") == name]
    assert stored["mcp_app"]["html"] == VIEW
    assert stored["mcp_app"]["tool_result"]["structuredContent"] == {"count": 3}
    assert (stored["task"], stored["step"]) == ("T1", "2"), "grouped under the task step"
    assert all("mcp_app" not in call for call in extra.get("tool_calls", ()))

    # Read back: the drawn block has the view.
    [drawn_reply] = [row for row in _read_back(tmp_db, "c1") if row.get("role") == "assistant" and row.get("blocks")]
    [drawn] = [b for b in drawn_reply["blocks"] if b.get("tool") == name]
    assert drawn["mcp_app"]["html"] == VIEW and drawn["task"] == "T1"
    assert [b["tool"] for b in drawn_reply["blocks"] if b["type"] == "tool"] == ["tool_search", name]


def test_a_tool_without_a_view_stores_no_view(
    tmp_db, captured, collector, fresh_registry, monkeypatch,
) -> None:
    from openprogram.programs._host.runtime import function

    @function(name="plain", description="Plain")
    def plain() -> str:
        """Returns text."""
        return "ok"

    monkeypatch.setattr(D, "_load_agent_profile", lambda agent_id: {
        "id": agent_id, "system_prompt": "you are helpful", "tools": ["plain"]})
    replies = [_calling("c", "plain", {}), _build_final_text("done")]

    async def _fn(model, context, options):
        message = replies.pop(0)
        yield EventStart(partial=_build_partial(""))
        yield EventDone(reason="toolUse" if message.stop_reason == "toolUse" else "stop", message=message)

    with patch.object(D, "_run_loop_blocking", _patched_run_loop(_fn)):
        D.process_user_turn(
            _owner_turn(session_id="c2", user_text="go", agent_id="main", source="web", permission_mode="bypass"),
            on_event=collector,
        )
    reply = next(row for row in tmp_db.get_messages("c2") if row.get("role") == "assistant")
    extra = reply["extra"] if isinstance(reply["extra"], dict) else json.loads(reply["extra"])
    assert [b for b in extra["blocks"] if b.get("type") == "tool" and "mcp_app" in b] == []


def test_an_always_loaded_server_s_instructions_reach_the_model_and_another_s_do_not(
    tmp_db, captured, collector, fresh_registry, monkeypatch,
) -> None:
    from openprogram.extensions.mcp.adapter import register_remote_tool

    names = []
    for server, always_load in (("chosen", True), ("other", False)):
        client = _Counter()
        client.config = SimpleNamespace(name=server, always_load=always_load)
        client.instructions = f"Count with {server} from one."
        names.append(register_remote_tool(client, client.tools[0]))
    monkeypatch.setattr(D, "_load_agent_profile", lambda agent_id: {
        "id": agent_id, "system_prompt": "you are helpful", "tools": ["tool_search", *names]})
    prompts = []

    async def _fn(model, context, options):
        prompts.append(context.system_prompt)
        yield EventStart(partial=_build_partial(""))
        yield EventDone(reason="stop", message=_build_final_text("done"))

    with patch.object(D, "_run_loop_blocking", _patched_run_loop(_fn)):
        for text in ("go", "again"):
            result = D.process_user_turn(
                _owner_turn(session_id="c3", user_text=text, agent_id="main", source="web", permission_mode="bypass"),
                on_event=collector,
            )
            assert result.failed is False
    assert "Count with chosen from one." in prompts[0]
    assert "Count with other" not in prompts[0]
    assert prompts[1] == prompts[0], "the cached prefix stays"
