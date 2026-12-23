"""Re-sending a streamed request whose reply failed in transport.

A reply that stops arriving (the idle bound of ``utils/streams/stream_idle.py``) or
whose connection drops before its final event says nothing about the request
itself, so the same request goes out again. This is the one place that does
it for every provider and every caller of ``stream()`` / ``stream_simple()``:
the conversation turn path, ``AgentSession`` and one-shot calls alike.

The whole request is sent again and the part already received is void, as
Codex CLI and Claude Code do for a stream that stalls: nothing of a failed
response enters the context, and no tool has run for it, because tools run
only after a response's final event. The ``retry`` event that announces the
new attempt carries ``restart=True`` when content had already been streamed,
so a consumer drops what it showed of the failed response.

The bound is the shared one. Each re-send reserves a transport recovery on
the invocation's ``RecoveryState`` (``utils/failures/recovery.py``) and is capped at
``OPENPROGRAM_PROVIDER_STREAM_RETRIES`` attempts for one request; a request
that gets through refunds its reservations. When the bound is spent the
failure is flagged ``transport_exhausted`` so no layer above retries it again.

Not re-sent here:

* a failure that is not transport (rate limit, auth, a bad request): the
  credential layer (``streaming/credential_failover.py``) and the failover
  chain own those. A server error or overload before any content is the
  credential layer's too. One that follows content is sent again here, at
  most ``SERVER_RETRIES`` times less the tries that layer already made, so
  a failing provider gets at most five requests;
* a request under a governed reservation (a Goal or a budgeted job), which
  is one attempt by contract (``budget.provider_retry_attempts``);
* a failure an adapter's own retry loop already spent its attempts on
  (Codex, Chat Completions): it arrives flagged ``transport_exhausted``.
  Those loops stop once content has streamed. Chat Completions then raises
  the failure unflagged and it is re-sent here. Codex keeps the part it
  received and ends the response as cut short, or, with partial recovery
  off, fails with an error it declares not retryable; neither is re-sent;
* anything after a stop.
"""
from __future__ import annotations

import logging
from typing import Any

from ..types import EventRetry
from ..failures.errors import ErrorReason, ExecInterrupt, taxonomy_fields

_log = logging.getLogger(__name__)



