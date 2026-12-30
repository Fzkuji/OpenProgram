"""
Simple stream options builder utilities.

Builds base StreamOptions from SimpleStreamOptions, clamps reasoning levels,
and adjusts max tokens for thinking budgets.

Mirrors simple-options.ts
"""

from __future__ import annotations

import inspect
import re
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from openprogram.models.providers.types import Model, SimpleStreamOptions, StreamOptions, ThinkingBudgets, ThinkingLevel

DEFAULT_THINKING_BUDGETS: "ThinkingBudgets" = {
    "minimal": 1024,
    "low": 2048,
    "medium": 8192,
    "high": 16384,
}

MIN_OUTPUT_TOKENS = 1024


def build_base_options(
    model: "Model",
    options: "SimpleStreamOptions | None" = None,
    api_key: str | None = None,
) -> "StreamOptions":
    """Build a StreamOptions dict from a Model and optional SimpleStreamOptions."""
    from openprogram.models.providers.types import StreamOptions
    return StreamOptions(
        temperature=options.temperature if options else None,
        max_tokens=(options.max_tokens if options and options.max_tokens else None) or model.max_tokens,
        signal=options.signal if options else None,
        api_key=api_key or (options.api_key if options else None),
        cache_retention=options.cache_retention if options else None,
        session_id=options.session_id if options else None,
        headers=options.headers if options else None,
        on_payload=options.on_payload if options else None,
        max_retry_delay_ms=options.max_retry_delay_ms if options else None,
        metadata=options.metadata if options else None,
        # Tool-pick policy and the built-in web_search switch must survive
        # this rebuild — they ride on SimpleStreamOptions and the codex /
        # responses request builder reads them via opts.get(...). Omitting
        # them silently dropped tool_choice="required" and web_search=True
        # (the latter left codex with no way to reach the internet, so
        # "search arXiv" prompts got refused).
        tool_choice=options.tool_choice if options else None,
        parallel_tool_calls=options.parallel_tool_calls if options else None,
        web_search=options.web_search if options else None,
        response_format=options.response_format if options else None,
        stop=options.stop if options else None,
        context_edits=options.context_edits if options else None,
        responses_compact=options.responses_compact if options else None,
        supports_idempotency_key=(options.supports_idempotency_key if options else False),
        idempotency_key=(options.idempotency_key if options else None),
        partial_recovery=(options.partial_recovery if options else None),
        partial_recovery_max_continuations=(options.partial_recovery_max_continuations if options else None),
        partial_recovery_min_chars=(options.partial_recovery_min_chars if options else None),
    )


def clamp_reasoning(effort: "ThinkingLevel | None") -> "ThinkingLevel | None":
    """Clamp 'xhigh' down to 'high' (not all providers support xhigh)."""
    return "high" if effort == "xhigh" else effort


def adjust_max_tokens_for_thinking(
    base_max_tokens: int,
    model_max_tokens: int,
    reasoning_level: "ThinkingLevel",
    custom_budgets: "ThinkingBudgets | None" = None,
) -> tuple[int, int]:
    """Return (max_tokens, thinking_budget) adjusted for a thinking level.

    Returns:
        Tuple of (max_tokens, thinking_budget).
    """
    budgets = {**DEFAULT_THINKING_BUDGETS, **(custom_budgets or {})}
    level = clamp_reasoning(reasoning_level) or "low"
    thinking_budget: int = budgets.get(level, budgets["low"])  # type: ignore[assignment]

    max_tokens = base_max_tokens or model_max_tokens
    if max_tokens > model_max_tokens or max_tokens <= thinking_budget:
        raise ValueError("Output token limit must exceed the thinking budget and fit model capacity")

    return max_tokens, thinking_budget


