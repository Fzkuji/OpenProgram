"""Alma, a desktop AI chat app, through its own local REST API.

After yetone/magpie ``internal/agent/alma.go`` and ``desktopapp.go``,
``desktopapp_xdg.go`` (MIT License, Copyright (c) yetone). Alma keeps its
providers and settings in the app, not in a file OpenProgram can edit: they
are reached through its local API (http://localhost:23001, while Alma runs):

  GET  /api/providers              [{"id","name","type","baseURL","enabled","models":[…],"availableModels":[…]},…]
  POST /api/providers              {"name","type","apiKey","baseURL","enabled","icon"} → the provider
  PUT  /api/providers/:id          the fields to change
  PUT  /api/providers/:id/models   {"models":[ids],"availableModels":[{"id","name","capabilityOverrides"}]}
  GET  /api/models                 every model Alma reaches, [{"id":"<providerId>:<model>","name","provider","providerId"},…]
  GET  /api/settings, PUT it back  the whole settings; chat.defaultModel is "<providerId>:<model>",
                                   imageGen.model the same ("" for Auto)

OpenProgram is one provider there, named ``openprogram``, of type openai at
the gateway's Chat Completions base with the Magpie preset's icon, made under
the id of Alma's own Magpie preset (``PRESET_ID``, ``"magpie"``) when no
provider has that id yet, as magpie does: Alma takes a provider of that id as
its preset set up and offers no second one. The id is Alma's own and kept as
Alma ships it; the name is OpenProgram's. A provider the user set up in Alma
first at the gateway's address is used in its place and kept (only turned off
again if it was off) when OpenProgram steps out (``made``). Each model is
told to Alma with what the catalog knows of it, its price included, since
Alma looks capabilities and prices up on models.dev by an id OpenProgram's
``provider/model`` ids are not.

The model field offers Alma's own models (its other providers', from
``/api/models``, named with their provider) beside OpenProgram's: one of
OpenProgram's becomes Alma's default model, one of Alma's own
(``<providerId>:<model>``) is set as the default as it is, OpenProgram's
provider staying there, so Alma stays connected on a lead of the user's own
(magpie #7916). Disconnecting takes OpenProgram's provider out and leaves
such a lead; a default or image model on OpenProgram's provider goes back to
none. The model the gateway draws images with (:func:`drawer`) is offered to
Alma's image generation and made its image model while Alma has none picked.
Alma not running is no error while reading or keeping the list current; a
change asked of it while it isn't running says so. Alma uninstalled keeps its
data: turning it off then leaves OpenProgram's provider to be taken out once
Alma answers again (``AppGone``), which is why "installed" here is the app
or alma-server, never the data folder Alma leaves behind.
"""
from __future__ import annotations

import copy
import json
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import urlparse

from ..edit import Explained
from . import local_api
from .base import Agent, App, AppGone, Field, Live, Wiring, app_bundles, find_tool, user_config_dir
from .model_rows import price

#: Where Alma's API answers.
API = "http://localhost:23001"
TIMEOUT = 1.5
#: The id of Alma's own Magpie provider preset (magpie ``almaPresetID``).
PRESET_ID = "magpie"
#: The name OpenProgram's provider has in Alma (magpie names its own ``magpie``).
NAME = "openprogram"
#: The reasoning levels Alma knows, in its order.
LEVELS = ("low", "medium", "high", "xhigh", "max")
#: Overrides whose value a model already has in Alma is the user's own.
USER_FIRST = ("functionCalling",)
DOWN = "Alma isn't running — open Alma and try again"
DOWN_ZH = "Alma 没有运行，请打开 Alma 后重试"
APP = App("com.yetone.alma", ("Alma.app",))
#: Where Alma's Windows installer puts it, under %LOCALAPPDATA%\Programs, and
#: the guid electron-builder registers it under (magpie ``almaApp``).
WIN_EXE = Path("Alma") / "Alma.exe"
WIN_GUID = "53efb302-dbc3-52a1-8bb5-041beae96976"
#: Linux: the folders its packages install it to (the native deb and rpm,
#: the Electron ones), its program there, and the desktop entry an AppImage
#: gets for ``alma://`` links.
LINUX_DIRS = ("/opt/alma", "/opt/Alma")
LINUX_EXE = "alma"
LINUX_NAME = "Alma"
SCHEME = "alma"
#: How long a look (:func:`_look`) takes Alma's answer as current.
READ_FOR = 5.0


