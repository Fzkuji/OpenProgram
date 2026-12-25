"""Claude Code (``$CLAUDE_CONFIG_DIR/settings.json``, default ``~/.claude``).

After yetone/magpie ``internal/agent/claude.go``, ``claude_dirs.go``,
``claude_subagent.go`` and ``claude_launch.go`` (MIT License, Copyright (c)
yetone). Connecting sets ``env.ANTHROPIC_BASE_URL``, ``env.ANTHROPIC_AUTH_TOKEN``
(the gateway key), the tier variables and the top-level ``model``;
``CLAUDE_CODE_USE_BEDROCK`` / ``_VERTEX`` / ``_FOUNDRY`` are removed while it is
on. ``ANTHROPIC_MODEL`` is never set: it would override the model picked
with ``/model``. Claude Code's own sign-in is never read by OpenProgram.

The Sign-in field (``login``, magpie's sign-in field, ``claudeSignIns``) at
Beside Claude plan (``claudeai``) keeps Claude Code signed in to its Claude
plan while it runs on the gateway: ``ANTHROPIC_AUTH_TOKEN`` is written empty,
which Claude Code reads as no key, so it sends its own sign-in, and the base
URL carries the row's path key, which lets it in whatever bearer it sends. A
tier not picked is then left to Claude Code (its own Opus, Sonnet, Haiku,
Fable) rather than following the main model: Anthropic's own models are
answered by running the user's own ``claude`` on the sign-in it keeps itself,
never relayed, and everything else runs on OpenProgram's providers
(``gateway/claude_plan.py``). Left empty, Claude Code sends the gateway's key
and is signed out of its plan while connected.

Subagents (``CLAUDE_CODE_SUBAGENT_MODEL``) get a model of their own only when
one is picked; unset they run on the session's, as Claude Code does by
itself. Claude Code's built-in Explore and Plan declare ``model: inherit``,
which it reads before the variable, so the gateway moves their turns itself
(``gateway/claude_subagent.py``).

Claude Code kept in more than one config folder (``CLAUDE_CONFIG_DIR``, as in
``alias claude-work='CLAUDE_CONFIG_DIR=~/.claude-work claude'``): the one the
variable (or ``~/.claude``) names is the ``claude_code`` row; every other
folder beside it under the home folder that is named ``.claude…`` and holds
Claude Code's own files is a row of its own, ``claude_code#<name>``, with its
own settings.json to connect (:func:`extra_agents`).

Claude Code takes one context window for every model it doesn't know, so
the wiring tells it each model's own (magpie ``agent/claude_budget.go``
``claudePlan``): the top-level ``autoCompactWindow`` is the largest window of
the models it may run on, and each model below it gets
``modelSettings.<id>.autoCompactWindow`` (Claude Code matches the id
lowercased, without ``[1m]``), each held to 100000–1000000, the bounds
Claude Code's settings schema takes (:func:`compact_writes`). The user's own
entries and top-level window are never written over; disconnecting takes
OpenProgram's out again.

What else it is told while it runs on the gateway (magpie ``writeTiers``
and ``Sync``, :func:`plan_writes`): ``CLAUDE_CODE_MAX_CONTEXT_TOKENS`` (the
largest window), ``CLAUDE_CODE_MODEL_CAPABILITIES`` (what each model can do,
its own first), ``CLAUDE_CODE_AUTO_MODE_SERVER=0`` while a model it can
reach doesn't answer the auto mode review, ``ENABLE_TOOL_SEARCH=true``,
``CLAUDE_CODE_MAX_OUTPUT_TOKENS`` (the least reply its models can write,
past the 32000 it asks one it doesn't know for), and ``modelPicker`` (every
model of OpenProgram's in /model). A tier not picked follows the main model,
the haiku tier a Claude main's Haiku, the fable tier none but a Fable's; a
1M model goes in marked ``[1m]``; on this computer's own file the main model
is said as the alias of a tier that carries it. ``ANTHROPIC_MODEL``, a cloud
switch that is on and what the env said about a tier's own model go while it
is on. Each is the user's once they set it, and goes back as it was. Its
first run is marked done in its global config (``~/.claude.json``) where it
isn't marked either way, and the mark goes again unless Claude Code signed
in or ran its own first run there since. Claude Desktop's Code tab runs
Claude Code on the same file: while both are on the gateway the file says
both's models, and either one turned off leaves the other's alone
(:func:`sync_beside`).

Where it compacts (magpie ``writeCompact`` and ``writePct``, after Grok's
"Compact at"): ``CLAUDE_AUTOCOMPACT_PCT_OVERRIDE`` is the "Compact at" percent
picked for Claude Code (a kept choice), else, on a model that isn't Claude,
OpenProgram's own ``context.auto_compact_percent`` of the window each model is
told; with no window told each model, ``CLAUDE_CODE_AUTO_COMPACT_WINDOW`` is
the main model's at that percent (:func:`compact_where`). Where that percent
of a window is over ``context.auto_compact_token_limit``, the ``autoCompactWindow``
told is held to the one it is that percent of (:func:`openprogram_window`). "Auto mode" puts
Claude Code's auto mode classifier on a model of OpenProgram's
(``CLAUDE_CODE_AUTO_MODE_MODEL``; Claude Code refuses Opus 5, Opus 5.5 and
Sonnet 5.5 there), and "Advisor model" its advisor (``advisorModel``, with
``CLAUDE_CODE_ENABLE_EXPERIMENTAL_ADVISOR_TOOL=1`` unless the user set the
switch). Effort, permission mode and OpenProgram's status line
(``claude_statusline.py``) are the user's own settings (kept choices, magpie
``Field.Own``): written into settings.json connected or not, as Claude
Code's /effort and /permissions write them, never put back by a disconnect,
and written again only when picked anew (:class:`Choices`).

Claude Code in each WSL distro that has it is a row of its own
(``claude_code_wsl.py``).

OpenProgram's own Claude Code chats run on an OpenProgram model through a
settings file of their own handed to ``claude --settings``
(:func:`launch_settings`), so the user's settings.json is never written for
them.

Cindy (a desktop app that runs Claude Code) bundles a copy of its own that
runs on ``~/.claude`` and ``~/.claude.json`` and makes them on its first run
(magpie ``claudeOnlyCindys``, ``cindy.go``): with only that copy here,
``~/.claude`` is no sign Claude Code is installed (:func:`only_cindys`).
"""
from __future__ import annotations

import os
import re
import sys
import threading
from pathlib import Path
from dataclasses import dataclass, replace
from typing import Any, Callable, Iterable, Optional

from openprogram.host._platform.language import tr
from openprogram.state.files.text_encoding import read_text

from .base import Agent, Field, Wiring, Write, agent_dir, find_tool, taken, worded

TIER_VARS = {
    "opus": "ANTHROPIC_DEFAULT_OPUS_MODEL",
    "sonnet": "ANTHROPIC_DEFAULT_SONNET_MODEL",
    "haiku": "ANTHROPIC_DEFAULT_HAIKU_MODEL",
    "fable": "ANTHROPIC_DEFAULT_FABLE_MODEL",
}
TIERS = tuple(TIER_VARS)
SUBAGENT_VAR = "CLAUDE_CODE_SUBAGENT_MODEL"
#: Claude Code's provider switches (magpie ``agentenv.ClaudeProviders``):
#: each sends its requests to a cloud of its own, past ANTHROPIC_BASE_URL.
CLOUD_SWITCHES = ("CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY",
                  "CLAUDE_CODE_USE_ANTHROPIC_AWS", "CLAUDE_CODE_USE_ANTHROPIC_GOOGLE_CLOUD", "CLAUDE_CODE_USE_MANTLE")
#: What Claude Code's env says about a tier's model beside it (magpie
#: ``claudeAbout``): about the user's own model, so it goes while the tier
#: is on OpenProgram's.
ABOUT = ("_NAME", "_DESCRIPTION", "_SUPPORTED_CAPABILITIES")
#: What a launch settings file sets to "", each over the user's settings.json
#: and the shell (magpie ``claudeLaunchBlanks``): an API key would go to the
#: gateway beside its own key, and a cloud switch takes Claude Code past it.
LAUNCH_BLANKS = ("ANTHROPIC_API_KEY", *CLOUD_SWITCHES)


def home() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or str(Path.home() / ".claude")).expanduser()


def config_path() -> Path:
    return home() / "settings.json"


def claude_code_env(model: str, tiers: dict[str, str] | None, *, base_url: str, token: str,
                    rows: Optional[list[dict[str, Any]]] = None, own_tiers: bool = False) -> dict[str, str]:
    """The Claude Code environment that sends its model calls to the gateway.

    ``tiers`` may also name ``subagent``: the variable is set only then
    (magpie writes it only for a model the user picked for subagents). A
    tier not picked follows the main model (:func:`follow`), or with
    ``own_tiers`` (the Claude plan sign-in kept) is left to Claude Code's own
    Claude model, and a 1M model goes in marked ``[1m]``, or Claude Code
    takes it for 200K (magpie ``writeTiers``)."""
    rows = _rows() if rows is None else rows
    from .engine import strip_ref
    picked = strip_ref(model)
    env = {"ANTHROPIC_BASE_URL": base_url, "ANTHROPIC_AUTH_TOKEN": token}
    for tier, name in TIER_VARS.items():
        value = strip_ref((tiers or {}).get(tier) or "") or ("" if own_tiers else follow(tier, picked, rows))
        if value:  # a tier on none is left to Claude Code (fable beside no Fable)
            env[name] = mark_1m(value, rows)
    if "ANTHROPIC_DEFAULT_HAIKU_MODEL" in env:
        env["ANTHROPIC_SMALL_FAST_MODEL"] = env["ANTHROPIC_DEFAULT_HAIKU_MODEL"]
    subagent = strip_ref((tiers or {}).get("subagent") or "")
    if subagent:
        env[SUBAGENT_VAR] = mark_1m(subagent, rows)
    return env


def _rows() -> list[dict[str, Any]]:
    try:
        from ..conversion import enabled_model_refs
        return enabled_model_refs()
    except Exception:  # noqa: BLE001 - no catalog: models as named
        return []


def mark_1m(model: str, rows: Optional[list[dict[str, Any]]] = None) -> str:
    """``model`` marked ``[1m]`` when its window is 1M or more, as Claude Code
    takes one so (magpie ``claude1M``); else as it is."""
    if not model or model.endswith("[1m]"):
        return model
    rows = _rows() if rows is None else rows
    window = next((int(row.get("context_window") or 0) for row in rows if row.get("id") == model), 0)
    return model + "[1m]" if window >= LONG_WINDOW else model


