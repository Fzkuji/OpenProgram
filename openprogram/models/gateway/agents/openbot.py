"""OpenBot (nightly-labs/openbot), an Electron workspace that runs Codex,
Claude, OpenCode and other agents and lists the user's own OpenAI-compatible
endpoints in its model picker.

After yetone/magpie ``internal/agent/openbot.go`` (MIT License, Copyright (c)
yetone). OpenBot keeps those endpoints in ``openbot-custom-providers-v1.json``
in Electron's userData folder: ``~/Library/Application Support/OpenBot`` on
a Mac, ``%APPDATA%\\OpenBot`` on Windows, ``~/.config/OpenBot`` on Linux
(src/main/index.ts; v0.58.0, model capability fields from v0.74.0). The file
(custom-provider-store.ts)::

    {"version":1,"providers":[{"id":"openprogram","name":"OpenProgram",
      "baseUrl":"http://127.0.0.1:<port>/gateway/agent/openbot/openai/v1",
      "models":[{"id":"<model>","name":"<name>","contextWindow":<n>,
        "maxOutput":<n>,"reasoningEfforts":["low","high"],
        "inputs":["image","pdf"]},…],
      "secret":null}]}

``version`` must be 1: a file OpenBot can't parse leaves it with no
endpoints and refuses every save, so a file it couldn't read is left alone
the same way. An entry's key and headers are one ciphertext, ``secret``,
sealed with Electron's safeStorage (the Keychain, DPAPI), which OpenProgram
doesn't open, so its entry has none: OpenBot hands it to OpenCode keyless.
Its address, ``/gateway/agent/openbot/``, names OpenBot where OpenCode sends
OpenCode's User-Agent, and lets it in with no key from this computer while
it is connected (``Agent.keyless``, magpie ``AgentPath``). OpenProgram's entry sits
in the list beside the user's own (``Members``), and a secret, a name or a
harness the user gave it in OpenBot stays.

OpenBot's list decoders fail closed: one entry or model it wouldn't accept
empties the whole list. So the models are the ones picked for it (its
Models field), at most 64, each with an id OpenBot takes as
``openprogram/<id>`` (ASCII letters, digits and ``._:/[],=-``, at most 160),
and a context window only inside its 1,024 to 100,000,000.

Each model also says what it takes (modelSchema, from v0.74.0; an older
OpenBot drops the keys). ``maxOutput`` is written only inside 256 to
1,000,000 and below the context window beside it. ``inputs`` is image (a
model that sees) and pdf (its catalog lists pdf), in that order; a known
text-only model writes ``[]``, which OpenCode reads as text-only, where a
missing field lets it send images. ``reasoningEfforts`` is the model's
levels OpenBot names (none … max, in that order; light and extra_high as low
and xhigh, which the gateway fits back; ultra and unknown words left out). A
model that doesn't think, or whose levels OpenBot doesn't name, writes
``[]``; one that thinks with no levels leaves it out, so OpenCode offers low,
medium and high and the gateway fits them. A value the user wrote by hand on
one of OpenProgram's models stays (:func:`kept_models`, magpie
``openBotKept``): one OpenProgram never wrote there is theirs.

OpenBot reads the file once, when it starts, and writes it whole from what
it holds only when an endpoint is saved, edited or removed there. So a
change shows after a restart, and an endpoint saved in OpenBot before that
writes OpenProgram's entry out again: the notice says both. The model is
picked in OpenBot's own picker, so the row is a switch: on puts
OpenProgram's models in that picker.
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import Any, Optional

from openprogram.host._platform.language import tr
from openprogram.state.files.text_encoding import read_text

from .base import Agent, App, Members, Wiring, Write
from .model_rows import listed, listed_field
from .opencode_format import PROVIDER_ID, config_home, unreadable

FILE = "openbot-custom-providers-v1.json"
MAX_MODELS = 64
MODEL_ID = re.compile(r"^[A-Za-z0-9._:/\[\],=-]+$")
APP = App("app.openbot.desktop", ("OpenBot.app",))
#: OpenBot's process: the .app's and the .exe's OpenBot, the AppImage's openbot.
PROCESS = r"(^|/)(OpenBot|openbot)( |$)"
#: The reasoning levels OpenBot takes, weakest first (isCustomProviderModelEfforts);
#: a list in any other order is refused.
EFFORT_ORDER = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
#: A vendor's own word for a level, as the gateway reads it (magpie ``catalog.EffortLevel``).
EFFORT_ALIASES = {"light": "low", "extra_high": "xhigh", "extra-high": "xhigh", "off": "none"}
#: The input kinds OpenBot takes, in the only order it accepts (isCustomProviderInputs).
INPUT_ORDER = ("image", "pdf")
#: The model fields a value the user wrote by hand on stays in.
KEPT_FIELDS = ("maxOutput", "inputs", "reasoningEfforts")
#: How many values of one field the record of those OpenProgram wrote keeps.
REMEMBERED = 8


def home() -> Path:
    """OpenBot's userData folder, as Electron finds it."""
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "OpenBot"
    if sys.platform == "win32":
        appdata = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        return Path(appdata) / "OpenBot"
    return config_home() / "OpenBot"


