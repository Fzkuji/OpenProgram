"""Tuanjie Cowork (codely.tuanjie.cn, Unity China's coworker app; ``~/.codely/settings.json``).

After yetone/magpie ``internal/agent/tuanjiecowork.go`` (MIT License,
Copyright (c) yetone). Tuanjie Cowork is a Tauri app,
``dev.codelycowork.desktop``, whose core runs Codely sessions. Its models of
one's own are its Settings' Custom Models, kept in ``~/.codely/settings.json``
(the core's settings path; read at 2.1.6-stable). The file is read afresh on
every lookup and written whole, JSON with two-space indent, other keys kept::

    "customModelProviders": [{"id": "custom-provider", "name": …, "baseUrl": …, "apiKey": …,
      "authType": "openai", "flashModelId"?, "multimodalModelId"?}, …],
    "customModels": [{"id": …, "model": …, "providerId": …, "displayName": …,
      "roles": ["model"], "wireApi": "chat"|"responses"|"messages", "supportsMultimodal": …}, …]

A model's id is unique across providers. A session on one is started with
its provider's baseUrl and key as ``OPENAI_BASE_URL`` and ``OPENAI_API_KEY``,
and Cowork lists a provider's models at ``baseUrl + /models`` when baseUrl
ends in ``/v1``.

So connecting adds a provider and a model of OpenProgram's own, both with id
``openprogram``: the gateway's ``/v1`` with a key naming Cowork, and the
model picked, on chat completions. A name, roles or other fields given them
in Cowork stay. The user's providers and models stay as they are, and an id
``openprogram`` of the user's own is theirs: nothing is written over it.
Which model a chat is on is Cowork's own pick in its model menu (per
workspace, by model id), which OpenProgram doesn't write: the user picks
"<model> (openprogram)" there once, and since the id stays ``openprogram``, a
model changed here later is the one Cowork's pick then sends. Cowork's
startup migrations only move models with no providerId, so these entries are
left alone.

The provider with OpenProgram's id is OpenProgram's by a key the gateway
takes (its key for Cowork, or another of the gateway's own the user put
there), or by the gateway's address, its host spelled ``127.0.0.1`` or
``localhost``: connecting takes it over and writes this gateway's own
address and key there.

What is drift is magpie's ``Check``, nothing more: while that provider is
OpenProgram's, its model gone, or the provider's ``baseUrl`` or ``apiKey``
no longer reaching the gateway (a key the gateway takes and a proxy in front
of it both still do). Every other field of the two entries is Cowork's to
change, and a provider the user has made their own again is no drift at
all. A sync writes only while the provider is OpenProgram's and its model is
there (magpie ``Sync``), and keeps the model the file has.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from openprogram.host._platform.language import tr
from openprogram.state.files.text_encoding import read_text

from .base import Agent, App, Members, Wiring, Write

ID = "openprogram"
PROVIDERS = "customModelProviders"
MODELS = "customModels"
APP = App("dev.codelycowork.desktop", ("Tuanjie Cowork.app",))
#: Its app process: the .app's cowork, the Windows build's cowork.exe.
PROCESS = (r"Tuanjie Cowork\.app/Contents/MacOS/cowork", r"(^|[/\\])cowork\.exe")


def home() -> Path:
    return Path.home() / ".codely"


def config_path() -> Path:
    return home() / "settings.json"


def _find(doc: dict[str, Any], key: str, field: str, value: str) -> dict[str, Any] | None:
    for entry in doc.get(key) or []:
        if isinstance(entry, dict) and entry.get(field) == value:
            return entry
    return None


def _wire(at: Wiring) -> list[Write]:
    from .engine import AgentConfigError
    path, v1 = config_path(), at.base("openai-chat")
    try:
        doc = json.loads(read_text(path) or "{}")
    except (OSError, ValueError):
        doc = {}
    if not isinstance(doc, dict):
        raise AgentConfigError(f"{path} isn't settings Tuanjie Cowork reads, so OpenProgram leaves it alone",
                               zh=f"{path} 不是 Tuanjie Cowork 可以读取的设置，因此 OpenProgram 不作更改")
    provider = _find(doc, PROVIDERS, "id", ID)
    pick = at.model
    if at.syncing:
        # nothing of OpenProgram's to keep in step unless its provider and
        # model are there; the model is the one the file has (magpie Sync)
        if provider is None or not mine(provider, v1, at.key) or _ours(doc) is None:
            return []
        pick = str(_ours(doc).get("model") or "") or pick
    # the provider with OpenProgram's id is OpenProgram's by a key the
    # gateway takes, or by the gateway's address
    if provider is not None and not mine(provider, v1, at.key):
        raise AgentConfigError(f"Tuanjie Cowork has a model provider of its own with the id {ID} ({path}), "
                               "so OpenProgram leaves it alone",
                               zh=f"Tuanjie Cowork 已有自己的模型服务商使用 ID {ID}（{path}），因此 OpenProgram 不作更改")
    model = _find(doc, MODELS, "id", ID)
    if model is not None and model.get("providerId") != ID:
        raise AgentConfigError(f"Tuanjie Cowork has a model of its own with the id {ID} ({path}), "
                               "so OpenProgram leaves it alone",
                               zh=f"Tuanjie Cowork 已有自己的模型使用 ID {ID}（{path}），因此 OpenProgram 不作更改")
    model = _find(doc, MODELS, "providerId", ID) if model is None else model
    pv: dict[str, Any] = dict(provider or {})
    pv.update({"id": ID, "baseUrl": v1, "apiKey": at.key, "authType": "openai"})
    if not pv.get("name"):
        pv["name"] = ID
    sees = next((bool(m.get("vision")) for m in at.models if m["id"] == pick), False)
    mv: dict[str, Any] = dict(model or {})
    mv.update({"id": ID, "providerId": ID, "model": pick, "displayName": pick,
               "wireApi": "chat", "supportsMultimodal": sees})
    if not isinstance(mv.get("roles"), list) or not mv["roles"]:
        mv["roles"] = ["model"]
    # what is drift is _check's alone (magpie Check): the entries are never
    # compared with what was written
    return [Write(path, "json", members={
        PROVIDERS: Members({"id": ID}, [dict(sorted(pv.items()))], checked=False),
        MODELS: Members({"providerId": ID}, [dict(sorted(mv.items()))], checked=False),
    })]


def _ours(doc: dict[str, Any]) -> dict[str, Any] | None:
    """OpenProgram's model, where it is: the entry with its id, on its provider."""
    model = _find(doc, MODELS, "id", ID)
    return model if model is not None and model.get("providerId") == ID else None


