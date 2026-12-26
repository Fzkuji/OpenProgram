"""Reasonix Studio 2.x and its CLI (``$REASONIX_HOME/config.toml`` and ``.env``).

After yetone/magpie ``internal/agent/reasonix.go``, ``reasonix_detect.go``,
``reasonix_detect_windows.go`` and ``reasonix_studio.go`` (MIT License,
Copyright (c) yetone). Reasonix Studio and its native CLI share
``config.toml`` and ``.env`` under ``REASONIX_HOME``, ``~/.reasonix``, or
``%APPDATA%\\reasonix`` on Windows. OpenProgram owns one ``[[providers]]``
entry, named ``openprogram``, never the user's other providers: kind
``openai`` at the gateway, its key read from the variable
``OPENPROGRAM_REASONIX_API_KEY`` in ``.env``, the catalog as its models with
a ``model_overrides`` table per model (window, output, vision as the catalog
says it, the efforts it takes, ``off`` spelt ``none``). Project and session
overrides stay the user's.

Executor (``default_model``) and Planner (``agent.planner_model``) are two
roles, each picked from the user's own Reasonix providers' models (spelt
``reasonix:<provider>%2F<model>`` here, so a slash never reads as one of
OpenProgram's refs) or from OpenProgram's, ``openprogram/<provider>/<model>``
in the file. OpenProgram's provider is written while either role is on it and
taken out, with its key, once neither is (magpie ``restore``): an Executor
switched to the user's own model leaves the connection to a Planner still on
OpenProgram. The Planner's "off" deletes ``agent.planner_model``; "" puts back
the planner Reasonix had before OpenProgram's was picked, or none. A role on
the user's own model is Reasonix's own setting, written as such: never put
back on disconnect. Studio's ``desktop.provider_access``, when it lists
providers, gets ``openprogram`` added and taken out again.

Connecting refuses a provider named ``openprogram``, or the key variable in
``.env``, that OpenProgram did not write, and a key variable another provider
names or ``.env`` repeats; disconnecting refuses the last two too (ownership is
ambiguous, so neither is removed). A sync keeps the provider's default and
effort as Reasonix has them. The effort field is the provider's ``effort``,
one of the Executor model's ``supported_efforts`` (unset, Reasonix picks:
magpie's "auto").

Studio is found from its app archive: in ``/Applications`` or
``~/Applications`` on macOS, beside ``reasonix-studio`` on Linux, and on
Windows in the folder its uninstall entry in the registry names, beside its
exe. The native CLI is a Go program whose main package is
``reasonix/cmd/reasonix`` (read from its build info, never run otherwise),
asked ``--version`` once per binary revision: 1.39.x or 2.x; a probe that
fails is asked again. Reasonix in a WSL distro is ``reasonix_wsl.py``.
"""
from __future__ import annotations

import json
import mmap
import os
import re
import struct
import subprocess
import sys
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

from openprogram.host._platform.language import tr
from openprogram.state.files.text_encoding import read_text

from .base import Agent, Field, Members, Pick, Wiring, Write, find_tool
from .model_rows import PROVIDER_ID, efforts, images, max_tokens, name, prefixed, window

KEY_ENV = "OPENPROGRAM_REASONIX_API_KEY"
NOTICE = ("Reasonix Studio 2.x and the native 1.39.x/2.x CLI read global settings at startup. "
          "Start a new process to load changes. Project/session models can override Executor and Plan.")
NOTICE_ZH = "Reasonix Studio 2.x 和原生 1.39.x/2.x CLI 在启动时读取全局设置。请启动新进程以加载更改。项目或对话的模型可以覆盖 Executor 和 Plan。"
#: The efforts Reasonix's ``supported_efforts`` takes.
EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
#: How a model of the user's own Reasonix providers is spelt as a pick.
OWN = "reasonix:"
#: The planner choice that disables Reasonix's separate planner.
OFF = "off"
PLANNER = "agent.planner_model"
#: The stash record's key for a planner choice that is Reasonix's own
#: setting, carried out once the files are written (:func:`_after`).
PENDING = "reasonix_planner"

_KEY_LINE = re.compile(r"^\s*(?:export\s+)?" + KEY_ENV + r"\s*=", re.MULTILINE)


