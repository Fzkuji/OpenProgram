"""The stdio MCP server of an :class:`~openprogram.interfaces.app.App`: one tool
per command, through the ``mcp`` package's public ``list_tools`` and
``call_tool`` handlers."""
from __future__ import annotations

import json
import threading
from typing import TYPE_CHECKING, Any

from openprogram.host.cancellation import Cancelled
from openprogram.interfaces.app.commands import CommandArgumentError

if TYPE_CHECKING:
    from openprogram.interfaces.app.app import App


class _ToolCallFailed(Exception):
    """A call the server answers with an error result: ``call_tool`` turns an
    exception into ``isError: true`` with its text, which is this message."""


def _tool_output(value: Any, *, structured: bool) -> Any:
    """What a ``call_tool`` handler returns for a command's result: text for
    the client to read and, for a dict, the same object as ``structuredContent``."""
    import mcp.types as mcp_types

    if isinstance(value, dict):
        text = json.dumps(value, ensure_ascii=False, indent=2, default=str)
        content = [mcp_types.TextContent(type="text", text=text)]
        return (content, value) if structured else content
    if value is None:
        text = ""
    elif isinstance(value, str):
        text = value
    else:
        text = json.dumps(value, ensure_ascii=False, default=str)
    return [mcp_types.TextContent(type="text", text=text)]


def build_server(app: "App"):
    """Construct an ``mcp.server.Server`` exposing all of ``app``'s commands."""
    import mcp.types as mcp_types
    from mcp.server import Server

    server = Server(app.name, version=app.version)
    tool_fields = mcp_types.Tool.model_fields
    structured = "structuredContent" in mcp_types.CallToolResult.model_fields

    @server.list_tools()
    async def list_tools() -> list[mcp_types.Tool]:
        tools: list[mcp_types.Tool] = []
        for entry in app.commands.values():
            fields: dict[str, Any] = {
                "name": entry.name,
                "description": entry.description,
                "inputSchema": entry.input_schema,
            }
            if entry.output_schema is not None and structured and "outputSchema" in tool_fields:
                fields["outputSchema"] = entry.output_schema
            meta = entry.meta()
            if meta:
                fields["_meta"] = meta
            tools.append(mcp_types.Tool(**fields))
        return tools

    # Arguments are checked by the command itself (the same check as the
    # command line and App.call), not by the server against the cached schema.
    @server.call_tool(validate_input=False)
    async def call_tool(name: str, arguments: dict[str, Any] | None) -> Any:
        entry = app.commands.get(name)
        if entry is None:
            raise _ToolCallFailed(f"Unknown tool: {name}")
        try:
            kwargs = entry.validate(arguments or {})
        except CommandArgumentError as exc:
            raise _ToolCallFailed(f"Input validation error: {exc.message}") from None
        cancel_event = threading.Event()
        try:
            result = await entry.ainvoke(kwargs, cancel_event)
        except Cancelled as exc:
            # The command stopped on its cancel event: an error, not an empty result.
            raise _ToolCallFailed(f"Cancelled: {exc}" if str(exc) else "Cancelled") from None
        except Exception as exc:  # noqa: BLE001 - every failure is the call's result
            raise _ToolCallFailed(f"{type(exc).__name__}: {exc}") from None
        return _tool_output(result, structured=structured)

    return server


__all__ = ["build_server"]
