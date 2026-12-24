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
by a short id: ``{"name", "command", "args", "env_names"}``, the fields other ACP clients
ask for; the values of its environment variables are with the credentials
(``variables.py``). Such an agent's harness id is ``acp-<id>`` and its provider
``acp-<id>-harness``; the web client derives one from the other by that form. A new name
keeps the id, so the conversations that run in the agent stay with it.
"""
from __future__ import annotations

import logging
import os
import re
import shlex
import threading
from dataclasses import dataclass, field
from typing import Any, Optional

_log = logging.getLogger(__name__)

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
    env: tuple[tuple[str, str], ...] = field(default=(), repr=False)
    #: Variables the person named whose value is not on this computer (a restored backup has none).
    missing_env: tuple[str, ...] = ()
    #: What the person does to sign in, for a turn the agent refuses with ``auth_required``.
    sign_in: str = "Sign in with the agent's own command"
    #: That command alone, and what to enter once it runs.
    sign_in_command: str = ""
    sign_in_then: str = ""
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
        sign_in="Run `grok login` in a terminal",
        sign_in_command="grok login", auth_methods=(("xai.api_key", "XAI_API_KEY"), ("cached_token", "")),
        aliases=("grok build", "grok-build", "grok cli"),
        install="Install Grok Build (`grok`, https://x.ai/cli) and run `grok login` once before delegating to it.",
    ),
    AcpAgent(
        "opencode", "OpenCode", "opencode", ("acp",), sign_in="Run `opencode auth login` in a terminal",
        sign_in_command="opencode auth login",
        aliases=("open code", "opencode cli"),
        install="Install OpenCode (`opencode`, https://opencode.ai) before delegating to it.",
    ),
    AcpAgent(
        "pi", "Pi", "pi-acp", sign_in="Run `pi` in a terminal and enter `/login`",
        sign_in_command="pi", sign_in_then="/login",
        aliases=("pi agent", "pi-acp", "pi coding agent"), has_version=False,
        install="Install Pi (`pi`) and its ACP adapter (`npm install -g pi-acp`) before delegating to it.",
    ),
    AcpAgent(
        "goose", "Goose", "goose", ("acp",), sign_in="Run `goose configure` in a terminal",
        sign_in_command="goose configure",
        aliases=("goose cli",),
        install="Install Goose (`goose`) and run `goose configure` once before delegating to it.",
    ),
    AcpAgent(
        "copilot", "GitHub Copilot CLI", "copilot", ("--acp",), sign_in="Run `copilot login` in a terminal",
        sign_in_command="copilot login",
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


def command_text(argv: list[str]) -> str:
    """``argv`` as it is typed in a terminal."""
    if os.name != "nt":
        import shlex
        return shlex.join(argv)
    import subprocess
    typed = subprocess.list2cmdline(argv)
    return f"& {typed}" if typed.startswith('"') else typed  # PowerShell runs a quoted path with &


def entered_command(agent: AcpAgent) -> str:
    """The agent's command as it is typed into a form: :func:`split_command` reads it back."""
    def quoted(word: str) -> str:
        if word and not re.search(r"""[\s"']""", word):
            return word
        mark = "'" if '"' in word else '"'
        return f"{mark}{word}{mark}"
    return " ".join(quoted(word) for word in (agent.command, *agent.args))


def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.casefold()).strip("-")[:40].strip("-")


def _names(entry: dict) -> list[str]:
    names = entry.get("env_names")
    return [name for name in names if isinstance(name, str)] if isinstance(names, list) else []