def home() -> Path:
    env = os.environ.get("REASONIX_HOME")
    if env:
        return Path(env).expanduser()
    if sys.platform == "win32" and os.environ.get("APPDATA"):
        return Path(os.environ["APPDATA"]) / "reasonix"
    return Path.home() / ".reasonix"


def config_path() -> Path:
    return home() / "config.toml"


def env_path() -> Path:
    return home() / ".env"


# Picks

def own_value(ref: str) -> str:
    """A model of the user's own providers (``native/old``) as a pick."""
    return OWN + ref.replace("%", "%25").replace("/", "%2F")


def own_ref(value: str) -> Optional[str]:
    """The Reasonix model a pick of the user's own names, ``None`` for one of OpenProgram's."""
    if not value.startswith(OWN):
        return None
    return value[len(OWN):].replace("%2F", "/").replace("%25", "%")


def ours(value: str) -> bool:
    """A role pick on OpenProgram's gateway."""
    return bool(value) and value != OFF and own_ref(value) is None


def on_gateway(values: dict[str, Any]) -> bool:
    """Either role is on OpenProgram: its provider is needed."""
    return ours(str(values.get("model") or "")) or ours(str(values.get("planner") or ""))


# The catalog as Reasonix's provider entry

def levels(model: dict[str, Any]) -> list[str]:
    """The efforts Reasonix takes for ``model`` (its ``supported_efforts``):
    the catalog's levels, ``off`` spelt ``none`` (magpie), none for a model
    that doesn't reason."""
    listed = [str(level) for level in (model.get("thinking_levels") or []) if level]
    raw = listed if any(level != "off" for level in listed) else efforts(model)
    out: list[str] = []
    for level in raw:
        level = "none" if level == "off" else level
        if level in EFFORTS and level not in out:
            out.append(level)
    return out


def image_input(model: dict[str, Any]) -> Optional[bool]:
    """Whether the model takes images, ``None`` when the catalog doesn't say
    (magpie ``ImageInput``): a model whose inputs are listed without images
    does not."""
    if images(model):
        return True
    listed = [str(kind) for kind in (model.get("input") or [])]
    if listed:
        return any(kind == "image" or kind.startswith("image/") for kind in listed)
    return None


def provider_entry(models: list[dict[str, Any]], selected: str, effort: str, v1: str) -> dict[str, Any]:
    """OpenProgram's ``[[providers]]`` entry (magpie ``reasonixCatalogAt``)."""
    ids = [m["id"] for m in models]
    overrides: dict[str, Any] = {}
    for m in models:
        override: dict[str, Any] = {}
        supported = levels(m)
        if not supported:
            override["reasoning_protocol"] = "none"
        else:
            override["supported_efforts"] = supported
        vision = image_input(m)
        if vision is not None:
            override["vision"] = vision
        if window(m):
            override["context_window"] = window(m)
        if max_tokens(m):
            override["max_output_tokens"] = max_tokens(m)
        overrides[m["id"]] = override
    default = selected if selected in ids else (ids[0] if ids else "")
    entry: dict[str, Any] = {"name": PROVIDER_ID, "kind": "openai", "base_url": v1, "api_key_env": KEY_ENV,
                             "models": ids, "default": default}
    if effort and effort in (overrides.get(default) or {}).get("supported_efforts", []):
        entry["effort"] = effort
    entry.update({"reasoning_protocol": "openai", "no_proxy": True, "model_overrides": overrides})
    return entry


# Reading Reasonix's files (magpie readReasonix, checkOwner, hasModel)

def read_config(path: Path) -> dict[str, Any]:
    """config.toml as read; raises ``ConfigUnreadable`` for one that doesn't
    parse, a provider whose name is OpenProgram's with spaces round it, or
    two providers of one name."""
    from .. import edit
    text = edit.ConfigText.read(path)
    doc = edit.load("toml", text.text, str(path)) if text.exists else {}
    names: set[str] = set()
    for p in providers(doc):
        given = str(p.get("name") or "")
        if given.strip() == PROVIDER_ID and given != PROVIDER_ID:
            raise edit.ConfigUnreadable("Reasonix provider has a noncanonical openprogram name",
                                        zh="Reasonix 的服务商名称 openprogram 写法不规范")
        if given in names:
            raise edit.ConfigUnreadable(f"Reasonix has duplicate provider {given!r}", zh=f"Reasonix 有重复的服务商 {given!r}")
        names.add(given)
    return doc


