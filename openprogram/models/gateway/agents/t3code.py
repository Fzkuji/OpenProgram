"""T3 Code (``$T3CODE_HOME/userdata/settings.json``, default ``~/.t3``).

After yetone/magpie ``internal/agent/t3code.go``, ``internal/appdir/t3code.go``
and the parts of ``internal/agent/claude.go`` it reads Claude Code's settings
with (``claudeEffortsFor``, ``claude1MFor``, ``claudeBaseURLIn``,
``claudeCloud``) (MIT License, Copyright (c) yetone).

T3 Code (pingdotgg/t3code, a GUI that drives Claude Code, Codex, Cursor and
others) keeps its settings in ``~/.t3/userdata/settings.json``, a sparse JSON
file its server watches and reloads on an outside edit. Each provider it
lists is an instance of a driver, and besides the built-in ones (keyed by the
driver, ``claudeAgent``, ``codex``, …) it takes instances of one's own::

    {"providerInstances":{"<id>":{"driver":"claudeAgent","displayName":…,
      "enabled":true,"environment":[{"name":…,"value":…,"sensitive":false}],
      "config":{"customModels":[{"slug":…,"name":…,"capabilities":
        {"optionDescriptors":[{"id":"effort","type":"select",…}]}}]}}}}

T3 Code is turned on and off, with no model of its own to pick: its models
are the ones picked for it (the Models field, :func:`model_rows.listed`),
every enabled model while none is picked.

A claudeAgent instance runs Claude Code (the user's ``~/.claude`` settings
read as Claude Code reads them) with the instance's environment added, and
lists Claude's models and its custom models, each sent as Claude Code's
model. So OpenProgram is an instance of its own, ``openprogram``: Claude Code
pointed at the gateway (``ANTHROPIC_BASE_URL`` and the agent's key), every
model picked for T3 one of its custom models, a dotted Claude version spelled
with dashes as Claude Code reads it and one with a 1M window marked ``[1m]``,
with a Reasoning pick of the levels Claude Code sends that model at and a
Thinking switch (:func:`capabilities`). It is OpenProgram's alone: the user's
own instances, their custom models and T3's other keys stay as they are,
and turning it off takes the whole instance out. A binary path or Claude
home the user gave T3's own Claude is carried over, so it runs the same
Claude Code. Claude Code applies its own settings' env over the instance env
T3 adds, so the gateway is also put in the instance's launch arguments as an
inline ``--settings`` (flag settings win over settings files,
:func:`claude_args`); a ``--settings`` of the user's naming a file is theirs.
What setting the instance again can't change (an administrator's base URL,
a base URL in Claude Code's settings beside the user's own ``--settings``
file, a cloud provider switch) is said, never written (:func:`check`).

T3 Code runs each thread on the harness of the instance its model is picked
from, so OpenProgram has a Codex instance too, ``openprogram-codex``
(OpenProgram · Codex): a codex instance whose ``launchArgs``, which T3 passes
to ``codex app-server`` and ``codex exec``, are Codex's own ``-c`` overrides
making the gateway its model provider (with the header Codex offers its
image tool for) and OpenProgram's model catalog for T3
(``openprogram-codex-models.json`` beside settings.json) its catalog, once
that catalog can be made (it needs Codex's base instructions, as the Codex
wiring does). The user's ``~/.codex/config.toml`` isn't written. One the user
removed in T3 isn't brought back while T3 Code stays connected, only by
connecting again.

Each instance's name, whether it is on, and every key OpenProgram doesn't
write are the user's once set: they stay through every connect and sync.
"""
from __future__ import annotations

import copy
import json
import os
import re
import sys
from pathlib import Path
from typing import Any, Optional

from openprogram.host._platform.language import tr

from .. import edit
from ..edit import ConfigText, ConfigUnreadable
from . import model_rows
from .base import Agent, Wiring, Write

INSTANCE_ID = "openprogram"
CODEX_INSTANCE_ID = "openprogram-codex"
INSTANCE = f"providerInstances.{INSTANCE_ID}"
CODEX_INSTANCE = f"providerInstances.{CODEX_INSTANCE_ID}"
CATALOG_NAME = "openprogram-codex-models.json"
#: The stash fact that says OpenProgram wrote its Codex instance (magpie
#: ``t3CodexOffered``): one gone after that the user removed in T3.
CODEX_OFFERED = "t3_codex_offered"