class _Down(Explained):
    """Alma does not answer."""


#: What Alma last answered each GET with, for :func:`_look`; any change sent
#: to Alma forgets it all (magpie ``almaRead``).
_read: dict[str, tuple[float, Any]] = {}
_read_gen = 0
_read_lock = threading.Lock()


def _ask(method: str, path: str, body: Any = None, recent: bool = False) -> Any:
    global _read_gen
    from .engine import AgentConfigError
    url = API.rstrip("/") + path
    with _read_lock:
        if method != "GET":
            _read.clear()
            _read_gen += 1
        elif recent and url in _read and time.monotonic() - _read[url][0] < READ_FOR:
            return copy.deepcopy(_read[url][1])
        gen = _read_gen
    try:
        answer = local_api.request(method, url, body, timeout=TIMEOUT)
    except local_api.NotRunning as exc:
        raise _Down(DOWN, zh=DOWN_ZH) from exc
    except local_api.ApiError as exc:
        raise AgentConfigError(f"Alma: {method} {path}: {exc.status} {exc}") from exc
    if method == "GET":
        with _read_lock:
            if _read_gen == gen:  # not answered across a change
                _read[url] = (time.monotonic(), copy.deepcopy(answer))
    return answer


def _call(method: str, path: str, body: Any = None) -> Any:
    """One request to Alma's API, its answer decoded."""
    return _ask(method, path, body)


def _look(path: str) -> Any:
    """A GET that may be answered with what Alma said a moment ago, for
    showing what Alma is on (magpie ``almaLook``): its providers run to most
    of a megabyte, and one look at the agents page asks several times. What
    is changed goes by :func:`_call`'s own GETs, never by these."""
    return _ask("GET", path, recent=True)


def _model_ids(raw: Any) -> list[str]:
    """A provider's models as ids: Alma keeps ids or model objects."""
    out = []
    for item in raw if isinstance(raw, list) else []:
        if isinstance(item, str) and item:
            out.append(item)
        elif isinstance(item, dict) and item.get("id") is not None:
            out.append(str(item["id"]))
    return out


def _providers(recent: bool = False) -> list[dict[str, Any]]:
    """Alma's providers; ``recent``, as :func:`_look` has them."""
    data = _look("/api/providers") if recent else _call("GET", "/api/providers")
    return [p for p in data if isinstance(p, dict)] if isinstance(data, list) else []


def _hostport(url: str) -> tuple[str, Optional[int]]:
    try:
        parsed = urlparse(url or "")
        host = (parsed.hostname or "").lower()
        return ("127.0.0.1" if host in ("localhost", "::1") else host), parsed.port
    except ValueError:
        return "", None


def _loopback(url: str) -> bool:
    return _hostport(url)[0] in ("127.0.0.1", "")


def ours(providers: list[dict[str, Any]], v1: str) -> Optional[dict[str, Any]]:
    """OpenProgram's provider among Alma's: the one named ``openprogram`` (not
    on another machine), else an OpenAI-shaped one at the gateway (magpie ``almaMagpie``)."""
    for p in providers:
        if p.get("name") == NAME and p.get("type") in ("openai", "custom") and _loopback(p.get("baseURL") or ""):
            return p
    for p in providers:
        if p.get("type") in ("openai", "custom") and p.get("baseURL") and _hostport(p["baseURL"]) == _hostport(v1):
            return p
    return None


def made(p: dict[str, Any]) -> bool:
    """The provider is the one OpenProgram made (magpie ``almaMade``)."""
    return p.get("name") == NAME


