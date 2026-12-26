"""OpenMausBot (``$OMB_DATA_DIR/config.json``, default ``~/.openmausbot``).

After yetone/magpie ``internal/agent/openmausbot.go`` and
``openmausbot_bots.go`` (MIT License, Copyright (c) yetone).

OpenMausBot (milind-soni/OpenMausBot, an Electron chat app whose bots run the
CLIs installed on the computer) keeps its settings in config.json in its data
folder: ``$OMB_DATA_DIR``, else ``~/.openmausbot`` on every system. Each
engine a bot can run on is an instance of a driver in that file's
``instances`` map; with none saved it runs its default fleet.

Its Claude bots run Claude Code isolated, with only the sign-in keys of
``~/.claude/settings.json`` carried over, so a Claude Code wired to the
gateway reached it already, but its picker listed Claude's own models alone.
So OpenProgram is an engine of its own there, ``openprogram``, written as
OpenMausBot's own "Claude endpoint" writes one: a claudeAgent instance with
access ``custom``, a Claude home of its own under the data folder,
``requireApiKey``, the gateway's address and a key naming OpenMausBot as
``ANTHROPIC_BASE_URL``, ``ANTHROPIC_AUTH_TOKEN`` and ``ANTHROPIC_API_KEY``,
and the models picked for it in ``endpointModels``, its picker, spelled as
Claude Code takes them (a dotted Claude version dashed, a 1M model marked
``[1m]``). An instance with any of those keys owns its routing: neither the
user's settings nor a provider switch in OpenMausBot's environment reaches
it. The Claude Code it runs sends Claude Code's User-Agent under a key naming
OpenMausBot; the gateway still treats it as Claude Code's
(:func:`claude_code_inside`).

A claudeAgent engine runs the claude CLI. Where OpenMausBot has none to run
(:func:`claude_cli`), OpenProgram's engine is OpenMausBot's own
OpenAI-compatible one instead: it calls the gateway's ``/v1`` itself and
needs no CLI, the models in ``managedModels``. A claudeAgent engine with no
CLI to run is written over so; one on the OpenAI-compatible driver stays on
it, so a bot's engine never changes under it twice. Its bots' choices on the
engine (bots.json, routines.json, config.json's defaults) are moved over
then: an effort becomes the variant of that name and a model the id the
engine lists for it, written only while OpenMausBot isn't running, else once
it has quit for a Restart.

The engine's name, colour, icon, on/off, the keys OpenProgram doesn't write
and the environment beside the routing are the user's, and so is the model
picked first (``ANTHROPIC_MODEL``) while it is still listed. The row is a
switch: on lists the models picked for OpenMausBot (its Models field).

A saved map is the whole fleet: one holding OpenProgram's alone would take
every other engine away. So when the file has none, OpenProgram writes the
default fleet beside its own, as OpenMausBot itself does when the user adds
an engine, and turning it off takes the map out again while it is still that
fleet (the map is written whole as well as the engine, and only a map still
as written is taken out).

OpenMausBot reads the file when it starts, and writes its whole map of
engines, as it holds it, when the user changes one in its Settings. So every
change, Disconnect too, is refused while it runs; a sync writes
anyway, and one OpenMausBot writes over is written again by the keeper
(:func:`keep`). One running on an older list than the file's offers a
Restart on its row.
"""
from __future__ import annotations

import json
import os
import re
import sys
import threading
from pathlib import Path
from typing import Any, Callable, Optional

from openprogram.host._platform.language import tr
from openprogram.state.files.text_encoding import read_text

from .. import edit
from ..edit import ConfigText, ConfigUnreadable
from .base import Agent, App, Wiring, Write, find_tool
from .json_kept import merge_theirs
from .model_rows import listed, listed_field

AGENT_ID = "openmausbot"
ENGINE_ID = "openprogram"
ENGINE = f"instances.{ENGINE_ID}"

