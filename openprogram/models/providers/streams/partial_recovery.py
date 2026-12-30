"""Opt-in mid-stream partial-output continuation recovery for streaming adapters.

When explicitly enabled (``OPENPROGRAM_PARTIAL_RECOVERY=1`` or
``options["partial_recovery"] = True`` — **default OFF** so existing stream
retry contracts stay 100% intact), adapters that lose a stream mid-response
after already emitting substantial text (and before any tool call has started)
can cleanly resume from the accumulated partial text with:

* bounded maximum continuations (default 2, configurable 1..5),
* zero duplicate ``EventStart`` emissions,
* refusal to continue on permanent failures (auth/invalid/context/policy/4xx)
  or user cancellation, and
* exact token & cost usage accumulation across the interrupted and resumed
  requests.
"""
from __future__ import annotations

import asyncio
import os
from typing import Any

from ..failures.errors import ErrorReason, ExecInterrupt, StreamAborted, classify_error
from ..types import Usage

PARTIAL_RECOVERY_ENV = "OPENPROGRAM_PARTIAL_RECOVERY"
MAX_CONTINUATIONS_ENV = "OPENPROGRAM_PARTIAL_RECOVERY_MAX_CONTINUATIONS"
MIN_PARTIAL_CHARS_ENV = "OPENPROGRAM_PARTIAL_RECOVERY_MIN_CHARS"

DEFAULT_MAX_CONTINUATIONS = 2
MAX_ALLOWED_CONTINUATIONS = 5
DEFAULT_MIN_PARTIAL_CHARS = 8

CONTINUATION_USER_PROMPT = (
    "Your previous response was interrupted mid-stream. "
    "Continue directly from the exact point where you stopped without repeating any text you already wrote."
)

_TRUTHY = frozenset({"1", "true", "yes", "on"})
_FALSY = frozenset({"0", "false", "no", "off", ""})
_PERMANENT_REASONS = frozenset({
    ErrorReason.AUTHENTICATION,
    ErrorReason.AUTHORIZATION,
    ErrorReason.INVALID_REQUEST,
    ErrorReason.CONTEXT_LENGTH,
    ErrorReason.CONTENT_POLICY,
    ErrorReason.RATE_LIMIT,
})
_TOOL_BLOCK_TYPES = frozenset({"toolCall", "tool_use", "serverToolUse", "server_tool_use"})


def _get_opt(opts: Any, key: str) -> Any:
    if opts is None:
        return None
    if isinstance(opts, dict):
        return opts.get(key)
    getter = getattr(opts, "get", None)
    if callable(getter):
        return getter(key)
    return getattr(opts, key, None)


def partial_recovery_enabled(opts: Any = None) -> bool:
    """Return True only when explicitly opted in via ``opts`` or env (default False)."""
    explicit = _get_opt(opts, "partial_recovery")
    if explicit is not None:
        if isinstance(explicit, bool):
            return explicit
        norm = str(explicit).strip().lower()
        if norm in _TRUTHY:
            return True
        if norm in _FALSY:
            return False
    return os.environ.get(PARTIAL_RECOVERY_ENV, "").strip().lower() in _TRUTHY


def max_continuations(opts: Any = None) -> int:
    """Bounded maximum continuation requests per turn (default 2, range 1..5)."""
    raw = _get_opt(opts, "partial_recovery_max_continuations")
    if raw is None:
        raw = os.environ.get(MAX_CONTINUATIONS_ENV, "").strip() or None
    if raw is not None:
        try:
            val = int(raw)
            if val >= 1:
                return min(val, MAX_ALLOWED_CONTINUATIONS)
            return 0
        except (TypeError, ValueError):
            pass
    return DEFAULT_MAX_CONTINUATIONS


def min_partial_chars(opts: Any = None) -> int:
    """Minimum stripped partial text characters required before continuing."""
    raw = _get_opt(opts, "partial_recovery_min_chars")
    if raw is None:
        raw = os.environ.get(MIN_PARTIAL_CHARS_ENV, "").strip() or None
    if raw is not None:
        try:
            val = int(raw)
            if val >= 1:
                return min(val, 10_000)
        except (TypeError, ValueError):
            pass
    return DEFAULT_MIN_PARTIAL_CHARS


