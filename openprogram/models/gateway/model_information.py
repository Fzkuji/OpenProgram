"""The gateway's model list, with what clients read about each model.

Ported from yetone/magpie ``internal/gateway/gateway.go`` ``modelObject``,
``toolsTold``, ``listModels``, ``model`` and ``info``, and ``claude_discovery.go`` (MIT License, Copyright
(c) yetone). Each model is listed with its window under the names clients
read it by (``context_window``, ``context_length``, ``max_input_tokens``),
its reply limit, whether it reasons and at which levels (as objects and as a
flat list, for Catwalk-schema clients), every kind of input it takes, and
that it takes tools (``tool_call``, ``supported_parameters``), which clients
such as Cline read before they offer a model their tools.

Some agents read a row their own way: Claude Code's Gateway
Model Discovery names a row by ``display_name``, DeepSeek Harness by
``name``, so theirs is the model's name with its provider's after it
(``conversion.label``) and one model of several providers reads apart;
Claude Code's discovery keeps only ids
that say claude or anthropic, so it is shown any other by the alias Claude
Desktop is (``anthropic/openprogram-<n>``), which every client may ask by.
The image, video, embedding and rerank models (``media.py``) are listed
beside the chat models when ``?kind=`` asks for them.

Each row carries its name as the agents' lists name it
(``openprogram_label``, magpie ``magpie_label``) and, when the catalog
knows it, its price in OpenRouter's shape (``pricing``: USD a token, as
decimal strings, magpie ``catalog.OpenRouterPricing``).
"""
from __future__ import annotations

import re
from typing import Any, Optional


def per_token(per_million: float) -> str:
    """A price of USD a million tokens as USD a token, a decimal written by
    moving the point, not dividing (magpie ``catalog.PerToken``): $0.3 is
    ``"0.0000003"``."""
    text = format(max(float(per_million), 0.0), "f").rstrip("0").rstrip(".") or "0"
    whole, _, frac = text.partition(".")
    whole = whole.rjust(7, "0")
    cut = len(whole) - 6
    whole, frac = whole[:cut].lstrip("0") or "0", (whole[cut:] + frac).rstrip("0")
    return f"{whole}.{frac}" if frac else whole


def pricing(price: Any) -> Optional[dict[str, str]]:
    """A model's price (``conversion.enabled_model_refs``' ``price``, USD a
    million tokens) as OpenRouter's ``pricing``, which OpenRouter-shaped
    clients read a cost from (magpie ``catalog.OpenRouterPricing``)."""
    if not isinstance(price, dict) or price.get("input") is None or price.get("output") is None:
        return None
    out = {"prompt": per_token(price["input"]), "completion": per_token(price["output"])}
    if float(price.get("cache_read") or 0) > 0:
        out["input_cache_read"] = per_token(price["cache_read"])
    if float(price.get("cache_write") or 0) > 0:
        out["input_cache_write"] = per_token(price["cache_write"])
    return out


def model_object(row: dict[str, Any]) -> dict[str, Any]:
    levels = _levels(row)
    reasoning = bool(row.get("reasoning") or levels)
    entry: dict[str, Any] = {
        "id": row["id"], "object": "model", "type": "model", "created": 0,
        "created_at": "2025-01-01T00:00:00Z", "owned_by": row.get("provider") or row["id"].split("/", 1)[0],
        "display_name": row.get("name") or row["id"], "reasoning": reasoning,
        "supported_reasoning_levels": [{"effort": level} for level in levels],
        "reasoning_levels": levels,
    }
    window = int(row.get("context_window") or 0)
    if window > 0:
        entry["context_window"] = entry["context_length"] = entry["max_input_tokens"] = window
    output = int(row.get("max_tokens") or 0)
    if output > 0:
        entry["max_output_tokens"] = min(output, window) if window else output
    entry["modalities"] = {"input": _inputs(row), "output": ["text"]}
    entry["tool_call"] = True
    entry["supported_parameters"] = ["tools", "tool_choice", *(["reasoning"] if reasoning else [])]
    return entry


def _levels(row: dict[str, Any]) -> list[str]:
    return [str(level) for level in row.get("thinking_levels") or [] if level and level != "off"]


def _inputs(row: dict[str, Any]) -> list[str]:
    """Every kind of input the model takes, audio, video and pdf too, not
    image alone (magpie ``Entry.Modalities``)."""
    inputs = [str(kind) for kind in row.get("input") or [] if kind] or ["text"]
    if row.get("vision") and "image" not in inputs:
        inputs.append("image")
    return inputs


#: The agent that names a row by ``name`` (DeepSeek Harness's model discovery).
NAME_NAMED = "dsh"
#: An id Claude Code's Gateway Model Discovery keeps (magpie ``claudeCodeKept``).
_CLAUDE_KEPT = re.compile(r"(?i)(claude|anthropic)")