def providers(doc: dict[str, Any]) -> list[dict[str, Any]]:
    return [p for p in (doc.get("providers") or []) if isinstance(p, dict)]


def ours_entry(doc: dict[str, Any]) -> Optional[dict[str, Any]]:
    return next((p for p in providers(doc) if p.get("name") == PROVIDER_ID), None)


def access_list(doc: dict[str, Any]) -> Optional[list[Any]]:
    desktop = doc.get("desktop")
    access = desktop.get("provider_access") if isinstance(desktop, dict) else None
    return access if isinstance(access, list) else None


def has_model(doc: dict[str, Any], ref: str) -> bool:
    """One of the user's own providers serves ``ref`` (magpie ``hasModel``)."""
    for p in providers(doc):
        if p.get("name") == PROVIDER_ID:
            continue
        models = [str(m) for m in (p.get("models") or [])]
        if ref in (p.get("name"), p.get("model")) or ref in models:
            return True
        provider, _, model = ref.partition("/")
        if model and provider == p.get("name") and (model == p.get("model") or model in models):
            return True
    return False


def own_models(doc: dict[str, Any]) -> list[str]:
    """The user's own providers' models as Reasonix names them, ``provider/model``."""
    out: list[str] = []
    for p in providers(doc):
        if p.get("name") == PROVIDER_ID:
            continue
        models = [str(m) for m in (p.get("models") or [])] or ([str(p["model"])] if p.get("model") else [])
        out.extend(f"{p.get('name')}/{m}" for m in models)
    return out


def env_text(env: Path) -> str:
    try:
        return read_text(env)
    except OSError:
        return ""


def env_value(env: Path) -> tuple[bool, str]:
    from .. import edit
    try:
        values = edit.load("dotenv", env_text(env), str(env))
    except edit.ConfigUnreadable:
        return False, ""
    return KEY_ENV in values, str(values.get(KEY_ENV) or "")


def owner_problem(doc: dict[str, Any], env: Path, connected: bool) -> Optional[tuple[str, str]]:
    """What makes OpenProgram's provider or key in Reasonix not provably its
    own (magpie ``checkOwner``), in English and in Chinese. ``connected``:
    OpenProgram's provider is there by an earlier pick of its own."""
    for p in providers(doc):
        if p.get("name") == PROVIDER_ID and (not connected or p.get("api_key_env") != KEY_ENV):
            return ("Reasonix already has a provider named openprogram that OpenProgram does not own",
                    "Reasonix 已有一个名为 openprogram 的服务商，它不是由 OpenProgram 创建的")
        if p.get("name") != PROVIDER_ID and p.get("api_key_env") == KEY_ENV:
            return f"Reasonix's {KEY_ENV} is used by another provider", f"Reasonix 的 {KEY_ENV} 正由另一个服务商使用"
    # Studio's dotenv reader resolves duplicate assignments differently from
    # the editor: ownership is ambiguous, so neither is replaced or removed
    if len(_KEY_LINE.findall(env_text(env))) > 1:
        return f"Reasonix credentials repeat {KEY_ENV}", f"Reasonix 的凭据中重复出现 {KEY_ENV}"
    if not connected and env_value(env)[0]:
        return (f"Reasonix's {KEY_ENV} already exists; it was not created by OpenProgram",
                f"Reasonix 的 {KEY_ENV} 已存在；它不是由 OpenProgram 创建的")
    return None


def original(record: dict[str, Any], path: Path, key: str) -> tuple[bool, Any]:
    """What ``key`` of ``path`` held before OpenProgram wrote it, from the
    agent's stash record: ``(False, None)`` for nothing, or never written."""
    files = (record or {}).get("files") or {}
    kept = files.get(os.path.realpath(path)) or files.get(str(path)) or {}
    was = (kept.get("originals") or {}).get(key) or {}
    return bool(was.get("had")), was.get("value")


# Reasonix at a place