#: Claude Code's effort levels, in order (magpie ``claudeEfforts``).
CLAUDE_EFFORTS = ("low", "medium", "high", "xhigh", "max")
#: T3 Code's names for Claude Code's levels, as its own Claude models show them.
EFFORT_LABELS = {"low": "Low", "medium": "Medium", "high": "High", "xhigh": "Extra High", "max": "Max"}
#: Auto mode's review (magpie ``claudeReviewEnv``) and tool search (``claudeSearchEnv``).
REVIEW_ENV = "CLAUDE_CODE_AUTO_MODE_SERVER"
SEARCH_ENV = "ENABLE_TOOL_SEARCH"
#: The variables of the instance OpenProgram sets; tool search is its only
#: until the user gives it a value there.
OWN_ENV = ("ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN", REVIEW_ENV)
#: Claude Code's switches that send its requests to a cloud in place of
#: ``ANTHROPIC_BASE_URL``, and the cloud each names (magpie
#: ``agentenv.ClaudeProviders``, ``claudeClouds``; Claude Code 2.1.300's).
CLAUDE_CLOUDS = {
    "CLAUDE_CODE_USE_BEDROCK": "Amazon Bedrock",
    "CLAUDE_CODE_USE_VERTEX": "Google Vertex AI",
    "CLAUDE_CODE_USE_FOUNDRY": "Microsoft Foundry",
    "CLAUDE_CODE_USE_ANTHROPIC_AWS": "Claude Platform on AWS",
    "CLAUDE_CODE_USE_ANTHROPIC_GOOGLE_CLOUD": "Claude Platform on Google Cloud",
    "CLAUDE_CODE_USE_MANTLE": "Amazon Bedrock (Mantle)",
}
CLAUDE_PROVIDERS = tuple(CLAUDE_CLOUDS)
#: Claude Code's mark on a model it takes for a 1M window.
MARK_1M = "[1m]"
LONG_WINDOW = 1_000_000


def base() -> Path:
    """T3 Code's folder: ``$T3CODE_HOME``, a leading ``~`` being home, else ``~/.t3``."""
    value = os.environ.get("T3CODE_HOME") or ""
    if not value:
        return Path.home() / ".t3"
    if value.startswith("~"):
        return Path(str(Path.home()) + value[1:])
    return Path(value)


def config_path() -> Path:
    return base() / "userdata" / "settings.json"


def catalog_path(path: Path) -> Path:
    """The model catalog of OpenProgram's Codex instance, beside settings.json."""
    return path.parent / CATALOG_NAME


def t3_app() -> bool:
    """T3 Code's app is in a Mac's Applications, by the names its builds take."""
    if sys.platform != "darwin":
        return False
    for folder in (Path("/Applications"), Path.home() / "Applications"):
        for name in ("T3 Code (Alpha).app", "T3 Code.app"):
            if (folder / name).exists():
                return True
    return False


# T3 Code's tokenizeCliArgs (packages/shared/src/cliArgs.ts)

def split_args(text: str) -> list[tuple[str, int, int]]:
    """T3 Code's tokenizer: each argument of ``text`` and where it is (from, to)."""
    out: list[tuple[str, int, int]] = []
    cur, quote, quoted, start = "", "", False, -1
    i = 0
    while i < len(text):
        c = text[i]
        if quote:
            if c == quote:
                quote, quoted = "", True
            elif c == "\\" and quote == '"' and i + 1 < len(text) and text[i + 1] in '"\\$`':
                cur += text[i + 1]
                i += 1
            else:
                cur += c
            i += 1
            continue
        if start < 0 and not c.isspace():
            start = i
        if c in "'\"":
            quote, quoted = c, True
        elif c.isspace():
            if cur or quoted:
                out.append((cur, start, i))
            cur, quoted, start = "", False, -1
        elif c == "\\" and i + 1 < len(text) and (text[i + 1].isspace() or text[i + 1] in "'\""):
            cur += text[i + 1]
            i += 1
        else:
            cur += c
        i += 1
    if cur or quoted:
        out.append((cur, start, len(text)))
    return out