def caps(row: dict[str, Any]) -> dict[str, Any]:
    """What Alma is told of a model as its capabilityOverrides (magpie ``almaCaps``):
    Alma looks capabilities up on models.dev by the id, which OpenProgram's
    ``provider/model`` ids are not."""
    out: dict[str, Any] = {}
    efforts = [str(level) for level in row.get("thinking_levels") or []]
    if row.get("reasoning") or [e for e in efforts if e != "off"]:
        out["reasoning"] = True
        levels = [level for level in LEVELS if level in efforts]
        if levels:
            out["reasoningLevels"] = levels
    if row.get("vision"):
        out["vision"] = True
    if int(row.get("context_window") or 0) > 0:
        out["contextWindow"] = int(row["context_window"])
    if int(row.get("max_tokens") or 0) > 0:
        out["maxOutputTokens"] = int(row["max_tokens"])
    # what a call costs: Alma prices a model by models.dev's id too, so it
    # counted every one of OpenProgram's at $0. Its pricing is USD per
    # million tokens, as the catalog's is, with one cache write price.
    cost = price(row)
    if cost is not None:
        pricing: dict[str, Any] = {"input": cost.get("input") or 0, "output": cost.get("output") or 0}
        if (cost.get("cache_read") or 0) > 0:
            pricing["cacheRead"] = cost["cache_read"]
        if (cost.get("cache_write") or 0) > 0:
            pricing["cacheWrite"] = cost["cache_write"]
        out["pricing"] = pricing
    return out


def drawer() -> str:
    """The model the gateway draws images with, ``provider/model``, ``""``
    for none (magpie ``gateway.Drawer``): ``image_models.drawer``'s pick of
    the models ``/v1/images/generations`` draws with."""
    from ..image_models import drawer as drawn
    try:
        return drawn()
    except Exception:  # noqa: BLE001 - a list that can't be read draws with none
        return ""


def models(at: Wiring) -> tuple[list[str], list[dict[str, Any]]]:
    """The catalog as Alma is shown it: the ids it offers, and each one's name
    and capabilities. Every model the gateway lists takes tools, which Alma
    would otherwise put in the prompt for an id models.dev doesn't know."""
    ids, known = [], []
    for row in at.models:
        ids.append(row["id"])
        overrides = caps(row)
        overrides["functionCalling"] = True
        known.append({"id": row["id"], "name": row.get("name") or row["id"], "capabilityOverrides": overrides})
    # the model the gateway draws with, which Alma offers for its image
    # generation, said to make images (Settings > Image Generation lists a
    # provider's models that make images)
    drawn = drawer()
    if drawn:
        if drawn in ids:
            known[ids.index(drawn)]["capabilityOverrides"]["imageOutput"] = True
        else:
            ids.append(drawn)
            known.append({"id": drawn, "name": drawn.partition("/")[2] or drawn,
                          "capabilityOverrides": {"imageOutput": True}})
    return ids, known


def with_overrides(p: dict[str, Any], known: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """``known`` with each model's overrides laid over the ones it has in Alma:
    the overrides sent replace a model's, so one the user set that OpenProgram
    says nothing of is sent back, and a :data:`USER_FIRST` one stays the user's."""
    had = {k.get("id"): k.get("capabilityOverrides") for k in p.get("availableModels") or []
           if isinstance(k, dict) and isinstance(k.get("capabilityOverrides"), dict)}
    out = []
    for k in known:
        old = had.get(k["id"])
        mine = k.get("capabilityOverrides")
        if not old or not isinstance(mine, dict):
            out.append(k)
            continue
        merged = dict(old)
        for key, value in mine.items():
            if key in old and key in USER_FIRST:
                continue
            merged[key] = value
        out.append({**k, "capabilityOverrides": merged})
    return out


def _same(a: Any, b: Any) -> bool:
    return json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)


def same_models(p: dict[str, Any], ids: list[str], known: list[dict[str, Any]]) -> bool:
    """Alma offers these models already, in this order, each named and described so."""
    have = [k for k in p.get("availableModels") or [] if isinstance(k, dict)]
    if _model_ids(p.get("models")) != ids or len(have) != len(known):
        return False
    for had, k in zip(have, known):
        if had.get("id") != k["id"] or had.get("name") != k["name"]:
            return False
        old = had.get("capabilityOverrides") if isinstance(had.get("capabilityOverrides"), dict) else {}
        for key, value in (k.get("capabilityOverrides") or {}).items():
            if key in old and key in USER_FIRST:
                continue
            if not _same(old.get(key), value):
                return False
    return True


def sync_models(at: Wiring, p: dict[str, Any]) -> None:
    ids, known = models(at)
    if same_models(p, ids, known):
        return
    _call("PUT", f"/api/providers/{p['id']}/models", {"models": ids, "availableModels": with_overrides(p, known)})


