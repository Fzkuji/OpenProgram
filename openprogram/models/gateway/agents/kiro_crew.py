"""Kiro Crew (``$KIROCREW_HOME/config.json``, default ``~/.kiro/crew``).

After yetone/magpie ``internal/agent/kirocrew.go`` (MIT License, Copyright
(c) yetone). Kiro Crew (kirodotdev/KiroCrew: the KiroCrew.app desktop app,
the ``kirocrew`` CLI, its web dashboard and the Gateway they share) is a
persistent agent that runs each session on a harness: an ACP agent it starts
and talks to. It has no model provider of its own to point at the gateway;
its models are its harness's. So what OpenProgram sets is which harness it
runs: one already connected to OpenProgram, whose own config then sends its
requests to the gateway.

Its settings are one JSON file in its home, ``$KIROCREW_HOME`` (made
absolute; a root, ``/usr``, ``/System`` or ``/etc`` is refused and the
default used) or ``~/.kiro/crew``, the desktop app's too.
``config.local.json`` beside it is merged over it key by key and wins. The
keys::

    {"agent": {"acp_backend": "codex",          // "" is kiro-cli, the default
               "member_acp_backend": "codex"}}  // crew members', default "kas"

``member_acp_backend`` is set only to a harness that can dispatch crew
members. The Gateway reloads the files when they change; a session already
open keeps its harness.

The harnesses offered are the agents OpenProgram wires itself through the
files the harness reads under Crew too: Codex (codex-acp reads ``~/.codex``),
Claude Code (claude-agent-acp runs the user's claude), OpenCode, Pi and
Goose, as far as the registry has them. Not deepseek: Crew runs it as a
profile of its own. Codex, Claude Code and Pi are reached through an npm
adapter Crew doesn't ship; OpenProgram looks for it where Crew does and says
how to install it when it isn't there, and installs nothing.

Connecting keeps the harness Kiro Crew is set to when it is one of these,
and connects that agent too, on the model picked here, when it isn't yet;
disconnecting takes that agent off again only when this connect is what put
it on and the user hasn't disconnected it since (magpie ``kiroCrewUserLeft``:
connected again after, it is theirs and stays on), and puts back the
agent's own OpenProgram settings (its model in OpenProgram's chats, on or
off) as the user had them before (magpie keeps the user's own earlier
disconnect of it). On a harness OpenProgram doesn't wire (KAS, kiro-cli, deepseek) it
picks the first connected one, one whose adapter is here first. A harness
set in ``config.local.json`` is the user's: nothing is written over it.
"""
from __future__ import annotations

import glob
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

from openprogram.host._platform.language import tr

from .base import Agent, App, Field, Wiring, Write, find_tool

BACKEND = "agent.acp_backend"
MEMBER = "agent.member_acp_backend"

APP = App("com.amazon.kiro.crew", ("KiroCrew.app", "Kiro Crew.app"))


@dataclass(frozen=True)
class Harness:
    """One harness OpenProgram can set: Crew's backend id, the registry agent
    that is it, and the adapter Crew runs it through, with the variable naming
    the adapter's path and the npm package it comes in (magpie ``kiroCrewHarness``)."""

    id: str
    agent: str
    name: str
    adapter: str = ""
    env: str = ""
    npm: str = ""
    dispatch: bool = False   # can run crew members (member_acp_backend)


#: The harnesses offered, in the order one is picked by itself.
HARNESSES = (
    Harness("codex", "codex", "Codex", "codex-acp", "CODEX_ACP_BIN", "@agentclientprotocol/codex-acp", True),
    Harness("claude", "claude_code", "Claude Code", "claude-agent-acp", "CLAUDE_AGENT_ACP_BIN",
            "@agentclientprotocol/claude-agent-acp", True),
    Harness("opencode", "opencode", "OpenCode", dispatch=True),
    Harness("pi", "pi", "Pi", "pi-acp", "PI_ACP_BIN", "pi-acp"),
    Harness("goose", "goose", "Goose", dispatch=True),
)

PINNED = ("Kiro Crew's config.local.json sets its harness (agent.acp_backend), and that wins over "
          "config.json, so OpenProgram leaves it alone: set it there to a harness connected to OpenProgram.")
PINNED_ZH = ("Kiro Crew 的 config.local.json 设置了它的 Harness（agent.acp_backend），并且优先于 config.json，因此 OpenProgram 不作更改："
             "请在那里把它设为已连接 OpenProgram 的 Harness。")


def harness_of(backend: Any) -> Optional[Harness]:
    return next((h for h in HARNESSES if h.id == backend), None)


