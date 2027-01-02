"""What OpenProgram's own MCP servers need of the layers above the models.

The gateway's web search, browser and tools MCP servers (``mcp_web_search``,
``mcp_browser``, ``mcp_tools``) answer with OpenProgram's own web search and
web fetch tools, its ``computer_use`` browser and the Runtime tools its MCP
server exposes (``interfaces/mcp_server``): all of them above the models
layer. The server routes hand them down through this port when they load
(``interfaces/server/routes/gateway_mcp.py``); each behaviour imports what it
runs when it is called, so a test that replaces one of its functions is what
the servers see.

Without them registered a server says so in its answer, and lists no tool it
can't run.
"""
from __future__ import annotations

from collections.abc import Callable
from typing import Any

_behaviours: dict[str, Callable[..., Any]] = {}

BEHAVIOURS = frozenset({
    "web_search", "web_fetch", "browsers", "browser", "runtime_tools", "call_runtime_tool",
    "sessions_list", "session_read", "session_send", "session_create", "session_manage", "session_stop",
    "room_manage", "board_post", "board_read", "work_item",
    "conversation_tools", "call_conversation_tool",
})


def register(**behaviours: Callable[..., Any]) -> None:
    """Install the upper layers' answer for each named behaviour."""
    unknown = set(behaviours) - BEHAVIOURS
    if unknown:
        raise ValueError(f"unknown own-MCP behaviours: {sorted(unknown)}")
    _behaviours.update(behaviours)


def has(name: str) -> bool:
    return name in _behaviours


def _get(name: str) -> Callable[..., Any]:
    found = _behaviours.get(name)
    if found is None:
        raise LookupError(f"OpenProgram's {name.replace('_', ' ')} isn't loaded in this process")
    return found


def web_search(query: str, count: int) -> tuple[str, list[dict[str, Any]]]:
    """``(text, [{"title", "url", "page_age"?}])`` of ``count`` results for
    ``query``: OpenProgram's web search, its saved default backend first.
    Raises ``LookupError`` saying why nothing could search."""
    return _get("web_search")(query, count)


def web_fetch(url: str) -> tuple[str, str]:
    """``(final URL, text)`` of the page at ``url`` (an HTML page as
    Markdown, with its links): OpenProgram's web fetch, from the addresses
    it may reach. Raises ``ValueError`` saying why it couldn't be read."""
    return _get("web_fetch")(url)


def browsers() -> list[dict[str, Any]]:
    """The user's browsers found on this computer: ``{"name", "label",
    "ready"}``, ``ready`` when OpenProgram can operate it."""
    return list(_get("browsers")())


def browser(call: dict[str, Any], session: str) -> dict[str, Any]:
    """One ``computer_use`` call on a browser (``type="browser"``, ``app``
    the user's own browser or ``""`` for OpenProgram's), for ``session``:
    ``{"text", "images": [(mime, base64)], "is_error"}``."""
    return _get("browser")(call, session)


def runtime_tools(client: str) -> list[dict[str, Any]]:
    """The Runtime tools OpenProgram's MCP server exposes to ``client`` (its
    allowlist, the live registry and a paired client's capabilities), each
    ``{"name", "description", "inputSchema"}``."""
    return list(_get("runtime_tools")(client))


async def call_runtime_tool(client: str, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """Runs one exposed Runtime tool for ``client`` under the MCP server's
    gates: ``{"content": [MCP content], "isError"}``. Raises ``LookupError``
    for a tool not exposed, ``ValueError`` for arguments its schema refuses."""
    return await _get("call_runtime_tool")(client, name, arguments)


def conversation_tools(turn: str) -> list[dict[str, Any]]:
    """The tools the agent running ``turn`` is given; ``LookupError`` for a turn that ended."""
    return _get("conversation_tools")(turn)


def call_conversation_tool(turn: str, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """The MCP result of ``name`` run for ``turn``; ``LookupError`` for a turn that ended or
    a tool it is not given. Blocks until the call is decided and done."""
    return _get("call_conversation_tool")(turn, name, arguments)


def sessions_list(**kwargs: Any) -> str:
    return str(_get("sessions_list")(**kwargs))


def session_read(**kwargs: Any) -> str:
    return str(_get("session_read")(**kwargs))


def session_send(**kwargs: Any) -> str:
    return str(_get("session_send")(**kwargs))


def session_create(**kwargs: Any) -> str:
    return str(_get("session_create")(**kwargs))


def session_manage(**kwargs: Any) -> str:
    return str(_get("session_manage")(**kwargs))


def session_stop(**kwargs: Any) -> str:
    return str(_get("session_stop")(**kwargs))


def room_manage(**kwargs: Any) -> str:
    return str(_get("room_manage")(**kwargs))


def board_post(**kwargs: Any) -> str:
    return str(_get("board_post")(**kwargs))


def board_read(**kwargs: Any) -> str:
    return str(_get("board_read")(**kwargs))


def work_item(**kwargs: Any) -> str:
    return str(_get("work_item")(**kwargs))


__all__ = [
    "BEHAVIOURS", "board_post", "board_read", "browser", "browsers",
    "call_conversation_tool", "call_runtime_tool", "conversation_tools",
    "has", "register", "room_manage", "runtime_tools", "session_create",
    "session_manage", "session_read", "session_send", "session_stop",
    "sessions_list", "web_fetch", "web_search", "work_item",
]