def claude_light(main: str, rows: list[dict[str, Any]]) -> str:
    """The newest Haiku served where the Claude model ``main`` is (magpie
    ``claudeLight``): the same provider, the same vendor on a router; ``""``
    when ``main`` is no Claude model, is a Haiku already, or there is none.
    Of one model's names it takes the one without a date."""
    ref = main.removesuffix("[1m]")
    at = ref.find("/claude-")
    dashed = ref.find("-claude-")
    if at < 0 or 0 <= dashed < at:
        at = dashed
    if at < 0 or "haiku" in ref[at:]:
        return ""
    prefix = ref[:at + 1] + "claude-haiku-"

    def undated(model_id: str) -> str:
        head, _, tail = model_id.rpartition("-")
        return head if len(tail) == 8 and tail.isdigit() else model_id

    best = ""
    for row in rows:
        model_id = str(row.get("id") or "")
        if not model_id.startswith(prefix):
            continue
        if not best or undated(model_id) > undated(best) or \
                undated(model_id) == undated(best) and len(model_id) < len(best):
            best = model_id
    return best


def follow(tier: str, main: str, rows: Optional[list[dict[str, Any]]] = None) -> str:
    """The model ``tier`` runs on while it follows the main model (magpie
    ``follow``): the main model, but for haiku on a Claude model the Haiku
    its provider serves, and for fable none unless the main model is a
    Fable (Claude Code takes the model the fable tier names for a Fable)."""
    if tier == "haiku" and main:
        light = claude_light(main, _rows() if rows is None else rows)
        if light:
            return light
    if tier == "fable" and not claude_name(main).startswith("claude-fable-"):
        return ""
    return main


# Each model's context window (magpie agent/claude_budget.go)

#: The window Claude Code takes a ``[1m]`` model for.
LONG_WINDOW = 1_000_000
#: The bounds of an ``autoCompactWindow`` Claude Code's settings schema takes
#: (an int of 100000 to 1000000; one outside reads as none, magpie
#: ``claudeCompactMin`` / ``claudeCompactMax``).
COMPACT_MIN = 100_000
COMPACT_MAX = 1_000_000
COMPACT_ENV = "CLAUDE_CODE_AUTO_COMPACT_WINDOW"


@dataclass
class Budget:
    """A model Claude Code may run on through the gateway (magpie ``claudeBudget``)."""
    id: str                # as Claude Code is handed it: its key under modelSettings
    window: int = 0        # its context window, 0 when unknown
    long: bool = False     # Claude Code takes it for 1M by its id ("[1m]")
    behaves: bool = False  # Claude Code runs it as a Claude model it knows: always its own entry


def compact_cap(n: int) -> int:
    """``n`` held within :data:`COMPACT_MIN` and :data:`COMPACT_MAX`; 0 and below stay."""
    return n if n <= 0 else min(max(n, COMPACT_MIN), COMPACT_MAX)


def budget_key(model_id: str) -> str:
    """A modelSettings key as Claude Code matches it."""
    return model_id.removesuffix("[1m]").lower()


def _key_ok(model_id: str) -> bool:
    return bool(model_id) and not any(c in model_id for c in '*?|#@\\"')


def budget_path(model_id: str) -> str:
    """The dotted key path of a model's auto-compact window."""
    return "modelSettings." + model_id.removesuffix("[1m]").replace(".", "\\.") + ".autoCompactWindow"


def compact_plan(models: Iterable[Budget], base: int = 0,
                 theirs: Optional[dict[str, str]] = None) -> tuple[int, dict[str, int]]:
    """The window to tell Claude Code (top) and the auto-compact window of each model
    whose own differs from what it would run at without one, by id without ``[1m]``
    (magpie ``claudePlan``). ``base`` is the user's own top-level window, 0 for none;
    ``theirs`` the user's own modelSettings windows by :func:`budget_key`, never written
    over. A model the user gave a window past its own holds top to its own window."""
    models = list(models)
    theirs = theirs or {}
    top = 0
    for m in models:
        if m.long:
            top = max(top, m.window or LONG_WINDOW)
        elif m.window > top:
            top = m.window
    for m in models:
        value = theirs.get(budget_key(m.id))
        if value is None or m.long or m.window <= 0:
            continue
        try:
            past = int(value) > m.window
        except ValueError:
            past = True
        if past:
            top = min(top, m.window)
    if top <= 0:
        return 0, {}
    entries: dict[str, int] = {}
    seen: dict[str, str] = {}
    for m in models:
        key = budget_key(m.id)
        if key in theirs or not _key_ok(m.id):
            continue
        assumed = LONG_WINDOW if m.long else top
        want = assumed
        if m.window > 0 and not m.long:
            want = min(m.window, top)
        elif m.long and 0 < m.window < LONG_WINDOW:
            want = m.window
        if base > 0:
            want = min(want, base)
        had = min(base, assumed) if base > 0 else assumed
        want = compact_cap(want)
        if want == had and not m.behaves:
            continue
        if key in seen:
            # two ids Claude Code matches as one: the smaller window
            entries[seen[key]] = min(entries[seen[key]], want)
            continue
        seen[key] = m.id.removesuffix("[1m]")
        entries[seen[key]] = want
    return top, entries


def _settings(path: Path) -> dict[str, Any]:
    import json
    try:
        doc = json.loads(read_text(path))
    except (OSError, ValueError):
        return {}
    return doc if isinstance(doc, dict) else {}


def compact_writes(path: Path, models: Iterable[Budget],
                   wrote: Optional[dict[str, Any]] = None) -> tuple[dict[str, Any], list[str]]:
    """The ``autoCompactWindow`` keys to set in the Claude Code settings file ``path`` for
    ``models``, and those OpenProgram wrote earlier (``wrote``, its stash record of the
    file) to take out again. The user's own top-level window is the base each model is
    held to and is never written; their own modelSettings entries are never written
    over; with a ``CLAUDE_CODE_AUTO_COMPACT_WINDOW`` of theirs, which comes before both,
    nothing is written."""
    sets, deletes, _top = compact_plan_writes(path, models, wrote)
    return sets, deletes


def compact_plan_writes(path: Path, models: Iterable[Budget],
                        wrote: Optional[dict[str, Any]] = None) -> tuple[dict[str, Any], list[str], int]:
    """:func:`compact_writes`, with the window to tell Claude Code (magpie
    ``claudePlan``'s top): ``-1`` while a ``CLAUDE_CODE_AUTO_COMPACT_WINDOW``
    of the user's leaves the plan out."""
    from ..edit import get_path
    wrote = wrote or {}
    doc = _settings(path)

    def ours(key: str) -> bool:
        present, current = get_path(doc, key)
        return present and "set" in (wrote.get(key) or {}) and wrote[key]["set"] == current

    earlier = [key for key in wrote if key == "autoCompactWindow"
               or (key.startswith("modelSettings.") and key.endswith(".autoCompactWindow"))]
    env = doc.get("env") if isinstance(doc.get("env"), dict) else {}
    if env.get(COMPACT_ENV) not in (None, "") and not ours(f"env.{COMPACT_ENV}"):
        return {}, [key for key in earlier if ours(key)], -1
    base = 0
    if "autoCompactWindow" in doc and not ours("autoCompactWindow"):
        try:
            base = int(doc["autoCompactWindow"])
        except (TypeError, ValueError):
            base = 0
    theirs: dict[str, str] = {}
    per = doc.get("modelSettings") if isinstance(doc.get("modelSettings"), dict) else {}
    for name, entry in per.items():
        if not isinstance(entry, dict) or "autoCompactWindow" not in entry:
            continue
        if ours(budget_path(name)):
            continue
        theirs[budget_key(name)] = str(entry["autoCompactWindow"])
    top, entries = compact_plan(models, base, theirs)
    sets: dict[str, Any] = {}
    if top > 0 and not base:
        sets["autoCompactWindow"] = compact_cap(top)
    for model_id, window in entries.items():
        sets[budget_path(model_id)] = window
    deletes = [key for key in earlier if key not in sets and ours(key)]
    return sets, deletes, top


# What a model Claude Code doesn't know can do (magpie claude.go
# claudeCapsEnv, claudeCapabilities)

#: Tells Claude Code what a model it doesn't know can do, as
#: ``<model>=effort,xhigh_effort;<model>=…`` (the model lowercased, ``[1m]``
#: taken off). Run on a gateway (as Claude Desktop's Code tab runs it) it
#: otherwise takes no model of OpenProgram's for one with effort, xhigh or
#: max, and without xhigh_effort Claude Code turns Ultracode down.
CAPS_ENV = "CLAUDE_CODE_MODEL_CAPABILITIES"
#: The longest :data:`CAPS_ENV` written; the models that don't fit are left
#: as Claude Code takes them.
CAPS_MAX = 8000
#: The context window Claude Code takes a model it doesn't know for.
CONTEXT_ENV = "CLAUDE_CODE_MAX_CONTEXT_TOKENS"
#: Claude Code 2.1.295's Explore inherit cap can replace Desktop's
#: mythos-openprogram compatibility alias with Opus: off while Desktop is on
#: the gateway, without forcing other subagents onto a model.
EXPLORE_ENV = "CLAUDE_CODE_DISABLE_EXPLORE_INHERIT_CAP"
EFFORTS = ("low", "medium", "high", "xhigh", "max")
_CLAUDE_NAME = re.compile(r"claude-(opus|sonnet|haiku|fable)-(\d+)(?:-(\d{1,2}))?(?:[^0-9]|$)")


def claude_name(model: str) -> str:
    """The Claude model a model id names, ``""`` for another vendor's, an
    alias (``opus``) or none (magpie ``claudeName``)."""
    from ..desktop import claude_dashed
    found = _CLAUDE_NAME.search(claude_dashed(model or "").lower())
    if not found:
        return ""
    return f"claude-{found.group(1)}-{found.group(2)}" + (f"-{found.group(3)}" if found.group(3) else "")


