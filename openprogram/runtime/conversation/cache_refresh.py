"""Keeps a resting conversation's prompt cache while that is worth its price.

A provider keeps a plain prompt cache for five minutes after the start of the
request that last wrote or read it. The first message after a longer pause
writes the whole conversation to the cache again, at 12 to 50 times the price
of reading it. While a conversation rests, its last request is therefore sent
again shortly before the cache expires, with one token of output: that reads
the cache once, which keeps it five minutes more (Pi's ``cacheWarming: idle``,
Hermes Agent's keep-alive).

What it may cost is bounded per pause:

- a refresh is sent only when the provider declares how long it keeps a cache
  (``lifetime_seconds``) and the catalog has the model's cache prices;
- the user who comes back must save at least :data:`MIN_SAVED_USD` after all
  refreshes are paid;
- ``tuning.refreshes_for`` decides how many are sent from the pauses the user
  really took, never more than fit in thirty minutes and never as much as the
  expired cache would cost;
- a refresh that did not read the cache is the last one, and its model is left
  alone until the process restarts;
- a refresh that comes too late (the computer slept) is not sent;
- nor is one that would hide other values than the turn did (a value allowed for
  that turn alone, a changed choice): it is another request to the provider.

Only a conversation somebody types into is refreshed, not a sub-agent's, a
scheduled run or another turn nobody comes back to. With the one-hour cache
nothing is refreshed: it outlasts the thirty minutes.

The requests wait in one thread, which ends when none is left.
"""
from __future__ import annotations

import asyncio
import importlib
import logging
import threading
import time
from dataclasses import dataclass, field, replace
from typing import Any, Optional

from openprogram.host._platform import background_passes
from openprogram.runtime.context.compaction import fork
from openprogram.runtime.context.token_accounting import tuning
from openprogram.runtime.conversation import side_work

_log = logging.getLogger(__name__)

#: What a refreshed cache must save the user who comes back, in dollars.
MIN_SAVED_USD = 0.05
#: A refresh that gets no answer for this long is given up.
_ANSWER_S = 60.0
#: How long the user's pauses are read once for.
_HISTORY_S = 3600.0
#: The attribution a refresh takes over from the turn. Not its execution or
#: Goal: those have ended, and the refresh is none of their work.
_ATTRIBUTION = ("agent_id", "principal_id", "tenant_id", "org_id", "workspace_id", "project_id",
                "billing_mode", "cost_multiplier")


@dataclass(frozen=True)
class _Rest:
    """A resting conversation whose cache is kept."""

    session_id: str
    branch_id: Optional[str]
    anchor_id: str
    prompt: int  # tokens
    lifetime: float
    read: float  # what the prompt costs read from the cache, in dollars
    write: float  # and written to it
    refreshed_at: float  # the start of the request that last read the cache
    sent: int = 0
    usage: dict[str, Any] = field(default_factory=dict)
    hides: tuple[Any, ...] = ()  # which values the turn's requests hid (``redaction.hiding_rules``)

    @property
    def due(self) -> float:
        return self.refreshed_at + self.lifetime * tuning.REFRESH_EVERY_S / tuning.FIVE_MINUTES_S


_changed = threading.Condition()
_waiting: dict[tuple[str, str], _Rest] = {}
_thread: Optional[threading.Thread] = None
#: Models whose cache was gone although a refresh came in time.
_not_kept: set[str] = set()
_history: tuple[float, list[float]] = (0.0, [])


