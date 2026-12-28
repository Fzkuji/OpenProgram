"""Load and query per-provider thinking.json specs.

Each provider directory contains a ``thinking.json`` that declares how
its API handles reasoning/effort parameters. This module loads those
files once and exposes helpers the rest of the codebase uses:

  get_thinking_spec(provider_id)  → the parsed dict for one provider
  translate_reasoning(model, level) → the API-ready value
  derive_thinking_levels(model, provider_id) → list of UI picker levels
"""
from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Any, Optional

_PROVIDERS_DIR = Path(__file__).parent.parent / "adapters"


def provider_json_block(dir_name: str, key: str) -> Optional[dict[str, Any]]:
    """The ``key`` block of a provider directory's ``provider.json``, or None."""
    from openprogram.models.providers.catalog.plugin_directories import find
    base = find(dir_name) or _PROVIDERS_DIR / dir_name
    prov = base / "provider.json"
    if not prov.is_file():
        return None
    try:
        return json.loads(prov.read_text(encoding="utf-8")).get(key)
    except (OSError, json.JSONDecodeError):
        return None

# Fallback for providers without thinking.json — most OpenAI-compatible
# providers accept reasoning_effort as a pass-through string.
# Providers that share another provider's thinking config (same API).
_THINKING_ALIASES: dict[str, str] = {
    "openai": "openai-responses",
    "xai": "xai-subscription",
    "gemini-subscription": "google",
}

_OPENAI_COMPAT_FALLBACK: dict[str, Any] = {
    "wire_format": "effort_string",
    "effort_map": {
        "low": "low",
        "medium": "medium",
        "high": "high",
    },
    "default_effort": "medium",
    "_fallback": True,
}


#: ``wire_format`` of a provider whose models always reason and decide how much
#: themselves (MiniMax): whatever is sent changes nothing, so nothing is sent
#: and the picker offers no levels, even where a model row stored some.
THINKS_ON_ITS_OWN = "always"


@lru_cache(maxsize=None)
def get_thinking_spec(provider_id: str) -> dict[str, Any]:
    """Load thinking.json for a provider.

    If no thinking.json exists, returns a generic OpenAI-compatible
    fallback (low/medium/high effort_string) so that community providers
    (groq, mistral, openrouter, etc.) work without hand-written configs.

    A missing / empty provider_id (e.g. the current provider couldn't be
    resolved because credentials expired) returns the same fallback
    rather than raising — agent_settings stays a 200 with a usable
    config instead of 500ing the whole panel.
    """
    if not provider_id:
        return _OPENAI_COMPAT_FALLBACK
    resolved = _THINKING_ALIASES.get(provider_id, provider_id)
    for dir_name in (resolved, resolved.replace("-", "_")):
        spec = provider_json_block(dir_name, "thinking")
        if spec is not None:
            return spec
    # A token-plan provider (``minimax-cn-coding-plan``) has no directory of
    # its own and speaks its region sibling's wire, as its endpoints do
    # (catalog.metadata.resolved_endpoints).
    if resolved.endswith("-coding-plan"):
        return get_thinking_spec(resolved[: -len("-coding-plan")])
    return _OPENAI_COMPAT_FALLBACK


def thinks_on_its_own(provider_id: str) -> bool:
    """Whether the provider's models reason by themselves, with no effort to choose."""
    return get_thinking_spec(provider_id).get("wire_format") == THINKS_ON_ITS_OWN


_GEMINI_3_FLASH_LEVELS = ("minimal", "low", "medium", "high")
_GEMINI_3_PRO_LEVELS = ("low", "high")


def _resolve_thinking_spec(provider_id: str, api: str | None = None) -> dict[str, Any]:
    """Resolve a provider's thinking spec, falling back to its API spec when generic."""
    spec = get_thinking_spec(provider_id)
    if spec.get("_fallback") and api:
        api_spec = get_thinking_spec(api)
        if not api_spec.get("_fallback"):
            return api_spec
    return spec


