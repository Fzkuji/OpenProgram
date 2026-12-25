"""OpenPencil (ZSeven-W/openpencil, the openpencil-desktop app; ``<config dir>/openpencil/settings.json``).

After yetone/magpie ``internal/agent/openpencil.go`` (MIT License, Copyright
(c) yetone). OpenPencil is a design canvas whose chat runs models through
"builtin agents" of the user's own: an Anthropic or OpenAI-compatible
endpoint, a key and a list of models, each listed in its chat's model
picker. It keeps them in one settings.json in the platform's config folder,
``dirs::config_dir()`` joined with ``openpencil``: ``~/Library/Application
Support/openpencil`` on a Mac, ``$XDG_CONFIG_HOME/openpencil``
(``~/.config/openpencil``) on Linux, ``%APPDATA%\\openpencil`` on Windows
(op-editor-host-core's settings_io.rs)::

    {"version": 1, …,
     "builtin_agents": [{"id": "openprogram", "preset": "custom", "display_name": "OpenProgram",
       "kind": "openai-compat", "api_key": "<key naming OpenPencil>",
       "model": "<first model>", "models": ["<model>", …],
       "base_url": "http://127.0.0.1:<port>/…/v1", "enabled": true}], …}

``version`` is required (no serde default): a file without it fails to
parse, is set aside as ``settings.json.corrupt-<time>``, and OpenPencil then
refuses to save at all; a version other than 1 has the whole file ignored.
So OpenProgram writes version 1 in a file it makes, and leaves alone a file
whose version it doesn't know. ``kind`` openai-compat posts to ``base_url +
/chat/completions``. ``models`` is the list (at most 64, written only when
there are two or more, the first again as ``model``); v0.8.4 knows only
``model`` and lists the first model alone.

OpenPencil reads the file once, when it starts, and writes the whole of it
back from what it holds when a setting changes and when it quits. A change
made while it runs is written over when it quits, so connecting and
disconnecting are refused then. A sync of the model list is written even
then: a quit puts back what OpenPencil read, and the next sync puts
OpenProgram's models back again.

The model is picked in OpenPencil's own chat picker
(``builtin:openprogram:<model>``), not in a file, so OpenPencil is turned on
and off, and what connecting sets is whether OpenProgram's models are in
that picker: one entry of ``builtin_agents``, id ``openprogram``, listing the
models picked for it in its Models field (every enabled model when none
is). The user's other entries and settings stay, and so do the name and the
on/off they give OpenProgram's entry in OpenPencil's settings. Its
User-Agent isn't known, so its requests are told apart by their key.

``version`` is written into a file OpenProgram makes and never taken out on
its own: disconnecting takes OpenProgram's entry out, and the file too when
nothing but ``version`` (and an empty ``builtin_agents``) is left in it, what
OpenProgram wrote in a file OpenPencil hasn't saved yet.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

from openprogram.host._platform.language import tr
from openprogram.state.files.text_encoding import read_text

from .base import Agent, App, Members, Wiring, Write
from .model_rows import listed, listed_field

ID = "openprogram"
#: How many models OpenPencil keeps for one entry (MAX_BUILTIN_AGENT_MODELS);
#: it drops the rest when it next saves.
MAX_MODELS = 64
APP = App("com.zseven-w.openpencil", ("OpenPencil.app",))
#: Its process, its binary's name on every system.
PROCESS = r"(^|/)openpencil-desktop( |$)"
WIN_EXE = "openpencil-desktop.exe"


def home(platform: str | None = None) -> Path:
    """Where Rust's ``dirs::config_dir()`` puts OpenPencil's folder."""
    platform = platform or sys.platform
    user = Path.home()
    if platform == "darwin":
        return user / "Library" / "Application Support" / "openpencil"
    if platform == "win32":
        return Path(os.environ.get("APPDATA") or str(user / "AppData" / "Roaming")) / "openpencil"
    return Path(os.environ.get("XDG_CONFIG_HOME") or str(user / ".config")) / "openpencil"


def config_path() -> Path:
    return home() / "settings.json"


def entry(models: list[dict[str, Any]], key: str, v1: str) -> dict[str, Any]:
    """OpenProgram's entry, fields in the order OpenPencil writes one, the
    models as it keeps a list (normalize_builtin_models)."""
    ids: list[str] = []
    for model in models:
        mid = model.get("id") or ""
        if not mid or mid in ids or len(mid) > 256:
            continue
        ids.append(mid)
        if len(ids) == MAX_MODELS:
            break
    out: dict[str, Any] = {"id": ID, "preset": "custom", "display_name": "OpenProgram", "kind": "openai-compat",
                           "api_key": key, "model": ids[0] if ids else ""}
    if len(ids) > 1:
        out["models"] = ids
    out["base_url"] = v1
    out["enabled"] = True
    return out


def running() -> bool:
    """OpenPencil is open. On Windows one that can't be read isn't seen, and
    the notice asks to quit it first."""
    from .running import any_running, win_pids
    return bool(win_pids(WIN_EXE)) if sys.platform == "win32" else any_running(PROCESS)


#: A change refused while OpenPencil runs.
RUNNING = ("OpenPencil writes its settings back when it quits, over what OpenProgram writes now: "
           "quit OpenPencil, then try again")
RUNNING_ZH = "OpenPencil 退出时会用自己的设置覆盖 OpenProgram 现在写入的内容：请退出 OpenPencil，然后重试"


def _wire(at: Wiring) -> list[Write]:
    from .engine import AgentConfigError
    path = config_path()
    if running() and not at.syncing:
        # a sync while it runs is written as well: a quit puts back what it
        # read, and the next sync puts OpenProgram's models back again
        raise AgentConfigError(RUNNING, zh=RUNNING_ZH)
    try:
        text = read_text(path)
    except OSError:
        text = ""
    want = entry(listed(at.values, at.models), at.key, at.base("openai-chat"))
    keep: dict[str, Any] = {}
    if text.strip():
        try:
            doc = json.loads(text)
        except ValueError:
            doc = None
        if not isinstance(doc, dict):
            raise AgentConfigError(f"{path} isn't JSON OpenPencil reads", zh=f"{path} 不是 OpenPencil 可以读取的 JSON")
        version = doc.get("version")
        if type(version) is not int or version != 1:
            raise AgentConfigError(f"{path} says version {json.dumps(version)}, not the 1 OpenPencil reads, "
                                   "so OpenProgram leaves it alone",
                                   zh=f"{path} 的版本是 {json.dumps(version)}，不是 OpenPencil 读取的版本 1，因此 OpenProgram 不作更改")
        agents = doc.get("builtin_agents")
        if agents is not None and not isinstance(agents, list):
            raise AgentConfigError(f"{path}: builtin_agents is not a list", zh=f"{path}：builtin_agents 不是列表")
        # an entry there already keeps the name and the on/off the user gave it
        for was in agents or []:
            if isinstance(was, dict) and was.get("id") == ID:
                if isinstance(was.get("display_name"), str):
                    want["display_name"] = was["display_name"]
                if isinstance(was.get("enabled"), bool):
                    want["enabled"] = was["enabled"]
    else:
        # OpenPencil reads no file without it: written, never taken out alone
        keep["version"] = 1
    return [Write(path, "json", listing=True, keep=keep, members={"builtin_agents": Members(
        # a name or an on/off the user gives it in OpenPencil is no drift
        {"id": ID}, [want], loose=("display_name", "enabled"))})]


def _refuse_running(record: dict[str, Any]) -> None:
    """Disconnecting while OpenPencil runs is refused, as connecting is."""
    from .engine import AgentConfigError
    if running():
        raise AgentConfigError(RUNNING, zh=RUNNING_ZH)


def _unwired(record: dict[str, Any]) -> None:
    """The file goes when nothing but ``version`` and an empty
    ``builtin_agents`` is left in it (magpie ``openPencilUnwire``)."""
    path = config_path()
    try:
        doc = json.loads(read_text(path))
    except (OSError, ValueError):
        return
    if not isinstance(doc, dict) or doc.get("builtin_agents") not in (None, []):
        return
    rest = {k: v for k, v in doc.items() if k not in ("version", "builtin_agents")}
    if not rest:
        path.unlink(missing_ok=True)


def _notice() -> str:
    from .running import any_running
    if any_running(PROCESS):
        return tr("OpenPencil reads its settings when it starts and writes them all back when it quits — quit OpenPencil "
                  "before changing this, then open it and pick an OpenProgram model in its chat's model picker.",
                  "OpenPencil 在启动时读取设置，在退出时全部写回；请在更改之前退出 OpenPencil，然后打开它，在对话的模型菜单中选择 OpenProgram 的模型。")
    return ""


def _windows_app() -> bool:
    """Its installer puts it in %ProgramFiles%\\OpenPencil."""
    if sys.platform != "win32":
        return False
    for name in ("ProgramW6432", "ProgramFiles"):
        folder = os.environ.get(name)
        if folder and (Path(folder) / "OpenPencil" / "openpencil-desktop.exe").is_file():
            return True
    return False


def _app_installed() -> bool:
    """Its desktop app is installed here, on any system (magpie ``HasApp``)."""
    from .desktop_apps import installed
    return installed(APP)


def _detect() -> bool:
    """Its settings folder once it has run, ~/.openpencil once its op CLI or
    MCP server has, else its app. No command: op is its CLI's name, and other
    tools' too."""
    return (home().is_dir() or (Path.home() / ".openpencil").is_dir() or _app_installed()
            or _windows_app())


def agent() -> Agent:
    return Agent(
        id="openpencil", name="OpenPencil", icon="generic", aliases=("open-pencil", "openpencil-desktop"),
        kind="app", protocol="openai-chat", dir=home, path=config_path, named_key=True, detect=_detect,
        # its picker lists the models picked for it (magpie ListsModels)
        fields=[listed_field()], wire=_wire, notice=_notice, unwire=_refuse_running, unwired=_unwired,
    )