def config_path() -> Path:
    return home() / FILE


def windows_app() -> bool:
    """OpenBot's installer has put it where it installs it for one user,
    ``%LOCALAPPDATA%\\Programs\\<its name>``, or for all of them (magpie
    ``openBotWindowsApp``)."""
    if sys.platform != "win32":
        return False
    folders = []
    if os.environ.get("LOCALAPPDATA"):
        folders.append(Path(os.environ["LOCALAPPDATA"]) / "Programs")
    for variable in ("ProgramW6432", "ProgramFiles"):
        if os.environ.get(variable):
            folders.append(Path(os.environ[variable]))
    return any((folder / name / "OpenBot.exe").is_file() for folder in folders for name in ("OpenBot", "openbot"))


def _current(path: Path) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """The file as it is and OpenProgram's entry in it; one OpenBot wouldn't
    read is left alone."""
    try:
        raw = read_text(path)
    except FileNotFoundError:
        return {}, None
    except OSError as exc:
        raise unreadable(path, str(exc)) from exc
    if not raw.strip():
        return {}, None
    try:
        doc = json.loads(raw)
    except ValueError:
        doc = None
    if not isinstance(doc, dict):
        raise unreadable(path, "isn't JSON OpenBot reads", zh="不是 OpenBot 可以读取的 JSON")
    if doc.get("version") != 1 or isinstance(doc.get("version"), bool):
        raise unreadable(path, f"says version {doc.get('version')!r}, not the 1 OpenBot reads, so it is left alone",
                         zh=f"版本是 {doc.get('version')!r}，不是 OpenBot 读取的版本 1，因此保持原样")
    providers = doc.get("providers")
    if not isinstance(providers, list):
        raise unreadable(path, "providers is not a list", zh="providers 不是列表")
    ours = next((p for p in providers if isinstance(p, dict) and p.get("id") == PROVIDER_ID), None)
    return doc, ours


def efforts(levels: list[Any]) -> list[str]:
    """The levels OpenBot offers of ``levels``, in its order, read lower
    case; ultra and words it doesn't name are left out (magpie ``openBotEfforts``)."""
    have = set()
    for level in levels:
        word = str(level or "").strip().lower()
        word = EFFORT_ALIASES.get(word, word)
        if word in EFFORT_ORDER:
            have.add(word)
    return [level for level in EFFORT_ORDER if level in have]


def effort_field(model: dict[str, Any]) -> Optional[list[str]]:
    """The ``reasoningEfforts`` to write: the levels OpenBot names, else
    ``[]`` (OpenCode sends no reasoning_effort), except a model that thinks
    with no levels, left out so OpenCode offers low, medium and high and the
    gateway fits them (magpie ``openBotEffortField``)."""
    levels = list(model.get("thinking_levels") or [])
    got = efforts(levels)
    if got:
        return got
    if model.get("reasoning") and not levels:
        return None
    return []


def inputs(model: dict[str, Any]) -> Optional[list[str]]:
    """The kinds the model takes that OpenBot names: image when it sees, pdf
    when its catalog lists pdf. None is ``[]`` when its input is known, so
    OpenCode sends no image to a text-only model, and left out when not
    (magpie ``openBotInputs``)."""
    listed_kinds = [str(kind) for kind in (model.get("input") or [])]
    out = [kind for kind in INPUT_ORDER
           if (kind == "image" and model.get("vision")) or (kind != "image" and kind in listed_kinds)]
    if out:
        return out
    return [] if listed_kinds else None


