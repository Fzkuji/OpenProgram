"""Which of OpenProgram's own MCP servers each agent is given, and as what.

After yetone/magpie ``internal/library/market.go`` (``selfServer``,
``browserServer``, ``searchServer``, ``visionServer``, ``memoryServer``,
``sessionsServer``, ``settingsServer``, ``artifactsServer``: ``OptIn``;
``internal/library/mcp_hub.go``, ``HubLink``, for the hub),
``internal/library/mcp_on.go`` (a Library server given to the agents
ticked for it) and ``internal/library/desktop_managed.go``
(``syncDesktopManaged``) (MIT License, Copyright (c) yetone).

The gateway serves MCP servers of its own (``mcp_serve``): web search,
image recognition, image and video generation, the user's browser,
OpenProgram's tools, and the ones the shared-memory worker adds (memory,
sessions, settings, artifacts). magpie offers each in its Library and
writes it into the agents ticked for it; one that costs what a model
charges, acts as the user in their browser or reads their other
conversations is given only to the agents picked for it (``OptIn``), and
memory, which is there to be shared and costs nothing, to every agent that
can take MCP servers. Here each is given as itself, streamable HTTP at the
gateway's ``/gateway/mcp/openprogram/<name>`` with the agent's own gateway
key in ``Authorization``, under the name ``openprogram-<name>``.

The picks are ``<gateway>/own-mcp.json``, ``{agent id: [server, …]}``, set
with ``PUT /api/harnesses/<agent>/mcp-servers``. Nothing is written into an
agent's config before the user picks it: an agent with no entry is given
none, and :attr:`Offer.opt_in` (magpie's ``OptIn``) only says which a page
offers ticked. Only a server the gateway serves in this process
(``mcp_serve.find``) is given.
Each agent's own module writes them where it reads MCP servers:
:func:`managed_entries` for Claude Desktop's ``managedMcpServers``
(``desktop_managed``), :func:`json_sets` for an ``mcpServers`` object of
JSON (Claude Code's ``~/.claude.json``, Cursor, Gemini CLI) and
:func:`toml_sets` for Codex's ``[mcp_servers.<name>]`` tables.
"""
from __future__ import annotations

import json
import logging
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

_log = logging.getLogger(__name__)
_lock = threading.Lock()

#: What each entry's name starts with, in an agent's config.
PREFIX = "openprogram-"


@dataclass(frozen=True)
class Offer:
    """One of the gateway's own servers as agents are offered it."""

    name: str
    title: str
    description: str
    opt_in: bool = True


#: The servers, in magpie's Library order (``featured``).
OFFERS: tuple[Offer, ...] = (
    Offer("image", "OpenProgram Image",
          "Generate and edit images with the image model OpenProgram draws with, and make short videos with a "
          "video model set up in OpenProgram."),
    Offer("browser", "OpenProgram Browser",
          "Use your own browser: your tabs, signed in to the sites you use. Open pages, click, type, upload, read "
          "and take screenshots."),
    Offer("web-search", "OpenProgram Web Search",
          "Search the web with the search OpenProgram gives its models, and read a page by its URL."),
    Offer("vision", "OpenProgram Image Recognition",
          "Read an image (a file, a URL, a screenshot) with a model enabled in OpenProgram that sees images, for "
          "a model that can't see."),
    Offer("memory", "OpenProgram Memory",
          "Memory shared by every agent: your preferences, rules and what each project needs, kept in "
          "OpenProgram.", opt_in=False),
    Offer("sessions", "OpenProgram Sessions",
          "Search, read, create, manage, stop, and send messages to any agent session on this computer "
          "(OpenProgram, Codex, Claude Code, Antigravity, Cursor, Gemini CLI, DeepSeek Harness, Hermes)."),
    Offer("settings", "OpenProgram Settings",
          "Read how OpenProgram is set up and change an agent's model or a model setting when you ask."),
    Offer("artifacts", "OpenProgram Artifacts", "Publish pages and files the agent made, and read them back."),
    Offer("tools", "OpenProgram Tools",
          "The tools OpenProgram exposes to MCP clients (mcp_server.exposed_tools)."),
    Offer("hub", "OpenProgram MCP Hub",
          "Every MCP server turned on in OpenProgram's MCP page, and OpenProgram Memory, as one server: each tool "
          "named <server>__<tool>."),
)


def offer(name: str) -> Optional[Offer]:
    return next((o for o in OFFERS if o.name == name), None)


def served(name: str) -> bool:
    """Whether the gateway serves the server called ``name`` in this process."""
    from ..mcp import serve as mcp_serve
    try:
        return mcp_serve.find(name) is not None
    except Exception:  # noqa: BLE001 - a server that fails to load isn't served
        _log.debug("MCP server %s not loaded", name, exc_info=True)
        return False


# The picks

def _path() -> Path:
    from ..keys import gateway_dir
    return gateway_dir() / "own-mcp.json"