def fit_thinking_budget_and_max_tokens(
    max_tokens: int,
    model_max_tokens: int,
    budget: int,
    *,
    min_budget: int = 1024,
    min_output_headroom: int = 1024,
) -> tuple[int, int]:
    """Fit a thinking budget inside ``max_tokens`` without raising when limits shrink.

    The output limit was resolved to fit the context window and thinking is
    spent inside it, so the limit is never raised: a budget it cannot hold
    shrinks to leave ``min_output_headroom`` for the answer. Returns
    ``(max_tokens, effective_budget)`` where ``effective_budget == 0`` signals
    that thinking should be omitted because too little is left to think with.
    """
    eff_max = max(1, int(max_tokens or model_max_tokens or 4096))
    eff_budget = max(0, int(budget or 0))
    if eff_budget <= 0:
        return eff_max, 0
    headroom = max(256, int(min_output_headroom))
    if eff_max <= eff_budget:
        eff_budget = eff_max - headroom
    if eff_budget < int(min_budget):
        return eff_max, 0
    return eff_max, eff_budget


_CLAUDE_VERSION_RE = re.compile(
    r"(opus|sonnet|haiku|fable|mythos)-(\d+)(?:[.-](\d+))?",
    re.IGNORECASE,
)


def claude_version(model_id: str | None) -> tuple[int, int] | None:
    """``(major, minor)`` of a Claude model, or None for another model or one
    whose id names no version."""
    m = _CLAUDE_VERSION_RE.search(model_id or "")
    if m and int(m.group(2)) < 100:
        minor = int(m.group(3) or 0)
        return int(m.group(2)), minor if minor < 100 else 0  # else a release date
    m = re.search(r"claude-(\d)(?:[.-](\d))?-(?:opus|sonnet|haiku)", model_id or "", re.IGNORECASE)
    return (int(m.group(1)), int(m.group(2) or 0)) if m else None


def claude_supports_adaptive_thinking(model_id: str | None) -> bool:
    """Return True for Claude models using adaptive thinking + output effort.

    Covers Opus 4.6+, Sonnet 4.6+, and Claude 5.x+ (Fable, Mythos, Opus/Sonnet/Haiku 5+).
    Older 4.x models (Opus 4.5, Sonnet 4.5, Haiku 4.5) use ``budget_tokens``.
    """
    m = _CLAUDE_VERSION_RE.search(model_id or "")
    if not m:
        return False
    family = m.group(1).lower()
    major = int(m.group(2))
    minor = int(m.group(3) or 0)
    if major >= 5:
        return True
    if major == 4 and family in ("opus", "sonnet"):
        return minor >= 6
    return False


def claude_disabled_thinking_type(model_id: str | None) -> str | None:
    """Return the Messages API ``thinking.type`` value that turns thinking off, or None.

    Verified against Anthropic ``GET /v1/models/{id}`` ``capabilities.thinking.types``:
    - Haiku 4.5 / 5.x (<=5.5), Opus 4.6–4.8 & 5, Sonnet 4.6 & 5 accept ``"disabled"``.
    - Sonnet 5.5 rejects ``"disabled"`` and accepts ``"between_tools"`` instead.
    - Opus 5.5/5.6, Sonnet 5.6, and Fable 5.x accept neither (must omit or use
      ``adaptive`` with ``output_config.effort="low"``).
    """
    m = _CLAUDE_VERSION_RE.search(model_id or "")
    if not m:
        return None
    family = m.group(1).lower()
    major = int(m.group(2))
    minor = int(m.group(3) or 0)
    if minor > 99:  # release date suffix (e.g. claude-haiku-4-5-20251001)
        minor = 0
    if family == "haiku":
        if (major == 4 and minor >= 5) or (major == 5 and minor <= 5):
            return "disabled"
        return None
    if family == "sonnet":
        if (major == 4 and minor >= 6) or (major == 5 and minor == 0):
            return "disabled"
        if major == 5 and minor == 5:
            return "between_tools"
        return None
    if family == "opus":
        if (major == 4 and minor >= 6) or (major == 5 and minor == 0):
            return "disabled"
        return None
    return None


