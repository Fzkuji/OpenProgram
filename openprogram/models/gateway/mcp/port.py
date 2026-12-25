"""What the gateway needs of OpenProgram's MCP servers.

The gateway lends a remote MCP server OpenProgram is signed in to
(``mcp_forward.py``), gives Claude Desktop the remote servers set up in
OpenProgram's MCP page (``agents/desktop_managed.py``), and hands the tools
of the servers the MCP client is connected to on to the agents through its
hub (``mcp_hub.py``: :func:`hub_servers`, :func:`call_tool`). The servers, their
sign-ins and their token files belong to the MCP client in the extensions
layer (``extensions/mcp/config.py``, ``extensions/mcp/token_storage.py``),
which sits above the models layer. The extensions hand them down through
this port when they load (``extensions.lower_layers``); each behaviour
imports the MCP client when it is called, so a test that replaces one of
its functions is what the gateway sees.

Without the extensions loaded there are no MCP servers: none is lent and
none is given.
"""
from __future__ import annotations

from collections.abc import Callable
from typing import Any

_behaviours: dict[str, Callable[..., Any]] = {}

BEHAVIOURS = frozenset({"servers", "token_storage", "oauth_over_http", "bearer_token", "hub_servers",
                        "call_tool", "tool_name"})


def register(**behaviours: Callable[..., Any]) -> None:
    """Install the MCP client's answer for each named behaviour."""
    unknown = set(behaviours) - BEHAVIOURS
    if unknown:
        raise ValueError(f"unknown MCP behaviours: {sorted(unknown)}")
    _behaviours.update(behaviours)


def servers() -> list[Any]:
    """The MCP servers turned on in OpenProgram's MCP page, in its order
    (each with ``name``, ``type``, ``url``, ``headers``, ``is_remote``)."""
    found = _behaviours.get("servers")
    return list(found()) if found else []


def token_storage(name: str) -> Any:
    """The token file of the server called ``name`` (``stored()``,
    ``set_tokens``, ``renewing()``)."""
    found = _behaviours.get("token_storage")
    if found is None:
        raise LookupError("OpenProgram's MCP client isn't loaded")
    return found(name)


def oauth_over_http(cfg: Any) -> bool:
    """Whether ``cfg`` is a server over streamable HTTP signed in to with OAuth."""
    found = _behaviours.get("oauth_over_http")
    return bool(found(cfg)) if found else False


def bearer_token(cfg: Any) -> str:
    """The bearer token set as ``cfg``'s sign-in, or ``""``."""
    found = _behaviours.get("bearer_token")
    return (found(cfg) or "") if found else ""


def loaded() -> bool:
    """Whether the MCP client handed its servers' tools down (the hub runs them)."""
    return "hub_servers" in _behaviours and "call_tool" in _behaviours


def hub_servers() -> list[dict[str, Any]]:
    """The servers the MCP client is connected to now, in its order, each
    ``{name, url, title, about, timeout, tools}``: its address (``""`` for a
    command), the title its initialize gave, what it is for, its call
    timeout in seconds, and its tools as it listed them (MCP ``Tool``
    objects as JSON)."""
    found = _behaviours.get("hub_servers")
    return list(found()) if found else []


def tool_name(server: str, tool: str) -> str:
    """The name agents call ``tool`` of ``server`` by, which permission rules name it with."""
    found = _behaviours.get("tool_name")
    return found(server, tool) if found else f"{server}__{tool}"


async def call_tool(server: str, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """Runs ``tool`` of the connected server called ``server`` and is its
    result as the server gave it (an MCP ``CallToolResult`` as JSON)."""
    found = _behaviours.get("call_tool")
    if found is None:
        raise LookupError("OpenProgram's MCP client isn't loaded")
    return await found(server, tool, arguments)


__all__ = ["BEHAVIOURS", "bearer_token", "call_tool", "hub_servers", "loaded", "oauth_over_http", "register",
           "servers", "token_storage", "tool_name"]