def _load() -> dict[str, list[str]]:
    try:
        data = json.loads(_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(agent): [str(n) for n in names if isinstance(n, str)]
            for agent, names in data.items() if isinstance(names, list)}


def picked(agent_id: str) -> list[str]:
    """The servers ``agent_id`` is given, in :data:`OFFERS` order: its
    picks, of those served; none before any is picked."""
    names = _load().get(agent_id) or []
    return [o.name for o in OFFERS if o.name in names and served(o.name)]


def pick(agent_id: str, names: list[str]) -> list[str]:
    """Sets the servers ``agent_id`` is given; the picks as kept."""
    kept = [o.name for o in OFFERS if o.name in names]
    with _lock:
        data = _load()
        data[agent_id] = kept
        from openprogram.host._platform.filesystem import write_json_atomic
        write_json_atomic(_path(), data, sort_keys=True, trailing_newline=True)
    return kept


def set_given(agent_id: str, server: str, given: bool) -> None:
    """Change one server without replacing concurrent picks or temporarily unavailable ones."""
    from openprogram.host._platform.filesystem import write_json_atomic
    with _lock:
        data = _load()
        names = set(data.get(agent_id, []))
        if given:
            names.add(server)
        else:
            names.discard(server)
        data[agent_id] = sorted(names)
        write_json_atomic(_path(), data, sort_keys=True, trailing_newline=True)


def copy_legacy_codex_picks() -> None:
    """Seed terminal assignments once, including picks temporarily unavailable in this worker."""
    from openprogram.host._platform.filesystem import write_json_atomic
    with _lock:
        data = _load()
        if "codex" in data and "codex_cli" not in data:
            data["codex_cli"] = list(data["codex"])
            write_json_atomic(_path(), data, sort_keys=True, trailing_newline=True)


def unpick(agent_id: str) -> None:
    """Back to none picked."""
    with _lock:
        data = _load()
        if data.pop(agent_id, None) is not None:
            from openprogram.host._platform.filesystem import write_json_atomic
            write_json_atomic(_path(), data, sort_keys=True, trailing_newline=True)


def rows(agent_id: str) -> list[dict[str, Any]]:
    """The servers as the agent's page lists them: each served one with
    whether it is given."""
    given = set(picked(agent_id))
    return [{"name": o.name, "title": o.title, "description": o.description, "opt_in": o.opt_in,
             "given": o.name in given} for o in OFFERS if served(o.name)]


# As each agent takes them

def entry_name(name: str) -> str:
    return PREFIX + name


def url_of(base: str, name: str, agent_id: str = "") -> str:
    """The server's address on the gateway at ``base`` (``http://127.0.0.1:<port>``):
    the hub's at the agent's own path, ``hub/<agent>`` (mcp_hub.py), so its
    memory calls carry the agent's name."""
    from urllib.parse import quote

    from ..mcp import serve as mcp_serve
    if name == "hub" and agent_id:
        return mcp_serve.address(base, "hub/" + quote(agent_id, safe=""))
    return mcp_serve.address(base, name)


def managed_entries(agent_id: str, base: str, key: str) -> list[dict[str, Any]]:
    """The servers ``agent_id`` is given as entries of Claude Desktop's
    ``managedMcpServers``: ``{name, transport, url, headers}``."""
    return [{"name": entry_name(name), "transport": "http", "url": url_of(base, name, agent_id),
             "headers": {"Authorization": f"Bearer {key}"}} for name in picked(agent_id)]


def json_sets(agent_id: str, base: str, key: str, at: str = "mcpServers") -> tuple[dict[str, Any], tuple[str, ...]]:
    """The servers as an ``mcpServers`` object's entries (Claude Code's and
    the JSON configs like it): the dotted sets and the keys OpenProgram owns
    whole (``Write.sets``, ``Write.owns``)."""
    sets: dict[str, Any] = {}
    for name in picked(agent_id):
        sets[f"{at}.{entry_name(name)}"] = {"type": "http", "url": url_of(base, name, agent_id),
                                            "headers": {"Authorization": f"Bearer {key}"}}
    return sets, tuple(sets)


def toml_sets(agent_id: str, base: str, key: str, at: str = "mcp_servers") -> tuple[dict[str, Any], tuple[str, ...]]:
    """The servers as Codex's ``[mcp_servers.<name>]`` tables (streamable
    HTTP: ``url`` and ``http_headers``)."""
    sets: dict[str, Any] = {}
    for name in picked(agent_id):
        sets[f"{at}.{entry_name(name)}"] = {"url": url_of(base, name, agent_id),
                                            "http_headers": {"Authorization": f"Bearer {key}"}}
    return sets, tuple(sets)


__all__ = ["OFFERS", "Offer", "PREFIX", "entry_name", "json_sets", "managed_entries", "offer", "pick", "picked",
           "rows", "served", "toml_sets", "unpick", "url_of"]
