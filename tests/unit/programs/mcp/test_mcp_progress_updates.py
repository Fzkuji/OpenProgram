"""What a running call says of itself: one bounded line of plain text, as an event of its own."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

from mcp.types import CallToolResult, TextContent, Tool
import pytest

from openprogram.extensions.mcp import progress
from openprogram.extensions.mcp.adapter import build_remote_tool
from openprogram.extensions.mcp.config import MCPServerConfig


def _tool(client):
    return build_remote_tool(client, Tool(name="sync", inputSchema={"type": "object"}))


def _client(call_tool):
    return SimpleNamespace(config=MCPServerConfig(name="tracker"), call_tool=call_tool)


def test_a_row_that_cannot_be_drawn_does_not_fail_the_call():
    async def call_tool(name, arguments, *, on_progress):
        await on_progress(1, None, None)
        return CallToolResult(content=[TextContent(type="text", text="ok")])

    def broken(_update):
        raise RuntimeError("no page")

    result = asyncio.run(_tool(_client(call_tool)).execute("c1", {}, None, broken))
    assert not result.is_error and result.content[0].text == "ok"


@pytest.mark.parametrize(("said", "line"), [
    ((45, 100, "Indexing files"), "45/100 · Indexing files"),
    ((45, 100, None), "45/100"),
    ((3, None, None), "3"),
    ((1_234_567, 2_000_000, None), "1234567/2000000"),
    ((0.256, 1, None), "0.256/1"),
    ((3, None, "one\n\x1b[31mtwo\x07"), "one [31mtwo"),
])
def test_a_progress_line_is_one_line_of_plain_text(said, line):
    assert progress.progress_line(*said) == line


def test_numbers_that_are_no_json_do_not_reach_the_page():
    async def call_tool(name, arguments, *, on_progress):
        await on_progress(float("nan"), None, "x")
        await on_progress(1, float("inf"), "half")
        return CallToolResult(content=[TextContent(type="text", text="ok")])

    updates = []
    asyncio.run(_tool(_client(call_tool)).execute("c1", {}, None, updates.append))
    assert [update.details["progress"] for update in updates] == [{"text": "half", "progress": 1, "total": None}]


def test_a_progress_line_is_bounded():
    assert len(progress.progress_line(1, 2, "x" * 10**6)) == 200


def test_progress_is_an_event_of_its_own():
    from openprogram.runtime.conversation.event_parsing import agent_event_to_envelope

    ev = SimpleNamespace(type="tool_execution_update", tool_name="tracker__sync", tool_call_id="c1",
                         partial_result=SimpleNamespace(content=[], details={
                             "progress": {"text": "1/2 · Reading", "progress": 1, "total": 2}}))
    envelope = agent_event_to_envelope(ev, SimpleNamespace(session_id="s1", user_msg_id="u1"))
    assert envelope["data"]["event"] == {"type": "tool_progress", "tool": "tracker__sync", "tool_call_id": "c1",
                                         "text": "1/2 · Reading", "progress": 1, "total": 2}