def settings_of(args: str) -> tuple[bool, int, int, Optional[dict[str, Any]]]:
    """The ``--settings`` T3 Code reads from a Claude instance's launchArgs:
    ``(there, from, to, inline JSON)`` — the last one, ``--append-system-prompt``
    taking the argument after it whatever it is, nothing after a bare ``--``
    read; inline is ``None`` when it names a file (the user's own)."""
    toks = split_args(args)
    found: tuple[bool, int, int, Optional[dict[str, Any]]] = (False, 0, 0, None)
    i = 0
    while i < len(toks):
        value = toks[i][0]
        if value == "--":
            break
        if not value.startswith("--"):
            i += 1
            continue
        start = toks[i][1]
        name, eq, val = value[2:].partition("=")
        end, has = toks[i][2], bool(eq)
        if not eq and i + 1 < len(toks) and (name == "append-system-prompt" or not toks[i + 1][0].startswith("--")):
            val, end, has = toks[i + 1][0], toks[i + 1][2], True
            i += 1
        if name == "settings":
            inline = None
            stripped = val.strip()
            if has and stripped.startswith("{"):
                try:
                    parsed = json.loads(stripped)
                    inline = parsed if isinstance(parsed, dict) else None
                except ValueError:
                    inline = None
            found = (True, start, end, inline)
        i += 1
    return found


def quote(value: str) -> str:
    """``value`` as one argument for T3 Code's tokenizer: single quotes unless it has one."""
    if "'" not in value:
        return f"'{value}'"
    for a, b in (("\\", "\\\\"), ('"', '\\"'), ("$", "\\$"), ("`", "\\`")):
        value = value.replace(a, b)
    return f'"{value}"'


def claude_args(args: str, gw: str, key: str) -> tuple[str, bool]:
    """``args``, the launch arguments of OpenProgram's Claude instance, with the
    gateway and its key in the env of their ``--settings``, so Claude Code takes
    them as flag settings, which win over its own settings files (where another
    router's ``ANTHROPIC_BASE_URL`` beat the instance env T3 adds). An inline
    ``--settings`` of the user's keeps all the rest of it; one that names a file
    is theirs, left as it is, and False says the gateway isn't there. Nothing
    else is put there: a cloud switch in Claude Code's own settings or the shell
    is the user's, and :func:`check` says what it does."""
    there, start, end, inline = settings_of(args)
    if there and inline is None:
        return args, False
    settings = dict(inline or {})
    env = dict(settings.get("env") or {}) if isinstance(settings.get("env"), dict) else {}
    env["ANTHROPIC_BASE_URL"] = gw
    env["ANTHROPIC_AUTH_TOKEN"] = key
    settings["env"] = env
    arg = "--settings " + quote(json.dumps(settings, separators=(",", ":"), ensure_ascii=False))
    if not there:
        return (args.strip() + " " + arg).strip(), True
    return args[:start] + arg + args[end:], True


# The models (magpie t3InstanceJSON, claudeEffortsFor, claude1MFor)

_CLAUDE_NAME = re.compile(r"claude-(opus|sonnet|haiku|fable)-(\d+)(?:-(\d{1,2}))?(?:[^0-9]|$)")


def claude_name(model: str) -> str:
    """The Claude model a model id names (``claude-opus-4-6`` in a dated id or
    under a provider's prefix), ``""`` for another vendor's or an alias. A
    version written with a dot is read as Claude Code is given it, dashed."""
    from ..desktop import claude_dashed
    m = _CLAUDE_NAME.search(claude_dashed(model).lower())
    if m is None:
        return ""
    name = f"claude-{m.group(1)}-{m.group(2)}"
    return name + f"-{m.group(3)}" if m.group(3) else name


def claude_efforts_for(model: str) -> tuple[str, ...]:
    """The levels Claude Code sends a model at, as 2.1.285 sends them: Opus
    4.5 takes up to high, Opus and Sonnet 4.6 skip xhigh, the Haiku and older
    Claude models none. A model it doesn't know (another vendor's, a Claude
    newer than it) gets the level as set."""
    name = claude_name(model)
    if name == "claude-opus-4-5":
        return ("low", "medium", "high")
    if name in ("claude-opus-4-6", "claude-sonnet-4-6"):
        return ("low", "medium", "high", "max")
    if name in ("claude-haiku-4-5", "claude-sonnet-4-5", "claude-opus-4", "claude-sonnet-4"):
        return ()
    if not name and "claude-3" in model.lower():
        return ()
    return CLAUDE_EFFORTS