@dataclass(frozen=True)
class Place:
    """Where a Reasonix lives (magpie ``place``): this computer's, or a WSL
    distro's, whose CLI keeps Linux's ``~/.reasonix`` (``REASONIX_HOME``
    there isn't read) and reaches the gateway at an address of its own."""

    id: str = "reasonix"
    name: str = "Reasonix Studio"
    dir: Callable[[], Path] = home
    v1: Optional[Callable[[Wiring], str]] = None
    cold: bool = False
    """A stopped distro's: its files are left unread (that would start it)
    until something is changed there."""
    unreached: Optional[tuple[str, str]] = None
    """Why its folder can't be opened (a link the distro couldn't follow), in
    English and in Chinese: nothing is written."""

    def config(self) -> Path:
        return self.dir() / "config.toml"

    def env(self) -> Path:
        return self.dir() / ".env"

    def gateway(self, at: Wiring) -> str:
        return self.v1(at) if self.v1 is not None else at.base("openai-chat")


HERE = Place()


def _record(place: Place) -> dict[str, Any]:
    from .. import stash
    try:
        return stash.entry(place.id) or {}
    except stash.StashUnreadable:
        return {}


def _wire(at: Wiring, place: Place = HERE) -> list[Write]:
    from ..edit import ConfigUnreadable
    from .engine import AgentConfigError
    if place.unreached:
        raise AgentConfigError(place.unreached[0], zh=place.unreached[1])
    path, env = place.config(), place.env()
    try:
        doc = read_config(path)
    except ConfigUnreadable as exc:
        raise AgentConfigError(str(exc)) from exc
    values = at.values
    model, planner = str(values.get("model") or ""), str(values.get("planner") or "")
    before = dict(at.previous.get("values") or {}) if at.previous else {}
    connected = bool(at.previous) and on_gateway(before)
    on = on_gateway(values)
    if at.syncing:
        current = ours_entry(doc)
        if not on or current is None:
            return []  # Reasonix's own picks only: nothing of OpenProgram's to keep in step
        entry = provider_entry(at.models, str(current.get("default") or ""), str(current.get("effort") or ""),
                               place.gateway(at))
        return _provider_writes(path, env, doc, entry, at.key)
    if on or connected:
        problem = owner_problem(doc, env, connected)
        if problem:
            raise AgentConfigError(problem[0], zh=problem[1])
    for key, value in (("model", model), ("planner", planner)):
        ref = own_ref(value)
        if ref is None or value == before.get(key):
            continue
        known = has_model(doc, ref) or ref in (doc.get("default_model"), (doc.get("agent") or {}).get("planner_model")) \
            or ref in (original(at.previous, path, "default_model")[1], original(at.previous, path, PLANNER)[1])
        if not known:
            raise AgentConfigError(f"Reasonix has no {'planner ' if key == 'planner' else ''}model {ref!r}",
                                   zh=f"Reasonix 没有{'规划' if key == 'planner' else ''}模型 {ref!r}")
    if on:
        effort = str(values.get("effort") or "")
        current = ours_entry(doc) or {}
        if not ours(model):
            effort = str(current.get("effort") or "")  # the Executor's effort stays Reasonix's
        selected = model if ours(model) else planner
        entry = provider_entry(at.models, selected, "" if effort == "auto" else effort, place.gateway(at))
        writes = _provider_writes(path, env, doc, entry, at.key)
    else:
        writes = _takeout_writes(path, env, doc, at.key)
    # each a pick Reasonix's own pickers rewrite, put back while it is still
    # OpenProgram's; one on the user's own model is Reasonix's own setting
    # (:func:`_own_choices`), never put back
    gateway_pick = {"prefix": PROVIDER_ID + "/"}
    sets: dict[str, Any] = {}
    picks: list[Pick] = []
    if ours(model):
        sets["default_model"] = prefixed(model)
        picks.append(Pick(("default_model",), "default_model", gateway_pick))
    if ours(planner):
        sets[PLANNER] = prefixed(planner)
        picks.append(Pick((PLANNER,), PLANNER, gateway_pick))
    if sets:
        writes.insert(1 if on else 0, Write(path, "toml", sets=sets, picks=tuple(picks)))
    at.record[PENDING] = _own_choices(at, path, model, planner, before) or None
    return writes