#: OpenMausBot's DEFAULT_FLEET (server/instance-fleets.ts, API_KEY_FLEET in
#: its place), the engines it runs while its file saves none.
FLEET: dict[str, Any] = json.loads("""{
  "grok": {"driver": "grokAgent"},
  "kimi": {"driver": "kimiAgent"},
  "droid": {"driver": "droidAgent"},
  "cursor": {"driver": "cursorAgent"},
  "githubCopilot": {"driver": "copilotAgent"},
  "commandCode": {"driver": "commandCodeAgent"},
  "claude": {"driver": "claudeAgent"},
  "codex": {"driver": "codex"},
  "chatgpt": {"driver": "codex", "displayName": "ChatGPT plan", "config": {"authMode": "chatgpt-plan"}},
  "antigravity": {"driver": "antigravityAgent"},
  "opencodeGo": {"driver": "opencodeGo"},
  "openaiCompat": {"driver": "openai-compat"},
  "mistral": {"driver": "mistral"},
  "cerebras": {"driver": "cerebras"},
  "groq": {"driver": "groq"},
  "greenference": {"driver": "greenference"},
  "meta": {"driver": "meta"},
  "deepseek": {"driver": "deepseekAgent"},
  "museCode": {"driver": "museCode"},
  "openai": {"driver": "openai-compat", "displayName": "OpenAI", "access": "api", "icon": {"kind": "preset", "preset": "openai"},
    "config": {"url": "https://api.openai.com/v1", "apiKeyEnv": "OMB_OPENAI_API_KEY", "catalog": "openai"}},
  "claudeApi": {"driver": "claudeAgent", "displayName": "Claude (API key)", "access": "api", "icon": {"kind": "preset", "preset": "anthropic"},
    "config": {"requireApiKey": true}},
  "xaiApi": {"driver": "grok", "displayName": "xAI", "access": "api", "icon": {"kind": "preset", "preset": "xai"}},
  "openrouter": {"driver": "openai-compat", "displayName": "OpenRouter", "access": "api", "icon": {"kind": "preset", "preset": "openrouter"},
    "config": {"url": "https://openrouter.ai/api/v1", "apiKeyEnv": "OMB_OPENROUTER_API_KEY"}},
  "qwen": {"driver": "qwenAgent"},
  "hermes": {"driver": "hermesAgent"},
  "cline": {"driver": "clineAgent"},
  "pi": {"driver": "piAgent"}
}""")

#: The model id OpenMausBot takes for a Claude endpoint (CLAUDE_MODEL_ID);
#: one other id in the list makes it refuse the whole engine.
MODEL_ID = re.compile(r"^[a-z0-9][a-z0-9._:/-]*(?:\[1m\])?$", re.IGNORECASE)

#: The environment that picks Claude Code's endpoint and sign-in
#: (CLAUDE_ROUTING_ENV): OpenProgram's on its engine, so none of the user's stays.
ROUTING = ("ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY", "ANTHROPIC_CUSTOM_HEADERS",
           "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY")

#: OpenMausBot's OpenAI-compatible driver, which calls a model's API itself
#: and needs no CLI (magpie ``ombAPIDriver``).
API_DRIVER = "openai-compat"
#: What an engine moved to another driver keeps of the one before: a Claude
#: endpoint's config and environment mean nothing to the other.
KEPT_ACROSS = ("displayName", "accentColor", "icon", "enabled", "hidden")

#: OpenMausBot's app as ps lists it: the Mac bundle's executable, the Linux one.
PROCESSES = (r"OpenMausBot\.app/Contents/MacOS/OpenMausBot( |$)", r"^([^ ]*/)?openmausbot( |$)")
WIN_EXE = "OpenMausBot.exe"

#: A change refused while OpenMausBot runs.
RUNNING = "OpenMausBot writes its engines back over what OpenProgram writes now: quit OpenMausBot, then try again"
RUNNING_ZH = "OpenMausBot 会用自己的引擎设置覆盖 OpenProgram 现在写入的内容：请退出 OpenMausBot，然后重试"


def data_dir() -> Path:
    """``$OMB_DATA_DIR`` (only an absolute path: OpenMausBot takes it as written), else ``~/.openmausbot``."""
    value = (os.environ.get("OMB_DATA_DIR") or "").strip()
    if value and os.path.isabs(value):
        return Path(value)
    return Path.home() / ".openmausbot"


def config_path() -> Path:
    return data_dir() / "config.json"


def windows_app() -> bool:
    """OpenMausBot's per-user Windows install (NSIS, the package's name under Programs)."""
    local = os.environ.get("LOCALAPPDATA")
    return sys.platform == "win32" and bool(local) and \
        (Path(local) / "Programs" / "openmausbot" / "OpenMausBot.exe").is_file()


def running() -> bool:
    """OpenMausBot is open (magpie ``ombRunning``). On Windows one that can't
    be read isn't seen, and the notice asks to quit it first."""
    from .running import any_running, win_pids
    return bool(win_pids(WIN_EXE)) if sys.platform == "win32" else any_running(*PROCESSES)


