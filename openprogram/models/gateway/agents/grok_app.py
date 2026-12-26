"""Grok App (``<data>/agent-home/config.toml``), a desktop front end for the grok CLI.

After yetone/magpie ``internal/agent/grokapp.go`` (MIT License, Copyright (c)
yetone). Grok App (RongleCat/grok-app, Tauri) starts the grok CLI over ACP.
Its models are its own: its composer lists only Grok Build's official
catalog, never a ``[model."<id>"]`` table of ``~/.grok/config.toml``, and a
model of the user's choosing is a "provider channel" of its Settings ›
Providers page, a ``[model.<id>]`` table with the App's own keys in
``agent-home/config.toml`` under its data folder. That file is the CLI's
config.toml while a channel is on: ``[models] default`` naming a channel is
what the App takes as the route, and it then starts the CLI with
``GROK_HOME`` at agent-home (grok-app's providers.rs,
ensure_independent_for_custom_route).

So OpenProgram adds itself as the channel ``openprogram``, written as the App
writes one (upsert_custom_provider): the gateway as ``base_url`` with Grok
App's own key, chat completions, ``app_models`` a JSON list of the enabled
models with each one's context window, images and effort levels, so
Accounts › Custom providers lists it and the composer can offer the models
and their efforts. It does not set ``[models] default``. That key is the
route, and making it the channel takes the App over: the App then drops its
own sign-in and the session no longer runs. The route stays whatever the App
had; pressing Use on the provider in the App is what switches it, and that
choice is the App's.

The route the App is on when OpenProgram connects is remembered. If the
user pressed Use on OpenProgram, disconnecting puts that route back (or
clears it), since a route naming a channel that is gone does not run; any
other route is the App's and stays. Disconnecting takes OpenProgram's
channel out whole, keys the App added to it too. A route left on
OpenProgram from before is put back once, on the next connect or sync
(magpie ``releaseRoute``); a Use pressed after that stays.

A model the user picks in the App's composer since is theirs and stays
through a sync: the channel keeps its own ``model``, with the window, images
and efforts the App copies onto the channel with it. The model field also
offers the App's own routes (magpie ``grokAppOwn``): Grok official
(``grok``, Grok Build's sign-in), the channels the user added and the route
it was on before OpenProgram, each labelled with who the App asks on it
(magpie ``Option.Direct``): xAI for the official one, a channel's
``base_url`` host for a channel. Picking one takes OpenProgram's channel out,
as Disconnect does, and makes that the route.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

from openprogram.host._platform.language import chinese_of, tr

from .base import Agent, Field, Wiring, Write
from .model_rows import PROVIDER_ID, PROVIDER_NAME, efforts, images, name, read_doc, window, write_now
from .own_pick import attach

AGENT_ID = "grok_app"
#: The route the App starts on.
ROUTE = "models.default"
#: OpenProgram's channel's table in the App's config.toml.
CHANNEL = f"model.{PROVIDER_ID}"
#: The channel's keys the App rewrites when a model is picked in its
#: composer: the model, and its window, images and efforts copied with it.
APP_PICKED = tuple(f"{CHANNEL}.{key}" for key in (
    "model", "context_window", "app_supports_vision", "app_efforts", "supports_reasoning_effort"))
#: The mark, among the App's kept picks, that a route left on OpenProgram
#: has been put back once (magpie ``grokAppReleased``).
RELEASED = "released_route"


def data_dir(platform: str | None = None) -> Path:
    """The App's data folder (magpie ``grokAppDir``): ``$GROK_APP_HOME``, else
    where the directories crate's ProjectDirs("com", "grokapp", "grok-app")
    puts its data (grok-app's paths.rs app_data_root) — on a Mac
    ~/Library/Application Support/com.grokapp.grok-app, on Windows
    %APPDATA%\\grokapp\\grok-app\\data, on Linux $XDG_DATA_HOME/grok-app. The
    App's README names ~/.grok-app on Linux and %APPDATA%\\grokapp\\grok-app
    on Windows, and the App falls back to ~/.grok-app (%APPDATA%\\grok-app)
    itself, so those are looked for too; the first that is there wins, else
    the App's own default."""
    moved = os.environ.get("GROK_APP_HOME", "").strip()
    if moved:
        return Path(moved).expanduser()
    home = Path.home()
    platform = platform or sys.platform
    if platform == "darwin":
        dirs = [home / "Library" / "Application Support" / "com.grokapp.grok-app", home / ".grok-app"]
    elif platform == "win32":
        app = Path(os.environ.get("APPDATA") or home / "AppData" / "Roaming")
        dirs = [app / "grokapp" / "grok-app" / "data", app / "grokapp" / "grok-app", app / "grok-app"]
    else:
        data = Path(os.environ.get("XDG_DATA_HOME") or home / ".local" / "share")
        dirs = [data / "grok-app", home / ".grok-app"]
    return next((d for d in dirs if d.is_dir()), dirs[0])


def config_path() -> Path:
    return data_dir() / "agent-home" / "config.toml"


def default_level(levels: list[str]) -> str:
    """The level the composer starts on (magpie ``zcodeDefaultLevel``):
    medium, else the middle one."""
    if "medium" in levels:
        return "medium"
    on = [level for level in levels if level != "disabled"]
    return on[len(on) // 2] if on else levels[0]


def app_models(models: list[dict[str, Any]], was: str) -> list[dict[str, Any]]:
    """The enabled models as the App is told them (magpie ``grokAppWant``),
    ``was`` the ``app_models`` the channel has now. Grok Build has no effort
    "none" of a channel's: the levels are the model's others, and the one
    the composer starts on is the default the user marked in the App's
    Providers page while the model has it, else medium."""
    try:
        before = json.loads(was) if was else []
    except ValueError:
        before = []  # a list not the App's: no defaults kept
    kept: dict[str, str] = {}
    for entry in before if isinstance(before, list) else []:
        for effort in (entry.get("efforts") or []) if isinstance(entry, dict) else []:
            if isinstance(effort, dict) and effort.get("isDefault"):
                kept[str(entry.get("id"))] = str(effort.get("id"))
    out = []
    for model in models:
        entry: dict[str, Any] = {"id": model["id"], "name": name(model) or model["id"]}
        if window(model):
            entry["contextWindow"] = window(model)
        if images(model):
            entry["supportsVision"] = True
        levels = [level for level in efforts(model) if level != "none"]
        if levels:
            chosen = kept.get(model["id"]) if kept.get(model["id"]) in levels else default_level(levels)
            entry["efforts"] = [{"id": level, "name": level, "isDefault": level == chosen} for level in levels]
        out.append(entry)
    return out


def _compact(value: Any) -> str:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)


def _route(doc: dict[str, Any]) -> Any:
    return (doc.get("models") or {}).get("default")


def _remember_route(path: Path, route: Any) -> None:
    """Keep the App's route, once, so a disconnect can put it back where the
    route became OpenProgram's channel (magpie ``rememberRoute``). Kept as an
    original never written, so a restore alone never touches it."""
    if not isinstance(route, str) or not route or route == PROVIDER_ID:
        return
    from .. import stash
    try:
        stash.remember(AGENT_ID, os.path.realpath(path), {ROUTE: (True, route)}, fmt="toml")
    except stash.StashUnreadable:
        pass


def _remembered(path: Path) -> str:
    """The route the App was on when OpenProgram connected, ``""`` for none."""
    from .. import stash
    try:
        files = (stash.entry(AGENT_ID) or {}).get("files") or {}
    except stash.StashUnreadable:
        return ""
    kept = (files.get(os.path.realpath(path)) or files.get(str(path)) or {}).get("originals") or {}
    original = kept.get(ROUTE) or {}
    value = original.get("value") if original.get("had") else None
    return value if isinstance(value, str) else ""


def _release_route(path: Path, doc: dict[str, Any]) -> bool:
    """Put back, once, a route left on OpenProgram's channel (magpie
    ``releaseRoute``): the App doesn't run on it. The route remembered, or
    none. A Use pressed in the App after this stays. Whether it wrote."""
    from ..kept_picks import keep, kept
    if kept(AGENT_ID).get(RELEASED) == "1":
        return False
    wrote = False
    if _route(doc) == PROVIDER_ID:
        was = _remembered(path)
        write_now([Write(path, "toml", sets={ROUTE: was} if was else {}, deletes=[] if was else [ROUTE])])
        wrote = True
    keep(AGENT_ID, {RELEASED: "1"})
    return wrote


def _wire(at: Wiring) -> list[Write]:
    path = config_path()
    doc = read_doc("toml", path)
    _remember_route(path, _route(doc))
    if _release_route(path, doc):
        doc = read_doc("toml", path)
    channel = (doc.get("model") or {}).get(PROVIDER_ID) or {}
    want = app_models(at.models, str(channel.get("app_models") or ""))
    if not want:
        return []
    # a model picked in the App's composer since stays through a sync and a
    # rewire (magpie's Sync wires the channel's own model); a new pick wins
    model = at.model
    own = channel.get("model")
    if (at.syncing or at.same_pick) and isinstance(own, str) and own:
        model = own
    # a model no longer enabled: the channel moves to the first
    picked = next((m for m in want if m["id"] == model), want[0])
    sets: dict[str, Any] = {
        f"{CHANNEL}.model": picked["id"],
        f"{CHANNEL}.base_url": at.base("openai-chat"),
        f"{CHANNEL}.name": PROVIDER_NAME,
        f"{CHANNEL}.api_key": at.key,
        f"{CHANNEL}.api_backend": "chat_completions",
        f"{CHANNEL}.app_provider_mode": "generic",
        f"{CHANNEL}.app_models": _compact(want),
        f"{CHANNEL}.app_efforts": _compact(picked.get("efforts") or []),
        # a TOML bool and integer, as the App and Grok Build read them
        f"{CHANNEL}.supports_reasoning_effort": bool(picked.get("efforts")),
    }
    deletes = []
    if picked.get("supportsVision"):
        sets[f"{CHANNEL}.app_supports_vision"] = "true"
    else:
        deletes.append(f"{CHANNEL}.app_supports_vision")
    if picked.get("contextWindow"):
        sets[f"{CHANNEL}.context_window"] = picked["contextWindow"]
    else:
        deletes.append(f"{CHANNEL}.context_window")
    return [Write(path, "toml", sets=sets, deletes=deletes, listing=True)]


def _unwire(record: dict[str, Any]) -> None:
    """OpenProgram's channel goes whole (magpie ``unwire``); a route still
    naming it, which no longer runs, goes back to the one remembered, or out."""
    path = config_path()
    doc = read_doc("toml", path)
    if not doc:
        return
    sets: dict[str, Any] = {}
    deletes = [CHANNEL] if PROVIDER_ID in (doc.get("model") or {}) else []
    if _route(doc) == PROVIDER_ID:
        files = record.get("files") or {}
        kept = (files.get(os.path.realpath(path)) or files.get(str(path)) or {}).get("originals") or {}
        original = kept.get(ROUTE) or {}
        if original.get("had") and original.get("value"):
            sets[ROUTE] = original["value"]
        else:
            deletes.append(ROUTE)
    write_now([Write(path, "toml", sets=sets, deletes=deletes)])


def _notice() -> str:
    from .running import any_running
    if any_running(r"(^|/)grok-app( |$)"):
        return tr("OpenProgram is a custom provider in Grok App's Settings › Account. A chat can pick its models "
                  "in its model picker, and Grok App stays on its current route until you press Use on OpenProgram there.",
                  "OpenProgram 是 Grok App 的 Settings › Account 中的一个自定义服务商。对话可以在模型菜单中选择它的模型；"
                  "在那里按下 OpenProgram 的 Use 之前，Grok App 仍使用当前的线路。")
    return ""


def own_routes() -> list[tuple[str, str]]:
    """The App's own routes for the picker (magpie ``grokAppOwn``): its
    official one (``grok``, Grok Build's sign-in), the channels the user
    added (a ``[model.<id>]`` table with a ``base_url``), the route it was on
    before OpenProgram and the one it is on now."""
    from .grok import host_of, labelled
    out: list[tuple[str, str]] = []

    def add(value: Any, label: str = "", direct: str = "") -> None:
        if not isinstance(value, str) or not value or value == PROVIDER_ID or value.startswith(PROVIDER_ID + "/") \
                or any(value == seen for seen, _label in out):
            return
        out.append((value, labelled(label or value, direct)))

    path = config_path()
    doc = read_doc("toml", path)
    add("grok", "Grok (official)", "xAI")
    tables = doc.get("model") if isinstance(doc.get("model"), dict) else {}
    for route, table in tables.items():
        if isinstance(table, dict) and isinstance(table.get("base_url"), str) and table["base_url"]:
            add(str(route), str(table.get("name") or ""), host_of(table["base_url"]))
    add(_remembered(path))
    add(_route(doc))
    return out


def _set_route(value: str) -> None:
    """Make ``value``, one of the App's own routes, the one it starts on;
    OpenProgram's channel goes first where it is still there (magpie's model
    ``Set`` of a route not magpie's)."""
    from .. import edit
    from .engine import AgentConfigError
    path = config_path()
    try:
        doc = read_doc("toml", path)
        deletes = [CHANNEL] if PROVIDER_ID in (doc.get("model") or {}) else []
        sets = {} if _route(doc) == value else {ROUTE: value}
        if not sets and not deletes:
            return
        text = edit.ConfigText.read(path)
        new = edit.edit("toml", text.text, sets=sets, deletes=deletes, where=str(path))
        if new != text.text:
            path.parent.mkdir(parents=True, exist_ok=True)
            text.write(new)
    except (OSError, edit.ConfigUnreadable) as exc:
        raise AgentConfigError(f"{exc}; it was left unchanged", zh=f"{chinese_of(exc) or exc}；保持原样") from exc


def agent() -> Agent:
    return attach(Agent(
        id=AGENT_ID, name="Grok App", icon="xai", aliases=("grok-app", "grokapp"), kind="app",
        protocol="openai-chat", dir=data_dir, path=config_path,
        fields=[Field("model", "Model", options=own_routes, with_catalog=True)],
        wire=_wire, unwire=_unwire, notice=_notice, loose=APP_PICKED,
    ), _set_route)