def _has_explicit_empty_map(spec: dict[str, Any], model_id: str) -> bool:
    """Whether the spec or model override explicitly disables effort control."""
    if spec.get("_fallback"):
        return False
    override = (spec.get("model_overrides") or {}).get(model_id)
    if override:
        emap = override.get("effort_map", override.get("budget_map"))
        if emap is not None:
            return len(emap) == 0
    if spec.get("wire_format") in ("none", THINKS_ON_ITS_OWN):
        return True
    emap = spec.get("effort_map", spec.get("budget_map"))
    return emap is not None and len(emap) == 0


def _nearest_effort_key(available: list[str], level: str) -> str | None:
    """Pick the nearest level in ``available`` (next stronger, else next weaker)."""
    if not available:
        return None
    if level in available:
        return level
    if level in _LEVEL_LADDER:
        at = _LEVEL_LADDER.index(level)
        for candidate in (*_LEVEL_LADDER[at + 1:], *reversed(_LEVEL_LADDER[:at])):
            if candidate in available:
                return candidate
    return None


def _is_gemini_3(provider_id: str, model_id: str) -> bool:
    return (provider_id or "").strip().lower() in {
        "google",
        "gemini",
        "google-vertex",
        "gemini-subscription",
        "google-gemini-cli",
    } and "gemini-3" in (model_id or "").strip().lower()


def _translate_gemini_3_level(model_id: str, level: str) -> str:
    norm = (level or "medium").strip().lower()
    if "-pro" in (model_id or "").strip().lower():
        return "low" if norm in {"minimal", "low"} else "high"
    return {
        "minimal": "minimal",
        "low": "low",
        "medium": "medium",
        "high": "high",
        "xhigh": "high",
        "max": "high",
        "ultra": "high",
        "persistent": "high",
    }.get(norm, "medium")


def translate_reasoning(
    provider_id: str,
    model_id: str,
    level: str,
    api: str | None = None,
) -> Any:
    """Translate a framework ThinkingLevel to the provider's API value.

    Returns a string (effort_string) or int (budget_tokens), or None
    if the provider has no thinking support.
    """
    if _is_gemini_3(provider_id, model_id):
        if level in ("off", "none"):
            return None
        return _translate_gemini_3_level(model_id, level)

    spec = _resolve_thinking_spec(provider_id, api)
    wire = spec.get("wire_format")
    if not wire or wire in ("none", THINKS_ON_ITS_OWN):
        return None

    # ``off`` is never a strength: it has a wire value only where the
    # provider declares one (OpenAI Responses sends ``effort: "none"``);
    # everywhere else it means "send no reasoning field".
    if level in ("off", "none"):
        return _off_value(spec, model_id)

    # Check model-level override first
    override = spec.get("model_overrides", {}).get(model_id)
    if override:
        emap = override.get("effort_map", override.get("budget_map"))
        if emap is not None:
            if not emap:
                return None
            if level in emap:
                return emap[level]
            # Preserve provider-level aliases such as Anthropic's
            # ``minimal -> low`` when a model override narrows the picker.
            provider_value = spec.get("effort_map", {}).get(level)
            if provider_value in emap.values():
                return provider_value
            nearest = _nearest_effort_key([k for k in emap if k != "off"], level)
            if nearest is not None:
                return emap[nearest]
            default = override.get("default_effort", spec.get("default_effort"))
            if default in emap:
                return emap[default]
            return next(iter(emap.values()))

    if wire == "effort_string":
        emap = spec.get("effort_map", {})
        if level in emap:
            return emap[level]
        nearest = _nearest_effort_key([k for k in emap if k != "off"], level)
        if nearest is not None:
            return emap[nearest]
        return emap.get(spec.get("default_effort", "medium"), spec.get("default_effort", "medium"))

    if wire == "budget_tokens":
        bmap = spec.get("budget_map", {})
        if level in bmap:
            return bmap[level]
        nearest = _nearest_effort_key([k for k in bmap if k != "off"], level)
        if nearest is not None:
            return bmap[nearest]
        return 8192

    return None