def _provider_writes(path: Path, env: Path, doc: dict[str, Any], entry: dict[str, Any], key: str) -> list[Write]:
    members = {"providers": Members(match={"name": PROVIDER_ID}, items=[entry])}
    if access_list(doc) is not None:
        members["desktop.provider_access"] = Members(match={"": PROVIDER_ID}, items=[PROVIDER_ID])
    return [Write(path, "toml", members=members, listing=True), Write(env, "dotenv", sets={KEY_ENV: key})]


def _takeout_writes(path: Path, env: Path, doc: dict[str, Any], key: str) -> list[Write]:
    """Neither role on OpenProgram: its provider, its access entry and its
    key go (magpie ``restore``); a key changed since is the user's and stays."""
    members: dict[str, Members] = {}
    deletes: list[str] = []
    if ours_entry(doc) is not None:
        if len(providers(doc)) > 1:
            members["providers"] = Members(match={"name": PROVIDER_ID}, items=[])
        else:
            # its last [[providers]] table goes whole: an empty array left
            # would clash with the next [[providers]] the user adds
            deletes.append("providers")
    access = access_list(doc)
    if access is not None and PROVIDER_ID in access:
        members["desktop.provider_access"] = Members(match={"": PROVIDER_ID}, items=[])
    writes = [Write(path, "toml", members=members, deletes=deletes)] if members or deletes else []
    held, value = env_value(env)
    if held and value == key:
        writes.append(Write(env, "dotenv", deletes=[KEY_ENV]))
    return writes


def _own_choices(at: Wiring, path: Path, model: str, planner: str,
                 before: dict[str, Any]) -> dict[str, Optional[str]]:
    """The picks that are Reasonix's own settings, by key: ``None`` deletes
    it. Carried out as they are picked and never put back (magpie's ``Set``
    of a native model): the user's own Executor or Planner model is written,
    the Planner's off deletes it, and its "" after a pick puts back the
    planner from before OpenProgram's, or none."""
    out: dict[str, Optional[str]] = {}
    native = own_ref(model)
    if native is not None and (model != before.get("model") or not at.previous):
        out["default_model"] = native
    was = str(before.get("planner") or "")
    if planner == was and at.previous:
        return out
    if planner == OFF:
        out[PLANNER] = None
    elif own_ref(planner) is not None:
        out[PLANNER] = own_ref(planner)
    elif not planner and was:
        had, value = original(at.previous, path, PLANNER)
        out[PLANNER] = value if had and isinstance(value, str) and value else None
    return out


def _after(connected: bool, record: dict[str, Any], place: Place = HERE) -> None:
    """Carry out the picks of Reasonix's own settings (:func:`_own_choices`)."""
    choices = record.get(PENDING)
    if not connected or not isinstance(choices, dict) or not choices:
        return
    from .. import stash
    from .model_rows import write_now
    sets = {key: value for key, value in choices.items() if isinstance(value, str)}
    deletes = [key for key, value in choices.items() if value is None]
    write_now([Write(place.config(), "toml", sets=sets, deletes=deletes)])
    stash.update(place.id, **{PENDING: None})


def _unwire(record: dict[str, Any], place: Place = HERE) -> None:
    """Disconnecting refuses a key variable another provider names or
    ``.env`` repeats: which of them is OpenProgram's can't be told (magpie
    ``restore``'s ``checkOwner``)."""
    from ..edit import ConfigUnreadable
    if not on_gateway(dict(record.get("values") or {})):
        return
    doc = read_config(place.config())
    problem = owner_problem(doc, place.env(), True)
    if problem:
        raise ConfigUnreadable(problem[0], zh=problem[1])


def _check(place: Place = HERE) -> str:
    """What keeps a connected Reasonix off the gateway (magpie ``Check``)."""
    from ..edit import ConfigUnreadable
    if place.cold or not on_gateway(dict(_record(place).get("values") or {})):
        return ""
    try:
        doc = read_config(place.config())
    except ConfigUnreadable:
        return tr("Reasonix configuration cannot be read", "无法读取 Reasonix 的配置")
    return tr(*(owner_problem(doc, place.env(), True) or ("", "")))


# Field options (magpie's Executor and Planner Options)

def _doc(place: Place) -> dict[str, Any]:
    from ..edit import ConfigUnreadable
    if place.cold or place.unreached:
        return {}
    try:
        return read_config(place.config())
    except (ConfigUnreadable, OSError):
        return {}