def claude_code_discovers(headers: Any) -> bool:
    """Claude Code's Gateway Model Discovery asking for the list (magpie
    ``claudeCodeDiscovers``): the ``anthropic-version`` header it sends, and
    its User-Agent, ``claude-code/`` or ``claude-cli/`` as its turns say."""
    if not headers.get("anthropic-version"):
        return False
    ua = headers.get("user-agent") or ""
    return ua.startswith("claude-code/") or ua.startswith("claude-cli/")


def claude_code_listed(model_id: str) -> str:
    """The id Claude Code's discovery is shown a model by (magpie
    ``claudeCodeListed``): its own when it says claude or anthropic, else the
    alias Claude Desktop is shown it by, which no Claude model's id says."""
    if _CLAUDE_KEPT.search(model_id):
        return model_id
    from .desktop import ALIAS, alias_number
    return ALIAS + alias_number(model_id)


def models_list(agent: str = "", *, kinds: Optional[set[str]] = None,
                discovers: bool = False) -> dict[str, Any]:
    """The models, each as :func:`model_object` gives it, as ``agent`` reads
    them (magpie ``listModels``): the chat models unless ``kinds`` (from
    ``media.list_kinds``) leaves them out, and the image, video, embedding
    and rerank models it names. ``discovers``: the list is Claude Code's
    Gateway Model Discovery's (:func:`claude_code_discovers`)."""
    from .conversion import enabled_model_refs, label
    kinds = {"chat"} if kinds is None else kinds
    data = []
    for row in enabled_model_refs() if "chat" in kinds else []:
        entry = model_object(row)
        entry["openprogram_label"] = label(row)
        price = pricing(row.get("price"))
        if price:
            entry["pricing"] = price
        if discovers:
            entry["id"] = claude_code_listed(row["id"])
        if agent == NAME_NAMED:
            entry["name"] = label(row)
        if discovers:
            entry["display_name"] = label(row)
        data.append(entry)
    if kinds - {"chat"}:
        from .media import media_objects
        data.extend(media_objects(kinds))
    out: dict[str, Any] = {"object": "list", "data": data, "has_more": False}
    if data:
        out["first_id"], out["last_id"] = data[0]["id"], data[-1]["id"]
    return out


#: The /models format Antigravity's app reads as its remote model catalog
#: (its settings' ``models.listSource``), after magpie
#: ``gateway/antigravity_models.go`` (MIT License, Copyright (c) yetone).
ANTIGRAVITY_FORMAT = "antigravity"
#: The app's language server keeps the first 32 entries of a catalog and
#: skips the rest ("exceeded the maximum placeholder limit (32)").
ANTIGRAVITY_MENU_MAX = 32
#: The levels the app's picker gathers a model's variants by, weakest
#: first, each as a name ends ("Gemini 3.1 Pro (High)").
ANTIGRAVITY_LEVEL_NAMES = {"low": "Low", "medium": "Medium", "high": "High", "xhigh": "XHigh", "max": "Max"}


def antigravity_levels(efforts: list[str]) -> list[str]:
    """The levels of ``efforts`` the app's picker offers, weakest first: none
    unless two or more (one is no choice)."""
    lowered = {str(e).lower() for e in efforts or []}
    found = [level for level in ANTIGRAVITY_LEVEL_NAMES if level in lowered]
    return found if len(found) >= 2 else []


def _antigravity_own(rows: list[dict[str, Any]], start: str) -> tuple[int, list[str]]:
    for index, row in enumerate(rows):
        if start and row["id"] == start:
            return index, antigravity_levels(_levels(row))
    return -1, []


def antigravity_fit(rows: list[dict[str, Any]], start: str) -> list[tuple[int, list[str]]]:
    """Which of ``rows`` the app's catalog lists, and at which levels, after
    magpie ``antigravityFit``: the first 32 models, each once, and each
    model's levels while the entries they add still fit. ``start``, the
    model the app starts on, is listed at its levels whatever else fits, and
    takes the last place when it is past the others."""
    s, own = _antigravity_own(rows, start)
    extra = max(len(own) - 1, 0)
    picks: list[list[Any]] = [[k, []] for k in range(min(len(rows), ANTIGRAVITY_MENU_MAX - extra))]
    if picks and s >= len(picks):
        picks[-1][0] = s
    room = ANTIGRAVITY_MENU_MAX - len(picks) - extra
    for pick in picks:
        if pick[0] == s:
            pick[1] = own
            continue
        levels = antigravity_levels(_levels(rows[pick[0]]))
        if levels and len(levels) - 1 <= room:
            pick[1] = levels
            room -= len(levels) - 1
    return [(k, levels) for k, levels in picks]