def _unsafe(path: Path) -> bool:
    """A home Kiro Crew refuses (``_is_unsafe_home``): a root, or a folder in
    /usr, /System or /etc (/private/etc, as a Mac resolves it)."""
    if path.parent == path:
        return True
    if sys.platform == "win32":
        return False
    text = str(path)
    return any(text == d or text.startswith(d + "/") for d in ("/usr", "/System", "/etc", "/private/etc"))


def home() -> Path:
    """Kiro Crew's home, as its ``config_dir`` finds it."""
    override = os.environ.get("KIROCREW_HOME")
    if override:
        try:
            path = Path(os.path.realpath(os.path.abspath(os.path.expanduser(override))))
            if not _unsafe(path):
                return path
        except (OSError, ValueError):
            pass
    return Path.home() / ".kiro" / "crew"


def config_path() -> Path:
    return home() / "config.json"


def local_path() -> Path:
    return home() / "config.local.json"


def _read(path: Path) -> dict[str, Any]:
    from ..edit import ConfigText, load
    text = ConfigText.read(path)
    return load("json", text.text, str(path)) if text.exists else {}


def _get(path: Path, key: str) -> tuple[bool, Any]:
    from ..edit import ConfigUnreadable, get_path
    try:
        return get_path(_read(path), key)
    except ConfigUnreadable:
        return False, None


def pinned() -> bool:
    return _get(local_path(), BACKEND)[0]


def backend() -> Any:
    """The harness it runs: config.local.json's, else config.json's."""
    present, value = _get(local_path(), BACKEND)
    return value if present else _get(config_path(), BACKEND)[1]


def _wired_check(agent_id: str) -> bool:
    from .. import stash
    from .engine import owned
    try:
        return stash.entry(agent_id) is not None and owned(agent_id)
    except Exception:  # noqa: BLE001 - an agent the registry lacks, or an unreadable stash
        return False


#: Whether a registry agent is connected to this OpenProgram; a module value for tests.
wired: Callable[[str], bool] = _wired_check


def connected() -> list[Harness]:
    return [h for h in HARNESSES if wired(h.agent)]


def finds(harness: Harness, user_home: Optional[Path] = None, getenv: Callable[[str], Optional[str]] = os.environ.get,
          windows: bool = sys.platform == "win32") -> bool:
    """Whether Crew would find the harness's adapter where it looks for it
    (``acp/launch.py``, ``env.py augmented_path``): the path its variable
    names, PATH, the folders Crew adds to its own, and every node version
    mise, asdf, nvm and fnm keep. A harness with no adapter is its own binary."""
    user_home = user_home or Path.home()
    binary = harness.adapter or harness.agent
    if harness.env:
        named = getenv(harness.env)
        if named and os.path.isfile(named):
            return True
    if find_tool(binary):
        return True
    mise = getenv("MISE_DATA_DIR") or (os.path.join(getenv("XDG_DATA_HOME"), "mise") if getenv("XDG_DATA_HOME")
                                       else str(user_home / ".local" / "share" / "mise"))
    dirs = [str(user_home / ".local" / "bin"), str(user_home / ".npm-packages" / "bin"),
            str(user_home / ".npm-global" / "bin"), os.path.join(mise, "shims"),
            str(user_home / ".volta" / "bin"), str(user_home / ".bun" / "bin")]
    bun = getenv("BUN_INSTALL")
    if bun and os.path.isabs(bun):
        dirs.append(os.path.join(bun, "bin"))
    if windows:
        dirs.append(os.path.join(getenv("APPDATA") or str(user_home / "AppData" / "Roaming"), "npm"))
    else:
        dirs += ["/opt/homebrew/bin", "/usr/local/bin"]
    for pattern in (os.path.join(mise, "installs", "node", "*", "bin"),
                    str(user_home / ".asdf" / "installs" / "nodejs" / "*" / "bin"),
                    os.path.join(getenv("NVM_DIR") or str(user_home / ".nvm"), "versions", "node", "*", "bin"),
                    os.path.join(getenv("FNM_DIR") or str(user_home / ".local" / "share" / "fnm"),
                                 "node-versions", "*", "installation", "bin"),
                    str(user_home / "Library" / "Application Support" / "fnm" / "node-versions" / "*" / "installation" / "bin")):
        dirs += glob.glob(pattern)
    # on Windows npm's shim is the name with .cmd, as Crew's shutil.which finds it
    names = [binary + ".cmd", binary + ".exe", binary + ".bat", binary] if windows else [binary]
    return any(os.path.isfile(os.path.join(folder, name)) for folder in dirs for name in names)


#: Whether a harness's adapter is here; a module value for tests.
has_adapter: Callable[[Harness], bool] = finds


#: The mark in a joined agent's own stash record that Kiro Crew's connect
#: put it on. Disconnecting that agent forgets its record and the mark with
#: it, so a mark gone says the user disconnected it themselves since
#: (magpie ``kiroCrewUserLeft``); a reconnect, a rewire or a reseat keeps it.
JOINED_BY = "joined_by"


