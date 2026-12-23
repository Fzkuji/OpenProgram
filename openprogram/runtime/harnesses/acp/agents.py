"""The agents the general ACP engine runs: five known ones, and those the person adds.

An entry is the command that starts an agent's ACP server on stdio, as the
agent's own documentation and the ACP registry
(https://cdn.agentclientprotocol.com/registry/v1/latest/registry.json) give it:

* Grok Build: ``grok agent stdio`` (docs.grok.com/build/cli/reference). Cursor's CLI
  is merged into it; ``cursor-agent`` installs keep their own ``cursor`` harness.
* OpenCode: ``opencode acp`` (opencode.ai/docs/acp).
* Pi: ``pi-acp``, the adapter the registry lists, which runs ``pi --mode rpc``
  (github.com/svkozak/pi-acp). Pi has no ACP server of its own.
* Goose: ``goose acp`` (goose-docs.ai/docs/guides/acp-clients).
* GitHub Copilot CLI: ``copilot --acp`` (docs.github.com, copilot-cli-reference/acp-server).

The person's own entries are kept under ``harnesses.acp_agents`` in the config, keyed
by a short id: ``{"name", "command", "args", "env"}``, the fields other ACP clients
ask for. Such an agent's harness id is ``acp-<id>`` and its provider ``acp-<id>-harness``;
the web client derives one from the other by that form.
"""
from __future__ import annotations

import os
import re
import shlex
import threading
from dataclasses import dataclass
from typing import Any, Optional

#: The start of the harness id of an agent the person added.
CUSTOM_PREFIX = "acp-"
#: Where the person's entries are in the config: ``harnesses.acp_agents``.
_CONFIG = ("harnesses", "acp_agents")


@dataclass(frozen=True)
class AcpAgent:
    id: str
    label: str
    command: str
    args: tuple[str, ...] = ()
    env: tuple[tuple[str, str], ...] = ()
    #: What the person does to sign in, for a turn the agent refuses with ``auth_required``.
    sign_in: str = "Sign in with the agent's own command"
    #: Sign-ins the agent wants chosen with ``authenticate`` before a session, in order, each with
    #: the environment variable it reads ("" for one the agent saved). None opens a browser.
    auth_methods: tuple[tuple[str, str], ...] = ()
    #: Other names the ``agent`` tool takes for it.
    aliases: tuple[str, ...] = ()
    install: str = ""
    #: Its command prints a version for ``--version``.
    has_version: bool = True

    @property
    def provider(self) -> str:
        return f"{self.id}-harness"

    @property
    def custom(self) -> bool:
        return self.id.startswith(CUSTOM_PREFIX)


BUILT_IN: dict[str, AcpAgent] = {agent.id: agent for agent in (
    AcpAgent(
        "grok", "Grok Build", "grok", ("agent", "stdio"),
        sign_in="Run `grok login` in a terminal", auth_methods=(("xai.api_key", "XAI_API_KEY"), ("cached_token", "")),
        aliases=("grok build", "grok-build", "grok cli"),
        install="Install Grok Build (`grok`, https://x.ai/cli) and run `grok login` once before delegating to it.",
    ),
    AcpAgent(
        "opencode", "OpenCode", "opencode", ("acp",), sign_in="Run `opencode auth login` in a terminal",
        aliases=("open code", "opencode cli"),
        install="Install OpenCode (`opencode`, https://opencode.ai) before delegating to it.",
    ),
    AcpAgent(
        "pi", "Pi", "pi-acp", sign_in="Run `pi` in a terminal and enter `/login`",
        aliases=("pi agent", "pi-acp", "pi coding agent"), has_version=False,
        install="Install Pi (`pi`) and its ACP adapter (`npm install -g pi-acp`) before delegating to it.",
    ),
    AcpAgent(
        "goose", "Goose", "goose", ("acp",), sign_in="Run `goose configure` in a terminal",
        aliases=("goose cli",),
        install="Install Goose (`goose`) and run `goose configure` once before delegating to it.",
    ),
    AcpAgent(
        "copilot", "GitHub Copilot CLI", "copilot", ("--acp",), sign_in="Run `copilot login` in a terminal",
        aliases=("github copilot", "github-copilot", "copilot cli", "github copilot cli"),
        install="Install GitHub Copilot CLI (`npm install -g @github/copilot`) and run `copilot login` once "
                "before delegating to it.",
    ),
)}


# -- the person's own entries -------------------------------------------------

