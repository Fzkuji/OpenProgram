"""Orca (orca.dev, stablyai/orca): on OpenProgram through the Codex and Claude Code it runs.

After yetone/magpie ``internal/agent/orca.go`` and ``along.go`` (MIT
License, Copyright (c) yetone). Orca is a desktop app that runs agents in
parallel worktrees. It keeps no provider of its own: its chat runs the
user's own Codex and Claude Code CLIs, each on that CLI's own settings
(Codex's managed homes mirror ``~/.codex/config.toml``, model providers
kept; a Claude profile has ``~/.claude/settings.json`` synced in). Its own
settings are a SQLite profile store that is the app's alone. So Orca is on
OpenProgram exactly when the Codex and Claude Code it runs are (``along.py``):
connecting it connects those of them installed here and not on OpenProgram
yet, and turning it off takes off again the ones it connected. One the user
connected themselves is theirs and stays on: with none OpenProgram connected
along with Orca, turning Orca off is refused and says to disconnect them
(:func:`along.follows`). One the user disconnects and connects again on its
own row is theirs from then on: the mark of Orca's connect goes with its
record (:data:`MARK`).

An engine Orca connects goes on the model it is on now where the gateway
serves that model, else the first enabled model of its own vendor (GPT for
Codex, Claude for Claude Code), else the first enabled one. Its Codex
sessions say ``clientInfo`` ``orca_desktop``, which Codex sends as its
User-Agent's product: those requests are Orca's. Orca is found by its
Electron userData folder or its app (``Orca.app``, ``Orca.exe`` under
``%LOCALAPPDATA%\\Programs\\orca``, ``/opt/Orca/orca-ide``), never by an
``orca`` command or ``~/.orca`` alone, which GNOME's screen reader has.
"""
from __future__ import annotations

import importlib
import os
import sys
from pathlib import Path
from typing import Any, Callable, Optional

from openprogram.host._platform.language import tr

from . import along
from .base import Agent, App, Live, Wiring, app_bundles

ID = "orca"
NAME = "Orca"
#: The registry agents Orca's chat runs, in order.
ENGINES = ("codex", "claude_code")
#: The key in an engine's stash record saying Orca's connect put it on.
MARK = "joined_by"
APP = App(bundle_id="com.stablyai.orca", names=("Orca.app",), win="orca/Orca.exe",
          guid="2b325ec9-0ed1-575f-ad70-e08307aee879", linux_dirs=("/opt/Orca",), linux_exe="orca-ide",
          linux_name="Orca", linux_scheme="orca")

NOTICE = "Orca's new sessions run on OpenProgram; sessions already open keep what they had."
NOTICE_ZH = "Orca 的新对话使用 OpenProgram；已打开的对话保持原来的设置。"
NO_ENGINE = "Orca runs Codex and Claude Code: install either one, then connect Orca"
NO_ENGINE_ZH = "Orca 运行 Codex 和 Claude Code：请安装其中一个，然后连接 Orca"
NO_MODEL = "add a model to OpenProgram first, then connect Orca"
NO_MODEL_ZH = "请先在 OpenProgram 中添加模型，然后连接 Orca"

#: The system Orca's folders are looked for on (``darwin``, ``windows``,
#: ``linux``); ``None`` is this one. Tests stand in another.
OS: Optional[str] = None


def _os() -> str:
    if OS:
        return OS
    if sys.platform == "darwin":
        return "darwin"
    return "windows" if sys.platform == "win32" else "linux"


def _env_abs(name: str) -> str:
    value = (os.environ.get(name) or "").strip()
    return value if value and os.path.isabs(value) else ""


def data_dir() -> Path:
    """Orca's Electron userData folder: its productName, Orca, under the
    system's app data folder."""
    user, goos = Path.home(), _os()
    if goos == "darwin":
        return user / "Library" / "Application Support" / "Orca"
    if goos == "windows":
        return Path(_env_abs("APPDATA") or user / "AppData" / "Roaming") / "Orca"
    return Path(_env_abs("XDG_CONFIG_HOME") or user / ".config") / "Orca"


