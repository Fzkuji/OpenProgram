"""A tool's late progress report stays with its own call.

A sync tool runs on a worker thread that a timeout or stop cannot interrupt,
so it can still call ``on_update`` after the dispatcher has moved on to the
next call of the same message. The update names the call that made it.
"""
from __future__ import annotations

import asyncio
import time

from openprogram.models.providers.types import (
    AgentTool, AgentToolResult, AssistantMessage, TextContent, ToolCall,
)
from openprogram.runtime.agent.loop import _execute_tool_calls
from openprogram.runtime.agent.loop.types import AgentEventToolUpdate


class _Events:
    def __init__(self) -> None:
        self.pushed: list = []

    def push(self, event) -> None:
        self.pushed.append(event)


def test_an_update_sent_after_the_next_call_started_names_its_own_call() -> None:
    kept: list = []

    async def first(call_id, args, cancel, on_update):
        kept.append(on_update)
        return AgentToolResult(content=[TextContent(text="first")])

    async def second(call_id, args, cancel, on_update):
        kept[0](AgentToolResult(content=[TextContent(text="late from first")]))
        return AgentToolResult(content=[TextContent(text="second")])

    tools = [
        AgentTool(name=name, label=name, description=name,
                  parameters={"type": "object", "properties": {}}, execute=execute)
        for name, execute in (("late_first_probe", first), ("late_second_probe", second))
    ]
    message = AssistantMessage(
        content=[ToolCall(id="c1", name="late_first_probe", arguments={}),
                 ToolCall(id="c2", name="late_second_probe", arguments={})],
        api="openai-completions", provider="openai", model="fake",
        stop_reason="toolUse", timestamp=int(time.time() * 1000))
    events = _Events()
    asyncio.run(_execute_tool_calls(tools, message, None, events, history=[]))

    updates = [event for event in events.pushed if isinstance(event, AgentEventToolUpdate)]
    assert [(event.tool_call_id, event.tool_name) for event in updates] == [("c1", "late_first_probe")]