def models_for(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The models OpenBot would list, at most 64, as OpenBot writes each."""
    models: list[dict[str, Any]] = []
    seen: set[str] = set()
    for model in rows:
        model_id = model.get("id") or ""
        if (not model_id or model_id in seen or len(model_id) > 128
                or len(PROVIDER_ID) + 1 + len(model_id) > 160 or not MODEL_ID.match(model_id)):
            continue
        seen.add(model_id)
        name = model.get("name") or ""
        if not name or len(name) > 160:
            name = model_id
        item: dict[str, Any] = {"id": model_id, "name": name}
        window = int(model.get("context_window") or 0)
        if 1024 <= window <= 100_000_000:
            item["contextWindow"] = window
        output = int(model.get("max_tokens") or 0)
        # OpenBot ignores maxOutput with no window and wants it below one
        if item.get("contextWindow") and 256 <= output <= 1_000_000 and output < item["contextWindow"]:
            item["maxOutput"] = output
        reasoning = effort_field(model)
        if reasoning is not None:
            item["reasoningEfforts"] = reasoning
        kinds = inputs(model)
        if kinds is not None:
            item["inputs"] = kinds
        models.append(item)
        if len(models) == MAX_MODELS:
            break
    return models


def _compact(value: Any) -> str:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)


def _fits(field: str, value: Any) -> bool:
    """A value of the file's that field can hold: a positive whole number for
    ``maxOutput``, a list of words for the others."""
    if field == "maxOutput":
        return isinstance(value, int) and not isinstance(value, bool) and value > 0
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def kept_models(models: list[dict[str, Any]], have: Any,
                wrote: dict[str, Any]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """``models`` with a ``maxOutput``, ``inputs`` or ``reasoningEfforts`` the
    user wrote by hand on one of OpenProgram's models in OpenBot's file kept,
    where ``have`` is OpenProgram's models there now, and the record of what
    OpenProgram has written into those fields (magpie ``openBotKept``). A
    value is the user's when it is none OpenProgram has written there: with no
    record, a value in the file is the user's too. A field missing from the
    file is never the user's, as OpenBot writes its whole list again from
    what it read at start."""
    current = {m.get("id"): m for m in have if isinstance(m, dict) and isinstance(m.get("id"), str)} \
        if isinstance(have, list) else {}
    record: dict[str, Any] = {}
    out = []
    for model in models:
        model = dict(model)
        was_all = wrote.get(model["id"]) if isinstance(wrote.get(model["id"]), dict) else {}
        for field in KEPT_FIELDS:
            want = _compact(model[field]) if field in model else ""
            was = [str(v) for v in was_all.get(field) or [] if isinstance(v, str)]
            kept = False
            there = current.get(model["id"], {})
            if field in there:
                found = _compact(there[field])
                if found != want and found not in was and _fits(field, there[field]):
                    model[field] = there[field]
                    kept = True
            if not kept and want and want not in was:
                was = [*was, want][-REMEMBERED:]
            if was:
                record.setdefault(model["id"], {})[field] = was
        out.append(model)
    return out, record


def entry(at: Wiring, have: dict[str, Any] | None = None) -> dict[str, Any]:
    """OpenProgram's entry: the gateway's Chat Completions on OpenBot's own
    path, its key in the address and none in ``secret``, and the models picked
    for it that OpenBot would list, at most 64; a name, harness or secret the
    user gave it there kept, and a model field they wrote by hand."""
    have = have or {}
    models, at.record["wrote_models"] = kept_models(
        models_for(listed(at.values, at.models)), have.get("models"), at.previous.get("wrote_models") or {})
    out: dict[str, Any] = {"id": PROVIDER_ID, "name": "OpenProgram", "baseUrl": at.base("openai-chat"),
                           "models": models, "secret": None}
    if isinstance(have.get("name"), str) and have["name"]:
        out["name"] = have["name"]
    if isinstance(have.get("harness"), str):
        out["harness"] = have["harness"]
    if isinstance(have.get("secret"), str):
        out["secret"] = have["secret"]
    return out


def _wire(at: Wiring) -> list[Write]:
    path = config_path()
    doc, ours = _current(path)
    # the version stays: OpenBot reads no file without it, and a provider of
    # the user's own may be beside OpenProgram's by the time it goes
    keep: dict[str, Any] = {} if "version" in doc else {"version": 1}
    ours_only = Members(match={"id": PROVIDER_ID}, items=[entry(at, ours)], keep_place=True, key="id",
                        kept=("name", "harness", "secret"))
    return [Write(path, "json", keep=keep, members={"providers": ours_only}, listing=True)]


def _unwire(record: dict[str, Any]) -> None:
    """OpenProgram's entry out of the file, however OpenBot has rewritten it
    since, and the file too where OpenProgram made it and nothing but the
    version and an empty list is left, which OpenBot starts on without a
    file as well (magpie ``openBotUnwire``)."""
    from .. import edit
    from ..edit import ConfigText, ConfigUnreadable
    path = config_path()
    kept = (record.get("files") or {}).get(str(path)) or {}
    try:
        doc, ours = _current(path)
    except ConfigUnreadable:  # a file OpenBot can't read is left as it is
        return
    if ours is None:
        return
    providers = [p for p in doc["providers"] if not (isinstance(p, dict) and p.get("id") == PROVIDER_ID)]
    if not providers and kept.get("absent") and not (set(doc) - {"version", "providers"}):
        path.unlink(missing_ok=True)
        return
    text = ConfigText.read(path)
    text.write(edit.edit("json", text.text, sets={"providers": providers}, where=str(path)))


def _notice() -> str:
    """Said while OpenBot may be running: Windows can't be asked what runs
    (magpie ``Running``)."""
    from .running import any_running
    if sys.platform == "win32" or any_running(PROCESS):
        return tr("OpenBot reads its custom endpoints at start-up — restart OpenBot to see OpenProgram's models in its "
                  "model picker, before adding or editing an endpoint there.",
                  "OpenBot 在启动时读取自定义端点；请重启 OpenBot，在模型菜单中查看 OpenProgram 的模型，然后再在那里添加或编辑端点。")
    return ""


def agent() -> Agent:
    return Agent(
        id="openbot", name="OpenBot", icon="openbot", aliases=("open-bot",), kind="app",
        protocol="openai-chat", dir=home, path=config_path,
        # a switch: the model is picked in OpenBot's own picker, which lists
        # the models picked for it here (magpie's provider field, ListsModels)
        fields=[listed_field()],
        keyless=True, app=APP, wire=_wire, unwire=_unwire, notice=_notice, detect=windows_app,
    )
