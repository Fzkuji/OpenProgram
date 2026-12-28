"""The Codex app on OpenProgram's models.

After yetone/magpie ``internal/codexcat``, ``internal/agent/codex.go``,
``codex_app.go``, ``codex_app_crash.go``, ``codex_portable.go`` and
``internal/provider/codex_app_server.go``, ``codex_app_crash.go`` (MIT
License, Copyright (c) yetone).

The Codex app (inside ChatGPT.app, the Windows Store's OpenAI.Codex, OpenAI's
Linux package) runs its own ``codex app-server`` on the same ``CODEX_HOME`` as
the CLI, so connecting Codex reaches it through ``config.toml`` too, with
what this module adds:

* **The model catalog.** Its picker lists ``model/list``, which for a
  provider Codex does not ship shows Codex's own GPT models only, so the
  gateway's models are written as a ``model_catalog_json`` file
  (``openprogram-models.json``) in Codex's own shape (:func:`catalog_text`):
  each model's window and where Codex compacts it, its thinking levels as
  Codex's efforts ("off" as ``none``, Ultra added on another vendor's model
  that reasons), the effort new chats start at, Fast where the model serves
  it, DeepSeek's own settings, and the instructions official Codex sends
  that model (its own entry in ``models_cache.json``, else Codex's bundled
  catalog, else the prompt Codex sends a model it doesn't know, kept in
  ``codex_bundled.py`` so a first connect with no network writes it too).
  What the user added to an entry by hand stays.
* **The app's app-server.** It reads ``config.toml`` and the catalog only as
  it starts. When where Codex sends its requests changes (connected,
  disconnected, a hand edit), its app-servers are ended as a clean exit once
  no Codex turn is open and no Codex request went through the gateway for
  :data:`IDLE` seconds; the app starts another at once and keeps its windows
  and chats. The chats it has open move to the provider first, as the new
  one resumes each on its row's provider. One that outlives
  :data:`TRIES` ends, or no app-server that comes back, has the row say to
  quit and reopen the app (:func:`problem`); a change of model alone
  restarts nothing, and the row's Restart for an app still on the old list
  ends only its app-server (:func:`restart_server`).
* **Its error page.** A signed-in app can't always take the app-server that
  was ended: it shows "ChatGPT hit a snag" till it is quit and opened
  again. For a minute after an end its logs are read for that page; with
  "Restart the Codex app" on (the ``relaunch`` field, off by default) the
  app is quit and opened again, never forced, else the row says to.
* **Its threads.** Codex lists only the threads of the provider it is on:
  they move with the switch and back (:func:`move_history`), and one held
  open or just written to is moved later, once it is let go
  (:func:`threads_later`). T3 Code's own threads on the gateway stay there.
  As Codex leaves the gateway, and every ten minutes while it is off it (:func:`keep_portable`),
  its rollouts are written so OpenAI takes them (:func:`leave`).
* **Its projects.** While the app is closed (between a restart's quit and
  open, :func:`app_quit_done`, or as the watcher finds it closed) every
  ChatGPT account it has gets one list of projects (``codex_projects.py``).
* **Its account.** Signed in to another of the ChatGPT accounts OpenProgram
  remembers for Codex, by the user or as the one it was on is spent
  (``codex_accounts.py``), its app-servers end as for a route change
  (:func:`account_switched`), and the new one reads that account.
* **Beside its sign-in.** Wired beside ChatGPT (``codex_beside.py``), the app
  reads OpenProgram's models beside ChatGPT's from
  ``openprogram-desktop-models.json``.
"""
from __future__ import annotations

import atexit
import json
import logging
import os
import re
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

from openprogram.host._platform.language import tr
from openprogram.models.providers.settings.thinking_spec import EFFORT_RANK
from openprogram.state.files.text_encoding import read_text

_log = logging.getLogger(__name__)

CATALOG_NAME = "openprogram-models.json"
PROMPT_URL = "https://raw.githubusercontent.com/openai/codex/rust-v{version}/codex-rs/models-manager/prompt.md"
#: Codex's window for a model it has no metadata for.
FALLBACK_WINDOW = 272_000
#: Where Codex compacts a conversation when nothing else says: the window
#: Codex holds OpenAI's models to (magpie ``settings.WorkingWindow``).
WORKING_WINDOW = 272_000
#: The share of the window Codex counts as the conversation's room (magpie ``effectivePct``).
EFFECTIVE_PCT = 95
#: How much of the catalog the Codex app's picker reads (magpie ``AppList``).
APP_LIST = 100
#: No Codex session file written for this long counts as no turn running.
QUIET_SECONDS = 20.0
#: What an entry's description ends with, which tells it from Codex's own.
VIA = " via OpenProgram"


def catalog_path(codex_home: Path) -> Path:
    return codex_home / CATALOG_NAME


def codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME") or str(Path.home() / ".codex")).expanduser()


# Codex's instructions

def _prompt_cache(version: str) -> Path:
    from openprogram.state.paths import get_state_dir
    return get_state_dir() / "cache" / f"codex-prompt-{version}.md"


def base_instructions(versions: list[str]) -> str:
    """Codex's instructions for a model it doesn't know, of the first of
    ``versions`` (the installed Codex's, then the newest release) whose
    release has them, read once and kept; the runtime names the versions
    (``maintenance.prompt_versions``). With none read, rust-v0.172.0's, which
    OpenProgram carries (``codex_bundled.PROMPT``)."""
    for version in versions:
        if not re.fullmatch(r"\d+\.\d+\.\d+", version or ""):
            continue
        cached = _prompt_cache(version)
        try:
            return cached.read_text(encoding="utf-8")
        except OSError:
            pass
        text = _fetch(PROMPT_URL.format(version=version))
        if text:
            cached.parent.mkdir(parents=True, exist_ok=True)
            cached.write_text(text, encoding="utf-8")
            return text
    from .bundled import PROMPT
    return PROMPT


def _fetch(url: str) -> Optional[str]:
    from openprogram.host.security import safe_http
    try:
        with safe_http.safe_client("harness.codex.release", timeout=15) as client:
            response = client.get(url, headers={"User-Agent": "openprogram"})
            return response.text if response.status_code == 200 and response.text.strip() else None
    except Exception as exc:  # noqa: BLE001 - offline: the bundled prompt
        _log.info("Could not read %s: %s", url, exc)
        return None