def _keyed(at: Wiring, p: dict[str, Any]) -> None:
    """Give the provider Alma's key in place of an older gateway key; a key
    of the user's own, or one Alma gives back encrypted, is left be."""
    key = p.get("apiKey") or ""
    if key == at.key or not key.startswith("opgw-"):
        return
    _call("PUT", f"/api/providers/{p['id']}", {"apiKey": at.key})


def wire(at: Wiring, kept: dict[str, Any]) -> str:
    """Alma has OpenProgram's provider, at the gateway, on, listing the
    catalog; its id (magpie ``almaWire``)."""
    from .engine import AgentConfigError
    v1 = at.base("openai-chat")
    providers = _providers()
    p = ours(providers, v1)
    if p is None:
        # with the Magpie preset's icon, as Alma's Providers page shows the preset
        body: dict[str, Any] = {"name": NAME, "type": "openai", "apiKey": at.key, "baseURL": v1, "enabled": True,
                                "icon": PRESET_ID}
        # under the id of Alma's own Magpie preset, so Alma offers no second
        # one; a provider of that id already there is the user's, and keeps it
        if not any(o.get("id") == PRESET_ID for o in providers):
            body["id"] = PRESET_ID
        new = _call("POST", "/api/providers", body)
        if not isinstance(new, dict) or not new.get("id"):
            p = ours(_providers(), v1)
            if p is None:
                raise AgentConfigError("Alma didn't keep OpenProgram's provider", zh="Alma 没有保留 OpenProgram 的服务商")
        else:
            p = new
    elif p.get("baseURL") != v1 or not p.get("enabled"):
        if not p.get("enabled") and not made(p):
            # a provider of the user's own, turned off: off again when OpenProgram is
            kept["was_off"] = p["id"]
        _call("PUT", f"/api/providers/{p['id']}", {"baseURL": v1, "apiKey": at.key, "enabled": True})
    else:
        _keyed(at, p)
    sync_models(at, p)
    return p["id"]


def _settings(recent: bool = False) -> dict[str, Any]:
    """Alma's whole settings, every key kept as it is; ``recent``, as
    :func:`_look` has them."""
    data = _look("/api/settings") if recent else _call("GET", "/api/settings")
    return data if isinstance(data, dict) else {}


def default_model(settings: dict[str, Any]) -> str:
    chat = settings.get("chat")
    value = chat.get("defaultModel") if isinstance(chat, dict) else None
    return value if isinstance(value, str) else ""


def set_default(value: str) -> None:
    """chat.defaultModel, the rest of the settings put back as they were:
    Alma takes only the whole object."""
    settings = _settings()
    if default_model(settings) == value:
        return
    chat = settings.get("chat")
    if not isinstance(chat, dict):
        chat = settings["chat"] = {}
    chat["defaultModel"] = value
    _call("PUT", "/api/settings", settings)


def image_model(settings: dict[str, Any]) -> str:
    """Alma's image generation model, ``""`` for Auto (magpie ``almaImage``)."""
    gen = settings.get("imageGen")
    value = gen.get("model") if isinstance(gen, dict) else None
    return value if isinstance(value, str) else ""


def _put_image(settings: dict[str, Any], value: str) -> None:
    """imageGen.model, the rest of the settings put back as they were."""
    gen = settings.get("imageGen")
    if not isinstance(gen, dict):
        gen = settings["imageGen"] = {}
    gen["model"] = value
    _call("PUT", "/api/settings", settings)


def set_image(at: Wiring, pid: str, fill: bool) -> None:
    """Make the model the gateway draws with Alma's image generation model,
    on OpenProgram's provider ``pid``, when Alma has one of OpenProgram's
    that is no longer offered or, with ``fill`` (a model of OpenProgram's
    picked, not a sync, which leaves an Auto the user went back to), none
    (magpie ``almaSetImage``). One the user picked, theirs or OpenProgram's,
    is left as it is; nothing when the gateway draws with none."""
    drawn = drawer()
    if not drawn:
        return
    settings = _settings()
    current, want = image_model(settings), f"{pid}:{drawn}"
    if current == want or (not current and not fill):
        return
    if current:
        owner, _, ref = current.partition(":")
        if owner != pid or ref in models(at)[0]:
            return
    _put_image(settings, want)


def _v1() -> str:
    """The gateway's Chat Completions base as Alma is given it."""
    from ..address import PROTOCOL_PATHS, worker_base_url
    return worker_base_url(stable=True) + "/gateway" + PROTOCOL_PATHS["openai-chat"]


