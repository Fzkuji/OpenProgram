"""How often a running call's progress reaches its row, whatever the server sends."""
from __future__ import annotations

import asyncio
import contextvars
from types import SimpleNamespace

from mcp.types import CallToolResult, TextContent, Tool

from openprogram.extensions.mcp import progress
from openprogram.extensions.mcp.adapter import build_remote_tool
from openprogram.extensions.mcp.config import MCPServerConfig


def test_a_thousand_notifications_are_a_few_updates_and_the_last_is_told(monkeypatch):
    monkeypatch.setattr(progress, "UPDATE_SECONDS", 0.05)
    turn = contextvars.ContextVar("turn", default="another turn's")

    async def call_tool(name, arguments, *, on_progress):
        async def notify():
            for step in range(1000):
                await on_progress(step + 1, 1000, f"Issue {step + 1}")
                if step % 100 == 0:
                    await asyncio.sleep(0.01)
        # The SDK calls back from the connection's task, not from the call's.
        await contextvars.Context().run(asyncio.ensure_future, notify())
        await asyncio.sleep(0.1)
        late = on_progress
        asyncio.get_running_loop().call_later(0.02, lambda: asyncio.ensure_future(late(1, 1, "late")))
        return CallToolResult(content=[TextContent(type="text", text="ok")])

    client = SimpleNamespace(config=MCPServerConfig(name="tracker"), call_tool=call_tool)

    async def run():
        turn.set("this turn's")
        updates = []
        result = await build_remote_tool(client, Tool(name="sync", inputSchema={"type": "object"})).execute(
            "c1", {}, None, lambda update: updates.append((turn.get(), update.details["progress"]["text"])))
        await asyncio.sleep(0.1)
        return result, updates

    result, updates = asyncio.run(run())
    assert result.content[0].text == "ok"
    assert 2 <= len(updates) <= 6, updates
    assert {owner for owner, _ in updates} == {"this turn's"}
    assert updates[0][1] == "1/1000 · Issue 1" and updates[-1][1] == "1000/1000 · Issue 1000"