def cache_entries(home: Optional[Path] = None) -> dict[str, dict[str, Any]]:
    """Codex's own models as ``models_cache.json`` describes them for the
    ChatGPT account it last listed with, by slug; one of OpenProgram's is
    not Codex's own (magpie ``CacheEntries``)."""
    try:
        cache = json.loads(((home or codex_home()) / "models_cache.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    out = {}
    for entry in (cache.get("models") or []) if isinstance(cache, dict) else []:
        if not isinstance(entry, dict):
            continue
        slug, desc = entry.get("slug"), str(entry.get("description") or "")
        if isinstance(slug, str) and slug and not desc.endswith(VIA):
            out[slug] = entry
    return out


def _longest_prefix(model: str, slugs: Iterable[str]) -> str:
    """The longest slug ``model`` starts with, as Codex matches one
    (``find_model_by_longest_prefix``); ``""`` for none."""
    best = ""
    for slug in slugs:
        if slug and model.startswith(slug) and len(slug) > len(best):
            best = slug
    return best


def _slug(model_id: str) -> str:
    return model_id.rsplit("/", 1)[-1].lower()


def official_for(own: dict[str, dict[str, Any]], model_id: str) -> tuple[Optional[str], Optional[dict]]:
    """The instructions official Codex sends the model ``model_id`` serves,
    and the ``model_messages`` they come with: its entry among Codex's own
    (``models_cache.json``, this Codex version's), else its bundled catalog's
    (instructions alone), matched by the longest slug the model's own id
    starts with; ``(None, None)`` for a model neither has, which gets the
    prompt for a model Codex doesn't know (magpie ``officialFor``)."""
    if model_id.startswith("group/"):
        return None, None
    slug = _slug(model_id)
    best = _longest_prefix(slug, own)
    if best:
        entry = own[best]
        messages = entry.get("model_messages") if isinstance(entry.get("model_messages"), dict) else None
        text = entry.get("base_instructions") or (messages or {}).get("instructions_template")
        if isinstance(text, str) and text:
            return text, messages
    from .bundled import INSTRUCTIONS
    best = _longest_prefix(slug, INSTRUCTIONS)
    return (INSTRUCTIONS[best], None) if best else (None, None)


_GPT = re.compile(r"^(gpt-|o\d)")


def openai_model(model_id: str) -> bool:
    """``model_id`` names an OpenAI model: a GPT, an o-series one, a Codex one."""
    slug = _slug(model_id)
    return bool(_GPT.match(slug)) or "gpt-" in slug or "codex" in slug


def own_window(model_id: str, own: dict[str, dict[str, Any]]) -> int:
    """The window official Codex holds the OpenAI model ``model_id`` serves
    to: its own entry's, else its bundled catalog's; 0 for another vendor's
    model or one Codex has no entry for (magpie ``OwnWindow``)."""
    if model_id.startswith("group/") or not openai_model(model_id):
        return 0
    slug = _slug(model_id)
    listed = {s.lower(): int(e["context_window"]) for s, e in own.items()
              if isinstance(e.get("context_window"), (int, float)) and e["context_window"] > 0}
    best = _longest_prefix(slug, listed)
    if best:
        return listed[best]
    from .bundled import WINDOWS
    best = _longest_prefix(slug, WINDOWS)
    return WINDOWS[best] if best else 0


def working(model_id: str, window: int, own: dict[str, dict[str, Any]]) -> int:
    """Where Codex compacts a conversation on a model of ``window`` tokens:
    the 272K Codex holds OpenAI's models to, more for one Codex holds to
    more, never above the window (magpie ``Working``)."""
    w = min(window, WORKING_WINDOW)
    held = own_window(model_id, own)
    return min(window, held) if held > w else w


# Reasoning levels

#: Codex's efforts in order of strength (SSOT from ``thinking_spec.EFFORT_RANK``).
_LEVEL_DESCRIPTIONS = {
    "none": "No reasoning", "minimal": "Minimal reasoning", "low": "Quick reasoning", "medium": "Balanced",
    "high": "Deep reasoning", "xhigh": "Extended effort", "max": "Maximum effort", "ultra": "Beyond maximum",
    "persistent": "Keep working on long-running tasks",
}


def _codex_effort(level: str) -> str:
    return "none" if level == "off" else level


def ultra_here(model_id: str, levels: list[str], fast: bool = False) -> bool:
    """The entry offers Codex's Ultra beside the model's levels: a model that
    reasons, of a vendor other than OpenAI (magpie ``ultraHere``). Codex sends
    the model its own top level for it, and in multi-agent V2 the lead hands
    parts of the task to agents of its own."""
    reasons = [level for level in levels if level != "none"]
    if not reasons or "ultra" in levels or "persistent" in levels or fast or model_id.startswith("group/"):
        return False
    return not openai_model(model_id)


def levels_of(row: dict[str, Any]) -> list[str]:
    """The efforts OpenProgram's entry for a model lists: its own thinking
    levels ("off" as Codex's ``none``) and Ultra after them where
    :func:`ultra_here` (magpie ``Levels``)."""
    levels = [_codex_effort(str(level)) for level in row.get("thinking_levels") or [] if level]
    levels = [level for level in dict.fromkeys(levels) if level in EFFORT_RANK]
    if ultra_here(str(row.get("id") or ""), levels, bool(row.get("fast"))):
        levels.append("ultra")
    return levels


def nearest_effort(want: str, levels: list[str]) -> str:
    """The level of ``levels`` nearest ``want`` by strength, a tie going up,
    never ``none`` unless it is ``want`` (magpie ``NearestEffort``)."""
    if not levels or want not in EFFORT_RANK or want in levels:
        return want
    at = EFFORT_RANK.index(want)
    best, dist = want, len(EFFORT_RANK)
    for level in levels:
        if level not in EFFORT_RANK or level == "none":
            continue
        i = EFFORT_RANK.index(level)
        d = abs(i - at)
        if d < dist or (d == dist and i > at):
            best, dist = level, d
    return best


def model_default(levels: list[str], chosen: str, own_default: Any = None) -> str:
    """The level a new chat on the model starts at: the one new sessions start
    at in config.toml (``model_reasoning_effort``) or the model's nearest it,
    else the model's own default, else medium or high, else the first
    (magpie ``ModelDefault``, ``DefaultEffort``). Codex takes a model's
    default as it is switched to."""
    if chosen:
        near = nearest_effort(_codex_effort(chosen), levels)
        if near in levels:
            return near
    own = _codex_effort(str(own_default)) if own_default else ""
    if own in levels:
        return own
    for want in ("medium", "high"):
        if want in levels:
            return want
    return levels[0]


def new_session_effort(home: Optional[Path] = None) -> str:
    """The effort new Codex sessions start at, as config.toml's top says it."""
    import tomllib
    try:
        doc = tomllib.loads(((home or codex_home()) / "config.toml").read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return ""
    value = doc.get("model_reasoning_effort")
    return value if isinstance(value, str) else ""


# The entries

_DEEPSEEK = re.compile(r"(?i)^deepseek-(v[4-9]|v\d\d|flash|pro|chat|reasoner)")
FAST_TIER = {"id": "priority", "name": "Fast", "description": "1.5x speed, increased usage"}


def deepseek(model_id: str) -> bool:
    """A DeepSeek model on any host, by the model's own id (magpie ``deepSeek``)."""
    return not model_id.startswith("group/") and bool(_DEEPSEEK.match(model_id.rsplit("/", 1)[-1]))


def _takes_images(row: dict[str, Any]) -> Optional[bool]:
    if "vision" not in row and "input" not in row:
        return None
    return bool(row.get("vision") or "image" in (row.get("input") or []))


def _entry(row: dict[str, Any], priority: int, prompt: str, own: dict[str, dict[str, Any]],
           effort: str) -> dict[str, Any]:
    slug = str(row["id"])
    name = str(row.get("name") or slug)
    text, messages = official_for(own, slug)
    text = text or prompt
    images = _takes_images(row)
    levels = levels_of(row)
    default = model_default(levels, effort, row.get("default_thinking_level")) if levels else None
    description = name + VIA
    if images is False and not slug.startswith(("group/", "auto/")):
        # Codex turns a pasted image away itself, saying only that the model
        # doesn't take images; this says where that is changed
        description = f"{name} (text only: images are turned on in its provider's model settings in OpenProgram){VIA}"
    entry: dict[str, Any] = {
        "slug": slug, "display_name": name, "description": description,
        "base_instructions": text,
        "model_messages": messages or {"instructions_template": text},
        "default_reasoning_level": default,
        "supported_reasoning_levels": [{"effort": level, "description": _LEVEL_DESCRIPTIONS.get(level, level)}
                                       for level in levels],
        "shell_type": "unified_exec", "visibility": "list", "supported_in_api": True,
        "priority": priority, "service_tiers": [],
        "availability_nux": None, "upgrade": None,
        "include_skills_usage_instructions": False, "include_plugin_usage_instructions": False,
        "include_apps_usage_instructions": False,
        "supports_reasoning_summary_parameter": True,
        "support_verbosity": False, "default_verbosity": None,
        # Codex's own patch tool, as its catalog gives its models
        "apply_patch_tool_type": "freeform",
        "web_search_tool_type": "text",
        # a tool's output cut at 10,000 tokens, as Codex's own entries do
        "truncation_policy": {"mode": "tokens", "limit": 10_000},
        "effective_context_window_percent": EFFECTIVE_PCT, "experimental_supported_tools": [],
        "input_modalities": ["text", "image"] if images in (None, True) else ["text"],
        # Codex names its MCP tools in tool_search's description and hands
        # over those searched for, instead of every schema on every request;
        # the gateway serves the search to any model (responses.py)
        "supports_search_tool": True,
        "supports_experimental_context": False, "use_responses_lite": False,
        "supports_reasoning_effort_updates": False,
        "node_repl_auto_review_required": False, "node_repl_disabled": False,
        # read by Codex before 0.147 (supports_parallel_tool_calls) and before
        # 0.145 (supports_reasoning_summaries), where a catalog without them
        # fails to load; later Codex ignore them (magpie ``Parallel``, ``Summaries``)
        "supports_parallel_tool_calls": True, "supports_reasoning_summaries": bool(levels),
        # Codex's auto-review follows the conversation's model, not
        # codex-auto-review, which no provider here has (magpie ``AutoReview``)
        "auto_review_model_override": slug,
    }
    window = int(row["context_window"]) if row.get("context_window") else 0
    if window > 0:
        entry["context_window"] = entry["max_context_window"] = window
        compact = working(slug, window, own)
        if compact < window:
            entry["auto_compact_token_limit"] = compact
    else:
        # a window OpenProgram doesn't know: Codex compacts at no point on an
        # entry with neither a window nor a limit, so the limit alone is given
        entry["context_window"] = entry["max_context_window"] = FALLBACK_WINDOW
        entry["auto_compact_token_limit"] = max(WORKING_WINDOW, own_window(slug, own))
    if row.get("fast"):
        # Fast: the tier Codex's own catalog gives its GPT models; older
        # app-server clients read the legacy speed names
        entry["service_tiers"] = [dict(FAST_TIER)]
        entry["additional_speed_tiers"] = ["fast"]
    if deepseek(slug):
        # as DeepSeek's own Codex setup has its models: the one-shot shell
        # tool, low verbosity, no reasoning summary asked for, Codex's
        # agents in V2, an image at its original detail on DeepSeek's own API
        entry["shell_type"] = "shell_command"
        entry["support_verbosity"], entry["default_verbosity"] = True, "low"
        entry["default_reasoning_summary"] = "none"
        entry["multi_agent_version"] = "v2"
        entry["supports_image_detail_original"] = bool(images) and slug.startswith("deepseek/")
    if "ultra" in levels:
        # Ultra hands work to Codex's agents in V2 alone
        entry["multi_agent_version"] = "v2"
    return entry


#: The keys of an entry OpenProgram writes; a true the user set by hand on
#: one of :data:`KEEP_TRUE` stays over OpenProgram's false (magpie ``owned``,
#: ``keepTrue``). ``default_reasoning_summary`` is written on some models
#: only: on the rest the user's stays.
KEEP_TRUE = ("supports_reasoning_summaries", "supports_image_detail_original")
_UNSET = ("default_reasoning_summary",)


def _owned() -> set[str]:
    sample = _entry({"id": "a/b", "context_window": 1, "thinking_levels": ["low"], "fast": True},
                    1, "", {}, "")
    return (set(sample) | {"auto_compact_token_limit", "additional_speed_tiers", "multi_agent_version",
                           "supports_image_detail_original", "max_context_window"}) - set(_UNSET)


def keep(current: Optional[str], text: str) -> str:
    """The catalog ``text`` with what the user added by hand to the entries of
    ``current``, the catalog about to be written over: a key OpenProgram
    doesn't own, and a true where it says false of :data:`KEEP_TRUE`. An
    entry of a model no longer given goes (magpie ``Keep``)."""
    try:
        was = json.loads(current or "")
        now = json.loads(text)
    except ValueError:
        return text
    owned = _owned()
    add: dict[str, dict[str, Any]] = {}
    for entry in (was.get("models") or []) if isinstance(was, dict) else []:
        slug = entry.get("slug") if isinstance(entry, dict) else None
        if not isinstance(slug, str) or not slug:
            continue
        for key, value in entry.items():
            if key not in owned or (key in KEEP_TRUE and value is True):
                add.setdefault(slug, {})[key] = value
    if not add:
        return text
    kept = False
    for entry in now.get("models") or []:
        for key, value in add.get(entry.get("slug"), {}).items():
            if key not in entry or (key in KEEP_TRUE and entry[key] is not True):
                entry[key], kept = value, True
    return json.dumps(now, indent=1) if kept else text


def _released(row: dict[str, Any]) -> str:
    """The day the model came out: its list's, else models.dev's for it."""
    if row.get("release_date"):
        return str(row["release_date"])
    try:
        from openprogram.models.providers.catalog.sources import models_dev
        meta = models_dev.lookup(str(row.get("provider") or ""), str(row["id"]).split("/", 1)[-1]) or {}
    except Exception:  # noqa: BLE001 - no metadata: undated
        return ""
    return str(meta.get("release_date") or "")


def newest_first(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Each provider's models the newest release first, a dated one before one
    with no date, two of a day by name, the undated in the list's order;
    each provider's models together where its first stands (magpie
    ``NewestFirst``)."""
    runs: dict[str, int] = {}
    keyed = []
    for at, row in enumerate(rows):
        provider = "\0group" if str(row["id"]).startswith("group/") else str(row.get("provider") or "")
        run = runs.setdefault(provider, len(runs))
        group = provider == "\0group"
        day = "" if group else _released(row)
        named = str(row.get("name") or row["id"]).lower()
        keyed.append((run, group, day, named, at, row))

    def order(item):
        run, group, day, named, at, _row = item
        if group:
            return (run, 0, (), "", at)
        # the later day first, "" after every day; a day's by name
        return (run, 0, tuple(-ord(c) for c in day) + ((1,) if not day else (0,)),
                named if day else "", at)
    return [item[-1] for item in sorted(keyed, key=order)]


def fit(rows: list[dict[str, Any]], used: list[str]) -> list[dict[str, Any]]:
    """The first :data:`APP_LIST` rows, all the Codex app reads, made to hold
    the models Codex used (most recent first) in place of the last of the
    others there; the order otherwise kept (magpie ``Fit``)."""
    if len(rows) <= APP_LIST or not used:
        return rows
    at = {str(row["id"]): i for i, row in enumerate(rows)}
    promoted = set()
    for model in used:
        if model in at and len(promoted) < APP_LIST:
            promoted.add(at[model])
    room = APP_LIST - len(promoted)
    first, rest = [], []
    for i, row in enumerate(rows):
        if i in promoted or room > 0:
            if i not in promoted:
                room -= 1
            first.append(row)
        else:
            rest.append(row)
    return first + rest


def used_models(home: Path) -> list[str]:
    """The gateway's models Codex's threads ran on, the most recent first."""
    from openprogram.state.store.session.external_import.codex_threads import threads
    try:
        found = threads(home)
    except Exception:  # noqa: BLE001 - none known
        return []
    return list(dict.fromkeys(t.model for t in found if t.provider == _gateway_provider() and t.model))


def _with_facts(row: dict[str, Any]) -> dict[str, Any]:
    """A row with what the catalog has of its model beyond it: Fast."""
    if "fast" in row:
        return row
    try:
        from openprogram.models.providers.catalog.enabled_models import ENABLED_MODELS
        model = ENABLED_MODELS.get(str(row["id"]))
    except Exception:  # noqa: BLE001 - the registry not loaded: nothing more
        model = None
    return {**row, "fast": bool(getattr(model, "fast", False))}


def catalog_text(chosen: str, versions: list[str], rows: list[dict[str, Any]], *,
                 effort: Optional[str] = None, home: Optional[Path] = None) -> Optional[str]:
    """The enabled models (``rows``) as Codex's catalog: ``chosen`` first,
    then each provider's newest first, the models Codex used among the first
    the Codex app reads. ``effort`` is the one new sessions start at (read
    from ``home``'s config.toml when not given). What the user added by hand
    to the catalog there stays. The agent registry writes it beside
    ``config.toml`` and removes it on disconnect (``agents/codex.py``)."""
    home = home or codex_home()
    prompt = base_instructions(versions)
    if prompt is None:
        return None  # no instructions to give: Codex keeps its own list
    own = cache_entries(home)
    effort = new_session_effort(home) if effort is None else effort
    rows = [_with_facts(row) for row in rows]
    if chosen and chosen not in {row["id"] for row in rows}:
        rows.insert(0, {"id": chosen, "name": chosen, "context_window": None})
    first = [row for row in rows if row["id"] == chosen]
    rows = first + newest_first([row for row in rows if row["id"] != chosen])
    rows = fit(rows, [chosen, *used_models(home)] if chosen else used_models(home))
    models = [_entry(row, index + 1, prompt, own, effort) for index, row in enumerate(rows)]
    text = json.dumps({"models": models}, indent=1)
    try:
        current = catalog_path(home).read_text(encoding="utf-8")
    except OSError:
        current = None
    return keep(current, text)


# Requests through the gateway (magpie's busy())

#: A Codex request through the gateway this recent counts as a turn going on
#: (a tool runs between two of a turn's requests; magpie ``codexAppIdle``).
IDLE = 10.0
#: A request whose end is never told stops counting after this long.
REQUEST_MAX = 600.0

_requests_lock = threading.Lock()
_inflight: dict[int, float] = {}
_last_end = 0.0
_next_request = 0


def note_request(agent: str = "codex") -> Callable[[], None]:
    """Note a request of ``agent``'s through the gateway as it begins; the
    function returned is called as it ends (its stream done). Only Codex's
    count: the Codex app's app-server is never ended under one."""
    global _next_request
    if agent not in ("codex", "codex-cli"):
        return lambda: None
    with _requests_lock:
        _next_request += 1
        token = _next_request
        _inflight[token] = time.time()
    done = threading.Event()

    def end() -> None:
        global _last_end
        if done.is_set():
            return
        done.set()
        with _requests_lock:
            _inflight.pop(token, None)
            _last_end = max(_last_end, time.time())
    return end


def busy(now: Optional[float] = None) -> tuple[int, float]:
    """How many Codex requests are in flight through the gateway, and when the
    last one ended (or began): a request begun counts as one ended then."""
    now = time.time() if now is None else now
    with _requests_lock:
        for token, began in list(_inflight.items()):
            if now - began > REQUEST_MAX:
                _inflight.pop(token, None)
        last = max([_last_end, *_inflight.values()]) if _inflight else _last_end
        return len(_inflight), last


# The app's own app-servers

APP_BUNDLE_ID = "com.openai.codex"
WINDOWS_PACKAGE = "OpenAI.Codex_2p2nqsd0c76g0"
WINDOWS_AUMID = f"{WINDOWS_PACKAGE}!App"
LINUX_APP = "/usr/lib/chatgpt/ChatGPT"


def _split_exe(args: str) -> tuple[str, str]:
    """A command line's program and the rest; a program with spaces in its
    path (``ps`` leaves them unquoted) is read up to ``/codex``."""
    args = args.strip()
    if args.startswith('"'):
        exe, _, rest = args[1:].partition('"')
        return exe, rest
    match = re.match(r"^(.*?[/\\]codex(?:\.exe)?)(?:\s+(.*))?$", args, re.IGNORECASE)
    if match:
        return match.group(1), match.group(2) or ""
    exe, _, rest = args.partition(" ")
    return exe, rest


def _app_exe(exe: str) -> bool:
    """A codex inside a Codex app: macOS's bundle, the Windows app's
    (``%LOCALAPPDATA%\\OpenAI\\Codex\\bin\\`` or its WindowsApps package),
    OpenAI's Linux package's (magpie ``isCodexAppServer``)."""
    lower = exe.lower()
    return (".app/Contents/" in exe or "\\appdata\\local\\openai\\codex\\bin\\" in lower
            or "\\windowsapps\\openai." in lower
            or (exe.startswith("/") and exe.endswith("/chatgpt/resources/codex")))


def is_app_own_server(args: str) -> bool:
    """A Codex app's bundled ``codex app-server`` it talks to over stdio; one
    another program starts with ``--listen`` is that program's, and Codex's
    managed daemon (``app-server daemon …``) its own (magpie ``isCodexAppOwnServer``)."""
    exe, rest = _split_exe(args)
    if not _app_exe(exe) or re.split(r"[/\\]", exe)[-1].lower() not in ("codex", "codex.exe"):
        return False
    words = rest.split()
    if "app-server" not in words:
        return False
    following = words[words.index("app-server") + 1:]
    if following and not following[0].startswith("-"):
        return False
    return not any(w == "--listen" or w.startswith("--listen=") for w in words)


def processes() -> list[tuple[int, str]]:
    """``(pid, command line)`` of each codex process (all processes off Windows)."""
    if sys.platform == "win32":
        from ..agents import winproc
        return [(p.pid, p.cmd) for p in winproc.listed("codex.exe")]
    out = subprocess.run(["ps", "-axo", "pid=,args="], capture_output=True, text=True, timeout=30).stdout
    found = []
    for line in out.splitlines():
        pid, _, args = line.strip().partition(" ")
        if pid.isdigit():
            found.append((int(pid), args.strip()))
    return found


def _home_of(pid: int) -> Optional[str]:
    """The Codex home process ``pid`` runs on (its CODEX_HOME, else HOME/.codex)."""
    env: dict[str, str] = {}
    if sys.platform.startswith("linux"):
        try:
            raw = Path(f"/proc/{pid}/environ").read_bytes()
        except OSError:
            return None
        for item in raw.split(b"\0"):
            name, _, value = item.decode("utf-8", "replace").partition("=")
            if name in ("CODEX_HOME", "HOME"):
                env[name] = value
    else:
        try:
            out = subprocess.run(["ps", "eww", "-o", "command=", "-p", str(pid)],
                                 capture_output=True, text=True, timeout=10).stdout
        except (OSError, subprocess.TimeoutExpired):
            return None
        env = dict(re.findall(r"(?:^|\s)(CODEX_HOME|HOME)=(\S+)", out))
    if env.get("CODEX_HOME"):
        return env["CODEX_HOME"]
    return str(Path(env["HOME"]) / ".codex") if env.get("HOME") else None


def _same_dir(a: str | Path, b: str | Path) -> bool:
    try:
        return Path(a).expanduser().resolve() == Path(b).expanduser().resolve()
    except OSError:
        return False


def app_servers(home: Path) -> list[int]:
    """The pids of the Codex app's own app-servers on ``home``; a system that
    doesn't tell a process's environment (Windows) counts every one, one
    Codex home being the rule there (magpie ``codexAppServersOn``). Raises
    ``OSError`` when the processes can't be listed."""
    try:
        listed = processes()
    except subprocess.SubprocessError as exc:
        raise OSError(str(exc)) from exc
    pids = []
    for pid, args in listed:
        if not is_app_own_server(args):
            continue
        if sys.platform == "win32":
            pids.append(pid)
            continue
        found = _home_of(pid)
        if found and _same_dir(found, home):
            pids.append(pid)
    return pids


def started(pid: int) -> Optional[float]:
    """When process ``pid`` started; ``None`` when that can't be read."""
    if sys.platform == "win32":
        return None
    try:
        out = subprocess.run(["ps", "-o", "etime=", "-p", str(pid)],
                             capture_output=True, text=True, timeout=10).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return None
    from ..agents.running import _elapsed
    up = _elapsed(out) if out else None
    return time.time() - up if up is not None else None


def servers_since(pids: Iterable[int]) -> float:
    """When the oldest of ``pids`` started: a turn begun before can't run in
    any of them. 0, unknown, when one's start can't be read."""
    since = 0.0
    for pid in pids:
        at = started(pid)
        if not at:
            return 0.0
        since = at if not since or at < since else since
    return since


def _windows_children(pid: int) -> list[int]:
    from openprogram.host._platform.processes import windows_processes
    parents: dict[int, list[int]] = {}
    for child, parent, _name in windows_processes():
        parents.setdefault(parent, []).append(child)
    found, todo = [], list(parents.get(pid, []))
    while todo:
        child = todo.pop(0)
        if child not in found:
            found.append(child)
            todo.extend(parents.get(child, []))
    return found


def _terminate_windows(pid: int, code: int) -> None:
    import ctypes
    kernel = ctypes.windll.kernel32  # type: ignore[attr-defined]
    handle = kernel.OpenProcess(0x0001, False, pid)  # PROCESS_TERMINATE
    if not handle:
        raise PermissionError(f"process {pid} can't be ended")
    try:
        if not kernel.TerminateProcess(handle, code):
            raise OSError(f"process {pid} didn't end")
    finally:
        kernel.CloseHandle(handle)


def end_server(pid: int) -> None:
    """End an app-server as a clean exit, which the app reads as expected and
    answers by starting another (magpie ``proc.End``). On Windows every
    process it started holds its stdout, so the app never sees it close till
    they end too: they are ended with it. ``PermissionError`` when it may not
    be ended."""
    if sys.platform == "win32":
        children = _windows_children(pid)
        _terminate_windows(pid, 0)
        for child in children:
            try:
                _terminate_windows(child, 1)
            except OSError:
                continue
        return
    os.kill(pid, signal.SIGTERM)


# Whether the Codex app runs, and reopening it

def _codex_app():
    from ..agents.codex import CODEX_APP
    return CODEX_APP


def _windows_app_pids() -> list[int]:
    from ..agents import winproc
    package = f"\\windowsapps\\{WINDOWS_PACKAGE.split('_')[0].lower()}_"
    return [p.pid for p in winproc.listed("ChatGPT.exe") if package in p.image.lower()]


def app_open() -> tuple[bool, bool]:
    """Whether the Codex app runs here, and whether that is known: ChatGPT.app
    on macOS, the Store app on Windows, OpenAI's package on Linux (magpie ``codexAppOpen``)."""
    try:
        if sys.platform == "darwin":
            from ..agents.running import find_app
            return find_app(_codex_app()) is not None, True
        if sys.platform == "win32":
            return bool(_windows_app_pids()), True
        if sys.platform.startswith("linux"):
            from ..agents.running import list_running
            return bool(list_running("^" + re.escape(LINUX_APP) + "( |$)")), True
    except (OSError, subprocess.SubprocessError):
        pass
    return False, False


#: How long a reopened Windows app has to close, end and come back.
WINDOWS_CLOSE_WAIT = 30.0
WINDOWS_TRAY_GRACE = 5.0
POLL = 0.5


def reopen_windows() -> str:
    """Quit the Windows Codex app and open it again, as the row's Restart
    does: its windows closed, its processes ended when it stays in the tray,
    and started again by its AppUserModelID; ``""`` when it did, else why
    not (magpie ``codexAppReopen``). Its threads are kept by Codex."""
    from ..agents import winproc
    try:
        pids = _windows_app_pids()
        if not pids:
            return ""  # quit meanwhile: it starts an app-server as it opens
        winproc.close(pids)
        start = time.monotonic()
        while _windows_app_pids():
            if time.monotonic() - start >= WINDOWS_TRAY_GRACE:
                # gone to the tray: no waiting ends it
                for pid in pids:
                    subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, timeout=30)
                deadline = time.monotonic() + WINDOWS_CLOSE_WAIT
                while _windows_app_pids():
                    if time.monotonic() > deadline:
                        return tr("The Codex app is still open. Quit it and open it again.", "Codex 应用仍在运行。请退出并重新打开它。")
                    time.sleep(POLL)
                break
            time.sleep(POLL)
        app_quit_done("codex")
        subprocess.run(["explorer.exe", f"shell:AppsFolder\\{WINDOWS_AUMID}"], capture_output=True, timeout=30)
        deadline = time.monotonic() + WINDOWS_CLOSE_WAIT
        while not _windows_app_pids():
            if time.monotonic() > deadline:
                return tr("The Codex app quit, but didn't open again. Open it yourself.", "Codex 应用已退出，但没有重新打开。请自行打开。")
            time.sleep(POLL)
        return ""
    except (OSError, subprocess.SubprocessError) as exc:
        return tr(f"OpenProgram couldn't reopen the Codex app ({exc}). Quit it and open it again.",
                  f"OpenProgram 无法重新打开 Codex 应用（{exc}）。请退出并重新打开它。")


def relaunch_app() -> str:
    """Quit the Codex app and open it again: ChatGPT.app as its own Quit does,
    never forced, on macOS; the Store app on Windows; ``""`` when it did,
    else why not (magpie ``codexAppRelaunch``). Linux isn't reopened."""
    if sys.platform == "win32":
        return reopen_windows()
    if sys.platform != "darwin":
        return tr("OpenProgram reopens the Codex app on macOS and Windows only.", "OpenProgram 只在 macOS 和 Windows 上重新打开 Codex 应用。")
    from types import SimpleNamespace
    from ..agents.running import find_app
    from ..agents.running import restart_app as reopen
    if find_app(_codex_app()) is None:
        return ""  # quit meanwhile
    app = SimpleNamespace(id="codex-app", name="The Codex app", app=_codex_app())
    return reopen(app, time.time() + 2)


def relaunch_on() -> bool:
    """Whether the user had OpenProgram restart the Codex app when it can't go
    on (the Codex row's "Restart the Codex app", off by default; magpie
    ``codexRestartsApp``)."""
    from ..kept_picks import kept
    try:
        return kept("codex").get("relaunch") == "on"
    except Exception:  # noqa: BLE001 - unknown: the app is left as it is
        return False


# A turn open in Codex's sessions

#: A session file written to this long ago counts as no turn running.
TURN_WINDOW = 30 * 60.0
#: How much earlier than the app-servers' start a turn may be and still be theirs.
TURN_SLACK = 2.0
_TAIL = 512 << 10
_STARTED = b'"type":"task_started"'
_ENDS = (b'"type":"task_complete"', b'"type":"turn_aborted"')


def _line_time(data: bytes, at: int) -> Optional[float]:
    start = data.rfind(b"\n", 0, at) + 1
    end = data.find(b"\n", at)
    line = data[start:end if end >= 0 else len(data)]
    try:
        stamp = json.loads(line).get("timestamp")
    except (ValueError, AttributeError):
        return None
    return _stamp(stamp) if isinstance(stamp, str) else None


def session_turn_open(path: Path, since: float = 0.0) -> bool:
    """Whether the session file ends inside a turn begun at ``since`` or later
    (``task_started`` after the last ``task_complete``/``turn_aborted``), read
    back from its end; one that can't be read counts as open (magpie
    ``sessionTurnOpen``)."""
    try:
        fh = open(path, "rb")
    except FileNotFoundError:
        return False
    except OSError:
        return True
    with fh:
        size = os.fstat(fh.fileno()).st_size
        over = len(_ENDS[0])
        end = size
        while end > 0:
            begin = max(end - _TAIL, 0)
            fh.seek(begin)
            data = fh.read(min(end + over, size) - begin)
            begun = data.rfind(_STARTED)
            ended = max(data.rfind(mark) for mark in _ENDS)
            if begun < 0 and ended < 0:
                end = begin
                continue
            if begun <= ended:
                return False
            if not since:
                return True
            at = begun + begin
            fh.seek(max(at - (16 << 10), 0))
            around = fh.read((16 << 10) * 2)
            when = _line_time(around, at - max(at - (16 << 10), 0))
            return when is None or when >= since - TURN_SLACK
    return False


def turn_open(home: Path, now: Optional[float] = None, since: float = 0.0) -> bool:
    """Whether a Codex session under ``home`` written within :data:`TURN_WINDOW`
    has a turn open that began at ``since`` or later: the app-server running
    it would cut it short (magpie ``codexTurnOpen``). A file's own time
    counts, never its folder listing's (Windows stamps a file only as it is closed)."""
    now = time.time() if now is None else now
    for folder, _dirs, files in os.walk(home / "sessions"):
        for name in files:
            if not name.endswith(".jsonl"):
                continue
            path = Path(folder) / name
            try:
                if now - os.lstat(path).st_mtime > TURN_WINDOW:
                    continue
            except OSError:
                continue
            if session_turn_open(path, since):
                return True
    return False


def sessions_quiet(codex_home: Path, now: Optional[float] = None, quiet: float = QUIET_SECONDS) -> bool:
    """No Codex session file written in the last ``quiet`` seconds."""
    now = time.time() if now is None else now
    for folder, _dirs, files in os.walk(codex_home / "sessions"):
        for name in files:
            if name.endswith(".jsonl"):
                try:
                    if now - os.lstat(os.path.join(folder, name)).st_mtime < quiet:
                        return False
                except OSError:
                    continue
    return True


# Restarting the app-server as where Codex sends its requests changes
# (magpie codexAppStep)

#: How often the watcher looks while it waits for an app-server; how often one app-server is ended before the
#: row says it can't be; how long after the ended ones are gone a new one has
#: to start (magpie ``codexAppEvery``, ``codexAppTries``, ``codexAppBackWait``).
EVERY = 3.0
TRIES = 3
BACK_WAIT = 30.0
#: How long after an end the app's logs are read for its error page.
CRASH_WAIT = 60.0


@dataclass
class _Watch:
    seen: bool = False
    route: Optional[str] = None
    stale: dict[int, int] = field(default_factory=dict)
    stuck: bool = False
    ended: dict[int, bool] = field(default_factory=dict)
    back_by: float = 0.0
    ended_at: float = 0.0
    changed_at: float = 0.0
    why: str = ""
    froms: set[str] = field(default_factory=set)
    crash_since: float = 0.0
    crash_by: float = 0.0
    snag: bool = False
    snag_pids: list[int] = field(default_factory=list)


_watch = _Watch()
_watch_lock = threading.RLock()


_route_cache_lock = threading.Lock()
_route_cache: dict[str, tuple[tuple[Any, ...], Optional[str]]] = {}


def route(home: Path) -> Optional[str]:
    """What of Codex's config the app-server reads as it starts and
    OpenProgram writes: its provider, base URL, the gateway's table's base
    URL and, while that is Codex's provider, whether it requires OpenAI
    auth; ``None`` when the config can't be read (magpie ``codexAppRoute``)."""
    import tomllib

    cfg = home / "config.toml"
    provider_id = _gateway_provider()
    try:
        st = cfg.stat()
        sig: tuple[Any, ...] = ("ok", st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size, provider_id)
    except FileNotFoundError:
        sig = ("missing", provider_id)
    except OSError:
        return None
    cache_key = str(cfg)
    with _route_cache_lock:
        hit = _route_cache.get(cache_key)
        if hit is not None and hit[0] == sig:
            return hit[1]
    if sig[0] == "missing":
        text = ""
    else:
        try:
            text = cfg.read_text(encoding="utf-8-sig")
        except FileNotFoundError:
            text = ""
        except OSError:
            return None
    try:
        doc = tomllib.loads(text)
    except ValueError:
        return None
    provider = doc.get("model_provider") or ""
    table = ((doc.get("model_providers") or {}).get(provider_id) or {})
    table = table if isinstance(table, dict) else {}
    parts = [f"model_provider={provider}", f"openai_base_url={doc.get('openai_base_url') or ''}",
             f"gateway.base_url={table.get('base_url') or ''}"]
    if provider == provider_id:
        parts.append(f"gateway.requires_openai_auth={table.get('requires_openai_auth', '')}")
    result = "\n".join(parts)
    with _route_cache_lock:
        if len(_route_cache) > 64:
            _route_cache.clear()
        _route_cache[cache_key] = (sig, result)
    return result


def _mark_stale(home: Path, now: float, why: str) -> bool:
    try:
        pids = app_servers(home)
    except OSError as exc:
        _log.info("the Codex app's app-servers not listed: %s", exc)
        return False
    with _watch_lock:
        _watch.why = why
        _watch.changed_at = now
        _watch.stale = {pid: 0 for pid in pids}
        _watch.stuck = False
    return True


def moved_from(*providers: str) -> None:
    """The providers Codex was on before the gateway: the chats the Codex app
    has open move from them too as its app-server is ended."""
    with _watch_lock:
        _watch.froms |= {p for p in providers if p}


def note_change(home: Path, from_providers: Iterable[str] = (), now: Optional[float] = None) -> None:
    """Where Codex sends its requests changed (connected or disconnected): the
    Codex app's app-servers running now are to end once no turn is open,
    the chats they have open moved first from ``from_providers``."""
    now = time.time() if now is None else now
    current = route(home)
    moved_from(*from_providers)
    if _mark_stale(home, now, "where Codex's config sends it changed"):
        with _watch_lock:
            _watch.seen, _watch.route = current is not None, current
    ensure_watching(home)


def account_switched(home: Path, now: Optional[float] = None) -> None:
    """Codex was switched to another of its ChatGPT accounts
    (``codex_accounts.switch``, ``switch_when_spent``): the app-servers running now, on the account
    they read as they started, end once no turn is open, as a route change's
    do, and the app starts another that reads the new one, so it shows that
    account and sends on it with no quit and reopen (magpie
    ``codexAppAccountSwitched``)."""
    now = time.time() if now is None else now
    _mark_stale(home, now, "Codex's ChatGPT account changed")
    ensure_watching(home)


def _watch_crash(now: float) -> None:
    with _watch_lock:
        if not _watch.crash_by or _watch.crash_since > now:
            _watch.crash_since = now
        _watch.crash_by = now + CRASH_WAIT


def got_none() -> bool:
    """No app-server started in place of the ones ended: nothing when the app
    was quit meanwhile, else the Windows app is reopened when the user asked
    for that. Whether it is stuck: the row says to quit and reopen it
    (magpie ``codexAppGotNone``)."""
    opened, known = app_open()
    if known and not opened:
        return False
    if not relaunch_on():
        _log.info("the Codex app started no app-server in place of the one ended; left for the user to reopen")
        return True
    if sys.platform != "win32":
        return True  # a reopen opens a new window there: the user's
    problem_ = reopen_windows()
    if problem_:
        _log.info("the Codex app started no app-server in place of the one ended; reopening it: %s", problem_)
        return True
    _log.info("the Codex app started no app-server in place of the one ended; reopened it")
    return False


def crash_step(home: Path, now: float, busy_: Callable[[], tuple[int, float]] = busy) -> None:
    """After an end: the app's logs read for its error page while a watch
    runs, the app that shows it reopened with "Restart the Codex app" on,
    else the row says to; a snag forgotten once the app-servers running then
    are gone (magpie ``codexAppCrashStep``)."""
    with _watch_lock:
        since, by, snag, snag_pids = _watch.crash_since, _watch.crash_by, _watch.snag, list(_watch.snag_pids)
    if snag:
        opened, known = app_open()
        if known and not opened:
            _unsnag()
            return
        try:
            pids = app_servers(home)
        except OSError:
            pids = None
        if pids is not None and (snag_pids or pids) and not any(p in snag_pids for p in pids):
            _unsnag()
        if not by:
            return
    if not by:
        return
    at, _known = app_crashed(since)
    if at is None:
        if now >= by:
            with _watch_lock:
                if _watch.crash_by == by:
                    _watch.crash_since = _watch.crash_by = 0.0
        return
    with _watch_lock:
        _watch.crash_since = _watch.crash_by = 0.0
    inflight, last = busy_()
    if inflight or last > at:
        _log.info("the Codex app showed its error page after its app-server ended, and has sent since")
        return
    if turn_open(home, now, at):
        _log.info("the Codex app showed its error page after its app-server ended, and a turn runs since")
        return
    try:
        pids = app_servers(home)
    except OSError:
        pids = []
    said = relaunch_app() if relaunch_on() else "Restart the Codex app is off"
    if not said:
        _log.info("the Codex app showed its error page after its app-server ended; quit it and opened it again")
        return
    _log.info("the Codex app showed its error page after its app-server ended: %s", said)
    with _watch_lock:
        _watch.snag, _watch.snag_pids = True, pids


def _unsnag() -> None:
    with _watch_lock:
        _watch.snag, _watch.snag_pids = False, []


def step(home: Path, now: Optional[float] = None, busy_: Callable[[], tuple[int, float]] = busy) -> list[int]:
    """One look: the app-servers running as where Codex sends its requests
    changed are noted, and each ended once no Codex turn is open; the pids
    ended (magpie ``codexAppStep``). The first look only notes the route:
    what the app-servers read before is not known."""
    now = time.time() if now is None else now
    crash_step(home, now, busy_)
    current = route(home)
    if current is None:
        return []
    with _watch_lock:
        changed = _watch.seen and _watch.route != current
        if not changed:
            _watch.seen, _watch.route = True, current
    if changed:
        if not _mark_stale(home, now, "where Codex's config sends it changed"):
            return []  # taken up again at the next look
        with _watch_lock:
            _watch.route = current
    with _watch_lock:
        pending = len(_watch.stale) + len(_watch.ended)
    if not pending:
        return []
    try:
        pids = app_servers(home)
    except OSError:
        return []
    none = False
    with _watch_lock:
        for pid in list(_watch.stale):
            if pid not in pids:
                del _watch.stale[pid]  # gone: the one in its place reads the config afresh
        if _watch.ended:
            back = any(pid not in _watch.ended for pid in pids)
            left = any(pid in _watch.ended for pid in pids)
            if back:
                _watch.ended = {}
            elif left:
                _watch.back_by = now + BACK_WAIT
            elif now >= _watch.back_by:
                _watch.ended, none = {}, True
        stale = list(_watch.stale)
        ended_at = _watch.ended_at
    if none:
        # a Codex request since the end came from an app-server not listed:
        # the app has one, and is never reopened under it
        inflight, last = busy_()
        if inflight or last > ended_at:
            return []
        if got_none():
            with _watch_lock:
                _watch.stuck = True
        return []
    if not stale:
        return []
    inflight, last = busy_()
    if inflight or now - last < IDLE:
        return []
    if turn_open(home, now, servers_since(stale)):
        return []
    retag_open_threads(home)
    # a request begun while the turn was looked for, or the chats moved: next look
    inflight, again = busy_()
    if inflight or again > last:
        return []
    ended = []
    with _watch_lock:
        for pid, tries in list(_watch.stale.items()):
            if tries >= TRIES:
                _watch.stuck = True
                continue
            _watch.stale[pid] = tries + 1
            try:
                end_server(pid)
            except PermissionError as exc:
                _log.info("the Codex app's app-server %d may not be ended: %s", pid, exc)
                _watch.stale[pid], _watch.stuck = TRIES, True
                continue
            except (OSError, ProcessLookupError) as exc:
                _log.info("the Codex app's app-server %d not ended: %s", pid, exc)
                continue
            ended.append(pid)
            _watch.ended[pid] = True
            _watch.back_by, _watch.ended_at = now + BACK_WAIT, now
        why = _watch.why
    if ended:
        _log.info("ended the Codex app's app-server %s for the app to start another: %s", ended, why)
        _watch_crash(now)
    return ended


def problem() -> str:
    """What the Codex row says while the app can't go on by itself: it showed
    its error page and wasn't reopened, an app-server outlived its ends, or
    none came back in place of one ended; ``""`` otherwise."""
    with _watch_lock:
        snag, stuck = _watch.snag, _watch.stuck
    if snag:
        return tr("The Codex app hit an error after its app-server restarted: quit it and open it again.",
                  "Codex 应用在它的 app-server 重启后出错：请退出并重新打开它。")
    if stuck:
        return tr("The Codex app is still on what it read before Codex's provider changed, and OpenProgram "
                  "couldn't restart it: quit it and open it again.",
                  "Codex 应用仍使用 Codex 的服务商更改之前读取的设置，OpenProgram 无法重启它：请退出并重新打开它。")
    return ""


# The row's Restart for an app still on the old model list (magpie RestartCodexApp)

#: How long a restart waits for the ended app-servers to be gone.
GONE_WAIT = 10.0
_behind_cache: dict[str, tuple[float, bool]] = {}


def server_behind(home: Path, changed_at: Optional[float]) -> bool:
    """An app-server of the Codex app's on ``home`` started before
    ``changed_at`` (OpenProgram's last change to Codex's files): the app
    lists the models it read then. Kept for a few seconds."""
    if not changed_at:
        return False
    key = f"{home}\0{changed_at}"
    hit = _behind_cache.get(key)
    if hit and time.monotonic() - hit[0] < 3.0:
        return hit[1]
    try:
        pids = app_servers(home)
    except OSError:
        pids = []
    behind = any((started(pid) or changed_at) < changed_at - 1 for pid in pids)
    _behind_cache.clear()
    _behind_cache[key] = (time.monotonic(), behind)
    return behind


def restart_server(home: Path, bundle: Optional[Path] = None, wait: float = BACK_WAIT) -> str:
    """End the app-servers the Codex app (at ``bundle``) runs for itself, so
    the app starts another that reads Codex's config and list afresh while
    its window, threads and drafts stay; ``""`` when a new one runs, else
    why not, in words for the row. Quitting the app and opening it again
    opened a new window."""
    try:
        pids = app_servers(home)
    except OSError as exc:
        return tr(f"OpenProgram couldn't list the Codex app's app-servers: {exc}",
                  f"OpenProgram 无法列出 Codex 应用的 app-server 进程：{exc}")
    if bundle is not None:
        inside = str(bundle).rstrip("/") + "/Contents/"
        try:
            pids = [pid for pid, args in processes() if pid in pids and args.strip().startswith(inside)] or pids
        except (OSError, subprocess.SubprocessError):
            pass
    if not pids:
        return tr("The Codex app's app-server isn't running.", "Codex 应用的 app-server 没有运行。")
    for pid in pids:
        try:
            end_server(pid)
        except OSError as exc:
            return tr(f"The Codex app's app-server couldn't be ended ({exc}). Quit the app and open it again.",
                      f"无法结束 Codex 应用的 app-server（{exc}）。请退出该应用并重新打开。")
    _watch_crash(time.time())
    ensure_watching(home)
    deadline = time.monotonic() + GONE_WAIT
    gone = False
    while True:
        try:
            now = app_servers(home)
        except OSError:
            now = None
        if now is not None:
            if not gone and not any(pid in pids for pid in now):
                gone, deadline = True, time.monotonic() + wait
            if gone and any(pid not in pids for pid in now):
                return ""
        if time.monotonic() > deadline:
            break
        time.sleep(POLL)
    if not gone:
        return tr("The Codex app's app-server didn't end. Quit the app and open it again.",
                  "Codex 应用的 app-server 没有结束。请退出该应用并重新打开。")
    return tr("The Codex app started no new app-server: quit it and open it again.", "Codex 应用没有启动新的 app-server：请退出并重新打开它。")


# The app's error page after its app-server ended (magpie codex_app_crash.go)

#: How many of a log root's newest day folders are read.
LOG_DAYS = 7
#: How much of the end of a log file is read.
LOG_TAIL = 512 << 10
#: What the app's AppServerConnection logs as it shows the page.
FATAL_LINE = " [AppServerConnection] fatal_error_broadcasted"


def log_roots() -> list[Path]:
    """The folders the Codex app writes its logs in here (its file logger:
    macOS ``~/Library/Logs/<bundle id>``, Windows ``%LOCALAPPDATA%\\Codex\\Logs``
    and the Store package's, Linux ``$XDG_STATE_HOME/codex/logs``)."""
    user = Path(os.environ.get("HOME") or Path.home())
    if sys.platform == "darwin":
        return [user / "Library" / "Logs" / APP_BUNDLE_ID]
    if sys.platform == "win32":
        local = Path(os.environ.get("LOCALAPPDATA") or user / "AppData" / "Local")
        return [local / "Codex" / "Logs",
                local / "Packages" / WINDOWS_PACKAGE / "LocalCache" / "Local" / "Codex" / "Logs"]
    state = Path(os.environ.get("XDG_STATE_HOME") or user / ".local" / "state")
    return [state / "codex" / "logs"]


def _digit_dirs(folder: Path) -> list[Path]:
    try:
        return [Path(e.path) for e in os.scandir(folder) if e.is_dir() and e.name.isdigit()]
    except OSError:
        return []


def _log_files(root: Path, since: float) -> tuple[list[Path], bool]:
    """The ``.log`` files under ``root``'s newest day folders written to at or
    after ``since``; ``False`` when ``root`` can't be read. A file's own time
    counts, never its folder's (Windows stamps a file only as it is closed)."""
    try:
        os.listdir(root)
    except FileNotFoundError:
        return [], True
    except OSError:
        return [], False
    days = sorted(str(d) for y in _digit_dirs(root) for m in _digit_dirs(y) for d in _digit_dirs(m))[-LOG_DAYS:]
    files = []
    for day in days:
        try:
            entries = list(os.scandir(day))
        except OSError:
            continue
        for entry in entries:
            if entry.is_file() and entry.name.endswith(".log"):
                try:
                    if os.lstat(entry.path).st_mtime >= since:
                        files.append(Path(entry.path))
                except OSError:
                    continue
    return files, True


def _stamp(text: str) -> Optional[float]:
    from datetime import datetime
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _fatal_in(path: Path, since: float) -> Optional[float]:
    """The time of the first page logged in ``path`` at or after ``since``, in
    its last :data:`LOG_TAIL` bytes; a line still being written is left out."""
    try:
        with open(path, "rb") as handle:
            size = handle.seek(0, os.SEEK_END)
            offset = max(size - LOG_TAIL, 0)
            handle.seek(offset)
            data = handle.read()
    except OSError:
        return None
    if offset > 0:
        cut = data.find(b"\n")
        if cut < 0:
            return None
        data = data[cut + 1:]
    end = data.rfind(b"\n")
    if end < 0:
        return None
    for line in data[:end + 1].decode("utf-8", "replace").splitlines():
        if FATAL_LINE not in line:
            continue
        at = _stamp(line.split(" ", 1)[0])
        if at is not None and at >= since:
            return at
    return None


def app_crashed(since: float) -> tuple[Optional[float], bool]:
    """When the Codex app first logged its error page at or after ``since``
    (less a second for the clock's grain), and whether its logs could be read
    (magpie ``codexAppCrashed``)."""
    since -= 1
    first: Optional[float] = None
    known = False
    for root in log_roots():
        files, readable = _log_files(root, since)
        known = known or readable
        for path in files:
            at = _fatal_in(path, since)
            if at is not None and (first is None or at < first):
                first = at
    return first, known


# Threads (magpie bringBack, bringOver, codexThreadsLater, t3BringBack,
# codexRetagOpenThreads)

def _gateway_provider() -> str:
    from ..agents.codex import PROVIDER_ID
    return PROVIDER_ID


def _threads():
    from openprogram.state.store.session.external_import import codex_threads
    return codex_threads


def t3_started(originator: str) -> bool:
    """A Codex thread's originator is T3 Code's ("T3 Code" from its app-server)."""
    return (originator or "").strip().lower().startswith("t3")


def t3_codex_runs_in(home: Path) -> bool:
    """T3 Code's settings have OpenProgram's Codex instance running Codex in
    the Codex home ``home``: its ``homePath`` (``~`` the user's home), or
    Codex's own home when it gives none. T3 starts its threads on the
    gateway by ``-c model_provider`` alone, and Codex resumes each on the
    provider it was started on, so those are T3's to resume through the
    gateway. Settings that can't be read say yes (magpie ``t3CodexRunsIn``)."""
    from ..agents import t3code
    path = t3code.config_path()
    try:
        raw = read_text(path)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    try:
        doc = json.loads(raw)
    except ValueError:
        return True
    instance = ((doc.get("providerInstances") or {}).get(t3code.CODEX_INSTANCE_ID)
                if isinstance(doc, dict) and isinstance(doc.get("providerInstances"), dict) else None)
    if not isinstance(instance, dict):
        return False
    given = str(((instance.get("config") or {}) if isinstance(instance.get("config"), dict) else {})
                .get("homePath") or "").strip()
    if not given:
        return True
    if given == "~" or given.startswith(("~/", "~\\")):
        given = str(Path.home()) + given[1:]
    return _same_dir(given, home)


def _t3_keep(home: Path) -> Optional[Callable[[str], bool]]:
    """Which of the gateway's threads are T3 Code's (kept there), when T3's
    instance runs Codex in ``home``; every one when that can't be read."""
    if not t3_codex_runs_in(home):
        return None
    by, ok = _threads().threads_by(home, _gateway_provider())
    return lambda thread_id: not ok or thread_id not in by or t3_started(by[thread_id][0])


def t3_bring_back(home: Path, to: str) -> None:
    """Bring the gateway's threads back with T3 Code's instance running Codex
    in ``home``: those another client started move to ``to``, T3's stay; a
    thread of T3's moved to ``to`` before on one of the gateway's models (an
    id with a ``/``) comes back. Nothing moves when who started them can't
    be read (magpie ``t3BringBack``)."""
    threads = _threads()
    on, ok = threads.threads_by(home, _gateway_provider())
    if not ok:
        return
    ids = sorted(i for i, (origin, _model) in on.items() if not t3_started(origin))
    if ids:
        threads.move_provider(home, to, from_provider=_gateway_provider(), thread_ids=ids, force=False)
    gone, ok = threads.threads_by(home, to)
    if not ok:
        return
    back = sorted(i for i, (origin, model) in gone.items() if t3_started(origin) and "/" in model)
    if back:
        threads.move_provider(home, _gateway_provider(), from_provider=to, thread_ids=back, force=False)


def names_gateway(home: Path) -> bool:
    """config.toml has Codex on the gateway's provider, at its top or in a profile."""
    import tomllib
    try:
        doc = tomllib.loads((home / "config.toml").read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return True  # unknown: nothing moves
    if doc.get("model_provider") == _gateway_provider():
        return True
    return any(isinstance(t, dict) and t.get("model_provider") == _gateway_provider()
               for t in (doc.get("profiles") or {}).values())


def bring_back(home: Path) -> int:
    """Move the threads started on the gateway onto the provider Codex is on
    now, once it is off the gateway (a disconnect, a hand edit): Codex lists
    only the threads of its provider. None while a profile still names the
    gateway; T3 Code's stay; one held open or just written to is tried again
    once it is let go (magpie ``bringBack``)."""
    threads = _threads()
    if names_gateway(home):
        return 0
    to = threads.provider_in(home)
    if to == _gateway_provider():
        return 0
    if t3_codex_runs_in(home):
        t3_bring_back(home, to)
        return 0
    moved = threads.move_provider(home, to, from_provider=_gateway_provider())
    if moved:
        _log.info("%d Codex thread(s) started on the gateway moved to %s, where Codex lists them", moved, to)
    keep_ = _t3_keep(home)
    if threads.busy_on(home, _gateway_provider(), skip=keep_):
        threads_later(home, _gateway_provider())
    return moved


def _desktop_thread_ids(home: Path, provider: str) -> Optional[set[str]]:
    """After the client split only the desktop's own histories follow its provider."""
    if not (home / "openprogram-cli" / ".app-connected").is_file():
        return None
    return _threads().desktop_thread_ids(home, provider)


def bring_over(home: Path, from_provider: str) -> int:
    """While the gateway is Codex's provider, move the threads Codex started
    on ``from_provider`` before onto it, where Codex lists them; one the
    Codex app has open moves once it is let go (magpie ``bringOver``)."""
    threads = _threads()
    if from_provider == _gateway_provider() or threads.provider_in(home) != _gateway_provider():
        return 0
    desktop_ids = _desktop_thread_ids(home, from_provider)
    if desktop_ids is None:
        moved = threads.move_provider(home, _gateway_provider(), from_provider=from_provider)
    else:
        moved = threads.move_provider(home, _gateway_provider(), from_provider=from_provider,
                                      thread_ids=desktop_ids, force=False)
    if moved:
        _log.info("%d Codex thread(s) moved from %s to the gateway", moved, from_provider)
    if threads.busy_on(home, from_provider, skip=(lambda key: key not in desktop_ids) if desktop_ids is not None else None):
        threads_later(home, from_provider)
    return moved


def move_history(codex_home: Path, to_provider: str, from_provider: str) -> int:
    """Keep the person's threads in the app's history across the switch:
    onto the gateway with a connect (:func:`bring_over`), back off it with a
    disconnect (:func:`bring_back`), its rollouts first written so OpenAI
    takes them (:func:`leave`)."""
    if from_provider == _gateway_provider():
        leave(codex_home)
        return bring_back(codex_home)
    return bring_over(codex_home, from_provider)


def _original_provider() -> str:
    from ..agents.codex import original_provider
    from .. import stash
    try:
        record = stash.entry("codex") or {}
    except stash.StashUnreadable:
        record = {}
    return original_provider(record)


def sync_threads(home: Path) -> None:
    """Move the threads a move left for later, as Codex is now: onto the
    gateway when it is Codex's provider, back off it when it isn't."""
    if _threads().provider_in(home) == _gateway_provider():
        bring_over(home, _original_provider())
    else:
        bring_back(home)


#: How often a wait for threads held open looks again, and for how long (magpie
#: ``codexThreadsWait``, ``codexThreadsFor``).
THREADS_WAIT = 15.0
THREADS_FOR = 12 * 3600.0
_later_lock = threading.Lock()
_later: set[str] = set()


def threads_later(home: Path, provider: str, again: Optional[Callable[[Path], None]] = None,
                  wait: Optional[float] = None, limit: Optional[float] = None) -> bool:
    """Move the threads a move left on ``provider`` once none of them is
    written to or held open any more: the Codex app resumes a chat it let go
    on the provider its row names, and nothing else may move them for hours.
    One wait for each home and provider; whether this one started it
    (magpie ``codexThreadsLater``)."""
    key = f"{home}\0{provider}"
    with _later_lock:
        if key in _later:
            return False
        _later.add(key)
    again = again or sync_threads
    wait = THREADS_WAIT if wait is None else wait
    limit = THREADS_FOR if limit is None else limit

    def run() -> None:
        start = time.monotonic()
        try:
            while time.monotonic() - start < limit:
                time.sleep(wait)
                skip = _t3_keep(home) if provider == _gateway_provider() else None
                if not _threads().busy_on(home, provider, skip=skip):
                    with _later_lock:
                        _later.discard(key)  # let go first: the move may find another busy
                    again(home)
                    return
        except Exception:  # noqa: BLE001 - the next sync takes them up
            _log.info("Codex threads left on %s not moved", provider, exc_info=True)
        with _later_lock:
            _later.discard(key)

    threading.Thread(target=run, daemon=True, name="codex-threads-later").start()
    return True


def retag_open_threads(home: Path) -> list[str]:
    """Move the chats the Codex app has open onto the provider Codex is on
    now, as its app-server is about to be ended: they hold their lock, so no
    other move takes them, and the one that starts in its place resumes each
    on its row's provider. From OpenAI, the gateway and the provider Codex was
    on before; T3 Code's on the gateway stay (magpie ``codexRetagOpenThreads``)."""
    threads = _threads()
    now = threads.provider_in(home)
    with _watch_lock:
        froms = {"openai", _gateway_provider(), *_watch.froms}
    moved = []
    for source in sorted(froms):
        if source == now:
            continue
        keep_ = _t3_keep(home) if source == _gateway_provider() else None
        desktop_ids = _desktop_thread_ids(home, source)
        if desktop_ids is not None:
            keep_ = lambda key, allowed=desktop_ids: key not in allowed
        try:
            ids = threads.retag_loaded(home, source, now, keep=keep_)
        except Exception:  # noqa: BLE001 - logged; the app-server ends all the same
            _log.info("the chats the Codex app has open not moved from %s", source, exc_info=True)
            continue
        if ids:
            _log.info("%d chat(s) the Codex app has open moved from %s to %s before its app-server restarts",
                      len(ids), source, now)
        moved += ids
    return moved


# Portable rollouts (magpie codex_portable.go)

#: How long after the watcher starts the first pass runs, and how often after.
PORT_AFTER = 120.0
PORT_EVERY = 600.0
#: How long a pass at quit may take; what is left is done by the next.
PORT_AT_QUIT = 3.0
_porting = threading.Lock()


def leave(codex_home: Path, wait: bool = False) -> None:
    """As Codex leaves the gateway, and while it stays off it, write its
    rollouts so their threads go on with OpenAI itself (``codex_portable``,
    magpie ``PortCodexRolloutsLeft``): in the background, as a first pass
    reads every rollout, one pass at a time."""
    from openprogram.state.store.session.external_import.codex_portable import port_rollouts

    def run() -> None:
        if not _porting.acquire(blocking=False):
            return
        try:
            port_rollouts(codex_home)
        except Exception:  # noqa: BLE001 - left for the next pass
            _log.info("Codex rollouts not made portable", exc_info=True)
        finally:
            _porting.release()

    if wait:
        run()
    else:
        threading.Thread(target=run, daemon=True, name="codex-portable").start()


def routed(home: Path) -> bool:
    """Codex goes through the gateway: its provider is the gateway's."""
    return _threads().provider_in(home) == _gateway_provider()


def _port_at_quit(home: Path) -> None:
    if routed(home):
        return
    worker = threading.Thread(target=leave, args=(home, True), daemon=True, name="codex-portable-quit")
    worker.start()
    worker.join(PORT_AT_QUIT)


_port_at: dict[str, float] = {}


def keep_portable(home: Path, now: Optional[float] = None) -> float:
    """A portable pass when one is due and Codex is off the gateway, and when
    the next is (``time.time()``): :data:`PORT_AFTER` after the first call,
    every :data:`PORT_EVERY` after, and one at quit (magpie
    ``KeepCodexRolloutsPortable``). For the gateway agents' keeper: it is due
    while no agent is connected and the watcher doesn't run."""
    now = time.time() if now is None else now
    key = str(home)
    if key not in _port_at:
        _port_at[key] = now + PORT_AFTER
        atexit.register(_port_at_quit, home)
    if now >= _port_at[key]:
        _port_at[key] = now + PORT_EVERY
        try:
            if not routed(home):
                leave(home)
        except Exception:  # noqa: BLE001 - the next pass
            _log.info("Codex rollouts not made portable", exc_info=True)
    return _port_at[key]


# The watcher

#: Signalled as Codex's config, sign-in or the app's state is written, and
#: with the key :data:`_ENDED` as one of the app's app-servers ends.
TOPIC = "codex.app"
_ENDED = "ended"
#: A look even when nothing was announced.
RESYNC = 300.0
_watching: dict[str, threading.Thread] = {}
_watching_lock = threading.Lock()


def wanted() -> bool:
    """Whether the Codex app is watched: a Codex of this instance is connected."""
    from .. import stash
    try:
        return any(agent.partition("#")[0] in ("codex", "codex_cli") for agent in stash.agents())
    except stash.StashUnreadable:
        return False


def _unsettled() -> bool:
    """An app-server is to end or to come back, or the app's error page is
    looked for: nothing announces those, so they are looked at again."""
    with _watch_lock:
        return bool(_watch.ended or _watch.crash_by or any(tries < TRIES for tries in _watch.stale.values()))


def _tell_when_ended(pids: Iterable[int]) -> bool:
    """Have the end of the app-servers ``pids`` announced; whether there is one."""
    from openprogram.host._platform.process_exits import watch_process
    from openprogram.host._platform.processes import process_start_token
    pids = list(pids)
    for pid in pids:
        watch_process(pid, process_start_token(pid), TOPIC, _ENDED)
    return bool(pids)


def ensure_watching(home: Path) -> None:
    """Start the watcher of ``home`` once: a :func:`step` as Codex's config
    or sign-in is written or an app-server of the app ends, and every
    :data:`EVERY` seconds while it waits for something nothing announces. It
    ends once no Codex is connected and nothing is left to do (magpie
    ``KeepCodexAppOnItsProvider``)."""
    from openprogram.host._platform import changes
    key = str(home)
    with _watching_lock:
        if key not in _watching or not _watching[key].is_alive():
            _watching[key] = threading.Thread(target=_watch_loop, args=(home,), daemon=True, name="codex-app-watch")
            _watching[key].start()
            return
    changes.signal(TOPIC)


def _watch_loop(home: Path) -> None:
    from openprogram.host._platform import changes
    from . import projects as codex_projects
    started_at = time.time()

    def held() -> tuple[int, float]:
        # a request the gateway before this one served may still be going:
        # its start counts as a Codex request ended then
        inflight, last = busy()
        return inflight, max(last, started_at)

    def told_when_closed() -> bool:
        try:
            return _tell_when_ended(app_servers(home))
        except OSError:
            return False

    files = changes.watch(home, TOPIC, names={"config.toml", "auth.json", codex_projects.state_path(home).name})
    with changes.listen(TOPIC) as announced:
        # what is there now is only noted, so the first look is at once
        said: set[str] = set()
        while True:
            again = RESYNC
            try:
                step(home, busy_=held)
                if problem():  # it goes as the app-servers there now do
                    again = RESYNC if told_when_closed() else EVERY
            except Exception:  # noqa: BLE001 - logged, looked at again
                _log.exception("watching the Codex app failed")
                again = EVERY
            try:
                again = min(again, codex_projects.step(
                    home, app_open, again=said != {TOPIC}, told_when_closed=told_when_closed))
            except Exception:  # noqa: BLE001 - the next look
                _log.info("the Codex app's projects not looked at", exc_info=True)
            if _unsettled():
                again = min(again, EVERY)
            elif not wanted():
                with _watching_lock:  # a change noted meanwhile keeps it running
                    if not _unsettled():
                        files.close()
                        with _watch_lock:
                            _watch.seen = False  # not seen from here on
                        del _watching[str(home)]
                        return
            said = changes.wait_for(announced, resync=again, poll=EVERY)


# Entry points the Codex agent uses

def app_quit_done(agent_id: str) -> None:
    """Run once an agent's app has quit and before it opens again (a row's
    Restart): for the Codex app, its accounts get one list of projects
    while it can't write over them (magpie ``appQuitDone``,
    ``CodexAppClosed``)."""
    if agent_id not in ("codex", "codex-app"):
        return
    from . import projects as codex_projects
    codex_projects.app_closed()


def restart_app(codex_home: Path, from_providers: Iterable[str] = ()) -> None:
    """Where Codex sends its requests changed: the Codex app's app-servers
    end once no turn is open, and the app starts one on the new config."""
    note_change(codex_home, from_providers)


_kept_at: dict[str, float] = {}


def keep_up(home: Path) -> None:
    """Run every few seconds while Codex is connected: the watcher running,
    and the gateway's threads moved back once a hand edit took Codex off
    it, at most once a minute."""
    ensure_watching(home)
    now = time.monotonic()
    if now - _kept_at.get(str(home), -60.0) < 60.0:
        return
    _kept_at[str(home)] = now
    if not routed(home):
        bring_back(home)


# Codex's ChatGPT sign-in (magpie codexChatGPTKnown)

def chatgpt_signed_in(home: Path) -> tuple[bool, bool]:
    """Whether Codex is signed in to ChatGPT, and whether that is known: its
    sign-in in ``auth.json`` (``codex_store``) holds an access token, and its
    config doesn't force an API key. One Codex keeps in the keychain or its
    encrypted storage, which are never looked into, is unknown. Only whether there is one is read here; the token
    itself goes to OpenAI alone (``codex_beside.py``)."""
    import tomllib
    from . import store as codex_store
    try:
        doc = tomllib.loads((home / "config.toml").read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        doc = {}
    except (OSError, ValueError):
        return False, False
    if str(doc.get("forced_login_method") or "").strip().lower() == "api":
        return False, True
    auth, known = codex_store.known(home)
    if auth is None:
        return False, known
    if auth.get("auth_mode") == "apikey":
        return False, True
    tokens = auth.get("tokens")
    return bool(isinstance(tokens, dict) and tokens.get("access_token")), True