def _app_paths() -> list[Path]:
    """Where Orca's app is installed on this system."""
    goos = _os()
    if goos == "windows":
        roots = [_env_abs("LOCALAPPDATA") and Path(_env_abs("LOCALAPPDATA")) / "Programs",
                 Path.home() / "AppData" / "Local" / "Programs",
                 _env_abs("ProgramFiles") and Path(_env_abs("ProgramFiles"))]
        return [Path(root) / "orca" / "Orca.exe" for root in roots if root]
    if goos == "linux":
        return [Path("/opt/Orca/orca-ide")]
    return []


def has_app() -> bool:
    """Orca's app is installed: its bundle on a Mac, its program elsewhere
    (where its installer put it, as ``desktop_apps`` finds it, or the usual
    places) (magpie ``HasApp``)."""
    if _os() == "darwin":
        return bool(app_bundles(APP))
    if OS is None:
        from .desktop_apps import installed as app_installed
        if app_installed(APP):
            return True
    return any(path.is_file() for path in _app_paths())


def _detect() -> bool:
    # its data folder, kept after the app is gone from a Mac, or its app
    return (data_dir().is_dir() and not (_os() == "darwin" and not has_app())) or has_app()


# The engines it runs

def _engine_of(agent_id: str) -> Optional[Agent]:
    try:
        return importlib.import_module(f"{__package__}.{agent_id}").agent()
    except (ImportError, AttributeError):
        return None


#: The registry agent of an engine; a module value for tests.
engine_of: Callable[[str], Optional[Agent]] = _engine_of
#: Whether a registry agent is connected to this OpenProgram; a module value for tests.
wired: Callable[[str], bool] = along.wired


def installed() -> list[Agent]:
    """Each engine installed here, in :data:`ENGINES`' order."""
    from . import codex_cli
    found = []
    for agent_id in ENGINES:
        engine = engine_of(agent_id)
        if engine is None:
            continue
        # Orca starts the executable directly and mirrors the native Codex
        # config, independently of an interactive terminal's shell profile.
        available = codex_cli.installed() if agent_id == "codex" else engine.installed()
        if available:
            found.append(engine)
    return found


def on() -> bool:
    """Orca is on OpenProgram: every engine it runs here is."""
    engines = installed()
    return bool(engines) and all(wired(engine.id) for engine in engines)


def _marked(agent_id: str) -> bool:
    from .. import stash
    try:
        return (stash.entry(agent_id) or {}).get(MARK) == ID
    except stash.StashUnreadable:
        return False


def off_takes() -> list[Agent]:
    """What turning Orca off takes off OpenProgram: the engines Orca's connect
    put on that are on it still, never one the user connected themselves."""
    out = []
    for agent_id in ENGINES:
        engine = engine_of(agent_id)
        if engine is not None and wired(engine.id) and _marked(engine.id):
            out.append(engine)
    return out


def model_for(engine: Agent) -> str:
    """The model an engine Orca connects goes on: the one it is on now where
    the gateway serves it, else the first of its own vendor's, else the first."""
    from ..conversion import enabled_model_refs
    from .engine import AgentConfigError
    from .lifecycle import same_model
    from .model_rows import read_doc
    rows = enabled_model_refs()
    ids = [str(row["id"]) for row in rows]
    if not ids:
        raise AgentConfigError(NO_MODEL, zh=NO_MODEL_ZH)
    try:
        path = engine.path()
        current = read_doc("toml" if path.suffix == ".toml" else "json", path).get("model")
    except Exception:  # noqa: BLE001 - a config that can't be read names no model
        current = None
    if isinstance(current, str) and current:
        if current in ids:
            return current
        alike = same_model(current if "/" in current else f"own/{current}", ids)
        if alike:
            return alike
    vendor = ("openai", "codex", "chatgpt") if engine.id == "codex" else ("anthropic", "claude")
    word = "gpt" if engine.id == "codex" else "claude"
    for row in rows:
        tail = str(row["id"]).rsplit("/", 1)[-1].lower()
        if str(row.get("provider") or "").lower() in vendor or tail.startswith(word):
            return str(row["id"])
    return ids[0]