def is_recoverable_partial_failure(exc: BaseException) -> bool:
    """True when ``exc`` is a mid-stream transport disconnect/truncation safe to continue from.

    Explicitly excludes:
    * caller cancellations / interrupts,
    * provider-reported HTTP/stream errors (``ReportedStreamError`` or any
      exception carrying an HTTP ``status_code`` / ``http_status`` — 4xx are
      permanent refusals, 429 belongs to credential failover, and 5xx/529
      belong to ``streaming/resend.py`` so retries never multiply across layers),
    * non-transient classified reasons (auth, invalid request, context length,
      content policy, rate limit).
    """
    from .stream_retry import ReportedStreamError

    if isinstance(exc, (ExecInterrupt, StreamAborted, ReportedStreamError, asyncio.CancelledError, KeyboardInterrupt)):
        return False
    status = getattr(exc, "http_status", None)
    if status is None:
        status = getattr(exc, "status_code", None)
    if isinstance(status, int) and status >= 400:
        return False
    if isinstance(exc, Exception):
        reason, _retryable = classify_error(exc)
        if reason in _PERMANENT_REASONS:
            return False
    return True


def extract_continuable_text(
    content_blocks: list[Any],
    *,
    min_chars: int = DEFAULT_MIN_PARTIAL_CHARS,
) -> str | None:
    """Return accumulated partial text iff safe to continue, else ``None``.

    Returns ``None`` if any tool call or server tool use has started, or if
    the accumulated non-whitespace text is shorter than ``min_chars``.
    """
    parts: list[str] = []
    for block in content_blocks:
        if isinstance(block, dict):
            btype = block.get("type")
            if btype in _TOOL_BLOCK_TYPES:
                return None
            if btype == "text":
                txt = block.get("text")
                if isinstance(txt, str) and txt:
                    parts.append(txt)
        else:
            btype = getattr(block, "type", None)
            if btype in _TOOL_BLOCK_TYPES:
                return None
            if btype == "text":
                txt = getattr(block, "text", None)
                if isinstance(txt, str) and txt:
                    parts.append(txt)
    if not parts:
        return None
    joined = "".join(parts)
    if len(joined.strip()) < min_chars:
        return None
    return joined


def accumulate_usage(total: Usage, part: Usage) -> Usage:
    """Sum token usage across an interrupted stream and its continuation(s)."""
    inp = (total.input or 0) + (part.input or 0)
    out = (total.output or 0) + (part.output or 0)
    cr = (total.cache_read or 0) + (part.cache_read or 0)
    cw = (total.cache_write or 0) + (part.cache_write or 0)
    tot_a = total.total_tokens or ((total.input or 0) + (total.output or 0) + (total.cache_read or 0) + (total.cache_write or 0))
    tot_b = part.total_tokens or ((part.input or 0) + (part.output or 0) + (part.cache_read or 0) + (part.cache_write or 0))
    tot = max(tot_a + tot_b, inp + out + cr + cw)

    provider_cost: float | None = None
    if total.provider_cost_usd is not None and part.provider_cost_usd is not None:
        provider_cost = total.provider_cost_usd + part.provider_cost_usd
    elif part.provider_cost_usd is not None and tot_a == 0:
        provider_cost = part.provider_cost_usd
    elif total.provider_cost_usd is not None and tot_b == 0:
        provider_cost = total.provider_cost_usd

    return Usage(
        input=inp,
        output=out,
        cache_read=cr,
        cache_write=cw,
        total_tokens=tot,
        tokens_reported=bool(total.tokens_reported or part.tokens_reported),
        provider_cost_usd=provider_cost,
        requested_service_tier=part.requested_service_tier or total.requested_service_tier,
        service_tier=part.service_tier or total.service_tier,
    )


def merge_adjacent_text_blocks(blocks: list[Any]) -> list[Any]:
    """Merge consecutive ``TextContent`` blocks created across continuations."""
    merged: list[Any] = []
    for block in blocks:
        if (
            merged
            and getattr(merged[-1], "type", None) == "text"
            and getattr(block, "type", None) == "text"
            and hasattr(merged[-1], "model_copy")
        ):
            prev = merged[-1]
            updates: dict[str, Any] = {"text": (prev.text or "") + (block.text or "")}
            prev_cits = getattr(prev, "citations", None)
            next_cits = getattr(block, "citations", None)
            if prev_cits or next_cits:
                updates["citations"] = [*(prev_cits or []), *(next_cits or [])]
            merged[-1] = prev.model_copy(update=updates)
        else:
            merged.append(block)
    return merged


__all__ = [
    "CONTINUATION_USER_PROMPT",
    "DEFAULT_MAX_CONTINUATIONS",
    "DEFAULT_MIN_PARTIAL_CHARS",
    "MAX_ALLOWED_CONTINUATIONS",
    "MAX_CONTINUATIONS_ENV",
    "MIN_PARTIAL_CHARS_ENV",
    "PARTIAL_RECOVERY_ENV",
    "accumulate_usage",
    "extract_continuable_text",
    "is_recoverable_partial_failure",
    "max_continuations",
    "merge_adjacent_text_blocks",
    "min_partial_chars",
    "partial_recovery_enabled",
]
