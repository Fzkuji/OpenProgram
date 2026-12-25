"""Grok Build, xAI's grok CLI (``$GROK_HOME/config.toml``, default ``~/.grok``).

After yetone/magpie ``internal/agent/grok.go`` (MIT License, Copyright (c)
yetone). Grok Build keeps the model new sessions start with under
``[models] default``, and models of the user's own as ``[model."<id>"]``
tables. OpenProgram adds one such table per enabled model, named
``"openprogram/<provider>/<model>"``, pointing at the gateway with
OpenProgram's own key — a model with no key of its own would be sent the
user's xAI sign-in — so the catalog joins Grok's own models in its
``/model`` picker (``listing``: rewritten whenever the catalog changes, a
table for a model gone from it taken out).

A signed-in Grok also takes remote "campaign" patches from xAI, applied
above config.toml, and a launch campaign sets ``models.default`` (September
2026's grok-4.7-launch did): a default picked here was ignored and every new
session started on the campaign's model. So a default picked here turns
campaigns off (``[features] campaigns = false``), and disconnecting gives
them back. Grok's ``/model`` rewrites the default and its effort as one
pick: they go back on disconnect while the default still names one of
OpenProgram's, and a sync of the model list never writes them.

Each table's ``api_backend`` is the API the model's provider serves it on
natively, so the gateway relays what Grok sent as it is instead of
translating Chat Completions: Grok Build takes ``chat_completions`` (its
default), ``responses`` and ``messages`` (Anthropic Messages) and sends each
to ``base_url``'s ``/chat/completions``, ``/responses`` or ``/messages``. A
Messages model's ``base_url`` is the gateway's Anthropic ``/v1``, the others
its OpenAI ``/v1``.

Kigi (``kigi.py``), a fork of Grok Build, keeps the same config.toml in a
home of its own and is built here from its own :class:`GrokKind`.

The ``effort`` field sets ``[models] default_reasoning_effort``, the effort
new sessions start with; only words Grok knows are written (any other stops
it at start-up). Each table's ``auto_compact_threshold_percent`` is
OpenProgram's own ``context.auto_compact_percent``, less on a window where
``context.auto_compact_token_limit`` comes first, so Grok compacts where
OpenProgram would, or the "Compact at" percent picked for Grok Build itself
(``compact_pct``, magpie ``AgentCompactPcts``: kept outside the stash, so it
outlives disconnecting); a percent the user set in a table, or one
``[session]`` sets for every model, stays theirs. Kigi has no such field
(magpie never read Kigi's binary for one).

The model field offers Grok's own models beside OpenProgram's (magpie
``grokOwnOptions``): those Grok last listed for its sign-in
(``models_cache.json`` in its home, the hidden ones left out), the xAI
subscription's models as OpenProgram last listed them (Grok Build only), the
user's own ``[model."<id>"]`` tables and the default it has now. Grok asks
for each itself, on its sign-in or the table's own key, so each is labelled
with who it asks (magpie ``Option.Direct``): xAI (Kigi for Kigi), or the
host of a table's ``base_url``. Picking one takes OpenProgram out of Grok, as
Disconnect does, and makes that model the default, campaigns kept off
(``own_pick``).

OpenProgram's rows for the very account Grok Build is signed in to are its
own models a second time (magpie ``grokVia``'s ``Same``: "grokbuild loads
duplicate models while signed in"), so they join Grok's own list, after its
own rows, labelled with the account: the ``xai-subscription`` models
OpenProgram has enabled, while that subscription's active sign-in has the
email Grok's ``auth.json`` names. Only that email is read from Grok's file;
its sign-in is never sent anywhere, and a pick of one of these goes through
the gateway on OpenProgram's own credential.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from openprogram.host._platform.language import chinese_of, tr

from .base import Agent, Field, Pick, Wiring, Write
from .model_rows import (PROVIDER_ID, choice, dotted, efforts, fixed, name, native_api, read_doc, window,
                         wrote_before)
from .model_rows import picked as picked_row

#: The reasoning efforts Grok knows, in its order (magpie ``grokEfforts``).
GROK_EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
#: The "Compact at" percents offered (magpie agentcompact.js ``PCTS``).
COMPACT_PCTS = ("50", "60", "65", "70", "75", "80", "85", "90")


@dataclass(frozen=True)
class GrokKind:
    """An agent that keeps Grok Build's config.toml (magpie ``grokKind``):
    Grok Build itself, or a fork of it with a home and a name of its own."""

    id: str
    name: str
    aliases: tuple[str, ...]
    ua: tuple[str, ...]
    env: str        # the variable its home is moved to
    dir: str        # else this folder under the user's home
    proc: str       # the pattern of its running process
    notice: tuple[str, str]  # what it says after a change while one runs, in English and in Chinese
    icon: str = ""  # its mark; its id when empty
    compact_pct: bool = False
    """It takes the "Compact at" percent (magpie ``CompactPctAgents``)."""
    subscription: str = ""
    """The OpenProgram provider whose last listing of models is offered among
    the agent's own (magpie ``catalog.Live("grok")``): a Grok subscription."""
    direct: str = ""
    """Who the agent asks for its own models itself (magpie ``Option.Direct``):
    xAI for Grok Build; its name when empty (Kigi)."""