def bots_held() -> bool:
    """OpenMausBot may be running, so its bots' files are left alone: yes on
    Windows, where :func:`running` can miss it (magpie ``ombBotsHeld``)."""
    if sys.platform == "win32":
        return True
    from .running import any_running
    return any_running(*PROCESSES)


# The file

def _doc(path: Optional[Path] = None) -> dict[str, Any]:
    path = path or config_path()
    try:
        text = ConfigText.read(path)
        doc = edit.load("json", text.text, str(path)) if text.text.strip() else {}
    except (OSError, ConfigUnreadable):
        return {}
    return doc if isinstance(doc, dict) else {}


def _engine_now(doc: dict[str, Any]) -> Optional[dict[str, Any]]:
    present, engine = edit.get_path(doc, ENGINE)
    return engine if present and isinstance(engine, dict) else None


def driver(doc: dict[str, Any]) -> str:
    """The driver of OpenProgram's engine in the file, ``""`` with none."""
    engine = _engine_now(doc) or {}
    return engine.get("driver") if isinstance(engine.get("driver"), str) else ""


def inherited_cli(doc: dict[str, Any]) -> str:
    """The Claude Code the user gave OpenMausBot (inheritedCli): the cli of
    the first claudeAgent that is no endpoint."""
    instances = doc.get("instances") if isinstance(doc.get("instances"), dict) else {}
    for engine_id in sorted(instances):
        engine = instances[engine_id] if isinstance(instances[engine_id], dict) else {}
        config = engine.get("config") if isinstance(engine.get("config"), dict) else {}
        if engine_id == ENGINE_ID or engine.get("driver") != "claudeAgent" or "endpointModels" in config:
            continue
        if isinstance(config.get("cli"), str) and config["cli"]:
            return config["cli"]
    return ""


def _claude_cli(doc: dict[str, Any], folder: Path) -> bool:
    """OpenMausBot has a claude CLI to run a claudeAgent engine with, as it
    looks for one (server/drivers/claude.ts, server/env-path.ts): the one a
    Claude engine of the user's names, the copy it installed in its own
    folder (tools/npm under its data folder), or claude on PATH and in the
    folders it adds to it (magpie ``ombClaudeCLI``)."""
    cli = inherited_cli(doc)
    if cli:
        if os.path.isabs(cli) and os.path.isfile(cli) or not os.path.isabs(cli) and find_tool(cli):
            return True
    own = folder / "tools" / "npm"
    if sys.platform != "win32":
        own = own / "bin"
    dirs = [own, Path.home() / ".claude" / "local"]
    if sys.platform != "win32":
        dirs += [Path("/opt/homebrew/bin"), Path("/usr/local/bin")]
    names = ("claude.cmd", "claude.exe", "claude") if sys.platform == "win32" else ("claude",)
    for where in dirs:
        for name in names:
            if (where / name).is_file():
                return True
    return bool(find_tool("claude"))


#: Whether OpenMausBot has a claude CLI to run (tests say).
claude_cli: Callable[[dict[str, Any], Path], bool] = _claude_cli


def on_api(doc: dict[str, Any], folder: Optional[Path] = None) -> bool:
    """OpenProgram's engine is to be OpenAI-compatible: it is already, or
    OpenMausBot has no Claude Code to run it as a Claude endpoint (magpie
    ``ombOnAPI``)."""
    return driver(doc) == API_DRIVER or not claude_cli(doc, folder or data_dir())


# The models

