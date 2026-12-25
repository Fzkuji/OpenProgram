"""Connected tools that do an application's work without its windows.

An MCP server for an application (Slack, Notion, Linear, ...) does through
its API what computer_use would do by clicking: faster, and without misreads.
Codex routes ``@Slack`` to its Slack plugin before Computer Use; here the
first call to an application's windows in a conversation says which connected
servers match it, with the tools this turn may call, so the model takes them
for what they cover and keeps the windows for the rest.

A server matches an application when their names share a word that names a
product (``Slack`` and ``slack``, ``Microsoft Outlook`` and ``outlook-mail``);
vendor words (Microsoft, Google, ...) alone never match.
"""
from __future__ import annotations

import re
import threading

# Words that name a vendor or a kind of thing, not an application.
_GENERIC = frozenset({"microsoft", "google", "apple", "adobe", "app", "apps", "desktop", "for", "the", "mac",
                      "macos", "windows", "server", "mcp", "client", "api", "tool", "tools", "official"})
_SHOWN_TOOLS = 8

_lock = threading.Lock()
# (conversation, application) pairs already told about their servers.
_told: set[tuple[str, str]] = set()


def _words(name: str) -> set[str]:
    spaced = re.sub(r"([a-z])([A-Z])", r"\1 \2", name or "")
    return {word for word in re.split(r"[^a-z0-9]+", spaced.lower().removesuffix(".app")) if len(word) >= 3}


def _matches(app: str, server: str) -> bool:
    own = _words(app) - _GENERIC
    joined = re.sub(r"[^a-z0-9]", "", app.lower().removesuffix(".app"))
    return bool(own & _words(server)) or bool(joined) and joined == re.sub(r"[^a-z0-9]", "", server.lower())


def matching(app: str) -> list[tuple[str, list[str]]]:
    """The ready MCP servers that match ``app``, each with the tool names this turn may call."""
    if not app.strip():
        return []
    try:
        from openprogram.extensions.mcp import registry as mcp
        from openprogram.host.runtime_facts import allowed_tool_names
    except Exception:
        return []
    allowed = allowed_tool_names()
    found = []
    for status in mcp.server_status():
        usable = status.get("ready") or status.get("standby")
        if not status.get("enabled") or not usable or not _matches(app, str(status.get("name") or "")):
            continue
        tools = [name for name in status.get("registered_tool_names") or [] if allowed is None or name in allowed]
        if tools:
            found.append((str(status["name"]), tools))
    return found


def note(conversation: str, app: str) -> str:
    """What the first call to ``app``'s windows in a conversation says about matching servers, else ``""``."""
    found = matching(app)
    if not found:
        return ""
    key = (conversation, app.strip().lower())
    with _lock:
        if key in _told:
            return ""
        _told.add(key)
    servers = "; ".join(f"{name} ({', '.join(tools[:_SHOWN_TOOLS])}{', ...' if len(tools) > _SHOWN_TOOLS else ''})"
                        for name, tools in found)
    return (f"Connected here for {app}: {servers}. Use those tools for what they cover, which is faster and surer "
            "than its windows; keep computer_use for what they cannot do.")


def forget(conversation: str) -> None:
    """The conversation went away."""
    with _lock:
        for key in [key for key in _told if key[0] == conversation]:
            _told.discard(key)


__all__ = ["forget", "matching", "note"]