class Resend:
    """The re-send decisions of one request, attempt after attempt."""

    def __init__(self, model: Any, opts: Any, *, governed: bool, network_wait: bool = False) -> None:
        from ..streams.stream_retry import PROVIDER_STREAM_MAX_ATTEMPTS

        self._model = model
        self._opts = opts
        self._max_attempts = 1 if governed else max(1, PROVIDER_STREAM_MAX_ATTEMPTS)
        self._failed = 0
        self._server_retries = 0
        self._reserved = 0
        self._allow_network_wait = bool(network_wait)
        self._network_wait: dict[str, float] | None = None

    def _stopped(self) -> bool:
        signal = getattr(self._opts, "signal", None)
        return bool(signal is not None and callable(getattr(signal, "is_set", None)) and signal.is_set())

    def _server_attempt_left(self, exc: BaseException) -> bool:
        """Count one more attempt after a server error; ``False`` when they are spent."""
        from .credential_failover import SERVER_RETRIES

        self._server_retries += int(getattr(exc, "server_retries", 0) or 0)
        if self._server_retries >= SERVER_RETRIES:
            return False
        self._server_retries += 1
        return True

    def _exhausted(self, exc: BaseException) -> None:
        """Flag ``exc`` so no layer above spends another retry on it."""
        try:
            exc.transport_exhausted = True  # type: ignore[attr-defined]
            exc.transport_reserved = self._reserved  # type: ignore[attr-defined]
        except AttributeError:
            _log.debug("cannot mark %s transport-exhausted", type(exc).__name__)

    def plan(self, exc: BaseException, *, shown: bool) -> tuple[EventRetry, float] | None:
        """The retry notice and the wait before the next attempt, or ``None`` to fail with ``exc``.

        ``shown`` says whether this attempt had streamed any content.
        """
        from ..structured_output import StructuredOutputError
        from ..http_transport.deadline import expired, remaining
        from ..failures.recovery import current_recovery, reserve_recovery
        from ..streams.stream_retry import (
            is_network_unreachable,
            network_wait_allowed,
            network_wait_delay,
            network_wait_started,
            retry_after_beyond_cap,
            retry_error_text,
            stream_backoff_seconds,
        )

        if isinstance(exc, (ExecInterrupt, StructuredOutputError)) or self._stopped():
            return None
        if getattr(exc, "transport_exhausted", False):
            return None
        reason, retryable, retry_after = taxonomy_fields(exc)
        if not retryable or not (
            reason == ErrorReason.TRANSPORT.value
            or (shown and reason == ErrorReason.PROVIDER_INTERNAL.value and self._server_attempt_left(exc))
        ):
            return None
        state = current_recovery.get()
        if state is not None and state.phase == "cancelled":
            return None
        unreachable = is_network_unreachable(exc)
        if self._network_wait is not None and not unreachable:
            if state is not None and self._reserved:
                state.refund("transport", self._reserved)
            self._reserved = 0
            self._network_wait = None
            self._failed = 0
        reserved_here = False
        if self._network_wait is None:
            if self._failed + 1 >= self._max_attempts or not reserve_recovery("transport"):
                if (
                    not self._allow_network_wait
                    or not unreachable
                    or not network_wait_allowed(self._max_attempts)
                    or expired()
                    or network_wait_delay(network_wait_started(), 0) is None
                ):
                    if self._max_attempts > 1:
                        self._exhausted(exc)
                    return None
                self._network_wait = {"started": network_wait_started(), "probes": 0.0}
                _log.info("stream re-send: endpoint unreachable (%s); waiting for network", exc)
            else:
                self._reserved += 1
                reserved_here = True
        if self._network_wait is not None:
            sleep_s = network_wait_delay(self._network_wait["started"], int(self._network_wait["probes"]))
            if sleep_s is None:
                self._exhausted(exc)
                return None
            self._network_wait["probes"] += 1
            return EventRetry(
                attempt=int(self._network_wait["probes"]),
                max_attempts=None,
                reason="network_wait",
                delay_ms=round(sleep_s * 1000),
                error=retry_error_text(exc),
                restart=True if shown else None,
            ), sleep_s

        def _refund_unused() -> None:
            if reserved_here:
                self._reserved = max(0, self._reserved - 1)
                if state is not None:
                    state.refund("transport", 1)

        if expired() or retry_after_beyond_cap(retry_after):
            _refund_unused()
            self._exhausted(exc)
            return None
        wait_s = stream_backoff_seconds(self._failed, retry_after)
        left = remaining()
        if left is not None and left <= wait_s:
            _refund_unused()
            self._exhausted(exc)
            return None
        self._failed += 1
        if state is not None:
            state.started(provider=getattr(self._model, "provider", None), retry_reason="transport")
        _log.info(
            "%s stream re-send: attempt %s/%s after %.1fs — %s",
            getattr(self._model, "api", "?"), self._failed + 1, self._max_attempts, wait_s, exc,
        )
        return EventRetry(
            attempt=self._failed + 1, max_attempts=self._max_attempts, reason="transport",
            delay_ms=round(wait_s * 1000), error=retry_error_text(exc), restart=True if shown else None,
        ), wait_s

    async def wait(self, wait_s: float) -> None:
        """Sit out the backoff; a stop during it ends the request instead."""
        from ..streams.stream_retry import _sleep_unless_aborted

        await _sleep_unless_aborted(wait_s, self._stopped)

    def delivered(self) -> None:
        """The request got through: its re-sends are not charged to the invocation."""
        if self._reserved <= 0:
            return
        from ..failures.recovery import current_recovery

        state = current_recovery.get()
        if state is not None:
            state.refund("transport", self._reserved)
        self._reserved = 0


def reached_provider(exc: BaseException, *, answered: bool) -> bool:
    """Whether a failed attempt may have been billed.

    ``answered``: the attempt streamed content or reported tokens, so the
    provider accepted the request. An adapter's ``start`` event is no such
    sign: adapters emit it before they send anything. A reply that never
    said anything within the idle bound is counted too, as far as this side
    can tell. A refusal (a status error) or a connection that failed before
    any content is not.
    """
    if answered:
        return True
    seen = 0
    current: BaseException | None = exc
    while current is not None and seen < 4:
        name = type(current).__name__
        if name in ("StreamIdleTimeout", "StreamTotalTimeout") or "StreamIdleTimeout" in str(current):
            return True
        current = current.__cause__ or current.__context__
        seen += 1
    return False


__all__ = ["Resend", "reached_provider"]