def _lifetime(source: fork.ForkSource) -> Optional[float]:
    """How long the cache of ``source`` is kept, or None when it is not one to refresh."""
    from openprogram.models.providers.settings.cache_spec import get_cache_spec, with_lifetime_setting
    from openprogram.models.providers.shared.simple_options import claude_supports_adaptive_thinking
    from openprogram.models.providers.types import is_reasoning_enabled

    model, options = source.model, source.sent
    lifetime = get_cache_spec(getattr(model, "provider", "") or "").get("lifetime_seconds")
    if not lifetime or options is None or source.model_key in _not_kept:
        return None
    if with_lifetime_setting(options.cache_retention) != "short" or options.response_format is not None:
        return None
    # A thinking budget needs more output than a refresh asks for, and a
    # request without it does not read the messages from the cache.
    if is_reasoning_enabled(options.reasoning) and not claude_supports_adaptive_thinking(model.id):
        return None
    return float(lifetime)


def _resting(source: fork.ForkSource, session_id: str, branch_id: Optional[str]) -> Optional[_Rest]:
    """The conversation that rests after ``source``, or None when keeping its
    cache cannot save enough."""
    from openprogram.models.providers.types import AssistantMessage

    messages = getattr(source.context, "messages", None) or []
    reply = messages[-1] if messages else None
    lifetime = _lifetime(source)
    if lifetime is None or not isinstance(reply, AssistantMessage):
        return None
    usage, cost = reply.usage, getattr(source.model, "cost", None)
    if cost is None or not cost.cache_read or not cost.cache_write or not usage.cache_read + usage.cache_write:
        return None
    prompt = usage.input + usage.cache_read + usage.cache_write
    rest = _Rest(
        session_id, branch_id, source.anchor_id, prompt, lifetime,
        read=prompt * cost.cache_read / 1_000_000, write=prompt * cost.cache_write / 1_000_000,
        refreshed_at=source.sent_at,
    )
    return rest if rest.write - 2 * rest.read >= MIN_SAVED_USD else None


def turn_ended(req: Any, anchor_id: Optional[str]) -> None:
    """The turn of the message ``anchor_id`` has ended: keep its conversation's
    cache while it rests. Never fails the turn."""
    try:
        _turn_ended(req, anchor_id)
    except Exception:  # noqa: BLE001 - the turn is done whatever becomes of its cache
        _log.debug("prompt cache of %s is not kept", getattr(req, "session_id", None), exc_info=True)


def _turn_ended(req: Any, anchor_id: Optional[str]) -> None:
    global _thread
    from openprogram.models.providers.request_hygiene.redaction import hiding_rules
    from openprogram.models.usage.context import current_usage_context
    from openprogram.models.usage.event import CALL_KIND_CHAT
    from openprogram.state.settings import setting_value

    if not anchor_id or not side_work.allowed():
        return
    if getattr(req, "background", False) or any(
        getattr(req, name, None) for name in ("spawn_caller", "scheduled_task", "automation")
    ):
        return
    source = fork.last_request(req.session_id, anchor_id)
    attributed = current_usage_context()
    if source is None or attributed.call_kind != CALL_KIND_CHAT:
        return
    rest = _resting(source, req.session_id, getattr(req, "branch_id", None))
    if rest is None or not setting_value("models.prompt_cache_refresh"):
        return
    rest = replace(rest, usage={name: getattr(attributed, name) for name in _ATTRIBUTION}, hides=hiding_rules())
    with _changed:
        _wait_for(rest)
        if _thread is None:
            _thread = threading.Thread(
                target=side_work.ends_with_worker(_run), name="openprogram-cache-refresh", daemon=True)
            _thread.start()


def _wait_for(rest: _Rest) -> None:
    """Hold ``rest`` until it is due; the lock is held."""
    _waiting[rest.session_id, rest.anchor_id] = rest
    _changed.notify_all()


def _run() -> None:
    global _thread
    try:
        while True:
            background_passes.rest()
            with _changed:
                rest = _next_due()
                if rest is None:
                    _thread = None
                    return
            background_passes.woke("interval")
            try:
                later = _refresh(rest)
            except Exception:  # noqa: BLE001 - the next message then writes the cache again
                _log.debug("prompt cache refresh of %s failed", rest.session_id, exc_info=True)
                continue
            if later is not None:
                with _changed:
                    # A turn that ended meanwhile rests under its own message.
                    _wait_for(later)
    finally:
        with _changed:
            if _thread is threading.current_thread():
                _thread = None