GROK_BUILD = GrokKind(
    id="grok", name="Grok Build", aliases=("grok-build", "grok-cli"), icon="xai",
    ua=("grok-shell", "grok-pager", "xai-grok-build"),  # grok-pager: its terminal front end
    env="GROK_HOME", dir=".grok", proc=r"(^|/)grok( |$)",
    notice=("Grok Build reads its settings at start-up — restart open grok sessions to use this.",
            "Grok Build 在启动时读取设置；请重启已打开的 grok 对话。"),
    compact_pct=True, subscription="xai-subscription", direct="xAI",
)


def grok_backend(model: dict[str, Any]) -> str:
    """The ``api_backend`` a model is asked on (magpie ``grokBackend``): the
    API its provider serves it on natively; Chat, or not known, stays on Chat."""
    api = native_api(model)
    # every Responses API (OpenAI's, Codex's, Azure's) is magpie's Responses
    if api.endswith("responses"):
        return "responses"
    if api == "anthropic-messages":
        return "messages"
    return "chat_completions"


def nearest_effort(effort: str, levels: list[str]) -> str:
    """The level of ``levels`` nearest ``effort`` in Grok's order, a tie going
    up (magpie ``catalog.NearestEffort``); ``""`` when none is comparable."""
    if effort not in GROK_EFFORTS:
        return ""
    at = GROK_EFFORTS.index(effort)
    best, gap = "", None
    for level in levels:
        if level not in GROK_EFFORTS:
            continue
        distance = GROK_EFFORTS.index(level) - at
        if gap is None or abs(distance) < abs(gap) or (abs(distance) == abs(gap) and distance > gap):
            best, gap = level, distance
    return best


def _home(kind: GrokKind) -> Path:
    moved = os.environ.get(kind.env, "").strip()
    return Path(moved).expanduser() if moved else Path.home() / kind.dir


def _table(ref: str) -> str:
    return dotted("model", f"{PROVIDER_ID}/{ref}")


