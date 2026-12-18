"""The authenticated MCP server: how outside programs (an editor, another agent) talk to OpenProgram over MCP.

The MCP SDK is loaded when one of these is first used, not when the package
is: the Worker imports ``lazy_routes`` while it builds its app, and an
outside client may never connect (docs/reference/design/runtime/operations/startup-latency.html).
"""
from __future__ import annotations

from typing import Any

__all__ = ["build_server", "serve", "serve_stdio"]


def __getattr__(name: str) -> Any:
    if name in __all__:
        from openprogram.interfaces.mcp_server import server

        return getattr(server, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