def _next_due() -> Optional[_Rest]:
    """Wait for the next conversation whose cache is to be read, and take it;
    None when none is left. The lock is held."""
    while _waiting:
        key, rest = min(_waiting.items(), key=lambda item: item[1].due)
        left = rest.due - time.time()
        if left <= 0:
            return _waiting.pop(key)
        _changed.wait(left)
    return None


def _refresh(rest: _Rest) -> Optional[_Rest]:
    """Read the cache of ``rest`` once; what to wait for next, None when that was the last."""
    from openprogram.state.settings import setting_value

    source = fork.last_request(rest.session_id, rest.anchor_id)
    now = time.time()
    if source is None or now >= rest.refreshed_at + rest.lifetime or not setting_value("models.prompt_cache_refresh"):
        return None
    # The model, the lifetime setting and the reasoning may have been ruled out since.
    if _lifetime(source) is None:
        return None
    if _hides_now(rest) != rest.hides:
        return None
    count = tuning.refreshes_for(_pauses(now), rest.read, rest.write)
    if rest.sent >= count or rest.write - (count + 1) * rest.read < MIN_SAVED_USD:
        return None
    reply = asyncio.run(_send(source, rest))
    if reply.stop_reason in ("error", "aborted"):
        _log.debug("prompt cache refresh of %s was refused: %s", rest.session_id, reply.error_message)
        return None
    if reply.usage.cache_read * 2 < rest.prompt:
        _not_kept.add(source.model_key)
        _log.info("%s did not keep its prompt cache; it is not refreshed again", source.model_key)
        return None
    from openprogram.models.listing import auto_model
    auto_model.cache_read(rest.session_id, rest.branch_id, source.model)
    fork.touch_cache(rest.session_id, rest.anchor_id, refreshed_at=now)
    return replace(rest, refreshed_at=now, sent=rest.sent + 1)


def _hides_now(rest: _Rest) -> tuple[Any, ...]:
    """The rules a refresh of ``rest`` sent now hides values by."""
    from openprogram.models.providers.request_hygiene.redaction import hiding_rules
    from openprogram.models.usage import usage_scope

    with usage_scope(session_id=rest.session_id):
        return hiding_rules()


async def _send(source: fork.ForkSource, rest: _Rest) -> Any:
    """Send the request of ``source`` again as it was, for one token of output."""
    from openprogram.models.usage import usage_scope
    from openprogram.models.usage.event import CALL_KIND_CACHE_REFRESH

    # It loads the token counter's library.
    bounded_summary = await asyncio.to_thread(
        importlib.import_module, "openprogram.runtime.context.compaction.bounded_summary")
    # The reply is remembered with its request; the request ended before it.
    context = source.context.model_copy(update={"messages": list(source.context.messages[:-1])})
    options = source.sent.model_copy(update={"max_tokens": 1, "idempotency_key": None})
    with usage_scope(call_kind=CALL_KIND_CACHE_REFRESH, session_id=rest.session_id, **rest.usage):
        return await bounded_summary.summary_reply(source.model, context, options, idle_s=_ANSWER_S)


def _pauses(now: float) -> list[float]:
    """The pauses the user took in conversations of the last thirty days."""
    global _history
    read_at, known = _history
    if now - read_at < _HISTORY_S:
        return known
    from openprogram.models.usage.event import CALL_KIND_CHAT
    from openprogram.models.usage.ledger import default_ledger

    rows = default_ledger.calls(since=now - 30 * 86400, call_kinds=(CALL_KIND_CHAT,))
    known = tuning.pauses(tuning.streams(tuning.calls_from(rows)), now)
    _history = (now, known)
    return known


__all__ = ["MIN_SAVED_USD", "turn_ended"]
