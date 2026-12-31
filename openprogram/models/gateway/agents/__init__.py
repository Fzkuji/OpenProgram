"""The outside agents OpenProgram's gateway can be written into: one registry.

After yetone/magpie ``internal/agent`` (MIT License, Copyright (c) yetone),
whose agents OpenProgram integrates the way magpie does. Each agent is one
module here returning an :class:`Agent` (``base.py``): what it is, where its
config lives, what connecting writes. The engine (``engine.py``) connects,
syncs, reports drift and disconnects every agent alike; ``lifecycle.py``
keeps connected agents in step with the providers and the Worker's port,
and puts them back as OpenProgram quits when asked; ``running.py`` finds an
app running on old settings and restarts it, on macOS and Windows;
``desktop_apps.py`` finds an agent's desktop app on macOS, Windows and
Linux.

  base.py         Agent, Field, Write, Wiring, App; detection helpers
  engine.py       connect / sync / disconnect / status / drift
  lifecycle.py    catalog sync, reseat off removed models, rewire on a new port
  running.py      running processes, an app behind its config, its restart
  winproc.py      Windows' processes and windows: list, close, end, launch
  desktop_apps.py an agent's desktop app installed here, and its version
  marks.py        a disconnect's mark, and the agents a quit put back
  user_folders.py the user's Downloads, Desktop and Documents folders
  wsl.py          WSL distros on Windows: which run, their paths and the links
                  among them, a command in one
  wsl_net.py      WSL's networking: where a distro reaches Windows, the WSL via
                  past a firewall
  claude_code_wsl.py  Claude Code in a WSL distro
  local_api.py    a running app's own HTTP API, on loopback or a Unix socket
  shellfn.py      a function in the user's shell profiles that starts an agent
  codex.py        Codex CLI and app
  claude_code.py  Claude Code, and a row per other config folder of it
  claude_desktop.py  Claude Desktop
  antigravity.py  the Antigravity app
  dsh.py          DeepSeek Harness
  model_rows.py   the enabled models as the provider-table agents list them
  context_cap.py  the longest context window any agent is told of a model
  remote_picks.py the models another OpenProgram's agents are on, told and followed
  desktop_managed.py  OpenProgram's MCP servers in Claude Desktop's gateway profile
  desktop_badge.py    the isolated Claude Desktop's launcher icon with OpenProgram's badge

To add an agent, write a module with ``agent() -> Agent`` and list it in
:data:`MODULES`; nothing else names agents. A module may also have
``extra_agents() -> list[Agent]``: rows of their own found on this computer
(Claude Code's other config folders, and an agent in each WSL distro that has it).
"""
from __future__ import annotations

import importlib
from typing import Optional

from .base import Agent, App, Field, Wiring, Write

#: The agent modules, in display order.
MODULES = (
    "codex",
    "codex_cli",
    "claude_code",
    "claude_desktop",
    "dsh",
    "antigravity",
)

__all__ = ["Agent", "App", "Field", "Wiring", "Write", "MODULES", "all_agents", "find", "detected", "agent_of_ua"]


def all_agents() -> list[Agent]:
    """Every agent OpenProgram knows, in display order (magpie ``All``)."""
    _install_marks()
    found = []
    for name in MODULES:
        module = importlib.import_module(f"{__name__}.{name}")
        found.append(module.agent())
        # rows of their own beside the main one (magpie's nested rows:
        # Claude Code's other config folders, claude_dirs.go)
        extra = getattr(module, "extra_agents", None)
        if extra is not None:
            found.extend(extra())
    return found


def find(query: str, agents: Optional[list[Agent]] = None) -> Optional[Agent]:
    """An agent by id, alias, or unique prefix of its id or name (magpie ``Find``)."""
    query = (query or "").strip().lower()
    if not query:
        return None
    agents = agents if agents is not None else all_agents()
    prefix = []
    for agent in agents:
        if agent.id.lower() == query or query in agent.aliases:
            return agent
        if agent.id.startswith(query) or agent.name.lower().startswith(query):
            prefix.append(agent)
    return prefix[0] if len(prefix) == 1 else None


def detected(agents: Optional[list[Agent]] = None) -> list[Agent]:
    """The agents that seem to be on this computer (magpie ``Detected``)."""
    return [agent for agent in (agents if agents is not None else all_agents()) if agent.installed()]


def agent_of_ua(user_agent: str, agents: Optional[list[Agent]] = None) -> Optional[str]:
    """The agent a User-Agent names: its product name an id or alias first,
    then a known prefix (magpie ``usage.AgentOf``)."""
    text = (user_agent or "").strip()
    name = text.split("/", 1)[0].split(" ", 1)[0].lower()
    if not name:
        return None
    agents = agents if agents is not None else all_agents()
    for agent in agents:
        if name == agent.id or name in agent.aliases:
            return agent.id
    for agent in agents:
        if any(name.startswith(prefix) for prefix in agent.ua):
            return agent.id
    if name in LIBRARIES:
        return _agent_after(text, agents)
    return None


#: HTTP libraries, runtimes and the vendors' SDKs, which an app calls a model
#: with (magpie ``usage.libraries``): such a User-Agent may name its app after it.
LIBRARIES = frozenset({
    "curl", "wget", "httpie", "postmanruntime", "insomnia",
    "bun", "node", "deno", "node-fetch", "undici", "axios", "got", "ky",
    "python", "python-httpx", "httpx", "python-requests", "requests", "python-urllib", "urllib3", "aiohttp",
    "go-http-client", "go-resty", "resty", "okhttp", "java", "java-http-client", "apache-httpclient",
    "reactor-netty", "ruby", "faraday", "rest-client", "guzzlehttp", "dart", "reqwest", "libcurl",
    "openai", "asyncopenai", "anthropic", "asyncanthropic", "ai-sdk", "google-genai-sdk",
})


def _agent_after(user_agent: str, agents: list[Agent]) -> Optional[str]:
    """The agent a library's User-Agent names after its first product, among
    the products (not the comments) it goes on to list: DeepSeek Harness's
    Gemini route goes out as ``google-genai-sdk/2.32.0 gl-node/v25.8.2,
    deepseek-harness/0.2.2-rc.5 (+https://…)`` (magpie ``agentAfter``)."""
    plain, depth = [], 0
    for char in user_agent:
        if char == "(":
            depth += 1
        elif char == ")" and depth:
            depth -= 1
        elif not depth:
            plain.append(char)
    words = [w for w in "".join(plain).replace(",", " ").split() if w]
    for word in words[1:]:
        name = word.split("/", 1)[0].lower()
        if not name or name in LIBRARIES:
            continue
        for agent in agents:
            if name == agent.id or name in agent.aliases or any(name.startswith(p) for p in agent.ua):
                return agent.id
    return None


def _install_marks() -> None:
    from ..edit import mark
    if mark.note is None:
        from .lifecycle import line_note
        mark.note = line_note