def efforts_for(model: str) -> tuple[str, ...]:
    """The levels Claude Code sends a model at (magpie ``claudeEffortsFor``):
    Opus 4.5 up to high, Opus and Sonnet 4.6 without xhigh, the Haiku and
    older Claude models none; any other the level as set."""
    name = claude_name(model)
    if name == "claude-opus-4-5":
        return ("low", "medium", "high")
    if name in ("claude-opus-4-6", "claude-sonnet-4-6"):
        return ("low", "medium", "high", "max")
    if name in ("claude-haiku-4-5", "claude-sonnet-4-5", "claude-opus-4", "claude-sonnet-4"):
        return ()
    if not name and "claude-3" in (model or "").lower():
        return ()
    return EFFORTS


def caps(levels: Iterable[str]) -> str:
    """What Claude Code is told a model at these levels can do (magpie ``claudeCaps``)."""
    levels = list(levels)
    if not any(level in EFFORTS for level in levels):
        return ""
    out = ["effort"]
    if "xhigh" in levels:
        out.append("xhigh_effort")
    if "max" in levels:
        out.append("max_effort")
    return ",".join(out)


def capabilities(models: Iterable[tuple[str, Iterable[str]]], first: Iterable[str] = ()) -> str:
    """:data:`CAPS_ENV`'s value for ``models`` (id as Claude Code is handed
    it, levels), ``first`` going in before the rest (magpie
    ``claudeCapabilities``). A model reaching max without xhigh is said to
    have xhigh too: the gateway runs it at max, and Claude Code's Ultracode
    needs xhigh_effort. One with no levels isn't named."""
    segs: list[tuple[str, str]] = []
    for model_id, levels in models:
        key = (model_id or "").removesuffix("[1m]").lower()
        if not key or any(c in key for c in ";=,") or key.endswith("*"):
            continue
        allowed = efforts_for(key)
        kept = [level for level in levels if level in allowed]
        if "max" in kept and "xhigh" not in kept and "xhigh" in allowed:
            kept.append("xhigh")
        said = caps(kept)
        if said and all(seg[0] != key for seg in segs):
            segs.append((key, said))
    front = {(m or "").removesuffix("[1m]").lower() for m in first}
    segs.sort(key=lambda seg: 0 if seg[0] in front else 1)
    out = ""
    for key, said in segs:
        part = f"{key}={said}" if not out else f";{key}={said}"
        if len(out) + len(part) > CAPS_MAX:
            break
        out += part
    return out


# Claude Code installed or only Cindy's copy (magpie claudeOnlyCindys)

def _exe(name: str) -> str:
    return name + ".exe" if sys.platform == "win32" else name


def cindy_claude_here() -> bool:
    """Cindy has its own Claude Code here: ``<its data folder>/claude-code/
    <version>/claude`` (magpie ``cindyClaudeHere``)."""
    from . import cindy
    for folder in cindy.dirs():
        try:
            versions = [v for v in (folder / "claude-code").iterdir() if v.is_dir()]
        except OSError:
            continue
        if any((v / _exe("claude")).is_file() for v in versions):
            return True
    return False


def _agent_host_sdk(user_home: Path) -> bool:
    """VS Code's agent host keeps a whole copy of Claude Code (magpie ``agentHostSDK``)."""
    import platform
    plat = {"darwin": "darwin", "win32": "win32"}.get(sys.platform, "linux")
    arch = {"x86_64": "x64", "amd64": "x64", "arm64": "arm64", "aarch64": "arm64"}.get(platform.machine().lower(), "")
    if not arch:
        return False
    if sys.platform == "darwin":
        roots = [user_home / "Library" / "Application Support"]
    elif sys.platform == "win32":
        roots = [Path(os.environ[v]) for v in ("APPDATA", "LOCALAPPDATA") if os.environ.get(v)] \
            or [user_home / "AppData" / "Roaming"]
    else:
        xdg = os.environ.get("XDG_CONFIG_HOME") or ""
        roots = [Path(xdg) if xdg else user_home / ".config"]
    for root in roots:
        for name in ("Code", "Code - Insiders", "VSCodium"):
            base = root / name / "agent-host" / "sdk-cache" / "claude"
            try:
                versions = [v for v in base.iterdir() if v.is_dir()]
            except OSError:
                continue
            if any((v / f"{plat}-{arch}" / ".complete").is_file() for v in versions):
                return True
    return False


def _extension_here(user_home: Path, ext_id: str) -> bool:
    """An editor here has the extension installed: ``~/.<editor>/extensions/<id>-<version>``."""
    try:
        editors = [e for e in os.scandir(user_home) if e.name.startswith(".")]
    except OSError:
        return False
    for editor in editors:
        try:
            if any(x.is_dir() and x.name.lower().startswith(ext_id + "-")
                   for x in os.scandir(Path(editor.path) / "extensions")):
                return True
        except OSError:
            continue
    return False


def _desktop_here(user_home: Path) -> bool:
    """Claude Desktop, whose Code tab runs Claude Code, is installed: on
    Windows its installed program alone says so (magpie ``desktopInstalled``)."""
    from . import desktop_apps, desktop_dirs
    from .claude_desktop import APP
    if sys.platform == "win32":
        return desktop_dirs.installed(home=user_home)
    return desktop_apps.installed(APP)


def only_cindys(user_home: Optional[Path] = None) -> bool:
    """``~/.claude`` is there for Cindy's bundled Claude Code alone: Cindy's
    copy is here and nothing else that is Claude Code or reads the folder as
    it does (magpie ``claudeOnlyCindys``): no claude command, no
    ``~/.claude/local``, no editor extension or agent host copy, no Claude
    Desktop, no JetBrains or Zed agent. Cindy strips CLAUDE_CONFIG_DIR when it
    starts, so a folder that variable names is the user's own Claude Code's."""
    user_home = Path(user_home) if user_home is not None else Path.home()
    if home() != user_home / ".claude" or not cindy_claude_here():
        return False
    if find_tool("claude") or (user_home / ".claude" / "local" / _exe("claude")).is_file():
        return False
    if _agent_host_sdk(user_home) or _extension_here(user_home, "anthropic.claude-code") or _desktop_here(user_home):
        return False
    if sys.platform == "darwin":
        jetbrains = [user_home / "Library" / "Application Support" / "JetBrains"]
        zed = user_home / "Library" / "Application Support" / "Zed"
    elif sys.platform == "win32":
        local = Path(os.environ.get("LOCALAPPDATA") or user_home / "AppData" / "Local")
        jetbrains = [Path(os.environ.get("APPDATA") or user_home / "AppData" / "Roaming") / "JetBrains",
                     local / "JetBrains"]
        zed = local / "Zed"
    else:
        jetbrains = [user_home / ".config" / "JetBrains", user_home / ".local" / "share" / "JetBrains"]
        zed = user_home / ".local" / "share" / "zed"
    return not any(d.is_dir() for d in jetbrains) and not (zed / "external_agents").is_dir()


def _installed(agent: Agent) -> bool:
    """Claude Code seems to be here (``Agent.installed``), its folder and
    settings no sign of it while only Cindy's copy made them."""
    folder = home()
    if taken(folder):
        return False
    try:
        config = config_path().is_file() or agent_dir(folder)
    except OSError:
        config = False
    if config and not only_cindys():
        return True
    return bool(agent.bin_path())


def _budgets(at: Wiring, picked: Iterable[str]) -> list[Budget]:
    """Every model Claude Code may run on through the gateway: those picked and those
    ``/model`` offers, each with its catalog window."""
    from .engine import strip_ref
    windows = {str(row.get("id")): int(row.get("context_window") or 0) for row in at.models}
    ids = [strip_ref(ref) for ref in picked if ref] + list(windows)
    out, seen = [], set()
    for model_id in ids:
        if model_id and model_id not in seen:
            seen.add(model_id)
            out.append(Budget(model_id, windows.get(model_id.removesuffix("[1m]"), 0), model_id.endswith("[1m]")))
    return out


# What else Claude Code is told while it runs on the gateway (magpie
# claude.go writeTiers and Sync: writeWindow, writeCaps, writeReview,
# writeSearch, claudeOutputEnv, writePicker, onboard, dropClouds, dropAbout)

#: The longest reply Claude Code asks a model for; one it doesn't know it
#: asks for :data:`UNKNOWN_OUTPUT` at most, so a model that writes more
#: (a reasoning one, whose thinking counts toward the reply) stopped there.
OUTPUT_ENV = "CLAUDE_CODE_MAX_OUTPUT_TOKENS"
UNKNOWN_OUTPUT = 32000
#: Whether Claude Code's auto mode asks the API to review its actions, "0"
#: for no: behind a gateway whose model doesn't answer the review, Claude
#: Code refuses every action the check would judge unless it is "0".
REVIEW_ENV = "CLAUDE_CODE_AUTO_MODE_SERVER"
#: Claude Code's tool search: MCP tools loaded by ToolSearch when the model
#: needs them, not sent whole on every request; "true" also keeps it on in a
#: conversation begun without it.
SEARCH_ENV = "ENABLE_TOOL_SEARCH"
#: Claude Code's first run, marked done in its global config, so it starts
#: straight into a session instead of the theme picker and a sign-in.
ONBOARD_MARK = "hasCompletedOnboarding"
#: What Claude Code's /model lists (2.1.287).
PICKER = "modelPicker"
PICKER_NOTE = "via OpenProgram"
#: The percent of its auto-compact window at which Claude Code compacts
#: (1 to 100; floor(window × pct / 100), never past the window less 13K).
PCT_ENV = "CLAUDE_AUTOCOMPACT_PCT_OVERRIDE"
#: The effort every session asks for; max lasts only a session in
#: settings.json's effortLevel, so it is said here (magpie ``claudeEffortEnv``).
EFFORT_ENV = "CLAUDE_CODE_EFFORT_LEVEL"
#: The model Claude Code's client-side auto mode classifier runs on.
AUTO_MODE_ENV = "CLAUDE_CODE_AUTO_MODE_MODEL"
#: The Claude models Claude Code won't run its classifier on from
#: :data:`AUTO_MODE_ENV` (magpie ``claudeNoClassifier``): it takes its own pick.
NO_CLASSIFIER = ("claude-sonnet-5-5", "claude-opus-5-5", "claude-opus-5")
#: The model Claude Code's advisor runs on (``/advisor`` writes it).
ADVISOR = "advisorModel"
#: Turns the advisor on for any model: without it Claude Code sends it only
#: for Anthropic's own models by their public names.
ADVISOR_ENV = "CLAUDE_CODE_ENABLE_EXPERIMENTAL_ADVISOR_TOOL"
#: The mode a new session starts in.
PERMISSION = "permissions.defaultMode"
#: The consent Claude Code otherwise asks for before Bypass permissions,
#: without which it ignores that mode at launch.
BYPASS_CONSENT = "skipDangerousModePermissionPrompt"
#: Claude Code's permission modes, each named as its /permissions names it
#: (magpie ``claudePermissionModes``).
PERMISSION_MODES = (
    ("default", "Default", "asks before each edit and command"),
    ("acceptEdits", "Accept edits", "edits files without asking"),
    ("plan", "Plan mode", "reads and plans, changes nothing"),
    ("auto", "Auto", "a classifier lets safe actions through"),
    ("dontAsk", "Don't ask", "refuses what isn't allowed, never asks"),
    ("bypassPermissions", "Bypass permissions", "runs everything without asking"),
)
PERMISSION_MODES_ZH = {"default": ("默认", "每次编辑和运行命令之前都询问"),
                       "acceptEdits": ("接受编辑", "编辑文件时不询问"),
                       "plan": ("计划模式", "只阅读和制定计划，不作更改"),
                       "auto": ("自动", "由分类器放行安全的操作"),
                       "dontAsk": ("不询问", "拒绝未获允许的操作，从不询问"),
                       "bypassPermissions": ("跳过权限检查", "运行所有操作，不询问")}