def _antigravity_start() -> str:
    try:
        from .agents.antigravity import start_model
        from .conversion import asked_at
        return asked_at(start_model())[0]
    except Exception:  # noqa: BLE001 - no config readable: list order alone
        return ""


def antigravity_model(ref: str, effort: str = "") -> str:
    """The id Antigravity's app is started on for ``ref``, after magpie
    ``AntigravityModel``: ``ref`` at ``effort`` (the effort picked for it)
    when the catalog lists it once a level and has that one, else at the
    level its picker itself starts it on, medium or its weakest; ``ref`` as
    it is otherwise."""
    from .conversion import enabled_model_refs
    rows = list(enabled_model_refs())
    for index, levels in antigravity_fit(rows, ref):
        if rows[index]["id"] == ref and levels:
            if effort in levels:
                return f"{ref}:{effort}"
            return f"{ref}:{'medium' if 'medium' in levels else levels[0]}"
    return ref


def _antigravity_entry(row: dict[str, Any], model_id: str, name: str) -> dict[str, Any]:
    entry: dict[str, Any] = {"modelId": model_id, "displayName": name}
    window = int(row.get("context_window") or 0)
    if window > 0:
        entry["maxTokens"] = window
    output = int(row.get("max_tokens") or 0)
    if output > 0:
        entry["maxOutputTokens"] = min(output, window) if window else output
    if row.get("vision"):
        entry["supportsImages"] = True
    if row.get("reasoning") or _levels(row):
        entry["supportsThinking"] = True
    return entry


def antigravity_list(start: str = "") -> dict[str, Any]:
    """``{"list": [{modelId, displayName, maxTokens, …}]}`` as Antigravity's
    app (2.29) reads a remote catalog. Its gateway discovery reads a model's
    id alone and gives one it doesn't know a 200K window whatever the
    model's; this catalog is read first and takes a window per model. Its
    picker gathers the models whose names end "(Low)", "(Medium)", "(High)",
    "(XHigh)" or "(Max)" into one row with a menu of those levels, so a model
    with two or more of them is listed once a level, ``<id>:<level>`` named
    ``<name> (<Level>)``, and the gateway asks for the one picked at its
    level (``conversion.asked_at``). The app keeps 32 entries, so levels are
    listed only as far as they fit, the model it starts on (``start``, else
    the one its config names) first."""
    from .conversion import enabled_model_refs
    rows = list(enabled_model_refs())
    start = start or _antigravity_start()
    out = []
    for index, levels in antigravity_fit(rows, start):
        row = rows[index]
        name = row.get("name") or row["id"]
        if not levels:
            out.append(_antigravity_entry(row, row["id"], name))
        for level in levels:
            out.append(_antigravity_entry(row, f"{row['id']}:{level}", f"{name} ({ANTIGRAVITY_LEVEL_NAMES[level]})"))
    return {"list": out}


def find_model(model_id: str) -> Optional[dict[str, Any]]:
    """One listed model by id (a ``openprogram:`` prefix taken off), or ``None``."""
    from .conversion import REF_PREFIX, enabled_model_refs, unaliased
    wanted = model_id[len(REF_PREFIX):] if model_id.startswith(REF_PREFIX) else model_id
    wanted = unaliased(wanted) or wanted
    for row in enabled_model_refs():
        if row["id"] == wanted:
            return model_object(row)
    return None


def info() -> dict[str, Any]:
    """What ``GET /gateway/openai/v1`` answers: a client that lists a provider
    only when its base URL answers 2xx finds one here."""
    from .conversion import enabled_model_refs
    return {"name": "openprogram", "models": len(enabled_model_refs()), "apis": list(SERVED_APIS)}


#: The APIs the gateway serves, as ``/v1`` and an unknown path name them
#: (magpie ``info``, ``notFound``).
SERVED_APIS = ("/v1/chat/completions", "/v1/responses", "/v1/responses/compact", "/v1/messages",
               "/v1beta/models/{model}:generateContent", "/v1/images/generations", "/v1/images/edits",
               "/v1/videos", "/v1/openprogram/native/{provider}/{path}", "/v1/embeddings", "/v1/rerank",
               "/v1/decisions", "/v1/audio/transcriptions", "/v1/audio/translations", "/v1/audio/speech",
               "/v1/realtime", "/v1/systemone", "/v1/openprogram/quotas", "/v1/openprogram/quotas/history",
               "/v1/openprogram/accounts", "/v1/openprogram/usage", "/v1/openprogram/usage/requests",
               "/v1/openprogram/route", "/v1/openprogram/route-events", "/v1/openprogram/statusline",
               "/v1/openprogram/trace")