def _join(agent_id: str, model: str) -> bool:
    """Connect a registry agent on ``model`` for Kiro Crew; False for one not
    here (magpie ``kiroCrewJoin``)."""
    from .. import stash
    from . import find
    from .engine import connect
    from .lifecycle import options_for
    agent = find(agent_id)
    if agent is None or not agent.installed():
        return False
    connect(agent.id, {"model": model}, options=options_for(agent.id))
    _harness_setting(agent, model)
    stash.update(agent.id, **{JOINED_BY: "kiro_crew"})
    return True


def _still_joined(agent_id: str) -> bool:
    """The agent Kiro Crew's connect put on is still on from that connect:
    the user hasn't disconnected it since."""
    from .. import stash
    try:
        return (stash.entry(agent_id) or {}).get(JOINED_BY) == "kiro_crew"
    except stash.StashUnreadable:
        return False


#: Whether the joined agent is still on from Kiro Crew's connect; a module value for tests.
still_joined: Callable[[str], bool] = _still_joined


def _settings_before(agent_id: str) -> dict[str, Any]:
    """A harness agent's own OpenProgram settings as they are before it is
    joined (its model and whether it runs on the gateway); ``{}`` for an
    agent with none."""
    from . import find
    agent = find(agent_id)
    if agent is None or not agent.harness:
        return {}
    from openprogram.state.settings import setting_value
    try:
        return {"model": setting_value(f"harnesses.{agent.id}.model") or "",
                "terminal": bool(setting_value(f"harnesses.{agent.id}.terminal"))}
    except KeyError:
        return {}


#: What a harness agent's settings were before it was joined; a module value for tests.
settings_before: Callable[[str], dict[str, Any]] = _settings_before


def _harness_setting(agent: Agent, model: str) -> None:
    """A harness agent's OpenProgram settings follow its config (on, or off for ``""``)."""
    if not agent.harness:
        return
    from openprogram.state.settings import set_setting
    if model:
        set_setting(f"harnesses.{agent.id}.model", model)
    set_setting(f"harnesses.{agent.id}.terminal", bool(model))


#: The registry agent connected along with Kiro Crew; module values for tests.
join: Callable[[str, str], bool] = _join


def _leave(agent_id: str, before: dict[str, Any]) -> None:
    """Take the agent connected along with Kiro Crew off again, its own
    OpenProgram settings as they were before (magpie ``kiroCrewLeave``):
    the model the user had there stays theirs, unless they picked another
    since, and it is on or off as it was."""
    from . import find
    from .engine import disconnect
    agent = find(agent_id)
    if agent is None or not wired(agent.id):
        return
    record = _record_of(agent.id)
    disconnect(agent.id)
    # A join recorded before the Codex client split may still own a saved
    # conversation preference. A new desktop join has no such snapshot.
    legacy_codex = agent.id == "codex" and "terminal" in before
    if not agent.harness and not legacy_codex:
        return
    if not before:
        _harness_setting(agent, "")
        return
    from openprogram.state.settings import set_setting, setting_value
    joined_on = str((record.get("values") or {}).get("model") or "")
    if setting_value(f"harnesses.{agent.id}.model") == joined_on and before.get("model") != joined_on:
        set_setting(f"harnesses.{agent.id}.model", before.get("model") or "")
    set_setting(f"harnesses.{agent.id}.terminal", bool(before.get("terminal")))


def _record_of(agent_id: str) -> dict[str, Any]:
    from .. import stash
    try:
        return stash.entry(agent_id) or {}
    except stash.StashUnreadable:
        return {}


leave: Callable[[str, dict[str, Any]], None] = _leave


def _pick(at: Wiring) -> tuple[Harness, dict[str, Any] | None]:
    """The harness to run: the one asked for; else the one Kiro Crew is set
    to when it is one of OpenProgram's, connected now if it isn't yet
    (joined: the agent's own settings before, ``None`` for none joined);
    else the first connected, one whose adapter is here first."""
    from .engine import AgentConfigError
    asked = at.values.get("harness", "")
    if asked:
        harness = harness_of(asked)
        if harness is None or not wired(harness.agent):
            raise AgentConfigError("that harness isn't connected to OpenProgram: connect it first",
                                   zh="该 Harness 没有连接到 OpenProgram：请先连接它")
        return harness, None
    current = harness_of(backend())
    if current is not None:
        if wired(current.agent):
            return current, None
        before = settings_before(current.agent)
        if join(current.agent, at.model):
            return current, before
    ready = connected()
    if not ready:
        raise AgentConfigError("Kiro Crew runs on a harness: connect Codex, Claude Code, OpenCode, Pi or Goose "
                               "to OpenProgram first, then connect Kiro Crew",
                               zh=("Kiro Crew 在 Harness 上运行：请先把 Codex、Claude Code、OpenCode、Pi 或 Goose 连接到 OpenProgram，"
                                   "然后连接 Kiro Crew"))
    return next((h for h in ready if has_adapter(h)), ready[0]), None


