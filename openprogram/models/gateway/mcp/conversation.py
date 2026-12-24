"""OpenProgram's tools for the conversation an outside agent is running, as an MCP server.

Served at ``/gateway/mcp/openprogram/conversation`` (``serve.py``) to an agent OpenProgram
started for a turn. The header ``X-OpenProgram-Turn`` names the turn: a key made as the turn
starts, given to that agent alone and worthless once the turn ended. Which tools there are,
who approves a call and in which conversation it runs is decided above the models
(``runtime/harnesses/host_tools.py``), handed down through ``own_mcp_port``. An agent on its
own is not offered this server; it has the ones on the MCP page (``agents/own_mcp.py``).
"""
from __future__ import annotations

import asyncio
from typing import Any, Optional

from . import serve as mcp_serve
from .. import own_mcp_port
from .serve import Call

NAME = "conversation"
TURN_HEADER = "x-openprogram-turn"


async def handle(call: Call) -> tuple[Any, Optional[dict[str, Any]]]:
    if call.method == "initialize":
        return mcp_serve.initialize(call, "openprogram-conversation", "OpenProgram Conversation",
                                    "OpenProgram's tools for the conversation you are running in its App."), None
    if call.method == "ping":
        return {}, None
    if call.method not in ("tools/list", "tools/call"):
        return mcp_serve.not_found(call.method)
    turn = call.headers.get(TURN_HEADER) or ""
    try:
        if not call.local:
            raise LookupError("this server answers agents on this computer only")
        if call.method == "tools/list":
            return {"tools": own_mcp_port.conversation_tools(turn)}, None
        # On a thread: it waits for the person's approval and for the tool.
        return await asyncio.to_thread(own_mcp_port.call_conversation_tool, turn, call.tool, call.arguments), None
    except LookupError as exc:
        return mcp_serve.invalid(str(exc))


SERVER = mcp_serve.register(mcp_serve.Server(NAME, "OpenProgram's conversation", handle))

__all__ = ["NAME", "SERVER", "TURN_HEADER"]