def _off_value(spec: dict[str, Any], model_id: str) -> Any:
    """The wire value for "thinking off", or None to send nothing.

    A model override's own ``"off"`` key (``null`` for models that reject
    ``none``) wins over its ``effort_map["off"]``, which wins over the
    provider's ``effort_map["off"]``.
    """
    override = spec.get("model_overrides", {}).get(model_id) or {}
    if "off" in override:
        return override["off"]
    emap = override.get("effort_map")
    if isinstance(emap, dict) and "off" in emap:
        return emap["off"]
    return (spec.get("effort_map") or {}).get("off")


def off_wire_value(provider_id: str, model_id: str, api: str | None = None) -> Any:
    """What a model sends when its thinking is turned off, or None.

    A provider without a thinking spec of its own (``openai`` falls back
    to the generic map) reads the spec of the API it speaks, so
    ``openai/gpt-5.x`` over ``openai-responses`` sends ``effort: "none"``.
    """
    spec = _resolve_thinking_spec(provider_id, api)
    wire = spec.get("wire_format")
    if not wire or wire in ("none", THINKS_ON_ITS_OWN):
        return None
    return _off_value(spec, model_id)


#: Canonical reasoning effort ladder from weakest to strongest (defined in
#: ``models.auth.held_accounts`` so auth never imports providers).
from openprogram.models.auth.held_accounts import EFFORT_RANK
#: Effort levels from least to most (excluding ``"none"``), for finding the nearest one a model has.
_LEVEL_LADDER = EFFORT_RANK[1:]


def normalize_reasoning_level(model: Any, level: str | None) -> str | None:
    """Keep an effort inside the selected model's advertised contract.

    A level the model lacks becomes the nearest one it has: the next
    stronger, else the next weaker (Pi's ``clampThinkingLevel``), so
    ``minimal`` on a model that starts at ``low`` sends ``low``, not the
    model's default. A name outside the ladder takes the model's default.
    """
    if not level:
        return None
    levels = list(getattr(model, "thinking_levels", None) or [])
    if not levels:
        return None
    if level in levels:
        return level
    if level in _LEVEL_LADDER:
        at = _LEVEL_LADDER.index(level)
        for candidate in (*_LEVEL_LADDER[at + 1:], *reversed(_LEVEL_LADDER[:at])):
            if candidate in levels:
                return candidate
    default = getattr(model, "default_thinking_level", None)
    return default if default in levels else levels[0]


def get_model_variant(provider_id: str, model_id: str, api: str | None = None) -> Optional[str]:
    """Return the thinking_variant for a model, or None."""
    spec = _resolve_thinking_spec(provider_id, api)
    override = spec.get("model_overrides", {}).get(model_id)
    return override.get("variant") if override else None


def derive_thinking_levels(
    provider_id: str,
    model_id: str,
    reasoning: bool,
    api: str | None = None,
) -> list[str]:
    """Derive the UI picker levels for a model from its provider's thinking.json.

    Returns the list of framework ThinkingLevel strings the model supports.
    Empty list means no thinking (UI hides the picker).
    """
    if not reasoning:
        return []

    if _is_gemini_3(provider_id, model_id):
        return list(_GEMINI_3_PRO_LEVELS if "-pro" in (model_id or "").lower() else _GEMINI_3_FLASH_LEVELS)

    spec = _resolve_thinking_spec(provider_id, api)
    wire = spec.get("wire_format")
    if not wire or wire in ("none", THINKS_ON_ITS_OWN):
        return []

    # Model override narrows the levels (empty map = no effort control)
    override = spec.get("model_overrides", {}).get(model_id)
    if override:
        emap = override.get("effort_map", override.get("budget_map"))
        if emap is not None:
            return [k for k in emap if k != "off"]

    # Provider-level map. ``off`` is how "no thinking" is sent, not a
    # picker level (the picker adds its own Off row).
    emap = spec.get("effort_map") or spec.get("budget_map")
    return [k for k in emap if k != "off"] if emap else []