def own_models() -> list[tuple[str, str]]:
    """The models Alma reaches through its other providers, as the model
    field offers them beside OpenProgram's (magpie ``almaOwn``): each
    ``<providerId>:<model>``, named with its provider after it, in Alma's
    order (by provider). None while Alma doesn't answer."""
    from .engine import AgentConfigError
    try:
        data = _look("/api/models")
        providers = _providers(recent=True)
    except (_Down, AgentConfigError):
        return []
    mine = ours(providers, _v1())
    out = []
    for m in data if isinstance(data, list) else []:
        if not isinstance(m, dict) or not isinstance(m.get("id"), str) or not m["id"]:
            continue
        pid = str(m.get("providerId") or m["id"].partition(":")[0])
        if mine is not None and pid == mine.get("id"):
            continue
        name = str(m.get("name") or m["id"].partition(":")[2] or m["id"])
        group = str(m.get("provider") or "")
        out.append((m["id"], f"{name} · {group}" if group else name))
    return out


def own(value: str, at: Wiring) -> bool:
    """``value`` is one of Alma's own models, ``<providerId>:<model>``, not
    one of OpenProgram's."""
    return ":" in value and value not in {row["id"] for row in at.models}


def current(at: Wiring) -> str:
    """Alma's default model as the row shows it (magpie ``almaGet``): one on
    OpenProgram's provider as its catalog ref, one of Alma's own as
    ``<providerId>:<model>``. While Alma doesn't answer, it is the pick
    OpenProgram set, so that isn't taken for something having changed it."""
    from .engine import AgentConfigError
    try:
        value = default_model(_settings(recent=True))
    except (_Down, AgentConfigError):
        return at.model
    pid, sep, model = value.partition(":")
    if not sep:
        return value
    try:
        p = ours(_providers(recent=True), at.base("openai-chat"))
    except (_Down, AgentConfigError):
        return at.model
    return model if p is not None and p.get("id") == pid else value


def read_back() -> dict[str, str]:
    """Alma's default model as it is in Alma now (:func:`current`), laid over
    the row's pick (``Agent.read_back``); ``{}`` when it has none."""
    from .. import stash
    from .engine import wiring
    try:
        values = dict((stash.entry("alma") or {}).get("values") or {})
    except stash.StashUnreadable:
        return {}
    value = current(wiring(agent(), values))
    return {"model": value} if value else {}


def data_dir() -> Path:
    """Alma's data: the desktop's folder under the user config folder, or on
    Linux alma-server's ($ALMA_DATA_DIR, else $XDG_DATA_HOME/alma)."""
    from .model_rows import env_dir
    dirs = [user_config_dir() / "alma"]
    if sys.platform not in ("darwin", "win32"):
        if env_dir("ALMA_DATA_DIR"):
            dirs.append(Path(env_dir("ALMA_DATA_DIR")))
        xdg = env_dir("XDG_DATA_HOME")
        dirs.append(Path(xdg) / "alma" if xdg else Path.home() / ".local" / "share" / "alma")
    for folder in dirs:
        if folder.is_dir():
            return folder
    return dirs[0]


# Where the desktop app is installed (magpie desktopApp.installed)

def read_registry(hive: str, path: str, name: str) -> str:
    """A string value of the Windows registry, the 64-bit view and then the
    32-bit one; ``""`` where there is none (and off Windows)."""
    try:
        import winreg  # type: ignore[import-not-found]
    except ImportError:
        return ""
    root = winreg.HKEY_LOCAL_MACHINE if hive == "HKLM" else winreg.HKEY_CURRENT_USER
    for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
        try:
            with winreg.OpenKey(root, path, 0, winreg.KEY_QUERY_VALUE | view) as key:
                value, _ = winreg.QueryValueEx(key, name)
        except OSError:
            continue
        if isinstance(value, str) and value:
            return value
    return ""


def registered_exe_dir(value: str) -> str:
    """The folder of the program a registry value names (``D:\\x\\Alma.exe,0``,
    ``"…\\Uninstall Alma.exe" /currentuser``), ``""`` when it names none
    (magpie ``registeredExeDir``)."""
    value = value.strip()
    if value.startswith('"'):
        end = value.find('"', 1)
        if end >= 0:
            value = value[1:end]
    else:
        at = value.lower().rfind(".exe")
        if at >= 0:
            value = value[:at + 4]
    if not value.lower().endswith(".exe"):
        return ""
    cut = max(value.rfind("\\"), value.rfind("/"))
    return value[:cut] if cut > 0 else ""