#: Keys of the settings that are the user's once they set them: written, no drift.
OWN_LOOSE = (f"env.{CAPS_ENV}", f"env.{CONTEXT_ENV}", f"env.{OUTPUT_ENV}", f"env.{REVIEW_ENV}",
             f"env.{SEARCH_ENV}", f"env.{EXPLORE_ENV}", PICKER, f"env.{COMPACT_ENV}", f"env.{PCT_ENV}",
             f"env.{AUTO_MODE_ENV}", ADVISOR, f"env.{ADVISOR_ENV}")


def switch_on(value: Any) -> bool:
    """Claude Code reads a switch's value as on (magpie ``claudeSwitchOn``)."""
    return str(value if value is not None else "").strip().lower() in ("1", "true", "yes", "on")


def claude_model(ref: str) -> bool:
    """``ref`` names one of Anthropic's Claude models, by whichever provider (magpie ``claudeModel``)."""
    return bool(claude_name((ref or "").removesuffix("[1m]")))


def _row(rows: list[dict[str, Any]], ref: str) -> Optional[dict[str, Any]]:
    ref = (ref or "").removesuffix("[1m]")
    return next((row for row in rows if row.get("id") == ref), None)


def claude_output(models: list[str], rows: list[dict[str, Any]]) -> int:
    """The reply length to tell Claude Code for the models it runs on, main
    first (magpie ``claudeOutput``): 0 to leave it to Claude Code, when the
    main model is a Claude one, when a model that isn't has no known limit,
    and when the least of theirs is no more than it asks for anyway."""
    if not models or claude_model(models[0]):
        return 0
    least = 0
    for ref in models:
        if not ref or claude_model(ref):
            continue
        row = _row(rows, ref)
        out = int((row or {}).get("max_tokens") or 0)
        if out <= 0:
            return 0
        least = out if not least else min(least, out)
    return least if least > UNKNOWN_OUTPUT else 0


_ANTHROPIC_MODEL = re.compile(r"^(anthropic/)?claude-")


def _answered(row: dict[str, Any]) -> bool:
    """Claude Code surely gets the auto mode review's results back for this
    model (magpie ``gateway.AutoModeAnswered``): a Claude model on
    Anthropic's own API. OpenProgram never runs one on a Claude sign-in."""
    if row.get("provider") != "anthropic" or not claude_model(str(row.get("id") or "")):
        return False
    try:
        from openprogram.models.providers.catalog.enabled_models import ENABLED_MODELS
        base = str(getattr(ENABLED_MODELS.get(str(row["id"])), "base_url", "") or "")
    except Exception:  # noqa: BLE001 - not known: not answered
        return False
    from urllib.parse import urlsplit
    return (urlsplit(base).hostname or "") == "api.anthropic.com"


def claude_reviewed(shown: list[dict[str, Any]], models: Iterable[str], rows: list[dict[str, Any]]) -> bool:
    """Every model Claude Code can reach through the gateway has its actions
    reviewed, the results coming back (magpie ``claudeReviewed``): those it
    is shown and those it is set to. One that isn't turns the review off,
    as /model can take a session there."""
    if not all(_answered(row) for row in shown):
        return False
    judged = 0
    for ref in models:
        if not ref:
            continue
        judged += 1
        row = _row(rows, ref)
        if row is not None:
            if not _answered(row):
                return False
        elif not _ANTHROPIC_MODEL.match(ref.removesuffix("[1m]").lower()):
            return False  # not one OpenProgram knows: judged by its name
    return len(shown) + judged > 0


def claude_window(main: str, tiers: dict[str, str], rows: list[dict[str, Any]]) -> int:
    """The window to tell Claude Code for the models it runs on, 0 when not
    known (magpie ``claudeWindow``): the main model's, or with the main
    marked ``[1m]`` the least of the tiers' that aren't."""
    def window(ref: str) -> int:
        return int((_row(rows, ref) or {}).get("context_window") or 0)
    if not main.endswith("[1m]"):
        return window(main)
    least = 0
    for ref in tiers.values():
        if ref and not ref.endswith("[1m]") and window(ref) > 0:
            least = window(ref) if not least else min(least, window(ref))
    return least


def claude_global(folder: Path, user_home: Optional[Path] = None, own: bool = True) -> Path:
    """Claude Code's global config for the config folder ``folder`` (magpie
    ``claudeGlobal``): its ``.config.json`` when there is one, else
    ``~/.claude.json`` beside the default folder (``own``: not one
    CLAUDE_CONFIG_DIR names), else ``<folder>/.claude.json``."""
    user_home = Path(user_home) if user_home is not None else Path.home()
    legacy = folder / ".config.json"
    try:
        if legacy.is_file() and legacy.stat().st_size > 0:
            return legacy
    except OSError:
        pass
    if folder == user_home / ".claude" and own:
        return user_home / ".claude.json"
    return folder / ".claude.json"


@dataclass
class Own:
    """Claude Code's own models as it is wired to the gateway at a settings file."""
    main: str                       # as Claude Code is handed it ([1m] on a 1M model)
    tiers: dict[str, str]           # each tier's, "" for none
    subagent: str = ""
    budgets: list[Budget] = None    # type: ignore[assignment]
    auto_mode: str = ""             # the auto mode classifier's model, "" for Claude Code's own pick
    advisor: str = ""               # the advisor's model, "" for no advisor
    pct: int = 0                    # the "Compact at" percent picked, 0 for none


def picked_pct(values: dict[str, Any]) -> int:
    """The "Compact at" percent picked, 0 for none or 100 (magpie
    ``CompactPercent``: 0 and 100 leave Claude Code where it compacts)."""
    try:
        pct = int(values.get("compact_pct") or 0)
    except (TypeError, ValueError):
        return 0
    return pct if 0 < pct < 100 else 0


def own_models(values: dict[str, Any], rows: list[dict[str, Any]]) -> Own:
    """Claude Code's models for its picks ``values``, as they are written."""
    from .engine import strip_ref
    main = mark_1m(strip_ref(str(values.get("model") or "")), rows)
    # the Claude plan sign-in kept: a tier not picked is Claude Code's own
    own_tiers = values.get("login") == LOGIN_PLAN
    tiers = {}
    for tier in TIERS:
        picked = strip_ref(str(values.get(tier) or "")) or (
            "" if own_tiers else follow(tier, main.removesuffix("[1m]"), rows))
        tiers[tier] = mark_1m(picked, rows)
    subagent = mark_1m(strip_ref(str(values.get("subagent") or "")), rows)
    windows = {str(row.get("id")): int(row.get("context_window") or 0) for row in rows}
    ids = [main, *tiers.values(), subagent] + [mark_1m(model_id, rows) for model_id in windows]
    budgets, seen = [], set()
    for model_id in ids:
        if model_id and model_id not in seen:
            seen.add(model_id)
            budgets.append(Budget(model_id, windows.get(model_id.removesuffix("[1m]"), 0), model_id.endswith("[1m]")))
    auto_mode = mark_1m(strip_ref(str(values.get("auto_mode") or "")), rows)
    advisor = mark_1m(strip_ref(str(values.get("advisor") or "")), rows)
    return Own(main, tiers, subagent, budgets, auto_mode, advisor, picked_pct(values))


def openprogram_percent() -> int:
    """OpenProgram's own ``context.auto_compact_percent``, 0 when it isn't
    one Claude Code takes below its whole window."""
    try:
        from openprogram.state.settings import setting_value
        pct = int(setting_value("context.auto_compact_percent"))
    except Exception:  # noqa: BLE001 - no setting: Claude Code's own
        return 0
    return pct if 0 < pct < 100 else 0


def openprogram_window() -> int:
    """The window whose :func:`openprogram_percent` is
    ``context.auto_compact_token_limit``, 0 for no limit: told as a longer
    model's ``autoCompactWindow``, it has Claude Code compact at the limit."""
    percent = openprogram_percent()
    try:
        from openprogram.state.settings import setting_value
        limit = int(setting_value("context.auto_compact_token_limit") or 0)
    except Exception:  # noqa: BLE001 - no setting: no limit
        return 0
    return limit * 100 // percent if percent else 0