def key_holds(value: Any, want: str) -> bool:
    """``value``, where OpenProgram wrote ``want``, still opens the gateway:
    ``want`` itself or another key the gateway takes (magpie ``keyHolds``)."""
    from ..keys import verify_gateway_key
    return isinstance(value, str) and bool(value) and (value == want or verify_gateway_key(value))


def mine(provider: dict[str, Any], v1: str, key: str) -> bool:
    """The provider with OpenProgram's id is OpenProgram's: by a key the
    gateway takes, or by the gateway's address."""
    from .kun import same_gateway
    base = provider.get("baseUrl")
    return key_holds(provider.get("apiKey"), key) or (isinstance(base, str) and same_gateway(base, v1))


def reaches(value: str, want: str, key: str) -> bool:
    """``value`` is another way to the gateway at ``want``: one that chains
    to it, or a proxy in front of it that the gateway answers through or
    hasn't been asked at yet (magpie ``reachesMagpie``)."""
    from . import reach
    if reach.chains_to_gateway(value, want):
        return True
    proxy, ok = reach.proxy_base(value, want)
    if not ok:
        return False
    answered, known = reach.gateway_at(proxy, want, key)
    return answered or not known


def wiring_off(entry: dict[str, Any], v1: str, key: str) -> str:
    """What of the provider no longer reaches the gateway, ``""`` for
    nothing (magpie ``wiringOff`` over ``baseUrl`` and ``apiKey``)."""
    for field, want in (("baseUrl", v1), ("apiKey", key)):
        value = entry.get(field)
        value = value if isinstance(value, str) else ""
        if key_holds(value, want) or (value and reaches(value, want, key)):
            continue
        where = tr(f"Tuanjie Cowork's {field} (settings.json)", f"Tuanjie Cowork 的 {field}（settings.json）")
        if not value:
            return tr(f"{where} is gone, so it no longer reaches OpenProgram", f"{where}已不存在，因此不再连接到 OpenProgram")
        if "url" in field.lower():
            return tr(f"{where} is {value}, not OpenProgram's gateway at {want}", f"{where}是 {value}，不是 OpenProgram 的网关 {want}")
        return tr(f"{where} was changed, so OpenProgram's gateway won't take its requests",
                  f"{where}已被更改，因此 OpenProgram 的网关不会接受它的请求")
    return ""


def check(v1: str, key: str) -> str:
    """What keeps a connected Cowork off the gateway, ``""`` for nothing
    (magpie ``Check``): nothing while the provider with OpenProgram's id isn't
    OpenProgram's; else its model gone, or its address or key off."""
    try:
        doc = json.loads(read_text(config_path()) or "{}")
    except (OSError, ValueError):
        doc = {}
    doc = doc if isinstance(doc, dict) else {}
    provider = _find(doc, PROVIDERS, "id", ID)
    if provider is None or not mine(provider, v1, key):
        return ""
    if _ours(doc) is None:
        return tr("Tuanjie Cowork's OpenProgram model (settings.json) is gone, so it no longer reaches OpenProgram",
                  "Tuanjie Cowork 的 OpenProgram 模型（settings.json）已不存在，因此不再连接到 OpenProgram")
    return wiring_off(provider, v1, key)


def _notice() -> str:
    from .running import any_running
    if any_running(*PROCESS):
        return tr("Pick OpenProgram's model in Tuanjie Cowork's model menu; if it isn't there yet, restart Tuanjie Cowork.",
                  "请在 Tuanjie Cowork 的模型菜单中选择 OpenProgram 的模型；如果还没有列出，请重启 Tuanjie Cowork。")
    return ""


def _app_installed() -> bool:
    """Its desktop app is installed here, on any system (magpie ``HasApp``)."""
    from .desktop_apps import installed
    return installed(APP)


def _detect() -> bool:
    """Its folder once it has run, else its app."""
    return home().is_dir() or _app_installed()


def agent() -> Agent:
    made: Agent

    def _check() -> str:
        from ..address import worker_base_url
        from .engine import agent_key
        at = Wiring(agent=made, values={}, worker=worker_base_url(stable=True), key=agent_key(made), models=[])
        return check(at.base("openai-chat"), at.key)

    made = Agent(
        id="tuanjie-cowork", name="Tuanjie Cowork", icon="tuanjie-cowork-color",
        aliases=("tuanjie", "tjcowork", "codely-cowork", "tuanjiecowork"), kind="app", protocol="openai-chat",
        dir=home, path=config_path, named_key=True, detect=_detect, wire=_wire, notice=_notice, check=_check,
    )
    return made
