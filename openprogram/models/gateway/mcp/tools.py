"""OpenProgram's tools as an MCP server of the gateway's own.

After yetone/magpie ``internal/gateway/tools_mcp.go`` (``toolsMCP``,
``toolsMCPServe``, ``toolsMCPRun``, ``namedTools``, ``ToolsMCPOne``) (MIT
License, Copyright (c) yetone).

magpie serves the tools its plugins give as an MCP server, so every agent
that takes one can call them. OpenProgram's tools are its Runtime tools,
which its own MCP server (``openprogram mcp serve``, ``interfaces/
mcp_server``) already exposes to outside clients over stdio; this is the
same exposure over the gateway's streamable HTTP, at
``/gateway/mcp/openprogram/tools``, with the same three gates: only the
tools named in ``mcp_server.exposed_tools`` (none by default) and in the live
registry, each held to a paired client's capabilities, and run with
approval fixed to ``ask`` and no one to approve, so a tool that would ask
is refused. Each agent is a client of its own, by its gateway identity
(:func:`client_of`), never the owner.

``/gateway/mcp/openprogram/tools/<tool>`` serves one tool alone, by its own
name (magpie ``ToolsMCPOne``, one plugin's tools), so it can be given to an
agent apart from the rest. An unknown tool, or one not exposed, is a
JSON-RPC error, as the stdio server answers it.
"""
from __future__ import annotations

import hashlib
from typing import Any, Optional

from . import serve as mcp_serve
from .. import own_mcp_port
from .serve import Call

NAME = "tools"
#: The longest body the server takes: a tool's arguments may carry a file's text.
BODY = 4 << 20


def client_of(call: Call) -> str:
    """The MCP client id an agent's calls run as: 16 hex characters of a
    hash of its gateway identity, as the stdio server derives one from its
    credential."""
    return hashlib.sha256(f"gateway:{call.agent or 'mcp'}".encode("utf-8")).hexdigest()[:16]


def listed(call: Call) -> list[dict[str, Any]]:
    """The tools the call's client is given: every exposed one, or the one
    the path names."""
    try:
        found = own_mcp_port.runtime_tools(client_of(call))
    except LookupError:
        return []
    if call.sub:
        found = [tool for tool in found if tool.get("name") == call.sub]
    out = []
    for tool in found:
        schema = tool.get("inputSchema")
        if not isinstance(schema, dict):
            schema = {"type": "object", "properties": {}}
        out.append({"name": tool["name"], "description": str(tool.get("description") or ""), "inputSchema": schema})
    return out


async def handle(call: Call) -> tuple[Any, Optional[dict[str, Any]]]:
    if call.method == "initialize":
        said = ("The tools OpenProgram exposes to MCP clients: those named in its mcp_server.exposed_tools "
                "setting, each run as a paired client, never asking anyone to approve.")
        if call.sub:
            said = f"OpenProgram's tool {call.sub}, as it exposes it to MCP clients."
        return mcp_serve.initialize(call, "openprogram-tools", "OpenProgram Tools", said), None
    if call.method == "ping":
        return {}, None
    if call.method == "tools/list":
        return {"tools": listed(call)}, None
    if call.method == "tools/call":
        name = call.tool
        if call.sub and name != call.sub:
            return mcp_serve.invalid(f"unknown tool {name}: this server has {call.sub}")
        if not own_mcp_port.has("call_runtime_tool"):
            return mcp_serve.tool_result("OpenProgram's tools aren't loaded in this process", True), None
        try:
            answer = await own_mcp_port.call_runtime_tool(client_of(call), name, call.arguments)
        except LookupError:
            return None, mcp_serve.rpc_error(-32601, f"unknown tool {name}: OpenProgram exposes no such tool "
                                                     "(mcp_server.exposed_tools)")
        except ValueError:
            return mcp_serve.invalid(f"invalid arguments for {name}")
        return answer, None
    return mcp_serve.not_found(call.method)


SERVER = mcp_serve.register(mcp_serve.Server(NAME, "OpenProgram's tools", handle, BODY))

__all__ = ["BODY", "NAME", "SERVER", "client_of", "listed"]