def claude_sampling_refused(model_id: str | None) -> bool:
    """Return True for Claude models whose API rejects ``temperature`` with HTTP 400."""
    m = _CLAUDE_VERSION_RE.search(model_id or "")
    if not m:
        return False
    family = m.group(1).lower()
    major = int(m.group(2))
    minor = int(m.group(3) or 0)
    if family in ("fable", "mythos"):
        return major >= 5
    if family == "opus":
        return (major == 4 and minor >= 7) or major >= 5
    if family == "sonnet":
        return major >= 5
    if family == "haiku":
        return major > 5 or (major == 5 and minor >= 5)
    return False


def claude_supports_threshold_compaction(model_id: str | None) -> bool:
    """Return True for Claude models that accept a ``compact_20260112`` edit.

    The Messages API list (platform.claude.com, "Compaction at a token
    threshold"): Opus and Sonnet 4.6+, Opus, Sonnet, Fable and Mythos 5.x,
    Haiku 5.5 and Mythos Preview. Every other model, Haiku 4.5 included,
    answers a request with the edit with HTTP 400, so an unlisted id is False.
    """
    if "claude-mythos-preview" in (model_id or "").lower():
        return True
    m = _CLAUDE_VERSION_RE.search(model_id or "")
    if not m:
        return False
    family, major, minor = m.group(1).lower(), int(m.group(2)), int(m.group(3) or 0)
    if minor > 99:  # a release date (``claude-opus-4-20250514``)
        minor = 0
    if major == 4:
        return family in ("opus", "sonnet") and minor >= 6
    return major == 5 and (family != "haiku" or minor >= 5)


def claude_supports_context_editing(model_id: str | None) -> bool:
    """Return True for Claude models that accept server-side context editing
    (``clear_tool_uses_20250919`` and ``clear_thinking_20251015`` via the
    ``context-management-2025-06-27`` beta).

    Covers Claude 4+ (Opus/Sonnet 4.0+, Haiku 4.5+, Fable/Mythos 4+/5+,
    Claude 5.x, and Mythos Preview). Claude 3.x and unlisted ids return False.
    """
    if "claude-mythos-preview" in (model_id or "").lower():
        return True
    m = _CLAUDE_VERSION_RE.search(model_id or "")
    if not m:
        return False
    family, major, minor = m.group(1).lower(), int(m.group(2)), int(m.group(3) or 0)
    if major >= 100:  # release date after a 3.x family name (e.g. ``claude-3-7-sonnet-20250219``)
        return False
    if minor > 99:  # a release date (``claude-opus-4-20250514``)
        minor = 0
    if major >= 5:
        return True
    if major == 4:
        if family == "haiku":
            return minor >= 5
        return family in ("opus", "sonnet", "fable", "mythos")
    return False


async def apply_on_payload(callback: Any, payload: Any, model: Any) -> Any:
    """Invoke a caller's ``on_payload`` hook safely across 1-arg and 2-arg signatures.

    ``StreamOptions.on_payload`` is documented as ``(payload, model) -> payload | None``
    (sync or async); legacy callers/tests sometimes pass a 1-arg ``(payload)``
    callback. Supports both without masking ``TypeError`` raised inside the hook.
    """
    if callback is None:
        return payload
    argc = 2
    try:
        sig = inspect.signature(callback)
        params = sig.parameters.values()
        has_varargs = any(p.kind is inspect.Parameter.VAR_POSITIONAL for p in params)
        if not has_varargs:
            pos = sum(
                1
                for p in params
                if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
            )
            argc = min(2, pos)
    except (ValueError, TypeError):
        argc = 2
    if argc >= 2:
        modified = callback(payload, model)
    elif argc == 1:
        modified = callback(payload)
    else:
        modified = callback()
    if inspect.isawaitable(modified):
        modified = await modified
    return modified if modified is not None else payload