def get_default_effort(
    provider_id: str,
    model_id: str | None = None,
    api: str | None = None,
) -> Optional[str]:
    """Return the provider's default effort level, or None."""
    if model_id and _is_gemini_3(provider_id, model_id) and "-pro" in model_id.lower():
        return "high"
    spec = _resolve_thinking_spec(provider_id, api)
    default = spec.get("default_effort")
    if model_id and default is not None and not _is_gemini_3(provider_id, model_id):
        override = (spec.get("model_overrides") or {}).get(model_id)
        if override:
            if override.get("default_effort"):
                default = override["default_effort"]
            emap = override.get("effort_map", override.get("budget_map"))
            if emap is not None:
                levels = [k for k in emap if k != "off"]
                if levels and default not in levels:
                    return _nearest_effort_key(levels, default) or levels[0]
    return default


def invalidate_cache() -> None:
    """Clear the cached specs (for tests or hot reload)."""
    get_thinking_spec.cache_clear()


def supports_minimal_effort(model_id: str) -> bool:
    """Whether a model accepts the ``minimal`` reasoning-effort level."""
    return "gpt-5.5" not in model_id


def derive_thinking_fields(
    provider_id: str,
    model_id: str,
    reasoning: bool,
    supports_xhigh: bool = False,
    api: str | None = None,
) -> tuple[list[str], str | None, str | None]:
    """Compute (thinking_levels, default_thinking_level, thinking_variant).

    Primary source: thinking.json via the spec helpers above. Falls back to
    the old hardcoded logic only if thinking.json yields nothing (and does
    not explicitly declare an empty map or ``wire_format: "none"``).
    """
    if thinks_on_its_own(provider_id):
        return [], None, None
    if not reasoning:
        return [], None, None
    spec = _resolve_thinking_spec(provider_id, api)
    levels = derive_thinking_levels(provider_id, model_id, reasoning, api=api)
    if levels:
        default = get_default_effort(provider_id, model_id=model_id, api=api)
        if default is not None and default not in levels:
            default = _nearest_effort_key(levels, default) or levels[0]
        return levels, default, get_model_variant(provider_id, model_id, api=api)

    if not _is_gemini_3(provider_id, model_id) and _has_explicit_empty_map(spec, model_id):
        return [], None, None

    # Fallback: old logic for providers without thinking.json
    minimal = ["minimal"] if supports_minimal_effort(model_id) else []
    if supports_xhigh:
        levels = minimal + ["low", "medium", "high", "xhigh", "max"]
    else:
        levels = minimal + ["low", "medium", "high", "max"]

    default = "xhigh" if "xhigh" in levels else (
        "medium" if "medium" in levels else levels[len(levels) // 2]
    )
    return levels, default, None


def apply_thinking_fields(models: dict) -> None:
    """Fill thinking_levels / default_thinking_level / thinking_variant on each
    Model in `models`. Called once at module load (see models.py).

    Respects existing thinking_levels: if a model already declared exact
    levels (e.g. DeepSeek only 4), don't overwrite them with auto-generated
    defaults. A provider that thinks on its own clears them: rows saved before
    it said so still carry the levels it was once given.
    """
    from ..catalog.models import supports_xhigh

    for key, model in list(models.items()):
        if thinks_on_its_own(model.provider or ""):
            if getattr(model, "thinking_levels", None) or getattr(model, "default_thinking_level", None):
                models[key] = model.model_copy(update={
                    "thinking_levels": [], "default_thinking_level": None, "thinking_variant": None,
                })
            continue
        if getattr(model, "thinking_levels", None):
            continue  # already declared exact levels
        levels, default, variant = derive_thinking_fields(
            model.provider, model.id, model.reasoning, supports_xhigh(model),
            api=getattr(model, "api", None),
        )
        models[key] = model.model_copy(update={
            "thinking_levels": levels,
            "default_thinking_level": default,
            "thinking_variant": variant,
        })
