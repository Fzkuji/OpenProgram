"""MCP (Model Context Protocol) client integration.

External MCP servers are listed in ``~/.openprogram/mcp_servers.json``. A
remote one is connected on worker startup; a local one is started then only
if its tools are not known yet, otherwise at its first request. Their
``tools/list`` output is wrapped as :class:`~openprogram.agent.types.AgentTool` and
registered in the shared registry so the LLM sees them alongside
``@function``-decorated local tools.

Design mirrors opencode's MCP client (TypeScript), translated to Python:

  * Started when needed: ``load_mcp_servers()`` lists a local server from
    its kept tool list (``tool_cache.py``) and waits in a managed
    background task for ``initialize`` + ``tools/list`` of the others.
    Core worker readiness does not wait for optional MCP startup.
  * Persistent connections: a supervisor task per server holds the
    ``stdio_client`` + ``ClientSession`` async-context-manager pair
    until the server is stopped or nothing used it for a while. Reduces per-call latency vs. respawn-
    on-every-call, and matches the protocol's intent (servers may
    push notifications, list_resources changes, etc.).
  * Namespaced tool names: ``{server}__{tool}`` (double underscore),
    chosen so the tool names stay valid under OpenAI's tool-name
    regex (no colons). Collisions across servers are still possible
    if two servers expose identically-named tools — last one wins
    in the registry, matching the rest of the framework.

Public surface:

  * :func:`load_mcp_servers` — call from worker startup
  * :func:`shutdown_mcp_servers` — call from worker shutdown
  * :func:`server_status` — diagnostic status dump (for the webui)

The MCP server, through which outside programs talk to OpenProgram, is an
interface: ``openprogram.interfaces.mcp_server``.
"""
from __future__ import annotations

import sys
from typing import Any

__all__ = [
    "add_server",
    "get_server",
    "load_mcp_servers",
    "remove_server",
    "restart_server",
    "server_status",
    "shutdown_mcp_servers",
]


def server_status() -> list[dict[str, Any]]:
    """The status of every loaded server (:func:`registry.server_status`).

    A server is loaded through the registry, so before that module is
    imported there is none; asking then does not import the MCP SDK.
    """
    registry = sys.modules.get(f"{__name__}.registry")
    return [] if registry is None else registry.server_status()


def __getattr__(name: str) -> Any:
    if name in __all__:
        from . import registry
        value = getattr(registry, name)
        globals()[name] = value
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