def registered(guid: str, read: Callable[[str, str, str], str]) -> str:
    """The folder an electron-builder installer registered the app with
    ``guid`` in, for the current user or all users (magpie ``registeredIn``):
    ``Software\\<guid>``'s InstallLocation, else its Uninstall entry's
    InstallLocation, DisplayIcon or UninstallString."""
    uninstall = "Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\" + guid
    for hive in ("HKCU", "HKLM"):
        at = read(hive, "Software\\" + guid, "InstallLocation") or read(hive, uninstall, "InstallLocation")
        for name in ("DisplayIcon", "UninstallString"):
            if at:
                break
            at = registered_exe_dir(read(hive, uninstall, name))
        at = at.strip().strip('"')
        if at:
            return at
    return ""


def _executable(program: str) -> bool:
    """A desktop entry's program is there: an executable file at its path,
    or one on PATH by its name (magpie ``programThere``)."""
    if not os.path.isabs(program):
        return bool(find_tool(program))
    return os.path.isfile(program) and os.access(program, os.X_OK)


def entry_program(entry: str, name: str = LINUX_NAME, scheme: str = SCHEME) -> str:
    """The program a desktop entry runs when it is the app's: named ``name``,
    handling ``scheme``'s links, not Hidden; ``""`` otherwise. A program run
    through ``env`` (``Exec=env VAR=x prog``) is ``prog`` (magpie
    ``appEntryProgram``)."""
    from .applink import desktop_args
    keys: dict[str, str] = {}
    inside = False
    for raw in entry.split("\n"):
        line = raw.strip()
        if line.startswith("["):
            inside = line == "[Desktop Entry]"
            continue
        key, sep, value = line.partition("=")
        if inside and sep and not keys.get(key.strip()):
            keys[key.strip()] = value.strip()
    if keys.get("Name") != name or keys.get("Hidden") == "true" or keys.get("Type", "Application") != "Application":
        return ""
    if f"x-scheme-handler/{scheme}" not in (keys.get("MimeType") or "").split(";"):
        return ""
    argv = desktop_args(entry, "") or []
    if argv and argv[0] == "env":
        argv = argv[1:]
        while argv and "=" in argv[0]:
            argv = argv[1:]
    return argv[0] if argv else ""


def _entry_programs() -> list[str]:
    """The programs of Alma's desktop entries, the first folder with an entry
    of a file name having the one that counts."""
    from .applink import xdg_data_dirs
    seen: set[str] = set()
    programs = []
    for data in xdg_data_dirs():
        folder = Path(data) / "applications"
        try:
            names = sorted(entry.name for entry in os.scandir(folder) if entry.name.endswith(".desktop"))
        except OSError:
            continue
        for file_name in names:
            if file_name in seen:
                continue
            seen.add(file_name)
            try:
                text = (folder / file_name).read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            program = entry_program(text)
            if program:
                programs.append(program)
    return programs


def app_installed() -> bool:
    """Alma's desktop app is installed (magpie ``almaApp.installed``):
    Alma.app on a Mac; Alma\\Alma.exe under %LOCALAPPDATA%\\Programs, or where
    its installer registered it, on Windows; on Linux /opt/alma or /opt/Alma
    with its program and an Electron app's resources, or a desktop entry
    named Alma for alma:// links whose program is there (an AppImage's)."""
    if sys.platform == "darwin":
        return bool(app_bundles(APP))
    if sys.platform == "win32":
        local = os.environ.get("LOCALAPPDATA")
        if local and os.path.isabs(local) and (Path(local) / "Programs" / WIN_EXE).is_file():
            return True
        return bool(registered(WIN_GUID, read_registry))
    for folder in LINUX_DIRS:
        if (Path(folder) / LINUX_EXE).is_file() and (Path(folder) / "resources" / "app.asar").is_file():
            return True
    return any(_executable(program) for program in _entry_programs())