def executor_options(place: Place = HERE) -> list[tuple[str, str]]:
    """The user's own Reasonix providers' models, offered beside
    OpenProgram's (``Field.with_catalog``): with the Executor Reasonix had
    before OpenProgram and the one picked now, wherever they are listed."""
    doc, record = _doc(place), _record(place)
    return _own_options(own_models(doc), _executor_extra(doc, record, place))


def _executor_extra(doc: dict[str, Any], record: dict[str, Any], place: Place) -> list[str]:
    """The Executors of Reasonix's own besides its providers' models: the
    one it has now, the one from before OpenProgram, the one picked."""
    picked = dict(record.get("values") or {})
    had, was = original(record, place.config(), "default_model")
    now = doc.get("default_model")
    return [now if isinstance(now, str) else "", was if had and isinstance(was, str) else "",
            own_ref(str(picked.get("model") or "")) or ""]


def planner_options(place: Place = HERE) -> list[tuple[str, str]]:
    """Off, the user's own models and OpenProgram's: the Planner's choices,
    with the planner Reasonix has now and had before OpenProgram."""
    from ..conversion import enabled_model_refs
    doc, record = _doc(place), _record(place)
    picked = dict(record.get("values") or {})
    had, was = original(record, place.config(), PLANNER)
    current = (doc.get("agent") or {}).get("planner_model") if isinstance(doc.get("agent"), dict) else None
    extra = [*_executor_extra(doc, record, place), str(current or ""), was if had and isinstance(was, str) else "",
             own_ref(str(picked.get("planner") or "")) or ""]
    own = _own_options(own_models(doc), extra)
    catalog = [(row["id"], name(row)) for row in enabled_model_refs()]
    return [(OFF, tr("Off (no separate planner)", "关闭（没有单独的规划模型）")), *own, *catalog]


def read_back(place: Place = HERE) -> dict[str, str]:
    """The Planner Reasonix has of its own while none is picked here, its
    ``agent.planner_model``, laid over the row's picks (``Agent.read_back``,
    magpie's Planner ``Get``); ``{}`` while one is picked or it has none."""
    if str(dict(_record(place).get("values") or {}).get("planner") or ""):
        return {}
    section = _doc(place).get("agent")
    current = section.get("planner_model") if isinstance(section, dict) else None
    if not isinstance(current, str) or not current:
        return {}
    if current.startswith(PROVIDER_ID + "/"):
        return {"planner": current[len(PROVIDER_ID) + 1:]}
    return {"planner": own_value(current)}


def _own_options(refs: list[str], extra: list[str]) -> list[tuple[str, str]]:
    out: list[str] = []
    for ref in [*refs, *extra]:
        if ref and not ref.startswith(PROVIDER_ID + "/") and ref not in out:
            out.append(ref)
    return [(own_value(ref), ref) for ref in out]


def effort_choices(values: dict[str, str]) -> list[str]:
    """The efforts the Executor model takes, after "auto" (Reasonix picks),
    none for a model that doesn't reason or isn't OpenProgram's (magpie's
    effort ``Options``)."""
    from .model_rows import picked
    if not ours(str(values.get("model") or "")):
        return []
    supported = levels(picked(values))
    return ["auto", *supported] if supported else []


# Detection (magpie reasonixDetected): config alone can't tell Studio 2.x and
# the native CLI from the historical npm 1.x client.

def studio_package(path: Path) -> bool:
    """Whether the Electron archive at ``path`` is Reasonix Studio 2.x: its
    package.json alone is read from the asar, never the app launched."""
    try:
        with open(path, "rb") as handle:
            size = os.fstat(handle.fileno()).st_size
            prefix = handle.read(16)
            if len(prefix) < 16 or struct.unpack_from("<I", prefix, 0)[0] != 4:
                return False
            header_size = struct.unpack_from("<I", prefix, 4)[0]
            json_size = struct.unpack_from("<I", prefix, 12)[0]
            if header_size < 8 or header_size > 4 << 20 or header_size > size - 8 or json_size < 2 or json_size > header_size - 8:
                return False
            header = json.loads(handle.read(json_size))
            entry = (header.get("files") or {}).get("package.json") or {}
            offset, length = int(entry.get("offset", -1)), int(entry.get("size", 0))
            data_size = size - 8 - header_size
            if entry.get("unpacked") or length <= 0 or length > 64 << 10 or offset < 0 or offset > data_size \
                    or length > data_size - offset:
                return False
            handle.seek(8 + header_size + offset)
            package = json.loads(handle.read(length))
    except (OSError, ValueError, TypeError, AttributeError):
        return False
    version = str(package.get("version") or "").strip().lstrip("v")
    return package.get("name") == "reasonix-studio-electron" and version.startswith("2.")