def _agent(slug: str, entry: Any) -> Optional[AcpAgent]:
    """The agent of one config entry, or None for one that names no command."""
    if not isinstance(entry, dict) or _slug(str(slug)) != slug:
        return None
    command = entry.get("command")
    if not isinstance(command, str) or not command.strip():
        return None
    from openprogram.runtime.harnesses.acp import variables
    args = entry.get("args") if isinstance(entry.get("args"), list) else []
    names = _names(entry)
    kept = variables.read(slug) if names else {}
    # Written into the config by an earlier version, or by hand, and not moved yet.
    written = entry.get("env") if isinstance(entry.get("env"), dict) else {}
    env = {**{name: kept[name] for name in names if name in kept}, **{str(k): str(v) for k, v in written.items()}}
    return AcpAgent(
        CUSTOM_PREFIX + slug, str(entry.get("name") or slug), command.strip(), tuple(str(a) for a in args),
        tuple(env.items()), tuple(name for name in names if name not in env), has_version=False,
    )


def _entries(config: Any) -> dict:
    section = config.get(_CONFIG[0]) if isinstance(config, dict) else None
    entries = section.get(_CONFIG[1]) if isinstance(section, dict) else None
    return entries if isinstance(entries, dict) else {}


def _stored() -> dict:
    """The entries of the config, by id."""
    from openprogram.state.user.config import read_config_value
    return _entries({_CONFIG[0]: read_config_value(_CONFIG[0])})


def _move_values() -> None:
    """Move the variables' values out of the config into the credential store. An entry whose
    values cannot be written stays as it is and is used from there."""
    from openprogram.runtime.harnesses.acp import variables
    from openprogram.state.user.config import update_config

    def move(config: dict) -> None:
        for slug, entry in _entries(config).items():
            env = entry.get("env") if isinstance(entry, dict) and _slug(str(slug)) == slug else None
            if isinstance(env, dict):
                values = {**variables.read(slug), **{str(k): str(v) for k, v in env.items()}}
                if values:
                    variables.write(slug, values)
                    entry["env_names"] = list(values)
                del entry["env"]

    update_config(move)
    update_config(lambda _config: None)  # the file kept from before the last write has no value either


def custom_agents() -> dict[str, AcpAgent]:
    """The agents the person added, by harness id."""
    entries = _stored()
    if any(isinstance(entry, dict) and isinstance(entry.get("env"), dict) for entry in entries.values()):
        try:
            _move_values()
            entries = _stored()
        except Exception:  # noqa: BLE001 - the agent still runs from the config; moved at the next reading
            _log.warning("the variables of added agents were not moved to the credential store", exc_info=True)
    found = (_agent(str(slug), entry) for slug, entry in entries.items())
    return {agent.id: agent for agent in found if agent is not None}


def find(agent_id: str) -> Optional[AcpAgent]:
    return BUILT_IN.get(agent_id) or (custom_agents().get(agent_id) if agent_id.startswith(CUSTOM_PREFIX) else None)


#: Agents with an engine of their own here that run on another machine as any ACP agent does.
ON_MACHINES: dict[str, AcpAgent] = {agent.id: agent for agent in (
    AcpAgent("gemini-cli", "Gemini CLI", "gemini", ("--acp",), sign_in="Run `gemini` in a terminal",
             sign_in_command="gemini"),
    AcpAgent("hermes", "Hermes", "hermes", ("acp",), sign_in="Run `hermes setup` in a terminal",
             sign_in_command="hermes setup"),
)}


def on_machine(agent_id: str) -> Optional[AcpAgent]:
    """:func:`find`, for an agent that runs on another machine (``harnesses.machine``)."""
    return ON_MACHINES.get(agent_id) or find(agent_id)


def _checked(name: Any, command: Any, env: Any, kept: dict[str, str]) -> tuple[dict, dict[str, str]]:
    """What a form sends, as the config entry and the variables' values. ``env`` maps each name
    to its value; ``None`` for one whose value in ``kept`` stays."""
    name = " ".join(name.split()) if isinstance(name, str) else ""
    if not name or len(name) > 60:
        raise AcpAgentError("bad_name")
    argv = split_command(command) if isinstance(command, str) else []
    if not argv or not argv[0]:
        raise AcpAgentError("bad_command")
    env = env if env is not None else {}
    if not isinstance(env, dict) or not all(
            isinstance(k, str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_()]*", k)
            and (v is None or isinstance(v, str) and "\0" not in v) for k, v in env.items()):
        raise AcpAgentError("bad_env")
    if any(value is None and key not in kept for key, value in env.items()):
        raise AcpAgentError("no_value")
    values = {key: kept[key] if value is None else value for key, value in env.items()}
    return ({"name": name, "command": argv[0], "args": argv[1:], **({"env_names": list(values)} if values else {})},
            values)