def installed() -> bool:
    """Alma is installed here: its desktop app, or on Linux alma-server (Alma
    without a desktop) on PATH (magpie ``almaInstalled``). Not its data
    folder, which an uninstalled Alma leaves: Alma gone then is what
    leaves OpenProgram's provider to be taken out once Alma is back."""
    if app_installed():
        return True
    return sys.platform not in ("darwin", "win32") and bool(find_tool("alma-server"))


def detected() -> bool:
    """Alma's row shows it here: installed, or its data folder there."""
    return installed() or data_dir().is_dir()


# Live hooks

def _connect(at: Wiring, kept: dict[str, Any]) -> dict[str, Any]:
    """OpenProgram's provider in Alma, and the pick Alma's default model: one
    of OpenProgram's on its provider, one of Alma's own as it is."""
    from .engine import AgentConfigError
    kept = dict(kept)
    kept.pop("default", None)
    mine = own(at.model, at)
    if not mine and "/" not in at.model:
        raise AgentConfigError(f"Alma: expected <providerId>:<model> or one of OpenProgram's models, got {at.model!r}",
                               zh=f"Alma：需要 <providerId>:<model> 或 OpenProgram 的一个模型，收到的是 {at.model!r}")
    try:
        had = at.same_pick and ours(_providers(), at.base("openai-chat")) is not None
        pid = wire(at, kept)
        if not had:
            # connected on this model already (a moved port, a new key): only
            # the provider's address and key, a default picked in Alma since stays
            set_default(at.model if mine else f"{pid}:{at.model}")
            if not mine:
                set_image(at, pid, True)
    except _Down as exc:
        raise AgentConfigError(str(exc)) from exc
    kept["provider"], kept["base"] = pid, at.base("openai-chat")
    return kept


def _disconnect(kept: dict[str, Any]) -> None:
    """Back to Alma's own (magpie ``almaSet("")``): a default model or image
    model on OpenProgram's provider goes back to none (a lead of the user's
    own stays), and OpenProgram's provider comes out; a provider of the
    user's own that OpenProgram used stays, turned off again if it was."""
    from .engine import AgentConfigError
    try:
        settings = _settings()
    except _Down as exc:
        if not installed():
            # Alma uninstalled keeps its data, which only Alma changes:
            # OpenProgram's provider comes out once it is back (magpie almaTakeOut)
            raise AppGone("Alma is uninstalled") from exc
        raise AgentConfigError(str(exc)) from exc
    try:
        providers = _providers()
        p = next((o for o in providers if o.get("id") == kept.get("provider")), None) \
            or ours(providers, kept.get("base") or _v1())
        if p is None:
            return
        if default_model(settings).partition(":")[0] == p["id"]:
            set_default("")
        if image_model(settings).partition(":")[0] == p["id"]:
            _put_image(_settings(), "")
        if not made(p):
            if kept.get("was_off") == p["id"]:
                _call("PUT", f"/api/providers/{p['id']}", {"enabled": False})
            return
        _call("DELETE", f"/api/providers/{p['id']}")
    except _Down as exc:
        raise AgentConfigError(str(exc)) from exc


def _sync(at: Wiring, kept: dict[str, Any]) -> dict[str, Any]:
    try:
        p = ours(_providers(), at.base("openai-chat"))
        if p is None:
            return kept
        _keyed(at, p)
        sync_models(at, p)
        set_image(at, p["id"], False)
    except _Down:
        pass  # not running: nothing to keep current
    return kept


def _check(at: Wiring, kept: dict[str, Any]) -> list[str]:
    try:
        settings = _settings(recent=True)
        p = ours(_providers(recent=True), at.base("openai-chat"))
    except _Down:
        return []
    if p is None or default_model(settings).partition(":")[0] != p["id"]:
        return []
    if not p.get("enabled"):
        return ["providers.enabled"]
    if p.get("baseURL") != at.base("openai-chat"):
        return ["providers.baseURL"]
    return []


def agent() -> Agent:
    return Agent(
        id="alma", name="Alma", icon="alma", kind="app", protocol="openai-chat",
        path=data_dir, dir=data_dir, detect_only=True, detect=lambda: detected(), ua=("alma",),
        fields=[Field("model", "Model", options=lambda: own_models(), with_catalog=True)], wire=lambda at: [],
        live=Live(connect=_connect, disconnect=_disconnect, sync=_sync, check=_check), read_back=read_back,
    )