def capabilities(model: str, levels: list[str]) -> Optional[dict[str, Any]]:
    """The picks T3 Code shows beside a custom model: without them it shows
    none and sends no effort. Reasoning is the levels the model takes that
    Claude Code sends it at, medium chosen first as on T3's own Claude models
    (else the lowest); T3 hands the level to Claude Code as it is. Thinking,
    on at first, is the switch for a model that thinks at some level: T3 sets
    Claude Code's ``alwaysThinkingEnabled`` by it. ``None`` for a model with
    neither."""
    descriptors = []
    options = [{"id": level, "label": EFFORT_LABELS[level]} for level in claude_efforts_for(model) if level in levels]
    if options:
        default = next((o for o in options if o["id"] == "medium"), options[0])
        default["isDefault"] = True
        descriptors.append({"id": "effort", "label": "Reasoning", "type": "select", "options": options})
    if any(level not in ("none", "off") for level in levels):
        descriptors.append({"id": "thinking", "label": "Thinking", "type": "boolean", "currentValue": True})
    return {"optionDescriptors": descriptors} if descriptors else None


def marked(row: dict[str, Any]) -> str:
    """A model's id, marked ``[1m]`` when its window is 1M or more: Claude Code
    takes a model not so marked for 200K and compacts it long before it runs
    out (it takes the mark off before it asks the gateway)."""
    model_id = str(row["id"])
    if model_id.endswith(MARK_1M) or model_rows.window(row) < LONG_WINDOW:
        return model_id
    return model_id + MARK_1M


