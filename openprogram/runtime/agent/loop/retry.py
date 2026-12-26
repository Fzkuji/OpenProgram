"""
Retry logic for agent errors.

Extracted from pi_coding_agent.core.agent_session into a standalone module
so Runtime or custom clients can use it without depending on AgentSession.
"""
from __future__ import annotations

import math
import random
from dataclasses import dataclass
from typing import Any, Callable

from openprogram.models.providers.failures.errors import parse_retry_after, read_failure
from openprogram.models.providers.failures.overflow import is_context_overflow

_MAX_RETRY_AFTER_MS = 300_000


@dataclass
class RetrySettings:
    """Auto-retry configuration."""
    enabled: bool = True
    max_retries: int = 3
    base_delay_ms: int = 2000
    max_delay_ms: int = 60_000
    jitter_ratio: float = 0.2


DEFAULT_RETRY_SETTINGS = RetrySettings()


def is_retryable_error(msg: Any, context_window: int = 0) -> bool:
    """True if this error response should trigger a retry.

    Context-overflow errors are *not* retryable — those should be handled by
    compaction instead.

    The verdict the provider layer read (``error_retryable``) decides. The
    message is read (``failures/errors.py`` ``read_failure``) only for an error
    that reached us without one.

    A ``stop_reason="error"`` with an *empty* ``error_message`` is also
    treated as retryable: a content-free error almost always means the
    provider stream dropped (connection reset, SSL EOF, gateway hiccup)
    before any structured error body arrived. Without this, such errors
    read as unknown, skip AgentSession's auto-retry entirely, and
    surface downstream as the opaque "Agent session failed".
    """
    if getattr(msg, "stop_reason", "") != "error":
        return False
    if context_window and is_context_overflow(msg, context_window):
        return False
    if getattr(msg, "error_transport_exhausted", False):
        return False
    verdict = getattr(msg, "error_retryable", None)
    if verdict is not None:
        return bool(verdict)
    err = getattr(msg, "error_message", "") or ""
    if not err.strip():
        return True
    return read_failure(RuntimeError(err)).retryable


def extract_retry_after_ms(msg: Any) -> int | None:
    """Return a bounded server-supplied ``Retry-After`` delay in ms, or ``None``."""
    for attr in ("error_retry_after_s", "retry_after_s"):
        raw = getattr(msg, attr, None)
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            val = float(raw)
            if math.isfinite(val) and val > 0:
                return min(_MAX_RETRY_AFTER_MS, int(round(val * 1000.0)))
    seconds = parse_retry_after(None, getattr(msg, "error_message", "") or "")
    return None if seconds is None else int(round(min(_MAX_RETRY_AFTER_MS, seconds * 1000.0)))


def compute_backoff_ms(attempt: int, base_delay_ms: int = 2000) -> int:
    """Exponential backoff delay: base * 2^(attempt-1).

    attempt=1 -> base, attempt=2 -> 2*base, attempt=3 -> 4*base, ...
    """
    if attempt < 1:
        return 0
    return base_delay_ms * (2 ** (attempt - 1))


def compute_retry_delay_ms(
    attempt: int,
    base_delay_ms: int = 2000,
    *,
    max_delay_ms: int = 60_000,
    retry_after_ms: int | None = None,
    jitter_ratio: float = 0.2,
    rng: Callable[[], float] | None = None,
) -> int:
    """Compute capped, symmetrically jittered retry delay honoring ``retry_after_ms``."""
    if attempt < 1:
        return 0
    cap = max(0, int(max_delay_ms))
    exp_ms = compute_backoff_ms(attempt, base_delay_ms)
    delay = min(cap, exp_ms) if cap > 0 else exp_ms
    ratio = min(0.5, max(0.0, float(jitter_ratio)))
    if ratio > 0.0 and delay > 0:
        sample = float(rng() if rng is not None else random.random())
        sample = min(1.0, max(0.0, sample))
        factor = 1.0 + (2.0 * sample - 1.0) * ratio
        delay = max(1, int(round(delay * factor)))
    if retry_after_ms is not None and retry_after_ms > 0:
        floor_ms = min(cap, int(retry_after_ms)) if cap > 0 else int(retry_after_ms)
        delay = max(delay, floor_ms)
    return min(cap, delay) if cap > 0 else delay