def _join(engine: Agent) -> None:
    """Connect an engine for Orca, marked as Orca's connect."""
    from .. import stash
    from .engine import connect
    from .kiro_crew import _harness_setting
    from .lifecycle import options_for
    model = model_for(engine)
    connect(engine.id, {"model": model}, options=options_for(engine.id))
    stash.update(engine.id, **{MARK: ID})
    _harness_setting(engine, model)


def _leave(engine: Agent) -> None:
    """Take an engine Orca connected off OpenProgram again."""
    from .engine import disconnect
    from .kiro_crew import _harness_setting
    disconnect(engine.id)
    _harness_setting(engine, "")


join: Callable[[Agent], None] = _join
leave: Callable[[Agent], None] = _leave


def _connect(at: Wiring, kept: dict[str, Any]) -> dict[str, Any]:
    from .engine import AgentConfigError
    if at.previous:
        # on already (a moved port, a new key): what it runs keeps its own
        # wiring, and one the user took off since stays off
        return kept
    engines = installed()
    if not engines:
        raise AgentConfigError(NO_ENGINE, zh=NO_ENGINE_ZH)
    now: list[Agent] = []
    for engine in engines:
        if wired(engine.id):
            continue
        try:
            join(engine)
        except AgentConfigError:
            # what this connect put on goes off again
            for done in now:
                try:
                    leave(done)
                except AgentConfigError:
                    pass
            raise
        now.append(engine)
    return {"joined": [engine.id for engine in now]}


def _disconnect(kept: dict[str, Any]) -> None:
    from .engine import AgentConfigError
    refused, refused_zh = along.follows(agent())
    if refused:
        raise AgentConfigError(refused, zh=refused_zh)
    for engine in off_takes():
        leave(engine)


def _check() -> str:
    engines = installed()
    if not engines:
        return tr(NO_ENGINE, NO_ENGINE_ZH)
    off = [engine.name for engine in engines if not wired(engine.id)]
    if not off:
        return ""
    names = along.and_list(off)
    return tr(f"Orca runs {names} on {'its' if len(off) == 1 else 'their'} own settings, and "
              f"{'it is' if len(off) == 1 else 'they are'} off OpenProgram now, so Orca's sessions on "
              f"{'it' if len(off) == 1 else 'them'} don't reach OpenProgram: connect {names} again.",
              f"Orca 按 {'、'.join(off)} 各自的设置运行它们，而它们现在没有使用 OpenProgram，"
              f"因此 Orca 在它们上的对话没有连接到 OpenProgram：请重新连接 {'、'.join(off)}。")


def _notice() -> str:
    if not on():
        return ""
    notes = [tr(NOTICE, NOTICE_ZH)]
    names = [engine.name for engine in off_takes()]
    if names:
        notes.append(tr(f"Orca runs {', '.join(names)} with their own settings, so OpenProgram connected them too; "
                        "turning Orca off disconnects them again.",
                        f"Orca 按 {'、'.join(names)} 各自的设置运行它们，因此 OpenProgram 也连接了它们；停用 Orca 时会一并断开。"))
    return " ".join(notes)


along.register(ID, along.Runner(runs=installed, off_takes=off_takes, on=on))


def agent() -> Agent:
    return Agent(
        id=ID, name=NAME, icon="orca", kind="app", protocol="openai-responses", dir=data_dir, path=data_dir,
        fields=[], ua=("orca_desktop",), detect=_detect, detect_only=True, wire=lambda at: [],
        check=_check, notice=_notice, live=Live(connect=_connect, disconnect=_disconnect), on=on,
    )