class AcpAgentError(ValueError):
    """An entry that cannot be kept; ``code`` says why."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def split_command(text: str) -> list[str]:
    """A typed command as its argv: quotes group words and a backslash is a character, as in a
    Windows path. Raises :class:`AcpAgentError` for an open quote."""
    lexer = shlex.shlex(text, posix=True, punctuation_chars=False)
    lexer.whitespace_split = True
    lexer.escape = ""
    lexer.commenters = ""
    try:
        return list(lexer)
    except ValueError as exc:
        raise AcpAgentError("bad_command") from exc


def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.casefold()).strip("-")[:40].strip("-")


def _agent(slug: str, entry: Any) -> Optional[AcpAgent]:
    """The agent of one config entry, or None for one that names no command."""
    if not isinstance(entry, dict) or _slug(str(slug)) != slug:
        return None
    command = entry.get("command")
    if not isinstance(command, str) or not command.strip():
        return None
    args = entry.get("args") if isinstance(entry.get("args"), list) else []
    env = entry.get("env") if isinstance(entry.get("env"), dict) else {}
    return AcpAgent(
        CUSTOM_PREFIX + slug, str(entry.get("name") or slug), command.strip(), tuple(str(a) for a in args),
        tuple((str(k), str(v)) for k, v in env.items()), has_version=False,
    )


def custom_agents() -> dict[str, AcpAgent]:
    """The agents the person added, by harness id."""
    from openprogram.state.user.config import read_config_value
    section = read_config_value(_CONFIG[0])
    entries = section.get(_CONFIG[1]) if isinstance(section, dict) else None
    if not isinstance(entries, dict):
        return {}
    found = (_agent(str(slug), entry) for slug, entry in entries.items())
    return {agent.id: agent for agent in found if agent is not None}


def find(agent_id: str) -> Optional[AcpAgent]:
    return BUILT_IN.get(agent_id) or (custom_agents().get(agent_id) if agent_id.startswith(CUSTOM_PREFIX) else None)


def add(name: Any, command: Any, env: Any = None) -> AcpAgent:
    """Keep an agent under ``name``, started with ``command`` as typed; the same name replaces it."""
    name = " ".join(name.split()) if isinstance(name, str) else ""
    slug = _slug(name)
    if not name or len(name) > 60:
        raise AcpAgentError("bad_name")
    if not slug:
        # A name with no Latin letter or digit keeps an id of its own.
        import hashlib
        slug = hashlib.sha256(name.encode("utf-8")).hexdigest()[:8]
    argv = split_command(command) if isinstance(command, str) else []
    if not argv or not argv[0]:
        raise AcpAgentError("bad_command")
    env = env if env is not None else {}
    if not isinstance(env, dict) or not all(
            isinstance(k, str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_()]*", k) and isinstance(v, str)
            and "\0" not in v for k, v in env.items()):
        raise AcpAgentError("bad_env")
    entry = {"name": name, "command": argv[0], "args": argv[1:], **({"env": env} if env else {})}

    def keep(config: dict) -> None:
        section = config.get(_CONFIG[0])
        if not isinstance(section, dict):
            section = config[_CONFIG[0]] = {}
        entries = section.get(_CONFIG[1])
        if not isinstance(entries, dict):
            entries = section[_CONFIG[1]] = {}
        entries[slug] = entry

    from openprogram.state.user.config import update_config
    update_config(keep)
    sync()
    agent = _agent(slug, entry)
    assert agent is not None
    return agent


def remove(agent_id: str) -> bool:
    """Forget an agent the person added; its own files and sessions stay."""
    if not agent_id.startswith(CUSTOM_PREFIX):
        return False
    removed: list[bool] = []

    def drop(config: dict) -> None:
        section = config.get(_CONFIG[0])
        entries = section.get(_CONFIG[1]) if isinstance(section, dict) else None
        if isinstance(entries, dict) and entries.pop(agent_id[len(CUSTOM_PREFIX):], None) is not None:
            removed.append(True)

    from openprogram.state.user.config import update_config
    update_config(drop)
    sync()
    return bool(removed)


# -- registration -------------------------------------------------------------

_sync_lock = threading.Lock()
_registered: dict[str, AcpAgent] = {}


def sync() -> None:
    """Register the person's agents as the config has them now, beside the built-in harnesses."""
    from openprogram.runtime import harnesses
    from openprogram.runtime.harnesses import capabilities, models
    from openprogram.runtime.harnesses.acp import client

    with _sync_lock:
        now = custom_agents()
        for agent_id, agent in list(_registered.items()):
            if now.get(agent_id) != agent:
                del _registered[agent_id]
                capabilities.ENGINES.pop(agent.provider, None)
                harnesses.HARNESS_IDS.pop(agent.provider, None)
                harnesses._loaded.pop(agent.provider, None)
                models.unregister(agent_id)
                client.forget(agent_id)
        for agent_id, agent in now.items():
            if agent_id not in _registered:
                _registered[agent_id] = agent
                capabilities.ENGINES[agent.provider] = capabilities.acp_engine(agent_id)
                harnesses.HARNESS_IDS[agent.provider] = agent_id
                models.register(agent_id)


def binary_variable(agent: AcpAgent) -> str:
    """The environment variable that names an agent's program (``GROK_ACP_BINARY``)."""
    return re.sub(r"\W", "_", agent.id).upper() + "_ACP_BINARY"


def on_path(name: str, folders: list[str], refused=None) -> Optional[str]:
    """``name`` in the first of ``folders`` that has it; ``refused`` tells a program of the same
    name that is not the agent. Each folder is searched by its full path, so a program in the
    current directory is never taken."""
    import shutil
    for folder in folders:
        if folder and os.path.isabs(folder):
            found = shutil.which(os.path.join(folder, name))
            if found and not (refused is not None and refused(found)):
                return found
    return None