def _rows(values: dict[str, str], rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return listed(values, rows)


def _marked(row: dict[str, Any]) -> str:
    """The row's id, ``[1m]`` after it for a model of a 1M window (magpie ``claude1MFor``)."""
    ref = str(row.get("id") or "")
    if not ref or ref.endswith("[1m]"):
        return ref
    window = row.get("context_window")
    return ref + "[1m]" if isinstance(window, (int, float)) and window >= 1_000_000 else ref


def claude_models(values: dict[str, str], rows: list[dict[str, Any]]) -> list[str]:
    """The models OpenMausBot's picker lists for a Claude endpoint, spelled as
    Claude Code takes them, a 1M one marked ``[1m]``; an id OpenMausBot
    wouldn't take is left out (magpie ``ombModels``)."""
    from ..desktop import claude_spelled
    served = [str(row.get("id") or "") for row in rows]
    out: list[str] = []
    for row in _rows(values, rows):
        ref = claude_spelled(_marked(row), served)
        if ref and MODEL_ID.match(ref) and ref not in out:
            out.append(ref)
    return out


def api_models(values: dict[str, str], rows: list[dict[str, Any]]) -> list[str]:
    """The models listed for an OpenAI-compatible engine: as the gateway's
    ``/v1`` serves them (magpie ``ombAPIModels``)."""
    out: list[str] = []
    for row in _rows(values, rows):
        ref = str(row.get("id") or "").strip()
        if ref and ref not in out:
            out.append(ref)
    return out


def wanted(values: dict[str, str], rows: list[dict[str, Any]], doc: dict[str, Any]) -> list[str]:
    """The models OpenProgram lists in its engine, as the engine it is to be takes them."""
    return api_models(values, rows) if on_api(doc) else claude_models(values, rows)


def saved(doc: dict[str, Any]) -> list[str]:
    """The models OpenProgram's engine lists in the file: a Claude endpoint's
    ``endpointModels``, an OpenAI-compatible engine's ``managedModels``."""
    key = "managedModels" if driver(doc) == API_DRIVER else "endpointModels"
    have = ((_engine_now(doc) or {}).get("config") or {}).get(key)
    return [m for m in have if isinstance(m, str)] if isinstance(have, list) else []


# The engine

def instance(at: Wiring, doc: dict[str, Any]) -> Optional[dict[str, Any]]:
    """OpenProgram's engine in the shape OpenMausBot's own Claude endpoint
    has, or its OpenAI-compatible one where it has no Claude Code to run;
    ``None`` with no model it would take (magpie ``ombInstanceJSON``)."""
    if on_api(doc):
        listed_ids = api_models(at.values, at.models)
        if not listed_ids:
            return None
        # access "custom": where OpenMausBot listed OpenProgram's engine before
        return {"driver": API_DRIVER, "displayName": "OpenProgram", "access": "custom",
                "config": {"url": at.base("openai-chat"), "key": at.key, "managedModels": listed_ids}}
    listed_ids = claude_models(at.values, at.models)
    if not listed_ids:
        return None
    config: dict[str, Any] = {"configDir": str(data_dir() / "providers" / ENGINE_ID), "requireApiKey": True,
                              "endpointModels": listed_ids}
    cli = inherited_cli(doc)
    if cli:
        config["cli"] = cli
    # a key naming OpenMausBot: the Claude Code it runs says nothing of it
    return {"driver": "claudeAgent", "displayName": "OpenProgram", "access": "custom", "config": config,
            "environment": {"ANTHROPIC_BASE_URL": at.base("anthropic"), "ANTHROPIC_AUTH_TOKEN": at.key,
                            # Claude Code's own sign-in check needs a key it knows
                            "ANTHROPIC_API_KEY": at.key, "ANTHROPIC_MODEL": listed_ids[0]}}


def merged(at: Wiring, doc: dict[str, Any]) -> Optional[dict[str, Any]]:
    """The engine as :func:`instance` writes it, merged into the one the file
    has (magpie ``ombMerged``): its name, colour, icon, on/off, the keys
    OpenProgram doesn't write and the environment beside the routing are the
    user's, and so is the model picked first while it is still listed. The
    routing, the Claude home and the models are OpenProgram's. One moved to
    another driver keeps only its name, colour, icon and on/off."""
    want = instance(at, doc)
    if want is None:
        return None
    have = _engine_now(doc)
    if have is None:
        return want
    have = dict(have)
    if have.get("driver") != want["driver"]:
        have = {key: value for key, value in have.items() if key in KEPT_ACROSS}
    if "displayName" in have:
        want.pop("displayName")  # the user's once they renamed it
    if want["driver"] == API_DRIVER:
        return merge_theirs(have, want)
    theirs = have.get("environment")
    if isinstance(theirs, dict):
        env = want["environment"]
        models = want["config"]["endpointModels"]
        for key, value in theirs.items():
            if not isinstance(value, str) or key in ROUTING:
                continue
            if key == "ANTHROPIC_MODEL":
                if value in models:
                    env[key] = value
            else:
                env[key] = value
    return merge_theirs(have, want, whole=("environment",))


def _wire(at: Wiring) -> list[Write]:
    from .engine import AgentConfigError
    path = config_path()
    if not at.syncing and running():
        raise AgentConfigError(RUNNING, zh=RUNNING_ZH)
    try:
        doc = edit.load("json", ConfigText.read(path).text, str(path))
    except ConfigUnreadable:
        doc = {}  # the engine reads it again and refuses
    doc = doc if isinstance(doc, dict) else {}
    present, instances = edit.get_path(doc, "instances")
    if present and not isinstance(instances, dict):
        raise AgentConfigError(f"{path}'s instances isn't a map of engines, so OpenProgram leaves it alone",
                               zh=f"{path} 中的 instances 不是引擎映射，因此 OpenProgram 不作更改")
    engine = merged(at, doc)
    if engine is None:
        raise AgentConfigError("no OpenProgram model OpenMausBot can list: pick models for OpenMausBot first",
                               zh="OpenProgram 没有 OpenMausBot 可以列出的模型：请先为 OpenMausBot 选择模型")
    # the default fleet beside the engine when the file saves none, written
    # whole: off takes it out again while it is still that fleet
    wrote = ((at.previous.get("files") or {}).get(str(path)) or {}).get("wrote") or {}
    ours = wrote.get("instances", {}).get("set") if isinstance(wrote.get("instances"), dict) else None
    sets: dict[str, Any] = {}
    at.record["fleet"] = bool(at.previous.get("fleet"))
    if not instances or (ours is not None and instances == ours):
        whole = dict(FLEET) if not instances else {k: v for k, v in instances.items() if k != ENGINE_ID}
        whole[ENGINE_ID] = engine
        sets["instances"] = whole
        at.record["fleet"] = at.record["fleet"] or not instances
    # the engine its own object as well, so off takes it out whatever became
    # of the fleet; what the user added inside it stays (Write.owns) but for
    # what a move to another driver leaves behind
    sets[ENGINE] = engine
    gone = [f"{ENGINE}.{key}" for key in (_engine_now(doc) or {}) if key not in engine]
    return [Write(path, "json", sets=sets, deletes=gone, listing=True, owns=(ENGINE,))]


def _unwired(record: dict[str, Any]) -> None:
    """The default fleet OpenProgram wrote with its engine goes while the rest
    is still that fleet, so OpenMausBot runs its defaults again as they are
    then (magpie ``ombUnwire``)."""
    if not record.get("fleet"):
        return
    path = config_path()
    text = ConfigText.read(path)
    if not text.exists:
        return
    try:
        doc = edit.load("json", text.text, str(path))
    except ConfigUnreadable:
        return
    if isinstance(doc, dict) and doc.get("instances") == FLEET:
        text.write(edit.edit("json", text.text, deletes=["instances"], where=str(path)))


def _unwire(record: dict[str, Any]) -> None:
    """Refused while OpenMausBot runs, which would write its own copy back
    over the file (magpie's provider field refuses Disconnect too)."""
    if running():
        from .engine import AgentConfigError
        raise AgentConfigError(RUNNING, zh=RUNNING_ZH)


def _notice() -> str:
    """Said while OpenMausBot may be running; on Windows always, as
    :func:`running` can miss it (magpie ``Running``)."""
    from .running import any_running
    if sys.platform == "win32" or any_running(*PROCESSES):
        return tr("OpenMausBot reads its engines when it starts and writes back the ones it holds when you change "
                  "one in it — quit OpenMausBot before changing this, then open it and pick OpenProgram as a "
                  "bot's engine.",
                  "OpenMausBot 在启动时读取引擎，并在你更改其中一个时写回它保留的引擎；请在更改之前退出 OpenMausBot，然后打开它，把 OpenProgram 选为 Bot 的引擎。")
    return ""


# The bots' choices (openmausbot_bots.go)

#: OpenMausBot's files that hold a model choice of a bot's.
BOT_FILES = ("bots.json", "routines.json", "config.json")
#: The reasoning variants OpenMausBot's OpenAI-compatible driver offers a
#: model in managedModels: the levels its claude driver offered as efforts.
VARIANTS = ("low", "medium", "high", "xhigh", "max")


def moved_models(rows: list[dict[str, Any]]) -> dict[str, str]:
    """Each id the Claude endpoint listed (Claude Code's spelling, a 1M one
    marked ``[1m]``) to the id the OpenAI-compatible engine lists for it
    (magpie ``ombMovedModels``)."""
    from ..desktop import claude_spelled
    served = [str(row.get("id") or "") for row in rows]
    out: dict[str, str] = {}
    for row in rows:
        ref = str(row.get("id") or "").strip()
        if not ref:
            continue
        for old in (claude_spelled(_marked(row), served), claude_spelled(ref, served), _marked(row)):
            if old not in out and old != ref:
                out[old] = ref
    return out


def model_for(model: str, api: list[str], moved: dict[str, str], served: list[str]) -> str:
    """The id among ``api`` for ``model``, saved under the Claude endpoint;
    ``model`` itself when ``api`` has it or has none for it (magpie ``ombModelFor``)."""
    from ..desktop import claude_undashed
    if model in api:
        return model
    if moved.get(model) in api:
        return moved[model]
    bare = model[:-4] if model.endswith("[1m]") else model
    for candidate in (claude_undashed(bare, served), bare):
        if candidate and candidate in api:
            return candidate
    return model


# A JSON value with where it is in the text, so a choice is rewritten in
# place and the rest of the file stays byte for byte.

_WS = re.compile(r"[ \t\n\r]*")
_SCALAR = re.compile(r"-?(?:0|[1-9]\d*)(?:\.\d+)?(?:[eE][-+]?\d+)?|true|false|null")


class _Node:
    __slots__ = ("start", "end", "kind", "members", "items", "value")

    def __init__(self, start: int, end: int, kind: str) -> None:
        self.start, self.end, self.kind = start, end, kind
        self.members: list[tuple[str, int, int, "_Node"]] = []  # key, key's raw start and end, value
        self.items: list[_Node] = []
        self.value: Any = None


def _parse(text: str, i: int) -> _Node:
    i = _WS.match(text, i).end()
    if i >= len(text):
        raise ValueError("end of text")
    ch = text[i]
    if ch == "{":
        node = _Node(i, i, "object")
        i = _WS.match(text, i + 1).end()
        if text[i:i + 1] == "}":
            node.end = i + 1
            return node
        while True:
            i = _WS.match(text, i).end()
            if text[i:i + 1] != '"':
                raise ValueError("a key")
            key, after = json.decoder.scanstring(text, i + 1)
            key_start = i
            i = _WS.match(text, after).end()
            if text[i:i + 1] != ":":
                raise ValueError("a colon")
            value = _parse(text, i + 1)
            node.members.append((key, key_start, after, value))
            i = _WS.match(text, value.end).end()
            if text[i:i + 1] == ",":
                i += 1
                continue
            if text[i:i + 1] == "}":
                node.end = i + 1
                return node
            raise ValueError("a comma")
    if ch == "[":
        node = _Node(i, i, "array")
        i = _WS.match(text, i + 1).end()
        if text[i:i + 1] == "]":
            node.end = i + 1
            return node
        while True:
            item = _parse(text, i)
            node.items.append(item)
            i = _WS.match(text, item.end).end()
            if text[i:i + 1] == ",":
                i += 1
                continue
            if text[i:i + 1] == "]":
                node.end = i + 1
                return node
            raise ValueError("a comma")
    if ch == '"':
        value, end = json.decoder.scanstring(text, i + 1)
        node = _Node(i, end, "string")
        node.value = value
        return node
    found = _SCALAR.match(text, i)
    if not found:
        raise ValueError("a value")
    node = _Node(i, found.end(), "scalar")
    node.value = json.loads(found.group(0))
    return node


def _member(node: _Node, key: str) -> list[_Node]:
    return [value for name, _, _, value in node.members if name == key] if node.kind == "object" else []


def _json_text(value: str) -> str:
    """``value`` as JSON.stringify writes it."""
    return json.dumps(value, ensure_ascii=False)


def _choice(text: str, sel: _Node, api: list[str], moved: dict[str, str], served: list[str]) -> str:
    """A model choice as the OpenAI-compatible engine takes it, its members
    in their order; ``""`` when it isn't on OpenProgram's engine or needs no
    change (magpie ``ombChoice``): an effort becomes the variant of its name
    (dropped where there is a variant already, or no such variant), the
    model the id the engine lists for it."""
    if sel.kind != "object":
        return ""
    engine = _member(sel, "instanceId")
    if not engine or engine[-1].kind != "string" or engine[-1].value != ENGINE_ID:
        return ""
    efforts, variants, models = _member(sel, "effort"), _member(sel, "variant"), _member(sel, "model")
    model = models[-1] if models else None
    to = model_for(model.value, api, moved, served) if model is not None and model.kind == "string" else None
    if not efforts and (to is None or to == model.value):
        return ""
    parts: list[str] = []
    for name, key_start, key_end, value in sel.members:
        raw_key = text[key_start:key_end]
        if name == "model" and value.kind == "string":
            parts.append(raw_key + ":" + _json_text(model_for(value.value, api, moved, served)))
            continue
        if name == "effort":
            if value.kind == "string" and not variants and value.value in VARIANTS:
                parts.append('"variant":' + _json_text(value.value))
            continue
        parts.append(raw_key + ":" + text[value.start:value.end])
    return "{" + ",".join(parts) + "}"


def bots_fixed(name: str, text: str, api: list[str], moved: dict[str, str], served: list[str]) -> Optional[str]:
    """``text``, OpenMausBot's file ``name``, with every model choice on
    OpenProgram's engine as its OpenAI-compatible driver takes it, the rest
    byte for byte as it was; ``None`` when nothing changes or the file can't
    be read as that file (magpie ``ombBotsFixed``)."""
    try:
        root = _parse(text, 0)
        if _WS.match(text, root.end).end() != len(text):
            return None
    except ValueError:
        return None
    sels: list[_Node] = []
    if name == "bots.json":
        if root.kind != "array":
            return None
        for bot in root.items:
            sels += _member(bot, "modelSelection")
            for backups in _member(bot, "fallback"):
                sels += backups.items
            for tasks in _member(bot, "tasks"):
                for task in tasks.items:
                    sels += _member(task, "modelSelection")
    elif name == "routines.json":
        if root.kind != "object":
            return None
        for routines in _member(root, "routines"):
            for routine in routines.items:
                sels += _member(routine, "modelSelection")
    elif name == "config.json":
        if root.kind != "object":
            return None
        sels += _member(root, "defaultModelSelection")
        for recovery in _member(root, "automaticRecovery"):
            sels += _member(recovery, "backup")
        for defaults in _member(root, "newBotDefaults"):
            for profile in _member(defaults, "profile"):
                sels += _member(profile, "modelSelection")
    else:
        return None
    out = text
    changed = False
    for sel in sorted(sels, key=lambda node: node.start, reverse=True):
        rewritten = _choice(text, sel, api, moved, served)
        if not rewritten:
            continue
        out = out[:sel.start] + rewritten + out[sel.end:]
        changed = True
    if not changed:
        return None
    try:
        json.loads(out)
    except ValueError:
        return None
    return out


def bots_wanted(doc: dict[str, Any], folder: Path, rows: list[dict[str, Any]]) -> dict[Path, str]:
    """Each bot file in ``folder`` with a choice to move to OpenProgram's
    engine, as it is to be written; none while the engine isn't
    OpenAI-compatible (magpie ``ombBotsWanted``)."""
    if driver(doc) != API_DRIVER:
        return {}
    api = saved(doc)
    if not api:
        return {}
    moved: Optional[dict[str, str]] = None
    served = [str(row.get("id") or "") for row in rows]
    out: dict[Path, str] = {}
    for name in BOT_FILES:
        path = folder / name
        try:
            text = read_text(path)
        except (OSError, UnicodeDecodeError):
            continue
        if f'"{ENGINE_ID}"' not in text:
            continue
        if moved is None:
            moved = moved_models(rows)
        fixed = bots_fixed(name, text, api, moved, served)
        if fixed is not None:
            out[path] = fixed
    return out


_seen_lock = threading.Lock()
_seen: dict[str, Any] = {"key": "", "was": False}


def bots_pending(doc: dict[str, Any], folder: Path, rows: list[dict[str, Any]]) -> bool:
    """A bot's choice is still to be moved to OpenProgram's engine, read
    again only when the files or the engine's list changed (bots.json holds
    every thread of every bot; magpie ``ombBotsPending``)."""
    if driver(doc) != API_DRIVER:
        return False
    parts = [str(folder), *saved(doc)]
    for name in BOT_FILES:
        try:
            st = (folder / name).stat()
        except OSError:
            continue
        parts.append(f"{name} {st.st_mtime_ns} {st.st_size}")
    key = "\n".join(parts)
    with _seen_lock:
        if _seen["key"] == key:
            return bool(_seen["was"])
    was = bool(bots_wanted(doc, folder, rows))
    with _seen_lock:
        _seen.update(key=key, was=was)
    return was


def move_bots(rows: Optional[list[dict[str, Any]]] = None) -> None:
    """Write the bots' choices over to OpenProgram's engine, each file
    through a temp file and a rename. The caller knows OpenMausBot isn't
    running (magpie ``ombMoveBots``)."""
    if rows is None:
        from ..conversion import enabled_model_refs
        rows = enabled_model_refs()
    for path, text in bots_wanted(_doc(), data_dir(), rows).items():
        try:
            ConfigText.read(path).write(text)
        except (OSError, ConfigUnreadable):
            pass
    with _seen_lock:
        _seen["key"] = ""


def move_bots_idle(rows: Optional[list[dict[str, Any]]] = None) -> None:
    """:func:`move_bots` while OpenMausBot isn't running (magpie ``ombMoveBotsIdle``)."""
    if rows is None:
        from ..conversion import enabled_model_refs
        rows = enabled_model_refs()
    if not bots_pending(_doc(), data_dir(), rows) or bots_held():
        return
    move_bots(rows)


def _after(written: bool, record: dict[str, Any]) -> None:
    if written:
        move_bots_idle()


def after_quit() -> None:
    """Run by a Restart once OpenMausBot has quit and before it opens again
    (magpie ``appQuitDone``): its bots' choices are moved to OpenProgram's
    engine as it is now, while it can't write them back."""
    move_bots()


#: OpenMausBot's macOS bundle (electron-builder.yml's appId).
APP = App("com.openmausbot.app", ("OpenMausBot.app",))


# The keeper

def list_stale(values: dict[str, str], rows: list[dict[str, Any]], doc: dict[str, Any]) -> bool:
    """OpenProgram's engine lists other models than OpenProgram does for
    OpenMausBot, or is a Claude endpoint with no Claude Code to run (magpie
    ``ombListStale``): OpenMausBot writes back the list it held since it
    started when the user changes an engine in it."""
    want = wanted(values, rows, doc)
    if not want:
        return False
    if on_api(doc) and driver(doc) != API_DRIVER:
        return True
    return sorted(saved(doc)) != sorted(want)


def _ours(at: Wiring, doc: dict[str, Any]) -> bool:
    """The engine in the file is on this instance's gateway: not another
    OpenProgram's, nor taken off by hand."""
    engine = _engine_now(doc) or {}
    if engine.get("driver") == API_DRIVER:
        return (engine.get("config") or {}).get("url") == at.base("openai-chat")
    return (engine.get("environment") or {}).get("ANTHROPIC_BASE_URL") == at.base("anthropic")


def keep() -> None:
    """Write the engine's models again when OpenMausBot wrote a list over them,
    or move it to the OpenAI-compatible driver once there is no Claude Code
    to run, the model picked staying; else move the bots' choices once
    OpenMausBot is closed (magpie ``KeepOpenMausBotListed``)."""
    from . import find
    from .engine import AgentConfigError, sync, wiring
    from .. import stash
    record = stash.entry(AGENT_ID) or {}
    agent_ = find(AGENT_ID)
    if agent_ is None or not record:
        return
    at = wiring(agent_, dict(record.get("values") or {}))
    doc = _doc()
    if _engine_now(doc) is None or not _ours(at, doc):
        return
    if list_stale(at.values, at.models, doc):
        try:
            sync(AGENT_ID)
        except AgentConfigError:
            pass
        return
    move_bots_idle(at.models)


# Claude Code inside another agent (magpie gateway ``claudeCodeInside``)

#: The agents whose Claude Code has handling of its own at the gateway.
CLAUDE_OWN = ("claude_code", "claude_desktop")


def claude_code_inside(headers: Any, agent: str) -> bool:
    """Whether a request is Claude Code's own (its User-Agent) sent under a
    key or address naming another agent: an app that runs the real Claude
    Code as its engine, given a key of its own so its requests are counted
    as the app's (OpenMausBot's engine). What the gateway does for Claude
    Code alone (its subagents' and tiers' models) still applies to it."""
    if not agent or agent in CLAUDE_OWN or agent in ("anthropic", "openai-chat", "openai-responses"):
        return False
    user_agent = str((headers.get("user-agent") if headers is not None else "") or "").strip().lower()
    return user_agent.startswith(("claude-cli/", "claude-code/"))


def agent() -> Agent:
    return Agent(
        id=AGENT_ID, name="OpenMausBot", icon="openmausbot", aliases=("omb", "openmaus", "open-maus-bot"),
        kind="app", protocol="anthropic", dir=data_dir, path=config_path, fields=[listed_field()],
        detect=windows_app, named_key=True, wire=_wire, unwire=_unwire, notice=_notice, app=APP, keep=keep,
        after=_after, unwired=_unwired, after_quit=after_quit,
    )