def _wire(at: Wiring) -> list[Write]:
    from .engine import AgentConfigError
    if pinned():
        raise AgentConfigError("Kiro Crew's config.local.json sets its harness, and that wins over config.json: "
                               "OpenProgram leaves it alone. Change agent.acp_backend there, or take it out, "
                               "then connect again",
                               zh=("Kiro Crew 的 config.local.json 设置了它的 Harness，并且优先于 config.json：OpenProgram 不作更改。"
                                   "请在那里更改或删除 agent.acp_backend，然后重新连接"))
    # a config.json that can't be written is said before a harness is
    # joined for it (magpie takes a joined harness off again then)
    _read(config_path())
    harness, before = _pick(at)
    if before is not None:
        at.record["joined"] = harness.agent
        at.record["joined_before"] = before
    sets: dict[str, Any] = {BACKEND: harness.id}
    if harness.dispatch:
        sets[MEMBER] = harness.id
    return [Write(config_path(), "json", sets=sets)]


def _on_route(_folder: Path, connected_now: bool, record: dict[str, Any]) -> None:
    """Disconnected: the agent this connect put on goes off again, unless
    the user has disconnected it themselves since, which makes it theirs."""
    joined = record.get("joined")
    if not connected_now and isinstance(joined, str) and joined and still_joined(joined):
        leave(joined, dict(record.get("joined_before") or {}))


def _joined_now() -> str:
    """The agent Kiro Crew's connect put on, while it is still on from it."""
    from .. import stash
    try:
        joined = (stash.entry("kiro_crew") or {}).get("joined")
    except stash.StashUnreadable:
        return ""
    return joined if isinstance(joined, str) and joined and still_joined(joined) else ""


def _on() -> Optional[Harness]:
    """The harness it runs while OpenProgram set it and that harness is connected."""
    from .. import stash
    try:
        if stash.entry("kiro_crew") is None:
            return None
    except stash.StashUnreadable:
        return None
    harness = harness_of(backend())
    return harness if harness is not None and wired(harness.agent) else None


def _notice() -> str:
    harness = _on()
    if harness is None:
        return tr(PINNED, PINNED_ZH) if pinned() else ""
    notes = [tr("Kiro Crew takes the new harness for new sessions; sessions already open keep theirs.",
                "Kiro Crew 的新对话使用新的 Harness；已打开的对话仍使用原来的 Harness。")]
    if _joined_now() == harness.agent:
        notes.append(tr(f"Kiro Crew runs on {harness.name}, so OpenProgram connected {harness.name} too; "
                        "turning Kiro Crew off disconnects it again.",
                        f"Kiro Crew 在 {harness.name} 上运行，因此 OpenProgram 也连接了 {harness.name}；停用 Kiro Crew 时会一并断开。"))
    if harness.adapter and not has_adapter(harness):
        notes.append(tr(f"Kiro Crew runs {harness.name} through {harness.adapter}, which OpenProgram didn't find here: "
                        f"install it with npm i -g {harness.npm}, then start a new session.",
                        f"Kiro Crew 通过 {harness.adapter} 运行 {harness.name}，但 OpenProgram 在这里没有找到它："
                        f"请运行 npm i -g {harness.npm} 安装，然后开始新对话。"))
    return " ".join(notes)


def _detect() -> bool:
    """Its app, or its command where its installer puts it; never ~/.kiro
    alone, which is Kiro's and kiro-cli's."""
    from .desktop_apps import installed
    user = Path.home()
    venv = user / ".kirocrew-app" / ".venv"
    return installed(APP) or (venv / "bin" / "kirocrew").is_file() or (
        sys.platform == "win32" and (venv / "Scripts" / "kirocrew.exe").is_file())


def _harness_options() -> list[tuple[str, str]]:
    return [(h.id, h.name if not h.adapter or has_adapter(h) else f"{h.name} (npm i -g {h.npm})")
            for h in connected()]


def agent() -> Agent:
    return Agent(
        id="kiro_crew", name="Kiro Crew", icon="kirocrew", aliases=("kirocrew", "kiro-crew", "crew"),
        kind="app", protocol="openai-responses", bin="kirocrew", path=config_path,
        fields=[Field("model", "Model"),
                Field("harness", "Harness", quiet=True, options=_harness_options)],
        wire=_wire, on_route=_on_route, notice=_notice, notice_off=_notice, detect=_detect, before_copy=True,
    )