def _custom_models(at: Wiring, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    from ..desktop import claude_spelled
    served = [str(row["id"]) for row in at.models]
    out = []
    for row in rows:
        # Claude Code reads a dotted Claude version as Claude Opus 4
        entry: dict[str, Any] = {"slug": claude_spelled(marked(row), served), "name": model_rows.name(row)}
        caps = capabilities(str(row["id"]), [str(level) for level in row.get("thinking_levels") or []])
        if caps:
            entry["capabilities"] = caps
        out.append(entry)
    return out


def _reviewed(rows: list[dict[str, Any]]) -> bool:
    """Every model listed is a Claude model on Anthropic's own API, whose auto
    mode review comes back (magpie ``claudeReviewed``)."""
    return bool(rows) and all(row.get("provider") == "anthropic" for row in rows)


def _environment(at: Wiring, rows: list[dict[str, Any]], theirs: Any) -> list[dict[str, Any]]:
    env: list[dict[str, Any]] = [
        {"name": "ANTHROPIC_BASE_URL", "value": at.base("anthropic"), "sensitive": False},
        {"name": "ANTHROPIC_AUTH_TOKEN", "value": at.key, "sensitive": False},
    ]
    if not _reviewed(rows):
        env.append({"name": REVIEW_ENV, "value": "0", "sensitive": False})
    env.append({"name": SEARCH_ENV, "value": "true", "sensitive": False})
    for item in theirs if isinstance(theirs, list) else []:
        name = item.get("name") if isinstance(item, dict) else None
        if name == SEARCH_ENV:
            env = [e for e in env if e["name"] != SEARCH_ENV]
        # a provider switch would take the instance past the gateway
        if name and name not in OWN_ENV and name not in CLAUDE_PROVIDERS:
            env.append(item)
    return env


def merge_theirs(have: dict[str, Any], want: dict[str, Any], whole: tuple[str, ...] = ()) -> dict[str, Any]:
    """``want`` with what ``have`` holds beside it (magpie ``mergeTheirs``):
    a key only ``have`` has stays, objects in both are merged the same way at
    every depth, and anything else, and the keys in ``whole``, is ``want``'s."""
    out = copy.deepcopy(want)
    for key, value in have.items():
        if key not in want:
            out[key] = copy.deepcopy(value)
        elif key not in whole and isinstance(value, dict) and isinstance(want[key], dict):
            out[key] = merge_theirs(value, want[key])
    return out


def _kept_name(want: dict[str, Any], have: dict[str, Any]) -> dict[str, Any]:
    """``want`` merged into the instance ``have`` (magpie ``t3Merged``): its
    name and whether it is on are the user's once set, and every key
    OpenProgram doesn't write inside it stays. Only the keys of ``want`` are
    given: the engine keeps the instance's others as they are."""
    name = have.get("displayName")
    if isinstance(name, str) and name.strip():
        want["displayName"] = name
    if isinstance(have.get("enabled"), bool):
        want["enabled"] = have["enabled"]
    merged = merge_theirs(have, want, ("environment",))
    return {key: merged[key] for key in want}


def _carried(doc: dict[str, Any], driver: str) -> dict[str, str]:
    """The binary path and home the user gave T3's own instance of ``driver``,
    else the setting it was before T3 had instances."""
    out = {}
    for key in ("binaryPath", "homePath"):
        value = edit.get_path(doc, f"providerInstances.{driver}.config.{key}")[1]
        if not value:
            value = edit.get_path(doc, f"providers.{driver}.{key}")[1]
        if isinstance(value, str) and value.strip():
            out[key] = value.strip()
    return out


def _instance(at: Wiring, doc: dict[str, Any], rows: list[dict[str, Any]]) -> dict[str, Any]:
    """OpenProgram's Claude instance (magpie ``t3InstanceJSON``), merged into the one there."""
    have = edit.get_path(doc, INSTANCE)[1]
    have = have if isinstance(have, dict) else {}
    config: dict[str, Any] = {"customModels": _custom_models(at, rows), **_carried(doc, "claudeAgent")}
    theirs = edit.get_path(doc, f"{INSTANCE}.config.launchArgs")[1]
    args, _ = claude_args(theirs if isinstance(theirs, str) else "", at.base("anthropic"), at.key)
    if args:
        config["launchArgs"] = args
    want = {"driver": "claudeAgent", "displayName": "OpenProgram", "enabled": True,
            "environment": _environment(at, rows, have.get("environment")), "config": config}
    return _kept_name(want, have)


# The Codex instance (magpie t3CodexJSON, t3CodexArgs, t3CodexCatalogPut)

def toml_string(value: str) -> str:
    """``value`` as a TOML basic string (JSON's quoting, which TOML reads alike)."""
    return json.dumps(value, ensure_ascii=False)


def codex_arg(key: str, value: str) -> str:
    """Codex's ``-c`` override of ``key`` to TOML ``value``, quoted as T3 Code's tokenizer reads it."""
    text = f"{key}={value}"
    for a, b in (("\\", "\\\\"), ('"', '\\"'), ("$", "\\$"), ("`", "\\`")):
        text = text.replace(a, b)
    return f'-c "{text}"'


def codex_args(at: Wiring, path: Path, catalog: bool = True) -> str:
    """The launch arguments of OpenProgram's Codex instance: the gateway as
    Codex's provider, as Codex's own ``[model_providers.openprogram]`` is when
    connected (``codex.py``), and its catalog when there is one."""
    table = f"model_providers.{INSTANCE_ID}."
    args = [
        codex_arg("model_provider", toml_string(INSTANCE_ID)),
        codex_arg(table + "name", toml_string("OpenProgram")),
        codex_arg(table + "base_url", toml_string(at.base("openai-responses"))),
        codex_arg(table + "wire_api", toml_string("responses")),
        codex_arg(table + "experimental_bearer_token", toml_string(at.key)),
        # Codex offers its image tool (and OpenAI's other provider tools) only
        # to a provider that carries this header (magpie codexProviderTable)
        codex_arg(table + "http_headers", '{"x-openai-actor-authorization"="openprogram"}'),
    ]
    if catalog:
        args.append(codex_arg("model_catalog_json", toml_string(str(catalog_path(path)))))
    return " ".join(args)


def _codex_catalog(at: Wiring, rows: list[dict[str, Any]]) -> Optional[str]:
    from ..codex.app import catalog_text
    if not rows:
        return None
    versions = list(at.options.get("codex_versions") or [])
    if not versions:
        from .lifecycle import options_for
        versions = list(options_for("codex").get("codex_versions") or [])
    return catalog_text(str(rows[0]["id"]), versions, rows)


def _codex_instance(at: Wiring, doc: dict[str, Any], path: Path, catalog: bool) -> dict[str, Any]:
    have = edit.get_path(doc, CODEX_INSTANCE)[1]
    have = have if isinstance(have, dict) else {}
    config = {"launchArgs": codex_args(at, path, catalog), **_carried(doc, "codex")}
    want = {"driver": "codex", "displayName": "OpenProgram · Codex", "enabled": True, "config": config}
    return _kept_name(want, have)


def _removed_codex(at: Wiring, doc: dict[str, Any]) -> bool:
    """OpenProgram wrote its Codex instance and the user removed it in T3 since."""
    return bool(at.previous.get(CODEX_OFFERED)) and not edit.get_path(doc, CODEX_INSTANCE)[0]


#: Inside each instance, what T3 Code's own settings change (its name, on or
#: off, the user's variables and launch arguments): written, but what keeps
#: it on the gateway is :func:`check`'s to say, as magpie's ``Check`` does.
_LOOSE = ("displayName", "enabled", "environment", "config")


def _wire(at: Wiring) -> list[Write]:
    path = config_path()
    try:
        doc = edit.load("json", ConfigText.read(path).text, str(path))
    except ConfigUnreadable:
        doc = {}  # the engine reads it again and refuses
    rows = model_rows.listed(at.values, at.models)
    sets: dict[str, Any] = {INSTANCE: _instance(at, doc, rows)}
    owns, loose = [INSTANCE], [f"{INSTANCE}.{key}" for key in _LOOSE]
    writes = []
    if _removed_codex(at, doc):
        at.record[CODEX_OFFERED] = True
    else:
        catalog = _codex_catalog(at, rows)
        if catalog is not None:
            writes.append(Write(catalog_path(path), "file", content=catalog, listing=True))
        sets[CODEX_INSTANCE] = _codex_instance(at, doc, path, catalog is not None)
        owns.append(CODEX_INSTANCE)
        loose += [f"{CODEX_INSTANCE}.{key}" for key in _LOOSE if key != "environment"]
        at.record[CODEX_OFFERED] = True
    writes.insert(0, Write(path, "json", sets=sets, owns=tuple(owns), loose=tuple(loose), listing=True))
    return writes


# What takes T3's Claude Code or Codex past the gateway (magpie Check, Outside)

def claude_managed() -> Path:
    """Where an administrator's Claude Code settings live, which win over every
    other settings file and a ``--settings`` flag."""
    if sys.platform == "darwin":
        return Path("/Library/Application Support/ClaudeCode/managed-settings.json")
    if sys.platform == "win32":
        return Path(r"C:\ProgramData\ClaudeCode\managed-settings.json")
    return Path("/etc/claude-code/managed-settings.json")


def claude_settings(doc: dict[str, Any]) -> Path:
    """The settings.json T3 has OpenProgram's Claude instance read: in the
    Claude home given the instance (``config.homePath``, ``~`` being home),
    else Claude Code's own."""
    from .claude_code import home as claude_home
    folder = claude_home()
    given = edit.get_path(doc, f"{INSTANCE}.config.homePath")[1]
    if isinstance(given, str) and given.strip():
        given = given.strip()
        if given == "~" or given.startswith("~/") or given.startswith("~\\"):
            given = str(Path.home()) + given[1:]
        folder = Path(given)
    return folder / "settings.json"


def claude_global(folder: Path) -> Path:
    """The global config of the Claude Code whose folder is ``folder`` (its
    ``.claude.json``), where Claude Code 2.1.316 reads it: a ``.config.json``
    in the folder that isn't empty, left by an older Claude Code, else
    ``~/.claude.json`` for the default folder, else ``.claude.json`` in it."""
    old = folder / ".config.json"
    try:
        if old.is_file() and old.stat().st_size > 0:
            return old
    except OSError:
        pass
    if folder == Path.home() / ".claude" and not os.environ.get("CLAUDE_CONFIG_DIR"):
        return Path.home() / ".claude.json"
    return folder / ".claude.json"


def _env_in(path: Path, name: str) -> tuple[bool, Any]:
    return edit.get_path(model_rows.read_doc("json", path), f"env.{name}")


def reaches(value: str, want: str, key: str) -> bool:
    """``value`` is the gateway's address ``want``, or another way to it the
    gateway answers through or hasn't been asked at yet (magpie
    ``reachesMagpie``): a proxy the user put in front of it is kept."""
    from . import reach
    value = (value or "").strip()
    if not value:
        return False
    if value.rstrip("/") == want.rstrip("/") or reach.chains_to_gateway(value, want):
        return True
    proxy, ok = reach.proxy_base(value, want)
    if not ok:
        return False
    answered, known = reach.gateway_at(proxy, want, key)
    return answered or not known


def base_url_in(files: list[Path], want: str, key: str) -> tuple[Optional[Path], str]:
    """Which of ``files``, in Claude Code's precedence (managed, settings.json,
    .claude.json), is the first to name an ``ANTHROPIC_BASE_URL``, when that one
    isn't the gateway: the file and the URL, ``(None, "")`` when the first that
    names one is the gateway's or none does (magpie ``claudeBaseURLIn``)."""
    for path in files:
        present, value = _env_in(path, "ANTHROPIC_BASE_URL")
        if not present or not isinstance(value, str) or not value.strip():
            continue
        if reaches(value, want, key):
            return None, ""
        return path, value.strip()
    return None, ""


def switch_on(value: Any) -> bool:
    """Claude Code reads a switch's value as on: 1, true, yes or on, in any case."""
    return isinstance(value, str) and value.strip().lower() in ("1", "true", "yes", "on")


def claude_cloud(managed: Path, settings: Path) -> str:
    """Which provider switch takes the Claude Code reading ``settings`` onto a
    cloud, past the gateway, and where it is set; ``""`` when none is on. The
    first of managed, settings.json and .claude.json that has the variable is
    the one Claude Code goes by, else the environment T3 was started in."""
    files = [managed, settings, claude_global(settings.parent)]
    for name, cloud in CLAUDE_CLOUDS.items():
        found = next(((path, value) for path in files for present, value in [_env_in(path, name)] if present), None)
        if found is not None:
            if switch_on(found[1]):
                return tr(f"{found[0]} sets {name}, so Claude Code sends its requests to {cloud}, not to "
                          "OpenProgram: take it out there to go through OpenProgram.",
                          f"{found[0]} 设置了 {name}，因此 Claude Code 把请求发往 {cloud}，不发往 OpenProgram：请在那里删除它，以使用 OpenProgram。")
            continue
        if switch_on(os.environ.get(name)):
            return tr(f"{name} is set in your shell's environment, so Claude Code started there sends its requests "
                      f"to {cloud}, not to OpenProgram: take it out of your shell's profile to go through OpenProgram.",
                      f"Shell 环境中设置了 {name}，因此从那里启动的 Claude Code 把请求发往 {cloud}，不发往 OpenProgram：请从 Shell 配置文件中删除它，以使用 OpenProgram。")
    return ""


def _env_of(doc: dict[str, Any], name: str) -> str:
    for item in edit.get_path(doc, f"{INSTANCE}.environment")[1] or []:
        if isinstance(item, dict) and item.get("name") == name:
            return item.get("value") if isinstance(item.get("value"), str) else ""
    return ""


def _launch_args(doc: dict[str, Any], instance: str) -> str:
    args = edit.get_path(doc, f"{instance}.config.launchArgs")[1]
    return args if isinstance(args, str) else ""


def codex_base_of(args: str) -> str:
    """The base URL the ``-c`` overrides in ``args`` give OpenProgram's Codex
    provider, as T3 tokenizes them (the last one); ``""`` when none does."""
    toks = [tok[0] for tok in split_args(args)]
    found, i = "", 0
    while i + 1 < len(toks):
        if toks[i] not in ("-c", "--config"):
            i += 1
            continue
        name, eq, value = toks[i + 1].partition("=")
        i += 2
        if not eq or name.strip() != f"model_providers.{INSTANCE_ID}.base_url":
            continue
        try:
            parsed = json.loads(value.strip())
            found = parsed if isinstance(parsed, str) else value.strip().strip("\"'")
        except ValueError:
            found = value.strip().strip("\"'")
    return found


def _gateway() -> Wiring:
    from .engine import wiring
    return wiring(agent(), {})


def check() -> str:
    """What keeps T3 Code's Claude Code or Codex off the gateway, ``""`` for nothing.

    The Codex instance's launch arguments that lost the gateway's base URL;
    the Claude instance's ``ANTHROPIC_BASE_URL`` gone or elsewhere; the inline
    ``--settings`` naming another address. Claude Code applies its own
    settings' env over the instance env, so with no gateway in the launch
    arguments (an instance an older connect wrote) a base URL in Claude Code's
    settings wins: connecting again mends that. What connecting can't change
    is said too: an administrator's base URL, which wins over flag settings;
    a base URL in Claude Code's settings while the user's own ``--settings``
    names a file; a provider switch, which takes it to that cloud."""
    path = config_path()
    doc = model_rows.read_doc("json", path)
    claude_on = edit.get_path(doc, INSTANCE)[0]
    codex_on = edit.get_path(doc, CODEX_INSTANCE)[0]
    if not claude_on and not codex_on:
        return tr(f"T3 Code's OpenProgram instances ({path.name}) are gone, so it no longer reaches OpenProgram",
                  f"T3 Code 中的 OpenProgram 实例（{path.name}）已不存在，因此不再连接到 OpenProgram")
    at = _gateway()
    if codex_on:
        want = at.base("openai-responses")
        if not reaches(codex_base_of(_launch_args(doc, CODEX_INSTANCE)), want, at.key):
            return tr(f"T3 Code's OpenProgram · Codex launch arguments ({path.name}) no longer reach "
                      f"OpenProgram's gateway at {want}",
                      f"T3 Code 的 OpenProgram · Codex 启动参数（{path.name}）不再指向 OpenProgram 的网关 {want}")
    if not claude_on:
        return ""
    return _claude_off(doc, path, at.base("anthropic"), at.key) or _outside(doc, at.base("anthropic"), at.key)


def _claude_off(doc: dict[str, Any], path: Path, gw: str, key: str) -> str:
    value = _env_of(doc, "ANTHROPIC_BASE_URL")
    where = tr(f"T3 Code's ANTHROPIC_BASE_URL ({path.name})", f"T3 Code 的 ANTHROPIC_BASE_URL（{path.name}）")
    if not value:
        return tr(f"{where} is gone, so it no longer reaches OpenProgram", f"{where}已不存在，因此不再连接到 OpenProgram")
    if not reaches(value, gw, key):
        return tr(f"{where} is {value}, not OpenProgram's gateway at {gw}", f"{where}是 {value}，不是 OpenProgram 的网关 {gw}")
    there, _start, _end, inline = settings_of(_launch_args(doc, INSTANCE))
    env = (inline or {}).get("env")
    flag = env.get("ANTHROPIC_BASE_URL") if isinstance(env, dict) else None
    if isinstance(flag, str) and flag.strip():
        if reaches(flag, gw, key):
            return ""
        return tr(f"The ANTHROPIC_BASE_URL in the launch arguments of OpenProgram's instance in T3 Code "
                  f"({path.name}) is {flag.strip()}, not OpenProgram's gateway at {gw}.",
                  f"T3 Code 中 OpenProgram 实例的启动参数里的 ANTHROPIC_BASE_URL（{path.name}）是 {flag.strip()}，不是 OpenProgram 的网关 {gw}。")
    if there and inline is None:
        return ""  # the user's own --settings file: _outside's
    managed, settings = claude_managed(), claude_settings(doc)
    found, url = base_url_in([managed, settings, claude_global(settings.parent)], gw, key)
    if url and found != managed:
        return tr(f"{found} sets ANTHROPIC_BASE_URL to {url}, which Claude Code puts over OpenProgram's instance "
                  "in T3 Code: reconnect to have the instance's launch arguments name OpenProgram, which win over it.",
                  f"{found} 把 ANTHROPIC_BASE_URL 设为 {url}，Claude Code 对它的使用优先于 T3 Code 中的 OpenProgram 实例：请重新连接，让实例的启动参数指定 OpenProgram，启动参数优先于它。")
    return ""


def _outside(doc: dict[str, Any], gw: str, key: str) -> str:
    managed, settings = claude_managed(), claude_settings(doc)
    found, url = base_url_in([managed, settings, claude_global(settings.parent)], gw, key)
    if url:
        if found == managed:
            return tr(f"Claude Code's managed settings ({found}) set ANTHROPIC_BASE_URL to {url}, which wins over "
                      "OpenProgram's: take it out there to go through OpenProgram.",
                      f"Claude Code 的托管设置（{found}）把 ANTHROPIC_BASE_URL 设为 {url}，优先于 OpenProgram 的设置：请在那里删除它，以使用 OpenProgram。")
        there, _start, _end, inline = settings_of(_launch_args(doc, INSTANCE))
        if there and inline is None:
            return tr(f"{found} sets ANTHROPIC_BASE_URL to {url}, which Claude Code puts over OpenProgram's "
                      "instance in T3 Code, whose own --settings names a file OpenProgram leaves alone: take it "
                      "out there to go through OpenProgram.",
                      f"{found} 把 ANTHROPIC_BASE_URL 设为 {url}，Claude Code 对它的使用优先于 T3 Code 中的 OpenProgram 实例；该实例的 --settings 指定了 OpenProgram 不更改的文件：请在那里删除它，以使用 OpenProgram。")
    return claude_cloud(managed, settings)


def agent() -> Agent:
    # ~/.t3 is made at its first start; a Mac app never opened yet is found
    # by its bundle. No command: `t3` is a common name.
    return Agent(
        id="t3code", name="T3 Code", icon="t3code", aliases=("t3", "t3-code"), kind="app",
        protocol="anthropic", dir=base, path=config_path,
        # turned on and off; its custom models are the models picked for it
        fields=[model_rows.listed_field()],
        detect=t3_app, wire=_wire, check=check,
        # either instance removed in T3 leaves it on the gateway in the other
        # (magpie's ``wired``); :func:`check` says what keeps each off
        loose=(INSTANCE, CODEX_INSTANCE),
        # the key lands in T3 Code's settings and in argv: this agent's own
        # HMAC key, never the gateway key itself
        named_key=True,
    )