def compact_percent(tokens: int, context: int) -> int:
    """The ``auto_compact_threshold_percent`` that has Grok compact at
    ``tokens`` of a ``context`` window (magpie ``grokPercent``): 0, Grok's
    own 85%, when it compacts at none of it; rounded down, so never later."""
    if tokens <= 0 or context <= 0 or tokens >= context:
        return 0
    return max(1, tokens * 100 // context)


def compact_percent_at(tokens: int, context: int, pct: int) -> int:
    """:func:`compact_percent` with the "Compact at" percent picked for the
    agent (magpie ``grokPercentAt``), 0 for none: ``pct`` of where it would
    compact, as a percent of the window."""
    if pct <= 0 or pct >= 100 or tokens <= 0 or context <= 0:
        return compact_percent(tokens, context)
    return max(1, min(tokens, context) * pct // context)


def picked_pct(values: dict[str, str]) -> int:
    """The "Compact at" percent picked, 0 for none (magpie ``CompactPercent``)."""
    try:
        pct = int(values.get("compact_pct") or 0)
    except ValueError:
        return 0
    return pct if 0 < pct <= 100 else 0


def compact_tokens(model: dict[str, Any]) -> int:
    """Where OpenProgram compacts ``model``'s conversations: at
    ``context.auto_compact_percent`` of its window, at the latest at
    ``context.auto_compact_token_limit`` (magpie ``grokCompactAt`` from its
    Long-conversations setting); 0 when the window isn't known."""
    context = window(model)
    if not context:
        return 0
    from openprogram.state.settings import auto_compact_tokens
    try:
        return auto_compact_tokens(context)
    except (TypeError, ValueError):
        return 0


def _compact_at(tables: dict[str, Any], table: str, model: dict[str, Any], context: int,
                had: dict[str, Any], before: dict[str, Any], session_percent: bool,
                drop: list[str], pct: int = 0, gave: Optional[dict[str, Any]] = None,
                given: Optional[dict[str, int]] = None) -> None:
    """Set ``table``'s auto_compact_threshold_percent: one the user set there
    stays (magpie ``grokOwnPercent``: other than OpenProgram last gave it, or
    one OpenProgram never gave); else OpenProgram's own, or ``pct`` of the
    window where "Compact at" is picked (the whole window is where OpenProgram
    gives the agent its threshold), unless ``[session]`` sets one for every
    model, which a per-model one would win over. ``gave`` is what OpenProgram
    gave each model last (``None`` with no such record: what it last wrote),
    and ``given`` takes what it gives now."""
    key = f"{table}.auto_compact_threshold_percent"
    own = had.get("auto_compact_threshold_percent")
    last = before.get(key) if gave is None else gave.get(model["id"])
    if isinstance(own, int) and not isinstance(own, bool) and 0 <= own <= 100 and last != own:
        tables[key] = own
        return
    tokens = window(model) if pct and window(model) else compact_tokens(model)
    percent = compact_percent_at(tokens, context, pct)
    if percent and not session_percent:
        tables[key] = percent
        if given is not None:
            given[model["id"]] = percent
    elif "auto_compact_threshold_percent" in had and key in before:
        drop.append(key)  # OpenProgram's, no longer given


def _original(agent_id: str, path: Path, key: str) -> Any:
    """The value ``key`` had before OpenProgram first wrote it; ``None`` when absent."""
    from .. import stash
    try:
        record = stash.entry(agent_id) or {}
    except stash.StashUnreadable:
        return None
    original = (((record.get("files") or {}).get(os.path.realpath(path)) or {}).get("originals") or {}).get(key) or {}
    return original.get("value") if original.get("had") else None


def _forget_stale(agent_id: str, path: Path, keys: list[str]) -> None:
    """Record a table of OpenProgram's own that a sync takes out as absent
    before OpenProgram: it was, and disconnecting must not bring it back."""
    from .. import stash
    try:
        stash.remember(agent_id, os.path.realpath(path), {key: (False, None) for key in keys}, fmt="toml")
    except stash.StashUnreadable:
        pass


def grok_like(kind: GrokKind) -> Agent:
    """The agent of ``kind`` (magpie ``grokLikeIn``), on this machine."""

    def home() -> Path:
        return _home(kind)

    def config_path() -> Path:
        return home() / "config.toml"

    def wire(at: Wiring) -> list[Write]:
        path = config_path()
        doc = read_doc("toml", path)
        had = doc.get("model") if isinstance(doc.get("model"), dict) else {}
        before = wrote_before(kind.id, path)
        session_percent = "auto_compact_threshold_percent" in (doc.get("session") or {})
        # what OpenProgram gave each model last (magpie's windows and
        # percents stash keys): a value written back as the user's own is
        # not OpenProgram's, so it stays theirs through every later write
        gave_windows = at.previous.get("gave_windows")
        gave_percents = at.previous.get("gave_percents")
        gave_windows = gave_windows if isinstance(gave_windows, dict) else None
        gave_percents = gave_percents if isinstance(gave_percents, dict) else None
        given_windows: dict[str, int] = {}
        given_percents: dict[str, int] = {}
        dropped: list[str] = []
        tables: dict[str, Any] = {}
        current = set()
        for model in at.models:
            ref = model["id"]
            current.add(f"{PROVIDER_ID}/{ref}")
            table = _table(ref)
            backend = grok_backend(model)
            base = at.base("anthropic") + "/v1" if backend == "messages" else at.base("openai-chat")
            tables[f"{table}.model"] = ref
            tables[f"{table}.name"] = name(model)
            tables[f"{table}.base_url"] = base
            tables[f"{table}.api_key"] = at.key
            tables[f"{table}.api_backend"] = backend
            context = window(model) or 0
            if context:
                # a context_window the user set by hand in OpenProgram's
                # table stays through a sync and a new pick (magpie
                # grokOwnWindow): one other than OpenProgram last gave it,
                # or, with no record, other than the model's window
                own = (had.get(f"{PROVIDER_ID}/{ref}") or {}).get("context_window")
                key = f"{table}.context_window"
                last = before.get(key) if gave_windows is None else gave_windows.get(ref)
                given_windows[ref] = context
                if isinstance(own, int) and own > 0 and own != context and own != last:
                    context = own
                tables[key] = context
            levels = [level for level in GROK_EFFORTS if level in efforts(model)]  # in Grok's order
            if levels:
                tables[f"{table}.reasoning_efforts"] = levels
            _compact_at(tables, table, model, context, had.get(f"{PROVIDER_ID}/{ref}") or {}, before,
                        session_percent, dropped, picked_pct(at.values) if kind.compact_pct else 0,
                        gave_percents, given_percents)
        at.record.update(gave_windows=given_windows, gave_percents=given_percents)
        stale = [dotted("model", table) for table in had
                 if table.startswith(PROVIDER_ID + "/") and table not in current]
        if stale:
            _forget_stale(kind.id, path, stale)
        listing = Write(path, "toml", sets=tables, deletes=[*stale, *dropped], listing=True)
        if at.syncing:
            return [listing]  # the default is the user's to change in Grok

        sets: dict[str, Any] = {"models.default": f"{PROVIDER_ID}/{at.model}"}
        # the default model is the user's, not a campaign's
        if (doc.get("features") or {}).get("campaigns") is not False:
            sets["features.campaigns"] = False
        deletes: list[str] = []
        chosen = at.values.get("effort", "")
        picked = next((m for m in at.models if m["id"] == at.model), None)
        if chosen in GROK_EFFORTS:
            # the effort new sessions start with; Grok applies it to a model
            # that supports it and ignores it otherwise. Any other word stops
            # the agent at start-up ("invalid reasoning effort"), so none is written
            sets["models.default_reasoning_effort"] = chosen
        else:
            key = "models.default_reasoning_effort"
            now = (doc.get("models") or {}).get("default_reasoning_effort")
            effort = now
            if key in before and before[key] == now:
                # OpenProgram's (a pick since cleared, or a nearest one):
                # back to the effort the user had before OpenProgram, if any
                effort = _original(kind.id, path, key)
            # a model without the effort new sessions start on starts at its
            # nearest one (a tie goes up), not at Grok's default: switching to a
            # group of low/medium/high from xhigh keeps high (Creat.wu on Discord)
            levels = efforts(picked) if picked is not None else []
            if effort and levels and effort not in levels:
                effort = nearest_effort(effort, levels) or None
            if effort and effort != now:
                sets[key] = effort
            elif not effort and now is not None and effort != now:
                deletes.append(key)
        pick = Pick(tuple(key for key in ("models.default", "models.default_reasoning_effort") if key in sets),
                    "models.default", {"prefix": PROVIDER_ID + "/"})
        return [listing, Write(path, "toml", sets=sets, deletes=deletes, picks=(pick,))]

    def effort_choices(values: dict[str, str]) -> list[str]:
        """The picked model's efforts in Grok's order, else low, medium, high."""
        levels = [level for level in GROK_EFFORTS if level in efforts(picked_row(values))]
        return levels or ["low", "medium", "high"]

    def notice() -> str:
        from .running import any_running
        return tr(*kind.notice) if any_running(kind.proc) else ""

    def own_options() -> list[tuple[str, str]]:
        # OpenProgram's rows for the account Grok is signed in to fold in
        # after Grok's own (magpie joinedVia(grokOwnOptions, grokVia))
        return own_models(kind, home(), config_path()) + same_account(kind, home())

    def set_own(value: str) -> None:
        set_default(config_path(), value)

    fields = [Field("model", "Model", options=own_options, with_catalog=True),
              Field("effort", "Effort", quiet=True, options=choice(kind.id, effort_choices))]
    if kind.compact_pct:
        fields.append(Field("compact_pct", "Compact at", quiet=True, kept=True, options=fixed(*COMPACT_PCTS)))
    from .own_pick import attach
    return attach(Agent(
        id=kind.id, name=kind.name, icon=kind.icon or kind.id, aliases=kind.aliases, kind="cli",
        protocol="openai-chat", dir=home, path=config_path, fields=fields,
        ua=kind.ua, wire=wire, notice=notice, notice_off=notice,
    ), set_own)


# The agent's own models (magpie grokOwnOptions, kigiOwnOptions)

_cache_memo: dict[str, tuple[tuple[int, int], list[tuple[str, str]]]] = {}


def cached_models(path: Path) -> list[tuple[str, str]]:
    """The models ``models_cache.json`` shows, ``(id, name)``, the hidden ones
    left out (magpie ``grokCache``); read again only once the file changed,
    as it is a few hundred KB read for every look."""
    try:
        stat = path.stat()
    except OSError:
        return []
    mark = (stat.st_mtime_ns, stat.st_size)
    hit = _cache_memo.get(str(path))
    if hit is not None and hit[0] == mark:
        return list(hit[1])
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    listed = data.get("models") if isinstance(data, dict) else None
    out = []
    for model_id, entry in (listed.items() if isinstance(listed, dict) else []):
        info = entry.get("info") if isinstance(entry, dict) else None
        info = info if isinstance(info, dict) else {}
        if info.get("hidden") is True:
            continue
        out.append((str(model_id), str(info.get("name") or "")))
    _cache_memo[str(path)] = (mark, out)
    return list(out)


def _subscription_models(provider: str) -> list[str]:
    """The ids OpenProgram last listed for ``provider``'s subscription."""
    if not provider:
        return []
    try:
        from openprogram.models.providers.catalog.subscription_catalog import load_catalog
        rows, _at = load_catalog(provider)
    except Exception:  # noqa: BLE001 - a listing that can't be read offers none
        return []
    return [str(row["id"]) for row in rows if row.get("id")]


def host_of(url: str) -> str:
    """The host of ``url``, its port kept, lower-cased (magpie ``HostOf``)."""
    rest = (url or "").strip()
    if "://" in rest:
        rest = rest.split("://", 1)[1]
    for mark in "/?#":
        rest = rest.split(mark, 1)[0]
    return rest.lower()


def labelled(label: str, direct: str) -> str:
    """An own option's label: its name, and who the agent asks for it
    itself (magpie ``Option.Direct``, shown beside the name)."""
    return f"{label} · {direct}" if direct else label


def own_models(kind: GrokKind, home: Path, path: Path) -> list[tuple[str, str]]:
    """The models the agent offers on its own sign-in and keys, ``(id,
    label)``: as it last listed them itself, as OpenProgram last listed the
    subscription, the user's own ``[model."<id>"]`` tables, and the default
    it has now first where none of those has it. None of OpenProgram's. Each
    label says who the agent asks for it: its vendor, or a table's host."""
    vendor = kind.direct or kind.name
    seen: set[str] = set()
    out: list[tuple[str, str]] = []

    def add(model_id: str, label: str = "", direct: str = "") -> None:
        if not model_id or model_id in seen or model_id.startswith(PROVIDER_ID + "/"):
            return
        seen.add(model_id)
        out.append((model_id, labelled(label or model_id, direct)))

    for model_id, label in cached_models(home / "models_cache.json"):
        add(model_id, label, vendor)
    for model_id in _subscription_models(kind.subscription):
        add(model_id, "", vendor)
    doc = read_doc("toml", path)
    tables = doc.get("model") if isinstance(doc.get("model"), dict) else {}
    for model_id, table in tables.items():
        if isinstance(table, dict):
            base = table.get("base_url")
            add(str(model_id), str(table.get("name") or ""),
                host_of(base) if isinstance(base, str) and host_of(base) else vendor)
    current = (doc.get("models") or {}).get("default") if isinstance(doc.get("models"), dict) else None
    if isinstance(current, str) and current and current not in seen and not current.startswith(PROVIDER_ID + "/"):
        out.insert(0, (current, labelled(current, vendor)))
    return out


def signed_in(home: Path) -> str:
    """The email of the account the agent with this home is signed in to,
    ``""`` for none: of its ``auth.json``, the first entry by key that holds a
    sign-in (magpie ``GrokUser``). Only the email is read out of it."""
    try:
        data = json.loads((home / "auth.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    if not isinstance(data, dict):
        return ""
    for key in sorted(data):
        entry = data[key]
        if isinstance(entry, dict) and entry.get("key"):
            email = entry.get("email")
            return email.strip() if isinstance(email, str) else ""
    return ""


def _account(provider: str) -> str:
    """The email of the sign-in a request of OpenProgram's ``provider`` goes
    to first, ``""`` for none (magpie ``Account.User``)."""
    try:
        from openprogram.models.auth.selection import choose
        identity = choose(provider, record=False).identity or {}
    except Exception:  # noqa: BLE001 - no sign-in there is no account
        return ""
    email = identity.get("email") if isinstance(identity, dict) else ""
    return email.strip() if isinstance(email, str) else ""


def same_account(kind: GrokKind, home: Path) -> list[tuple[str, str]]:
    """OpenProgram's enabled rows for the account the agent is signed in to
    itself (magpie ``grokVia``, its rows marked ``Same``): the subscription's,
    while its sign-in here is the account of the agent's ``auth.json``.
    ``(provider/model, label)``, the label naming the account, as magpie's
    folded row does."""
    if not kind.subscription:
        return []
    email = signed_in(home)
    if not email or _account(kind.subscription) != email:
        return []
    try:
        from ..conversion import enabled_model_refs
        rows = enabled_model_refs()
    except Exception:  # noqa: BLE001 - a catalog that can't load offers none
        return []
    return [(row["id"], tr(f"{name(row) or row['id']} · {email} · via OpenProgram",
                           f"{name(row) or row['id']} · {email} · 通过 OpenProgram"))
            for row in rows if row.get("provider") == kind.subscription and row.get("id")]


def set_default(path: Path, value: str) -> None:
    """Make ``value``, one of the agent's own models, the default new sessions
    start on, campaigns kept off so a launch campaign doesn't set its own
    over it (magpie's model ``Set`` of a model not magpie's)."""
    from .. import edit
    from .engine import AgentConfigError
    try:
        text = edit.ConfigText.read(path)
        doc = edit.load("toml", text.text, str(path)) if text.exists else {}
        sets: dict[str, Any] = {"models.default": value}
        if (doc.get("features") or {}).get("campaigns") is not False:
            sets["features.campaigns"] = False
        new = edit.edit("toml", text.text, sets=sets, where=str(path))
        if new != text.text:
            path.parent.mkdir(parents=True, exist_ok=True)
            text.write(new)
    except (OSError, edit.ConfigUnreadable) as exc:
        raise AgentConfigError(f"{exc}; it was left unchanged", zh=f"{chinese_of(exc) or exc}；保持原样") from exc



def agent() -> Agent:
    return grok_like(GROK_BUILD)