_GO_MAGIC = b"\xff Go buildinf:"


def _uvarint(data: bytes, at: int) -> tuple[int, int]:
    value = shift = 0
    while at < len(data) and shift < 64:
        byte = data[at]
        at += 1
        value |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return value, at
        shift += 7
    raise ValueError("bad varint")


def go_main_path(path: str) -> Optional[str]:
    """The main package a Go program was built from (Go's
    ``debug/buildinfo``), ``None`` for a file that isn't one; the build info
    of Go 1.18 on, whose strings sit inline after its header."""
    try:
        with open(path, "rb") as handle, mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ) as data:
            at = data.find(_GO_MAGIC)
            while at >= 0:
                header = data[at:at + 32]
                if len(header) == 32 and header[15] & 0x2:
                    try:
                        size, start = _uvarint(data[at + 32:at + 32 + 10], 0)
                        version = data[at + 32 + start:at + 32 + start + size]
                        rest = at + 32 + start + size
                        size, start = _uvarint(data[rest:rest + 10], 0)
                        info = data[rest + start:rest + start + size].decode("utf-8", "replace")
                    except ValueError:
                        info, version = "", b""
                    if version.startswith(b"go") or version.startswith(b"devel"):
                        if len(info) >= 33 and info[-17] == "\n":
                            info = info[16:-16]
                        for line in info.split("\n"):
                            if line.startswith("path\t"):
                                return line[len("path\t"):]
                        return ""
                at = data.find(_GO_MAGIC, at + 1)
    except (OSError, ValueError):
        return None
    return None


_versions: dict[tuple[str, int, float], bool] = {}
_versions_lock = threading.Lock()


def native_cli(path: str) -> bool:
    """The native Reasonix CLI, 1.39.x or 2.x (magpie ``reasonixCLI``): only
    a Go program built from ``reasonix/cmd/reasonix`` is asked its version,
    once per binary revision; a probe that fails is asked again."""
    try:
        resolved = os.path.realpath(path)
        stat = os.stat(resolved)
    except OSError:
        return False
    import stat as stat_mode
    if not stat_mode.S_ISREG(stat.st_mode):
        return False
    key = (resolved, stat.st_size, stat.st_mtime)
    with _versions_lock:
        if key in _versions:
            return _versions[key]
        main = go_main_path(resolved)
        if main is None:
            return False
        detected = False
        if main == "reasonix/cmd/reasonix":
            try:
                done = subprocess.run([resolved, "--version"], capture_output=True, text=True,
                                      encoding="utf-8", errors="replace", timeout=2)
            except (OSError, subprocess.SubprocessError):
                return False  # retry a failed probe; only a confirmed version is kept
            if done.returncode != 0:
                return False
            version = done.stdout.strip()
            if version.startswith("reasonix v"):
                version = version[len("reasonix v"):]
                detected = version.startswith("2.") or version.startswith("1.39.")
        _versions[key] = detected
        return detected


def _registry_dirs() -> list[Path]:
    """Where Reasonix Studio 2.x is installed, by its uninstall entries in
    the Windows registry (magpie ``reasonixStudioDirs``)."""
    if sys.platform != "win32":
        return []
    import winreg  # noqa: PLC0415 - Windows only
    dirs: list[Path] = []
    roots = (r"Software\Microsoft\Windows\CurrentVersion\Uninstall",
             r"Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall")
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for root in roots:
            try:
                key = winreg.OpenKey(hive, root)
            except OSError:
                continue
            with key:
                index = 0
                while True:
                    try:
                        entry_name = winreg.EnumKey(key, index)
                    except OSError:
                        break
                    index += 1
                    try:
                        with winreg.OpenKey(key, entry_name) as entry:
                            found = _registry_dir(entry)
                    except OSError:
                        continue
                    if found is not None:
                        dirs.append(found)
    return dirs