def _keep(slug: str, entry: dict, values: dict[str, str]) -> AcpAgent:
    from openprogram.runtime.harnesses.acp import variables
    from openprogram.state.user.config import update_config

    def keep(config: dict) -> None:
        section = config.get(_CONFIG[0])
        if not isinstance(section, dict):
            section = config[_CONFIG[0]] = {}
        entries = section.get(_CONFIG[1])
        if not isinstance(entries, dict):
            entries = section[_CONFIG[1]] = {}
        entries[slug] = entry

    variables.write(slug, values)  # first: an entry never names a value that was not kept
    update_config(keep)
    sync()
    agent = _agent(slug, entry)
    assert agent is not None
    return agent


def _named(name: str, but: str = "") -> bool:
    """Whether another agent, one of the known ones included, already has this name."""
    taken = [agent.label for agent in BUILT_IN.values()]
    taken += [agent.label for agent in custom_agents().values() if agent.id != but]
    return name.casefold() in (label.casefold() for label in taken)


def add(name: Any, command: Any, env: Any = None) -> AcpAgent:
    """Keep an agent under ``name``, started with ``command`` as typed. A name in use is refused."""
    entry, values = _checked(name, command, env, {})
    if _named(entry["name"]):
        raise AcpAgentError("name_taken")
    import hashlib
    # A name with no Latin letter or digit keeps an id of its own.
    base = _slug(entry["name"]) or hashlib.sha256(entry["name"].encode("utf-8")).hexdigest()[:8]
    base = base[:36].strip("-")  # the number below stays within an id's length
    taken, slug, number = _stored(), base, 1
    while slug in taken:
        number += 1
        slug = f"{base}-{number}"
    return _keep(slug, entry, values)


def update(agent_id: str, name: Any, command: Any, env: Any = None) -> Optional[AcpAgent]:
    """Change an added agent, its id kept; ``None`` when there is none. A variable sent with the
    value ``None`` keeps its value, one not sent is dropped."""
    from openprogram.runtime.harnesses.acp import variables
    agent = custom_agents().get(agent_id)
    if agent is None:
        return None
    slug = agent_id[len(CUSTOM_PREFIX):]
    entry, values = _checked(name, command, env, variables.read(slug))
    if _named(entry["name"], agent_id):
        raise AcpAgentError("name_taken")
    if (agent.command, agent.args) != (entry["command"], tuple(entry["args"])):
        from openprogram.runtime.harnesses.acp import client
        client.forget_kept(agent_id)  # it was read from another program
    return _keep(slug, entry, values)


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
    if removed:
        from openprogram.runtime.harnesses.acp import client, variables
        variables.remove(agent_id[len(CUSTOM_PREFIX):])
        client.forget_kept(agent_id)
    sync()
    return bool(removed)


def named(ref: str) -> Optional[AcpAgent]:
    """The agent ``ref`` names, in any case: its id, name, another name it has, or its provider.
    Agents the person added are also found by their id without ``acp-``."""
    folded = " ".join((ref or "").split()).casefold()
    if not folded:
        return None
    for agent in BUILT_IN.values():
        if folded in (agent.id, agent.label.casefold(), agent.provider, *agent.aliases):
            return agent
    for agent in custom_agents().values():
        if folded in (agent.id, agent.id[len(CUSTOM_PREFIX):], agent.label.casefold(), agent.provider):
            return agent
    return None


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