def compact_where(own: Own, rows: list[dict[str, Any]], budgeted: bool, user_window: bool) -> tuple[int, int]:
    """Where Claude Code compacts on the gateway, as (``CLAUDE_CODE_AUTO_COMPACT_WINDOW``,
    ``CLAUDE_AUTOCOMPACT_PCT_OVERRIDE``), 0 for none of either (magpie
    ``writeCompact`` and ``writePct``, after Grok's "Compact at"): the percent
    picked of each model's whole window; else on a model that isn't Claude
    (Anthropic runs one to its whole window), with no window of the user's,
    where OpenProgram compacts, as its percent of the windows Claude Code
    is told each model's, or, with none told, as the main model's window
    at that percent."""
    if own.pct:
        return 0, own.pct
    if claude_model(own.main) or user_window:
        return 0, 0
    percent = openprogram_percent()
    if budgeted or not percent:
        return 0, percent
    window = int((_row(rows, own.main) or {}).get("context_window") or 0)
    held = openprogram_window()
    return compact_cap((min(window, held) if held else window) * percent // 100), 0


def written_here(path: Path) -> dict[str, list[Any]]:
    """What any connected agent of OpenProgram's wrote at each key of the
    settings file ``path`` (Claude Code's rows and Claude Desktop write the
    same file): a value at a key that one of these is OpenProgram's."""
    from .. import stash
    out: dict[str, list[Any]] = {}
    try:
        records = stash.connected()
    except stash.StashUnreadable:
        return out
    for record in records.values():
        kept = ((record or {}).get("files") or {}).get(str(path)) or {}
        for key, written in (kept.get("wrote") or {}).items():
            if isinstance(written, dict) and "set" in written:
                out.setdefault(key, []).append(written["set"])
    return out


def _merged(doc: dict[str, Any], written: dict[str, list[Any]]) -> dict[str, Any]:
    """``written`` as one record: each key's value the one the file holds, where one does."""
    from ..edit import get_path
    merged = {}
    for key, values in written.items():
        present, current = get_path(doc, key)
        merged[key] = {"set": current if present and current in values else values[-1]}
    return merged


def adopt_originals(agent_id: str, path: Path, keys: Iterable[str]) -> None:
    """For each of ``keys`` of the shared settings file ``path`` that
    ``agent_id`` is about to write for the first time while another
    connected agent of OpenProgram's already wrote it, keep that agent's
    original as its own: what was there before OpenProgram, not the other
    agent's value, is what goes back last. A record not made yet takes the
    other's whole on its first write (the engine's shared file)."""
    from .. import stash
    try:
        records = stash.connected()
    except stash.StashUnreadable:
        return
    mine = ((records.get(agent_id) or {}).get("files") or {}).get(str(path))
    if mine is None:
        return
    have = mine.get("originals") or {}
    adopted: dict[str, tuple[bool, Any]] = {}
    for key in keys:
        if key in have:
            continue
        for other, record in records.items():
            kept = ((record or {}).get("files") or {}).get(str(path)) or {}
            if other == agent_id or key not in (kept.get("wrote") or {}) or key not in (kept.get("originals") or {}):
                continue
            original = kept["originals"][key]
            adopted[key] = (bool(original.get("had")), original.get("value"))
            break
    if adopted:
        stash.remember(agent_id, str(path), adopted, fmt="json")


def connected_on(path: Path, prefix: str = "claude_code") -> list[tuple[str, dict[str, Any]]]:
    """The connected agents (by id prefix) whose stash names ``path``."""
    from .. import stash
    try:
        records = stash.connected()
    except stash.StashUnreadable:
        return []
    return [(agent_id, record) for agent_id, record in records.items()
            if agent_id.startswith(prefix) and str(path) in ((record or {}).get("files") or {})]


def picker(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Claude Code's ``modelPicker`` with every model of OpenProgram's (magpie
    ``writePicker``): /model lists them, by each model's label, a 1M one
    marked ``[1m]``."""
    from ..conversion import label
    return {"options": [{"model": mark_1m(str(row["id"]), rows), "label": label(row), "description": PICKER_NOTE}
                        for row in rows]}


def plan_writes(path: Path, rows: list[dict[str, Any]], own: Optional[Own], desktop: Optional[Any],
                written: Optional[dict[str, list[Any]]] = None) -> tuple[dict[str, Any], list[str]]:
    """What Claude Code's settings at ``path`` are told of the models it runs
    on through the gateway: ``own`` while Claude Code itself is wired there,
    ``desktop`` (``claude_desktop.CodeModels``) while Claude Desktop's Code
    tab runs on it (magpie ``writeWindow`` with ``desktopPlan``,
    ``putCaps``, ``writeExplore``, ``writeReview``, ``writeSearch``,
    ``claudeOutputEnv``, ``writePicker``). A value the user set is theirs:
    one is OpenProgram's only while it holds what an agent of OpenProgram's
    wrote, and what is OpenProgram's goes where neither needs it."""
    from ..edit import get_path
    doc = _settings(path)
    env = doc.get("env") if isinstance(doc.get("env"), dict) else {}
    written = written_here(path) if written is None else written
    wrote = _merged(doc, written)

    def ours(key: str) -> bool:
        present, current = get_path(doc, key)
        return present and current in written.get(key, [])

    sets: dict[str, Any] = {}
    deletes: list[str] = []

    def theirs(name: str) -> bool:
        return env.get(name) not in (None, "") and not ours(f"env.{name}")

    def drop(key: str) -> None:
        if ours(key):
            deletes.append(key)

    # the window of each model, the largest Claude Code's one window
    budgets = [*(own.budgets if own else []), *(desktop.budgets if desktop else [])]
    context = f"env.{CONTEXT_ENV}"
    budgeted = False
    user_window = "autoCompactWindow" in doc and not ours("autoCompactWindow")
    if theirs(CONTEXT_ENV):
        deletes += compact_plan_writes(path, [], wrote)[1]
    else:
        windows, stale, top = compact_plan_writes(path, budgets, wrote)
        # where OpenProgram's own percent is written below, no window is longer
        # than the one it is OpenProgram's token limit of
        held = openprogram_window() if own and not (
            own.pct or claude_model(own.main) or user_window or theirs(PCT_ENV)) else 0
        if held and top > held:
            windows, stale, _top = compact_plan_writes(path, [
                replace(b, window=min(b.window or (LONG_WINDOW if b.long else 0), held)) for b in budgets], wrote)
        budgeted = bool(windows)
        sets.update(windows)
        deletes += stale
        told = top
        if top < 0:
            told = claude_window(own.main, own.tiers, rows) if own else 0
            if desktop and desktop.window > 0 and (told <= 0 or desktop.window < told):
                told = desktop.window
        if told > 0:
            sets[context] = str(told)
        else:
            drop(context)
    # what each model can do, Claude Code's own models first
    if not theirs(CAPS_ENV):
        pairs: list[tuple[str, Iterable[str]]] = []
        if own:
            pairs += [(mark_1m(str(row["id"]), rows), _levels(row)) for row in rows]
        if desktop:
            pairs += list(desktop.caps)
        said = capabilities(pairs, first=[own.main, *own.tiers.values()] if own else ())
        if said:
            sets[f"env.{CAPS_ENV}"] = said
        else:
            drop(f"env.{CAPS_ENV}")
    # Explore kept on Desktop's model; an explicit empty value is the user's too
    explore = f"env.{EXPLORE_ENV}"
    if desktop:
        if EXPLORE_ENV not in env or ours(explore):
            sets[explore] = "1"
    else:
        drop(explore)
    if own:
        models = [own.main, *own.tiers.values()]
        # the auto mode review off while a model doesn't answer it
        if not theirs(REVIEW_ENV):
            shown = rows + (list(desktop.rows) if desktop else [])
            if claude_reviewed(shown, models, rows):
                drop(f"env.{REVIEW_ENV}")
            else:
                sets[f"env.{REVIEW_ENV}"] = "0"
        # tool search on; any value of the user's, an empty one too, stays
        if SEARCH_ENV not in env or ours(f"env.{SEARCH_ENV}"):
            sets[f"env.{SEARCH_ENV}"] = "true"
        # the longest reply the models can write
        if not theirs(OUTPUT_ENV):
            out = claude_output([*models, own.subagent], rows)
            if out > 0:
                sets[f"env.{OUTPUT_ENV}"] = str(out)
            else:
                drop(f"env.{OUTPUT_ENV}")
        # /model: OpenProgram's models; a picker of the user's stays
        if PICKER not in doc or ours(PICKER):
            listed = picker(rows)
            if listed["options"]:
                sets[PICKER] = listed
            else:
                drop(PICKER)
        # where it compacts; a window or percent of the user's stays
        window, pct = compact_where(own, rows, budgeted, user_window)
        for name, value in ((COMPACT_ENV, window), (PCT_ENV, pct)):
            if theirs(name):
                continue
            if value > 0:
                sets[f"env.{name}"] = str(value)
            else:
                drop(f"env.{name}")
        # the auto mode classifier on the model picked, none: Claude Code's own
        if own.auto_mode:
            sets[f"env.{AUTO_MODE_ENV}"] = own.auto_mode
        else:
            drop(f"env.{AUTO_MODE_ENV}")
        # the advisor on the model picked, turned on for it unless the user
        # set the switch; none picked, no advisor of OpenProgram's
        if own.advisor:
            sets[ADVISOR] = own.advisor
            if env.get(ADVISOR_ENV) in (None, "") or ours(f"env.{ADVISOR_ENV}"):
                sets[f"env.{ADVISOR_ENV}"] = "1"
        else:
            drop(ADVISOR)
            drop(f"env.{ADVISOR_ENV}")
    else:
        # only Claude Code's own requests to the gateway are told these
        # (magpie desktopOnly), Desktop's writes of them beside it included
        for key in (f"env.{REVIEW_ENV}", f"env.{SEARCH_ENV}", f"env.{OUTPUT_ENV}", PICKER, f"env.{COMPACT_ENV}",
                    f"env.{PCT_ENV}", f"env.{AUTO_MODE_ENV}", ADVISOR, f"env.{ADVISOR_ENV}"):
            drop(key)
    return sets, deletes


def _levels(row: dict[str, Any]) -> list[str]:
    return [level for level in (row.get("thinking_levels") or []) if level != "off"]


def main_word(main: str, tiers: dict[str, str]) -> str:
    """The main model as settings.json's ``model`` says it on this computer's
    own file (magpie ``mainWord``): the alias of a tier that carries it, as a
    Claude Code that reads the file without the gateway (Desktop's Code tab
    on the user's own subscription) would send a provider's id to Anthropic."""
    for tier in ("sonnet", "opus", "haiku", "fable"):
        if tiers.get(tier) and tiers[tier] == main:
            return tier + "[1m]" if main.endswith("[1m]") else tier
    return main


def _desktop_code(path: Path) -> Optional[Any]:
    """Claude Desktop's models while its Code tab runs Claude Code on ``path``."""
    from . import claude_desktop
    return claude_desktop.code_models_on(path)


def _wire_at(path: Callable[[], Path], *, reach: Optional[Callable[[str], str]] = None, main_row: bool = False,
             global_at: Optional[Callable[[], Path]] = None):
    """Claude Code's wiring at the settings file ``path()`` (magpie
    ``writeTiers``): ``reach`` is the gateway's address as that Claude Code
    reaches it (a WSL distro's), ``main_row`` this computer's own file, whose
    model is said as a tier's alias, ``global_at`` its global config."""
    def wire(at: Wiring) -> list[Write]:
        file = path()
        rows = at.models
        tiers = {key: at.values.get(key, "") for key in (*TIERS, "subagent")}
        plan = at.values.get("login") == LOGIN_PLAN
        # the Claude plan sign-in kept: no key, which keeps Claude Code signed
        # in, and the row's own key in the address (magpie keepSignIn, wiredKey)
        base = plan_base(at) if plan else at.base("anthropic")
        env = claude_code_env(at.model, tiers, base_url=reach(base) if reach else base,
                              token="" if plan else at.key, rows=rows, own_tiers=plan)
        doc = _settings(file)
        have = doc.get("env") if isinstance(doc.get("env"), dict) else {}
        sets: dict[str, Any] = {f"env.{name}": value for name, value in env.items()}
        own = own_models(at.values, rows)
        if claude_name(own.auto_mode) in NO_CLASSIFIER:
            from .engine import AgentConfigError
            raise AgentConfigError(f"auto mode: Claude Code doesn't run its classifier on {own.auto_mode}, "
                                   "and would take its own pick instead; pick another model",
                                   zh=f"自动模式：Claude Code 不能用 {own.auto_mode} 运行分类器，会改用它自己选择的模型；请选择其他模型")
        sets["model"] = main_word(own.main, own.tiers) if main_row else own.main
        # the main model is settings.json's alone: ANTHROPIC_MODEL would
        # outrank a pick in /model; a cloud switch on takes Claude Code past
        # the gateway; what the env says about a tier's model is about the
        # user's own; a tier on none is Claude Code's own
        deletes = [f"env.{name}" for name in ("ANTHROPIC_MODEL",) if name in have]
        deletes += [f"env.{name}" for name in CLOUD_SWITCHES if switch_on(have.get(name))]
        deletes += [f"env.{var}{part}" for var in TIER_VARS.values() for part in ABOUT if var + part in have]
        deletes += [f"env.{var}" for var in (*TIER_VARS.values(), "ANTHROPIC_SMALL_FAST_MODEL")
                    if var not in env and var in have]
        if SUBAGENT_VAR not in env:
            # following the main model: the variable goes (an older value
            # comes back on disconnect), as magpie's Subagents field "Same
            # as main model" does
            deletes.append(f"env.{SUBAGENT_VAR}")
        written = written_here(file)
        previous = ((at.previous.get("files") or {}).get(str(file)) or {}).get("wrote") or {}
        for key, value in previous.items():
            if isinstance(value, dict) and "set" in value:
                written.setdefault(key, []).append(value["set"])
        more, stale = plan_writes(file, rows, own, _desktop_code(file), written)
        sets.update(more)
        deletes += [key for key in stale if key not in sets]
        adopt_originals(at.agent.id, file, [*sets, *deletes])
        # rewritten when the model list changes (magpie Sync): the windows follow it
        writes = [Write(file, "json", sets=sets, deletes=deletes, listing=True, shared=True)]
        # the first run marked done where it isn't marked either way
        onboarded = bool((at.previous or {}).get("onboarded"))
        if global_at is not None:
            target = global_at()
            known = _global_doc(target)
            keep: dict[str, Any] = {}
            if known is not None and ONBOARD_MARK not in known:
                keep[ONBOARD_MARK] = True
                onboarded = True
            # the gateway's own MCP servers picked for Claude Code, in its
            # global mcpServers; each entry OpenProgram's whole, so
            # disconnecting takes exactly it out (own_mcp_wiring.py)
            from .own_mcp_wiring import given
            mcp, owns, stale = given(at, target, "json") if known is not None else ({}, (), [])
            if keep or mcp or stale:
                writes.append(Write(target, "json", keep=keep, sets=mcp, owns=owns, deletes=stale))
            at.record["global"] = str(target)
        at.record["onboarded"] = onboarded
        return writes
    return wire


def _global_doc(path: Path) -> Optional[dict[str, Any]]:
    """Claude Code's global config, ``{}`` for none, ``None`` when it can't be read."""
    import json
    try:
        text = read_text(path)
    except FileNotFoundError:
        return {}
    except OSError:
        return None
    try:
        doc = json.loads(text) if text.strip() else {}
    except ValueError:
        return None
    return doc if isinstance(doc, dict) else None


def _unonboard(record: dict[str, Any]) -> None:
    """The first-run mark OpenProgram wrote taken out again (magpie
    ``claudeUnonboard``): kept once Claude Code has a sign-in or ran its own
    first run there since."""
    import json

    from ..edit import write_atomic
    target = record.get("global")
    if not record.get("onboarded") or not target:
        return
    doc = _global_doc(Path(target))
    if not doc or doc.get(ONBOARD_MARK) is not True or "oauthAccount" in doc or "lastOnboardingVersion" in doc:
        return
    doc.pop(ONBOARD_MARK, None)
    write_atomic(Path(target), json.dumps(doc, indent=2) + "\n")


_crossing = threading.local()


def sync_beside(path: Path, skip: str) -> None:
    """The other agents of OpenProgram's that write ``path`` written again
    after a change of ``skip``'s (magpie ``desktopClaudeSync``: Claude Code
    and Claude Desktop's Code tab tell one settings.json of their models)."""
    if getattr(_crossing, "on", False):
        return
    from . import claude_desktop
    from .engine import AgentConfigError, sync
    ids = [agent_id for agent_id, _ in connected_on(path) if agent_id != skip]
    if skip != claude_desktop.AGENT_ID and claude_desktop.code_models_on(path) is not None:
        ids.append(claude_desktop.AGENT_ID)
    _crossing.on = True
    try:
        for agent_id in ids:
            try:
                sync(agent_id)
            except AgentConfigError:
                continue
    finally:
        _crossing.on = False


def _after_at(agent_id: str, path: Callable[[], Path], chmod: Optional[Callable[[Path], None]] = None,
              choices: Optional["Choices"] = None):
    def after(connected: bool, record: dict[str, Any]) -> None:
        if connected and choices is not None:
            # the user's own choices picked with a connect (magpie Field.Own)
            from ..kept_picks import kept
            choices.apply(kept(agent_id))
        if connected and chmod is not None:
            chmod(path())  # it holds the gateway key
        sync_beside(path(), agent_id)
    return after


# The user's own choices on a Claude Code row (magpie claude.go's effort and
# permission mode fields, claude_statusline.go): written into settings.json
# connected or not, never put back by a disconnect

#: The kept_picks key under which what OpenProgram last wrote for a choice is
#: remembered: a choice is written again only when it changes, so Claude
#: Code's own /effort or /permissions since stands until it is picked anew.
WROTE = "wrote:"


def clamp(level: str, levels: Iterable[str]) -> str:
    """``level`` as a model taking ``levels`` runs it (magpie ``claudeClamp``):
    the highest of them up to it, ``""`` for none (Opus 4.5 at max runs at high)."""
    levels = [lv for lv in EFFORTS if lv in tuple(levels)]
    if level in levels or level not in EFFORTS:
        return level if level in levels else ""
    below = [lv for lv in levels if EFFORTS.index(lv) <= EFFORTS.index(level)]
    return below[-1] if below else ""


def _model_settings(name: str) -> str:
    return f"modelSettings.{name}.effortLevel"


def effort_edits(doc: dict[str, Any], model: str, level: str, wrote: str = "") -> tuple[dict[str, Any], list[str], str]:
    """The writes that have Claude Code start at the effort ``level`` on
    ``model`` (magpie's effort field ``Set``): under modelSettings for the
    model, which Opus 5.5 and later read alone, and at the top for the
    others; max, which lasts only a session there, as
    ``CLAUDE_CODE_EFFORT_LEVEL``. ``level`` ``""`` takes out what OpenProgram
    wrote (``wrote``, ``level@name,…``: the level and the models it was
    written under) where it still holds it. Also the new ``wrote``."""
    from ..edit import get_path
    env = doc.get("env") if isinstance(doc.get("env"), dict) else {}
    said, _, names_said = wrote.partition("@")
    # max is the env's alone: the level the file kept beside it rides along
    old, _, under = said.partition(":")
    base = under if old == "max" else old
    names = [name for name in names_said.split(",") if name]
    # the models OpenProgram gave the level before, that still hold it
    held = [name for name in names if base and get_path(doc, _model_settings(name)) == (True, base)]
    if not level:
        deletes = []
        if old == "max" and env.get(EFFORT_ENV) == "max":
            deletes.append(f"env.{EFFORT_ENV}")
        if base and doc.get("effortLevel") == base:
            deletes.append("effortLevel")
        per = doc.get("modelSettings") if isinstance(doc.get("modelSettings"), dict) else {}
        for name in held:
            # an entry of the level alone goes whole; its other keys stay
            alone = isinstance(per.get(name), dict) and set(per[name]) == {"effortLevel"}
            deletes.append(f"modelSettings.{name}" if alone else _model_settings(name))
        return {}, deletes, ""
    level = clamp(level, efforts_for(model))
    if not level:
        return {}, [], wrote
    if level == "max":
        kept_base = base if base and doc.get("effortLevel") == base else ""
        return {f"env.{EFFORT_ENV}": "max"}, [], f"max:{kept_base}@{','.join(held)}"
    name = claude_name(model)
    sets: dict[str, Any] = {"effortLevel": level}
    # the models given the level before move with it, the one it starts on too
    given = list(dict.fromkeys([*held, *([name] if name else [])]))
    for each in given:
        sets[_model_settings(each)] = level
    # what an open session reads is its env: a level of it goes
    deletes = [f"env.{EFFORT_ENV}"] if EFFORT_ENV in env else []
    return sets, deletes, f"{level}@{','.join(given)}"


def effort_read(doc: dict[str, Any], model: str) -> str:
    """The effort Claude Code starts ``model`` at, as the model runs it
    (magpie's effort field ``Get``)."""
    from ..edit import get_path
    levels = efforts_for(model)
    env = doc.get("env") if isinstance(doc.get("env"), dict) else {}
    if env.get(EFFORT_ENV):
        return clamp(str(env[EFFORT_ENV]), levels)
    name = claude_name(model)
    if name:
        present, value = get_path(doc, _model_settings(name))
        if present and value:
            return clamp(str(value), levels)
    return clamp(str(doc.get("effortLevel") or ""), levels)


def _statusline_exe() -> tuple[str, Path]:
    """This OpenProgram's Python and usage ledger, as the status line runs them."""
    from openprogram.state.paths import get_usage_db_path
    return sys.executable, get_usage_db_path()


@dataclass
class Choices:
    """A Claude Code row's own choices in its settings file ``path()``:
    effort, permission mode and (``here``: this computer's Claude Code
    only) OpenProgram's status line. ``reachable`` says the file can be
    read without starting anything (a stopped WSL distro's can't)."""
    agent_id: str
    path: Callable[[], Path]
    here: bool = True
    reachable: Optional[Callable[[], bool]] = None

    def _model(self, doc: dict[str, Any]) -> str:
        """The model Claude Code starts on: OpenProgram's main pick while
        connected, else the file's own."""
        from .. import stash
        from .engine import strip_ref
        try:
            values = (stash.entry(self.agent_id) or {}).get("values") or {}
        except stash.StashUnreadable:
            values = {}
        if values.get("model"):
            return strip_ref(str(values["model"]))
        return str(doc.get("model") or "")

    def _doc(self) -> Optional[dict[str, Any]]:
        if self.reachable is not None and not self.reachable():
            return None
        try:
            return _settings(self.path())
        except Exception:  # noqa: BLE001 - a file that can't be found is read as none
            return None

    def apply(self, picks: dict[str, str]) -> None:
        """Write the choices ``picks`` (kept_picks' of the row) where they changed."""
        from .. import edit
        from ..edit import ConfigText, ConfigUnreadable
        from ..kept_picks import keep
        if self.reachable is not None and not self.reachable():
            return
        path = self.path()
        try:
            text = ConfigText.read(path)
            doc = edit.load("json", text.text, str(path)) if text.exists and text.text.strip() else {}
        except (ConfigUnreadable, OSError, ValueError):
            return  # a file that doesn't parse is left as it is
        sets: dict[str, Any] = {}
        deletes: list[str] = []
        marks: dict[str, str] = {}
        # effort, on the model it starts on
        level, wrote = picks.get("effort", ""), picks.get(WROTE + "effort", "")
        if level or wrote:
            want, gone, now = effort_edits(doc, self._model(doc), level, wrote)
            if now != wrote or not level:
                sets.update(want)
                deletes += gone
                marks[WROTE + "effort"] = now
        # permission mode, Bypass with the consent Claude Code asks for
        mode, wrote = picks.get("permission_mode", ""), picks.get(WROTE + "permission_mode", "")
        if mode and mode != wrote and any(mode == m[0] for m in PERMISSION_MODES):
            sets[PERMISSION] = mode
            if mode == "bypassPermissions":
                sets[BYPASS_CONSENT] = True
            marks[WROTE + "permission_mode"] = mode
        elif not mode and wrote:
            from ..edit import get_path
            if get_path(doc, PERMISSION) == (True, wrote):
                deletes.append(PERMISSION)
            marks[WROTE + "permission_mode"] = ""
        # the status line: one of the user's own is never written over
        if self.here:
            from . import claude_statusline as line
            has, ours = line.status_line(doc)
            if picks.get("statusline") == "on":
                exe, db = _statusline_exe()
                want = line.entry(exe, db, windows=sys.platform == "win32")
                if not has or ours and doc.get("statusLine") != want:
                    sets["statusLine"] = want
            elif ours:
                deletes.append("statusLine")
        deletes = [key for key in dict.fromkeys(deletes) if key not in sets]
        if sets or deletes:
            new = edit.edit("json", text.text if text.exists else "", sets=sets, deletes=deletes, where=str(path))
            if new != text.text:
                path.parent.mkdir(parents=True, exist_ok=True)
                text.write(new)
        if marks:
            keep(self.agent_id, marks)

    def read_back(self) -> dict[str, str]:
        """The choices as the file has them now (magpie ``Field.Get``)."""
        doc = self._doc()
        if doc is None:
            return {}
        out = {"effort": effort_read(doc, self._model(doc))}
        from ..edit import get_path
        present, mode = get_path(doc, PERMISSION)
        out["permission_mode"] = str(mode) if present and isinstance(mode, str) else ""
        if self.here:
            from .claude_statusline import status_line
            out["statusline"] = "on" if status_line(doc)[1] else ""
        return out

    def efforts(self) -> list[tuple[str, str]]:
        """The effort row's choices: the levels the model it starts on takes."""
        doc = self._doc() or {}
        return [(level, level) for level in efforts_for(self._model(doc))]

    def status_options(self) -> list[tuple[str, ...]]:
        """The status line switch, offered here while the file has no status line of the user's own."""
        if not self.here:
            return []
        doc = self._doc()
        if doc is None:
            return []
        from . import claude_statusline as line
        has, ours = line.status_line(doc)
        return [] if has and not ours else [("on", tr("On", "开启"), tr(line.NOTE, line.NOTE_ZH))]

    def fields(self) -> list[Field]:
        from .grok import COMPACT_PCTS
        from .model_rows import fixed
        return [
            Field("effort", "Effort", quiet=True, kept=True, options=self.efforts),
            Field("compact_pct", "Compact at", quiet=True, kept=True, options=fixed(*COMPACT_PCTS)),
            Field("auto_mode", "Auto mode", quiet=True),
            Field("advisor", "Advisor model", quiet=True),
            Field("permission_mode", "Permission mode", quiet=True, kept=True, options=lambda: worded(PERMISSION_MODES, PERMISSION_MODES_ZH)),
            Field("statusline", "Status line", quiet=True, kept=True, options=self.status_options),
        ]


def _notice() -> str:
    from .running import any_running
    if any_running(r"(^|/)claude( |$)"):
        return tr("an open Claude Code session keeps the model it started with — restart it to use this.",
                  "已打开的 Claude Code 对话仍使用启动时的模型；请重启它。")
    return ""


def _held() -> list[Path]:
    return [home() / "local" / "claude", Path("/Applications/Claude.app")]


#: The Sign-in field's value that keeps Claude Code's Claude plan sign-in (magpie ``claudeai``).
LOGIN_PLAN = "claudeai"
#: The Sign-in field's choices (magpie ``claudeSignIns``); ``""`` is OpenProgram's key.
LOGIN_CHOICES = [
    (LOGIN_PLAN, "Beside Claude plan",
     "Claude Code keeps its Claude plan sign-in (/login): its own Opus, Sonnet, Haiku and Fable, where no "
     "OpenProgram model is picked for them, run on your plan through your own Claude Code, whose sign-in "
     "never leaves it; every other model runs on OpenProgram's providers. Remote Control and ultrareview "
     "stay off: Claude Code has them only on Anthropic's own address"),
]
LOGIN_CHOICES_ZH = {LOGIN_PLAN: ("与 Claude 套餐同时使用",
                                 "Claude Code 保留它的 Claude 套餐登录（/login）：没有另选 OpenProgram 模型时，它自带的 Opus、Sonnet、"
                                 "Haiku 和 Fable 通过你自己的 Claude Code 使用你的套餐，登录信息不会离开它；其他模型都使用 OpenProgram "
                                 "的服务商。远程控制和 ultrareview 保持关闭：Claude Code 只在 Anthropic 自己的地址上提供它们")}


#: Added to that choice where Claude Code's interactive mode can't be run.
PRINT_ONLY = (". On this system each run on your plan is claude -p, which the plan counts at about twice Claude Code's "
              "interactive mode")
PRINT_ONLY_ZH = "。在这个系统上，每次使用套餐都是 claude -p 运行，套餐对它的计量约为 Claude Code 交互模式的两倍"


def _logins() -> list[tuple[str, str, str]]:
    from ..claude_plan import pseudo_terminal
    if pseudo_terminal():
        return worded(LOGIN_CHOICES, LOGIN_CHOICES_ZH)
    return [(value, label, note + tr(PRINT_ONLY, PRINT_ONLY_ZH) if value == LOGIN_PLAN else note)
            for value, label, note in worded(LOGIN_CHOICES, LOGIN_CHOICES_ZH)]


def plan_base(at: Wiring) -> str:
    """Claude Code's base URL beside its Claude plan sign-in: the gateway's
    Anthropic path under the row's own path key, which lets it in whatever
    bearer it sends (``Agent.path_keyed``, as Claude Science's address)."""
    from urllib.parse import quote
    from ..address import PROTOCOL_PATHS
    from ..keys import path_key
    return f"{at.worker}/gateway/agent/{quote(path_key(at.key), safe='.-_~')}{PROTOCOL_PATHS['anthropic']}"


#: The Claude plan runs' choice (magpie ``ClaudePrintMode``): unset, each runs
#: in Claude Code's interactive mode (``claude_plan_tui.py``). Offered only
#: where that mode can be run.
RUNS_CHOICES = [
    ("print", "Always claude -p",
     "Runs the Claude plan's models as claude -p. Unset, they run in Claude Code's interactive mode, as you "
     "run it, which the plan counts at about half a -p request"),
]
RUNS_CHOICES_ZH = {"print": ("始终使用 claude -p",
                          "用 claude -p 运行 Claude 套餐的模型。不设置时，它们像你平时使用那样在 Claude Code 的交互模式中运行，"
                          "套餐对它的计量约为 claude -p 请求的一半")}


def _warmups() -> list[tuple[str, str]]:
    from ..claude_plan.warm import WARMUPS, WARMUPS_ZH
    return worded(WARMUPS, WARMUPS_ZH)


def _fields(choices: Optional[Choices] = None) -> list[Field]:
    from ..claude_plan import pseudo_terminal
    return [Field("model", "Model"),
            *(Field(tier, tier.capitalize(), quiet=True, follows="model") for tier in TIERS),
            Field("subagent", "Subagents", quiet=True, follows="model"),
            *(choices.fields() if choices is not None else ()),
            Field("login", "Sign-in", quiet=True, options=_logins),
            # beside the Claude plan: how its runs go, and its windows started
            # as they reset (magpie ClaudePrintMode, ClaudeWarmup)
            *([Field("runs", "Plan runs", quiet=True, kept=True, options=lambda: worded(RUNS_CHOICES, RUNS_CHOICES_ZH))]
              if pseudo_terminal() else []),
            Field("warmup", "Plan warm-up", quiet=True, kept=True, options=_warmups)]


def _global() -> Path:
    return claude_global(home(), own=not os.environ.get("CLAUDE_CONFIG_DIR"))


def agent() -> Agent:
    choices = Choices("claude_code", config_path)
    made = Agent(
        id="claude_code", name="Claude Code", icon="anthropic", aliases=("claude", "cc", "claude-code"),
        kind="cli", protocol="anthropic", bin="claude", dir=home, path=config_path,
        fields=_fields(choices), ua=("claude-cli", "claude-code"), harness=True,
        wire=_wire_at(config_path, main_row=True, global_at=_global), unwire=_unonboard,
        after=_after_at("claude_code", config_path, choices=choices),
        apply_kept=choices.apply, read_back=choices.read_back,
        notice=_notice, held_at=_held, detect_only=True, loose=OWN_LOOSE, sign_in="Claude",
    )
    made.detect = lambda: _installed(made)
    return made


# More than one config folder (magpie claude_dirs.go)

def dir_name(base: str) -> str:
    """The part of a folder's name after ``.claude`` as a row's name:
    ``.claude-work`` is ``work``, ``.claude2`` is ``2``; ``""`` for a name
    that is no extra Claude Code folder (``~/.claude.json`` and its backups,
    ``.claude`` itself, magpie's launch file's)."""
    lowered = base.lower()
    if not lowered.startswith(".claude"):
        return ""
    rest = lowered[len(".claude"):]
    if not rest or rest.startswith("."):
        return ""
    rest = rest.strip("-_")
    if not rest or rest == "launch":
        return ""
    return re.sub(r"[^a-z0-9_-]", "-", rest)


def dir_is_claude(folder: Path) -> bool:
    """``folder`` holds what Claude Code itself keeps in a config folder: its
    settings.json or its sign-in file, or its projects. Another tool's
    ``.claude-…`` folder (a router's, a launcher's) has none."""
    for name in ("settings.json", ".credentials.json"):
        if (folder / name).is_file():
            return True
    return (folder / "projects").is_dir()


def extra_agents(user_home: Optional[Path] = None) -> list[Agent]:
    """The Claude Code config folders beside the main row's, each an agent of
    its own (magpie ``claudeDirAgents``); none while a folder has no Claude
    Code's files: a leftover is no agent."""
    user_home = Path(user_home) if user_home is not None else Path.home()
    from . import claude_code_wsl
    try:
        entries = sorted(os.scandir(user_home), key=lambda e: e.name)
    except OSError:
        return claude_code_wsl.agents()
    main = home()
    by_name: dict[str, Path] = {}
    for entry in entries:
        name = dir_name(entry.name)
        folder = user_home / entry.name
        if not name or not entry.is_dir(follow_symlinks=False) or folder == main or not dir_is_claude(folder):
            continue
        by_name.setdefault(name, folder)
    # with CLAUDE_CONFIG_DIR elsewhere, the default folder is one of the others
    default = user_home / ".claude"
    if default != main and default.is_dir() and dir_is_claude(default):
        by_name["default"] = default
    found = []
    for name in sorted(by_name):
        folder = by_name[name]
        settings = (lambda folder=folder: folder / "settings.json")
        choices = Choices(f"claude_code#{name}", settings)
        found.append(Agent(
            id=f"claude_code#{name}", name=f"Claude Code · {name}", icon="anthropic", kind="cli",
            protocol="anthropic", dir=(lambda folder=folder: folder), path=settings,
            fields=_fields(choices), wire=_wire_at(settings, global_at=lambda folder=folder: claude_global(folder)),
            unwire=_unonboard, after=_after_at(f"claude_code#{name}", settings, choices=choices),
            apply_kept=choices.apply, read_back=choices.read_back, notice=_notice, loose=OWN_LOOSE,
            sign_in="Claude",
            # the claude_code row keeps the command, the names and the requests
            detect=(lambda folder=folder: dir_is_claude(folder)),
        ))
    # Claude Code in each WSL distro that has it (magpie wslKinds' claude)
    found.extend(claude_code_wsl.agents())
    return found


# OpenProgram's own Claude Code chats on the gateway (magpie claude_launch.go)

#: The header each chat's launch file has Claude Code send, naming the file:
#: the gateway reads that chat's subagent model from it, never the user's
#: settings.json (:func:`openprogram.models.gateway.claude_subagent.subagent_model`).
LAUNCH_HEADER = "x-openprogram-launch"
#: A launch file left by a chat not run for this long is removed by the next write.
LAUNCH_KEEP_SECONDS = 14 * 24 * 3600
_LAUNCH_ID = re.compile(r"[0-9a-f]{24}")


def launch_id(chat: str) -> str:
    """The name of a chat's launch file: a digest of the chat's key (its session and branch)."""
    import hashlib
    return hashlib.sha256(chat.encode("utf-8")).hexdigest()[:24]


def launch_path(launch: str) -> Path:
    """The settings file OpenProgram hands ``claude --settings`` for one chat
    on one of its models. magpie keeps one file; OpenProgram runs many chats
    at once, each on a model and tiers of its own, so each has its own."""
    from ..keys import gateway_dir
    if not _LAUNCH_ID.fullmatch(launch or ""):
        raise ValueError(f"not a launch id: {launch!r}")
    return gateway_dir() / "claude-launch" / launch / "settings.json"


def _prune_launches(keep: Path) -> None:
    import shutil
    import time
    cutoff = time.time() - LAUNCH_KEEP_SECONDS
    try:
        folders = list(keep.parent.parent.iterdir())
    except OSError:
        return
    for folder in folders:
        if folder == keep.parent or not _LAUNCH_ID.fullmatch(folder.name):
            continue
        try:
            if (folder / "settings.json").stat().st_mtime < cutoff:
                shutil.rmtree(folder, ignore_errors=True)
        except OSError:
            continue


def launch_document(model_ref: str, tiers: Optional[dict[str, str]], chat: str, *, base_url: str,
                    more: Optional[dict[str, Any]] = None) -> str:
    """The text of the chat's launch file (:func:`launch_settings`) for a Claude Code that reaches
    the gateway at ``base_url``; ``more`` are other settings of the launch."""
    import json

    from ..keys import token_for
    from .engine import strip_ref
    if "/" not in strip_ref(model_ref):
        raise ValueError(f"not an OpenProgram model ref: {model_ref!r}")
    env = claude_code_env(model_ref, tiers, base_url=base_url, token=token_for("claude_code"))
    env.update({name: "" for name in LAUNCH_BLANKS})
    env["ANTHROPIC_CUSTOM_HEADERS"] = f"{LAUNCH_HEADER}: {launch_id(chat)}"
    return json.dumps({**(more or {}), "env": env, "model": strip_ref(model_ref)}, indent=2) + "\n"


def launch_settings(model_ref: str, tiers: Optional[dict[str, str]], chat: str, more: Optional[dict[str, Any]] = None) -> Path:
    """Write the launch file of the chat ``chat`` for ``model_ref`` and answer its path.

    Claude Code puts a ``--settings`` file over the user's settings.json, its
    env key by key over the user's env and the shell's, so the user's own
    file is never written and a plain ``claude`` stays on the user's own
    account. What could still take a request past the gateway, an
    ``ANTHROPIC_API_KEY`` or a cloud switch from the user's file or the
    shell, is blanked in the file (:data:`LAUNCH_BLANKS`). Claude Code sends
    :data:`LAUNCH_HEADER` with each request, so the gateway knows the chat's
    file. The file holds a key that names Claude Code, never the gateway key,
    and only its owner may read it."""
    from ..address import anthropic_base_url
    from ..edit import write_atomic
    text = launch_document(model_ref, tiers, chat, base_url=anthropic_base_url(), more=more)
    path = launch_path(launch_id(chat))
    write_atomic(path, text, keep_mode=False)
    _prune_launches(path)
    return path


# What a launch session's /model leaves in the user's file (magpie
# ClaudeLaunchBefore / ClaudeLaunchAfter)

def _user_doc() -> Optional[dict]:
    import json
    try:
        doc = json.loads(read_text(config_path()))
    except (OSError, ValueError):
        return None
    return doc if isinstance(doc, dict) else None


def launch_before(read: Callable[[], Optional[dict]] = _user_doc) -> tuple[Any, bool]:
    """What the user's settings.json says of its model before a launch session
    (magpie ``ClaudeLaunchBefore``), for :func:`launch_after`. ``read`` reads the file where it
    is on another machine."""
    doc = read() or {}
    return doc.get("model"), "model" in doc


def _rewrote(was: tuple[Any, bool], now: Any) -> bool:
    """``now`` is Claude Code's own rewrite of the user's model at a launch
    start, not a pick: with the launch file's opus tier on a 1M model,
    Claude Code turns a user's ``"opus"`` into ``"opus[1m]"`` in their
    settings.json once (its opus-to-1M migration). Plain claude, on the
    user's own account, would then ask for 1M context it may not have."""
    model, has = was
    return (has and isinstance(model, str) and not model.endswith("[1m]")
            and now == model + "[1m]")


def _served(model: Any) -> bool:
    from ..conversion import enabled_model_refs
    from .engine import strip_ref
    if not isinstance(model, str):
        return False
    model = strip_ref(model.removesuffix("[1m]"))
    if "/" not in model:
        return False
    try:
        return model in {row["id"] for row in enabled_model_refs()}
    except Exception:  # noqa: BLE001 - no catalog: nothing of OpenProgram's to tell apart
        return False


def launch_after(was: tuple[Any, bool], read: Callable[[], Optional[dict]] = _user_doc,
                 write: Optional[Callable[[str], None]] = None) -> None:
    """Undo what a launch session left in the user's settings.json (magpie
    ``ClaudeLaunchAfter``). Claude Code saves a ``/model`` pick to the user's
    settings.json, never to a ``--settings`` file, so a pick of one of
    OpenProgram's models would leave a plain ``claude`` asking Anthropic for
    a model only the gateway serves, and its opus-to-1M rewrite would ask for
    a context the user's account may not have. The user's model comes back
    then, while the gateway isn't wired into their file; a Claude model of
    their own (``sonnet``) is one plain claude can run, and stays. The chat's
    model is OpenProgram's setting, so a pick of the gateway's goes nowhere
    else."""
    import json

    from ..edit import write_atomic
    from .lifecycle import on_gateway
    doc = read()
    if doc is None:
        return
    now, has = doc.get("model"), "model" in doc
    if (now, has) == tuple(was):
        return
    env = doc.get("env") if isinstance(doc.get("env"), dict) else {}
    if on_gateway(str(env.get("ANTHROPIC_BASE_URL") or "")):
        return
    if not _rewrote(was, now) and not _served(now):
        return
    model, had = was
    if had:
        doc["model"] = model
    else:
        doc.pop("model", None)
    text = json.dumps(doc, indent=2) + "\n"
    if write is not None:
        write(text)
        return
    write_atomic(config_path(), text)