def _registry_dir(entry: Any) -> Optional[Path]:
    import winreg  # noqa: PLC0415 - Windows only

    def value(field: str) -> str:
        try:
            return str(winreg.QueryValueEx(entry, field)[0] or "")
        except OSError:
            return ""
    return studio_dir(value("DisplayName"), value("DisplayVersion"), value("InstallLocation"), value("DisplayIcon"))


def studio_dir(display: str, version: str, location: str, icon: str) -> Optional[Path]:
    """The folder an uninstall entry of Studio 2.x names: its install
    location, else its icon's folder; ``None`` for another program's."""
    if not studio_release(display, version):
        return None
    folder = location
    if not folder:
        if "," in icon:
            icon = icon[:icon.rindex(",")]
        if icon:
            import ntpath  # a Windows path, whichever OS reads it
            folder = ntpath.dirname(icon.strip('"'))
    return Path(folder) if folder and (os.path.isabs(folder) or re.match(r"^[A-Za-z]:[\\/]", folder)) else None


def studio_release(display: str, version: str) -> bool:
    """An uninstall entry of Reasonix Studio 2.x (magpie ``reasonixStudioRelease``)."""
    named = display == "Reasonix Studio" or display.startswith("Reasonix Studio ")
    return named and version.strip().removeprefix("v").startswith("2.")


#: The names Studio's program has in its Windows folder.
STUDIO_EXES = ("Reasonix Studio.exe", "reasonix-studio.exe")


def _studio_archives() -> list[Path]:
    """Where Studio 2.x's app archive is, for each install of it found: on
    Windows only a folder that holds its exe too."""
    if sys.platform == "darwin":
        return [folder / "Reasonix Studio.app" / "Contents" / "Resources" / "app.asar"
                for folder in (Path("/Applications"), Path.home() / "Applications")]
    if sys.platform.startswith("linux"):
        found = []
        for program in ("reasonix-studio", "reasonix-studio-electron"):
            where = find_tool(program)
            if where:
                found.append(Path(os.path.realpath(where)).parent / "resources" / "app.asar")
        return found
    if sys.platform == "win32":
        return [folder / "resources" / "app.asar" for folder in _registry_dirs()
                if any((folder / exe).is_file() for exe in STUDIO_EXES)]
    return []


def detected() -> bool:
    if any(studio_package(archive) for archive in _studio_archives()):
        return True
    where = find_tool("reasonix")
    return bool(where) and native_cli(where)


def _held() -> list[Path]:
    return [archive for archive in _studio_archives() if archive.exists()]


def agent_at(place: Place, *, detect: Callable[[], bool], held_at: Callable[[], list[Path]] = lambda: [],
             notice: Callable[[], str] = lambda: tr(NOTICE, NOTICE_ZH)) -> Agent:
    """Reasonix at ``place``."""
    from .model_rows import choice
    return Agent(
        id=place.id, name=place.name, icon="reasonix",
        aliases=("reasonix-studio",) if place is HERE else (), kind="app",
        protocol="openai-chat", bin="reasonix", dir=place.dir, path=place.config,
        fields=[Field("model", "Executor", options=lambda: executor_options(place), with_catalog=True),
                Field("planner", "Planner", quiet=True, options=lambda: planner_options(place), with_catalog=True),
                Field("effort", "Effort", quiet=True, options=choice(place.id, effort_choices))],
        ua=("reasonix",), before_copy=True, wire=lambda at: _wire(at, place),
        notice=notice, notice_off=notice, held_at=held_at,
        check=lambda: _check(place), unwire=lambda record: _unwire(record, place),
        after=lambda connected, record: _after(connected, record, place),
        # Studio 2.x or the native CLI; config alone can't tell them from npm 1.x
        detect=detect, detect_only=True, read_back=lambda: read_back(place),
    )


def agent() -> Agent:
    return agent_at(HERE, detect=detected, held_at=_held)


def extra_agents() -> list[Agent]:
    """Reasonix in each WSL distro that has it (``reasonix_wsl.py``)."""
    from .reasonix_wsl import agents
    return agents()
