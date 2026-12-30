"""
Unified streaming functions — mirrors packages/ai/src/stream.ts

Provides stream(), complete(), stream_simple(), complete_simple().
"""
from __future__ import annotations

import asyncio
from contextlib import aclosing, contextmanager
from contextvars import ContextVar
import inspect
import time
from typing import AsyncGenerator, Awaitable, Callable

from ..catalog.api_registry import get_api_provider
from ..catalog import remote_port
from .budget import (
    BudgetedRequest,
    evaluate_stream_budget_action,
    has_active_budget_controls,
)
from ..failures import request_repair
from .first_token import FirstToken
from .resend import Resend, reached_provider
from ..failures.errors import ExecInterrupt
from ..streams.event_stream import close_stream
from ..streams.progress import StreamProgress, event_field
from ..streams.stream_retry import check_dispatch
from ..streams.stream_idle import bounds_own_stream_idle, event_idle_timeout_s, idle_bounded
from ..usage_port import begin_request, check_request, settle_check
from ..recording.capture import RequestSlot, bind_slot
from ..shared.refused_images import without_refused_images
from ..types import (
    AssistantMessage,
    AssistantMessageEvent,
    Context,
    EventError,
    EventRetry,
    EventStart,
    Model,
    SimpleStreamOptions,
    StreamOptions,
    TextContent,
    ThinkingContent,
)
import logging

_log = logging.getLogger(__name__)


@contextmanager
def _job_operation_deadline():
    """Bind one provider request to the claimed job's remaining time."""
    from openprogram.state.facts.execution import current_job_operation_timeout, record_current_job_activity
    from openprogram.models.providers.http_transport.deadline import (
        get_deadline,
        reset_deadline,
        set_deadline,
    )

    timeout = current_job_operation_timeout(None, preemptibility="async")
    deadline = None if timeout is None else time.monotonic() + timeout
    outer = get_deadline()
    if outer is not None and (deadline is None or outer < deadline):
        deadline = outer
    token = set_deadline(deadline) if deadline is not None else None
    record_current_job_activity("operation_start")
    try:
        yield record_current_job_activity
    finally:
        if token is not None:
            reset_deadline(token)


async def _routed_stream_simple(
    model: Model,
    context: Context,
    options: SimpleStreamOptions | None = None,
) -> AsyncGenerator[AssistantMessageEvent, None]:
    from .routing import routed
    async with aclosing(routed(model, lambda way, keys: _stream_simple_on(
            way, context, _following(options, keys, SimpleStreamOptions)))) as events:
        async for event in events:
            yield event


_BUDGET_EVALUATED: ContextVar[bool] = ContextVar("_stream_budget_evaluated", default=False)


def _apply_budget_action_to_request(
    model: Model,
    options: SimpleStreamOptions | None,
    budget_action: dict | None,
) -> tuple[Model, SimpleStreamOptions | None]:
    """Apply a soft-budget model downgrade and clear stale provider credentials."""
    if budget_action is None:
        return model, options
    new_model = budget_action["model"]
    if (
        options is not None
        and getattr(new_model, "provider", None) != getattr(model, "provider", None)
        and hasattr(options, "model_copy")
    ):
        clear_fields = {
            field: None
            for field in ("api_key", "credential", "only_credentials")
            if getattr(options, field, None) is not None
        }
        if clear_fields:
            options = options.model_copy(update=clear_fields)
    return new_model, options


async def stream_simple(
    model: Model,
    context: Context,
    options: SimpleStreamOptions | None = None,
) -> AsyncGenerator[AssistantMessageEvent, None]:
    """
    Stream a response with unified reasoning options.
    Automatically resolves API key from environment if not provided.
    Mirrors streamSimple() from TypeScript.
    """
    from .native_bandit import bandit_stream_simple, should_use_bandit_routing

    budget_action = None
    if has_active_budget_controls(options):
        budget_action = await asyncio.to_thread(evaluate_stream_budget_action, model, options)
        model, options = _apply_budget_action_to_request(model, options, budget_action)

    if should_use_bandit_routing(model, options):
        source = bandit_stream_simple(model, context, options, deliver_fn=_routed_stream_simple)
    else:
        source = _routed_stream_simple(model, context, options)

    started_emitted = False
    if budget_action is not None and budget_action.get("notice_reason"):
        started_emitted = True
        yield EventStart(partial=AssistantMessage.empty(model))
        yield EventRetry(
            attempt=1,
            reason=str(budget_action["notice_reason"]),
            error=str(budget_action.get("notice_text") or ""),
            delay_ms=0,
        )

    async with aclosing(source) as events:
        async for event in events:
            if started_emitted and _event_kind(event) == "start":
                started_emitted = False
                continue
            yield event


def _following(options, keys, kind):
    """``options`` for a request moved along ``keys`` (unchanged for ``None``)."""
    if not keys:
        return options
    return (options or kind()).model_copy(update={"only_credentials": keys})


async def _stream_simple_on(model: Model, context: Context, options: SimpleStreamOptions | None):
    """``stream_simple`` through one way (``routing.routed`` picks it)."""
    from openprogram.models.auth.provider_policy import require_supported_provider
    require_supported_provider(model.provider)
    with _job_operation_deadline() as record_activity:
        provider = get_api_provider(model.api)
        token = _BUDGET_EVALUATED.set(True)
        try:
            inner = stream_simple_with_provider(provider, model, context, options)
            async with aclosing(inner) as events:
                async for event in events:
                    if token is not None:
                        _BUDGET_EVALUATED.reset(token)
                        token = None
                    record_activity("provider_data")
                    yield event
        finally:
            if token is not None:
                _BUDGET_EVALUATED.reset(token)


async def _prepare_and_deliver(
    provider,
    stream_fn,
    model: Model,
    context: Context,
    opts,
    get_api_key: Callable[[str], str | None | Awaitable[str | None]] | None = None,
) -> AsyncGenerator[AssistantMessageEvent, None]:
    """Reserve budget/usage, optionally resolve a key, and stream through ``_delivered``.

    Every model call passes here, so its secrets become placeholders here and
    the reply gets the real values back (``request_hygiene/redaction.py``)."""
    from .local_server import ensure_running
    from ..request_hygiene import redaction

    context, vault = await asyncio.to_thread(redaction.prepared, context)

    check_dispatch(opts.signal)
    await ensure_running(model)
    context = await without_refused_images(context, model)
    check_dispatch(opts.signal)

    # Reserve budget BEFORE credentials or network: a denied call must never
    # resolve a key or open a socket. Returns None for unbudgeted callers.
    budget = BudgetedRequest.begin(model, context, opts, provider)
    receipt = None
    try:
        receipt = begin_request(model, opts, provider_context=context, provider=provider, budget=budget)
        if budget is not None:
            opts = budget.clamp(opts, model)
        if receipt is not None:
            opts = receipt.clamp(opts, model)

        if get_api_key is not None:
            key_result = get_api_key(model.provider)
            if inspect.isawaitable(key_result):
                key_result = await key_result
            if key_result:
                opts = opts.model_copy(update={"api_key": key_result})
    except BaseException:
        if budget is not None:
            budget.release()
        if receipt is not None:
            receipt.release()
        raise

    async with aclosing(_delivered(stream_fn, provider, model, context, opts, budget, receipt)) as events:
        if vault is None:
            async for event in events:
                yield event
            return
        async with aclosing(redaction.restored_events(events, vault)) as restored:
            async for event in restored:
                yield event


async def stream_simple_with_provider(
    provider,
    model: Model,
    context: Context,
    options: SimpleStreamOptions | None = None,
    get_api_key: Callable[[str], str | None | Awaitable[str | None]] | None = None,
) -> AsyncGenerator[AssistantMessageEvent, None]:
    """Stream through an already-resolved request-scoped provider snapshot."""
    from openprogram.models.auth.provider_policy import require_supported_provider

    budget_action = None
    if not _BUDGET_EVALUATED.get() and has_active_budget_controls(options):
        budget_action = await asyncio.to_thread(evaluate_stream_budget_action, model, options)
        if budget_action is not None:
            new_model, options = _apply_budget_action_to_request(model, options, budget_action)
            if getattr(new_model, "api", None) != getattr(model, "api", None):
                provider = get_api_provider(new_model.api)
            model = new_model

    require_supported_provider(model.provider)
    opts = options or SimpleStreamOptions()

    if provider is None:
        raise ValueError(f"No stream function registered for API: {model.api!r}")

    started_emitted = False
    if budget_action is not None and budget_action.get("notice_reason"):
        started_emitted = True
        yield EventStart(partial=AssistantMessage.empty(model))
        yield EventRetry(
            attempt=1,
            reason=str(budget_action["notice_reason"]),
            error=str(budget_action.get("notice_text") or ""),
            delay_ms=0,
        )

    async with aclosing(_prepare_and_deliver(
        provider, provider.stream_simple, model, context, opts, get_api_key=get_api_key
    )) as events:
        async for event in events:
            if started_emitted and _event_kind(event) == "start":
                started_emitted = False
                continue
            yield event


async def _complete_from(events) -> AssistantMessage:
    final_message: AssistantMessage | None = None
    async for event in events:
        final_message = _extract_final(event) or final_message
    if final_message is None:
        raise RuntimeError("Stream completed without a final message")
    return final_message


async def complete_simple(
    model: Model,
    context: Context,
    options: SimpleStreamOptions | None = None,
) -> AssistantMessage:
    """
    Get a complete (non-streaming) response.
    Mirrors completeSimple() from TypeScript.
    """
    return await _complete_from(stream_simple(model, context, options))


async def stream(
    model: Model,
    context: Context,
    options: StreamOptions | None = None,
) -> AsyncGenerator[AssistantMessageEvent, None]:
    """
    Stream with provider-specific options (no reasoning normalization).
    Mirrors stream() from TypeScript.
    """
    from .routing import routed
    async with aclosing(routed(model, lambda way, keys: _stream_on(
            way, context, _following(options, keys, StreamOptions)))) as events:
        async for event in events:
            yield event


async def _stream_on(model: Model, context: Context, options: StreamOptions | None):
    """``stream`` through one way (``routing.routed`` picks it)."""
    from openprogram.models.auth.provider_policy import require_supported_provider
    require_supported_provider(model.provider)
    with _job_operation_deadline() as record_activity:
        opts = options or StreamOptions()

        provider = get_api_provider(model.api)
        if provider is None:
            raise ValueError(f"No stream function registered for API: {model.api!r}")

        async with aclosing(_prepare_and_deliver(provider, provider.stream, model, context, opts)) as events:
            async for event in events:
                record_activity("provider_data")
                yield event


async def complete(
    model: Model,
    context: Context,
    options: StreamOptions | None = None,
) -> AssistantMessage:
    """
    Get a complete response with provider-specific options.
    Mirrors complete() from TypeScript.
    """
    return await _complete_from(stream(model, context, options))


def _idle_bound(provider) -> float | None:
    """The idle bound this provider's stream is read under, or ``None`` when it keeps its own."""
    if bounds_own_stream_idle(provider):
        return None
    return event_idle_timeout_s()


async def _delivered(stream_fn, provider, model: Model, context, opts, budget, receipt):
    """Yield one request's events, re-sending it when its reply fails in transport.

    Each attempt is read under the idle bound and metered on its own. The
    usage of a reply is recorded at its terminal event, not after the loop:
    the consumer (agent_loop) returns the moment it sees the done/error
    event and closes this generator at its ``yield``, and the terminal
    event carries the final message. An attempt that ends without one after
    reaching the provider is recorded too (``_record_failed``), since the
    provider may have billed it.

    A failed attempt whose error is transport is sent again within the
    shared retry bound (``resend.py``). The consumer sees one ``start``, then
    a ``retry`` event before each new attempt; ``restart=True`` on it voids
    the content the failed attempt streamed.

    Each attempt binds a request slot the adapter fills with the body it
    sends (``recording/capture.py``). The request is checked against its
    lane's previous one before it goes out, the check is settled with the
    reply's usage, and the usage event records it.
    """
    governed = budget is not None or receipt is not None
    if getattr(provider, "requires_credentials", True):
        stream_fn = _credentialed(stream_fn)
    resend = Resend(model, opts, governed=governed)
    # Another computer's OpenProgram with more than one address: the turn
    # goes first to the one that last answered, and to the next when the
    # connection was never made (catalog/remote_port.py).
    ways = remote_port.bases(model)
    if ways and ways[0] != model.base_url:
        model = model.model_copy(update={"base_url": ways[0]})
    way = 0
    told_way = not ways
    idle_s = _idle_bound(provider)
    started = False
    while True:
        progress = StreamProgress()
        recorded = False
        shown = False
        partial = None
        slot = RequestSlot(on_capture=check_request)
        try:
            async with aclosing(_metered(stream_fn, model, context, opts, budget, receipt,
                                         idle_s=idle_s, slot=slot)) as events:
                async for event in events:
                    kind = progress.observe(event)
                    final = _extract_final(event)
                    if final is not None:
                        recorded = True
                        if not governed:
                            _retain_observed_usage(event, final, partial)
                        prefix = settle_check(slot.result, final.usage)
                        if receipt is not None:
                            receipt.settle(final, prefix)
                        elif budget is not None:
                            budget.settle(model, final, opts, prefix=prefix)
                        else:
                            # A stop after delivered work counts even without a report.
                            # Empty starts and local refusals alone prove no provider I/O.
                            confirmed = _reported(final) or (
                                final.stop_reason == "aborted" and (shown or progress.irreversible)
                            )
                            _record_usage(model, final, opts, prefix, observed=confirmed)
                        resend.delivered()
                    else:
                        observed = _partial_of(event, model)
                        # An adapter can initialize zero counters before sending.
                        partial = _fuller(partial, observed, allow_zero=kind not in ("start", "retry"))
                        if receipt is not None and observed is not None:
                            receipt.observe(observed)
                    if kind == "start":
                        if started:
                            # One reply to the consumer: a second ``start`` would
                            # have it append a second partial message.
                            continue
                        started = True
                    elif kind != "retry":
                        shown = True
                        if not told_way:
                            told_way = True
                            remote_port.answered(model)
                    yield event
            if not recorded:
                raise RuntimeError("stream ended without a final message")
            return
        except (ExecInterrupt, asyncio.CancelledError, Exception) as exc:
            if recorded:
                raise
            # A start may already contain hosted work. Such an attempt reached
            # the provider even if no subsequent event or usage was delivered.
            answered = shown or progress.irreversible or partial is not None
            if isinstance(exc, (ExecInterrupt, asyncio.CancelledError)):
                if not governed and answered:
                    _record_failed(model, partial, opts)
                raise
            if not answered and way + 1 < len(ways) and remote_port.never_connected(exc):
                # nothing reached anyone: the same request, at the next address
                way += 1
                model = model.model_copy(update={"base_url": ways[way]})
                continue
            if not governed and reached_provider(exc, answered=answered):
                _record_failed(model, partial, opts)
            _read_quota_after(model, exc)
            if progress.irreversible:
                raise progress.failure(exc)
            plan = resend.plan(exc, shown=shown)
            if plan is None:
                raise
            notice, wait_s = plan
            if not started:
                # A consumer shows a retry on the reply it is building.
                started = True
                yield EventStart(partial=AssistantMessage.empty(model))
            yield notice
            await resend.wait(wait_s)


def _credentialed(stream_fn):
    """``stream_fn`` sent through the provider's credentials: which key a
    request uses, and what a refusal, a limit or a spent quota does to it,
    is decided in one place for every adapter
    (``models/providers/streaming/credential_failover.py``). A request whose options already carry a
    key (a caller's own) is sent with that key."""
    from openprogram.models.providers.streaming.credential_failover import (
        ensure_not_blocked_by_byok_only,
        with_credential,
    )

    def call(model, context, opts):
        if opts.api_key:
            ensure_not_blocked_by_byok_only(model, opts)
            return stream_fn(model, context, opts)

        def _attempt(chosen):
            lease_obj = getattr(chosen, "credential", None)
            alias = getattr(lease_obj, "model_alias", None) if lease_obj is not None else None
            eff_model = model.model_copy(update={"id": alias}) if alias else model
            return stream_fn(eff_model, context, chosen)

        return with_credential(model, opts, _attempt)
    return call


def _event_kind(event) -> str | None:
    return event.get("type") if isinstance(event, dict) else getattr(event, "type", None)


def _partial_of(event, model: Model) -> AssistantMessage | None:
    partial = event.get("partial") if isinstance(event, dict) else getattr(event, "partial", None)
    if isinstance(partial, dict) and partial.get("usage"):
        # Incomplete wire blocks need not parse as complete tool calls.
        return AssistantMessage.model_validate({
            "api": model.api, "provider": model.provider, "model": model.id, "timestamp": 0,
            **partial, "content": [],
        })
    return partial if isinstance(partial, AssistantMessage) else None


def _usage_seen(message: AssistantMessage | None) -> int:
    usage = getattr(message, "usage", None)
    return 0 if usage is None else max(usage.total_tokens, usage.input + usage.output + usage.cache_read + usage.cache_write)


def _reported(message: AssistantMessage, *, allow_zero: bool = True) -> bool:
    """A provider can report zero, a total, or just a price."""
    price = message.usage.provider_cost_usd
    return _usage_seen(message) > 0 or (price or 0) > 0 or (
        allow_zero and (message.usage.tokens_reported or price == 0)
    )


def _fuller(held: AssistantMessage | None, partial: AssistantMessage | None, *,
            allow_zero: bool) -> AssistantMessage | None:
    """Keep the highest cumulative counters and any independently reported price.

    Providers often mutate a shared AssistantMessage for every token. Its
    counters may later be reset, and its growing content is not needed here.
    """
    if partial is None or not _reported(partial, allow_zero=allow_zero):
        return held
    price = partial.usage.provider_cost_usd
    if held is not None:
        # Partial counters and prices are cumulative and can arrive out of order.
        prior = held.usage.provider_cost_usd
        if prior is not None and (price is None or prior > price):
            price = prior
        count = _usage_seen(held)
        if _usage_seen(partial) <= count:
            if price != prior:
                held.usage.provider_cost_usd = price
            if partial.usage.tokens_reported and not count:
                held.usage.tokens_reported = True
            return held
    snapshot = partial.usage.model_copy(update={"provider_cost_usd": price})
    return partial.model_copy(update={"usage": snapshot, "content": []})


def _read_quota_after(model: Model, exc: BaseException) -> None:
    """A 402, 429 or spent quota: read the provider's quota once, to show the new state."""
    try:
        from openprogram.models.providers.usage_port import after_failure
        after_failure(getattr(model, "provider", "") or "", exc)
    except Exception:
        _log.debug("quota read after a failure not scheduled", exc_info=True)


def _record_failed(model: Model, partial, options) -> None:
    """Record a request that reached the provider and ended without a final message."""
    try:
        from openprogram.models.providers.usage_port import record_failed_request
        record_failed_request(
            model, partial, session_id=getattr(options, "session_id", None) if options else None,
        )
    except Exception:
        _log.warning("failed request not recorded for %s", getattr(model, "id", model), exc_info=True)


class _StopReply:
    """Reconstruct a stopped reply from delivered text, never a mutable partial.

    A provider may append content, replace prior blocks or finish a tool
    while the reader is observing Stop. Keep references to the immutable
    deltas, joining them only for the provider's cancellation receipt.
    """

    def __init__(self) -> None:
        self._parts: dict[tuple[int, str], list[str]] = {}

    def observe(self, event) -> None:
        kind = _event_kind(event)
        if kind == "retry" and event_field(event, "restart"):
            self._parts.clear()
        elif kind in ("text_delta", "thinking_delta", "text_end", "thinking_end"):
            index = event_field(event, "content_index")
            end = kind.endswith("_end")
            value = event_field(event, "content" if end else "delta")
            if isinstance(index, int) and isinstance(value, str):
                key = (index, kind.split("_", 1)[0])
                if end:
                    self._parts[key] = [value]
                else:
                    self._parts.setdefault(key, []).append(value)

    def acknowledge(self, event) -> EventError | None:
        if _event_kind(event) != "error" or event_field(event, "reason") != "aborted":
            return None
        source = event_field(event, "error")
        if event_field(source, "stop_reason") != "aborted":
            return None
        content = [
            TextContent(text="".join(parts)) if kind == "text" else ThinkingContent(thinking="".join(parts))
            for (_, kind), parts in sorted(self._parts.items())
        ]
        # Keep request attribution and usage but no tool, structured
        # result, retry instructions or new provider text.
        fields = ("api", "provider", "model", "timestamp", "usage", "credential_id", "billing_mode", "markup_bps")
        metadata = {k: value for k in fields if (value := event_field(source, k)) is not None}
        try:
            reply = AssistantMessage(content=content, stop_reason="aborted", **metadata)
        except ValueError:
            return None
        # The adapter may clear its mutable counters while closing.
        reply.usage = reply.usage.model_copy(deep=True)
        return EventError(reason="aborted", error=reply)


async def _metered(stream_fn, model: Model, context, opts, budget, receipt=None, *,
                   idle_s: float | None = None, slot: RequestSlot | None = None):
    """Drive the provider stream, marking the reservation started around I/O.

    Failures while constructing the provider iterator release a reservation.
    Once ``start`` succeeds, any failure or cancellation conservatively keeps
    exposure held because the request may already have reached the provider.

    ``idle_s`` bounds the wait for each event (``utils/streams/stream_idle.py``): a
    reply silent that long ends with ``StreamIdleTimeout``, a transport error
    the caller's retry policy re-sends, and the stalled provider stream is
    closed first.
    """
    events = None
    signal = getattr(opts, "signal", None)
    try:
        check_dispatch(signal)
        # An opaque provider may perform I/O while constructing its iterator.
        # Once invoked, absence of a receipt cannot prove the request was free.
        if receipt is not None:
            receipt.start()
        context = request_repair.prepared(model, context)
        if slot is not None:
            bind_slot(slot)
        if budget is not None and receipt is None:
            budget.check_startable()
        check_dispatch(signal)
        events = request_repair.repairing(stream_fn(model, context, opts), stream_fn, model, context, opts)
        if budget is not None and receipt is None:
            budget.start()
    except BaseException:
        if events is not None:
            await close_stream(events, timeout=0.5)
        if budget is not None:
            budget.release()
        if receipt is not None:
            receipt.release()
        raise

    first_token = FirstToken()
    stopped = _StopReply() if signal is not None else None
    reads = idle_bounded(
        events, idle_s, label=f"{model.provider} stream", signal=signal, close_on_exit=True,
        acknowledge_stop=stopped.acknowledge if stopped is not None else None,
    )
    async with aclosing(reads):
        async for event in reads:
            if stopped is not None:
                stopped.observe(event)
            first_token.see(event)
            first_token.stamp(event)
            if _event_kind(event) in ("done", "error"):
                break
            yield event
        else:
            return
    # The consumer leaves at the terminal event, often with its loop. The
    # provider's stream is closed by then, not by whatever ends that loop.
    yield event


def _record_usage(model: Model, final, options, prefix=None, *, observed: bool = False) -> None:
    """Single metering chokepoint: every stream()/stream_simple() ends here,
    so every LLM call this module serves gets recorded. Best-effort — a
    metering failure must never surface to the caller. The call source
    (chat / compaction / memory / …) is read from the contextvar set by
    the caller's ``usage_scope(...)``; session_id comes off the options.
    """
    if final is None:
        return
    try:
        from openprogram.models.providers.usage_port import record_message
        session_id = getattr(options, "session_id", None) if options else None
        record_message(model, final, session_id=session_id, prefix=prefix, observed=observed)
    except Exception:
        # Metering must never fail the turn, but the usage row is lost.
        _log.warning(
            "usage not recorded for %s (session %s)",
            getattr(model, "id", model),
            getattr(options, "session_id", None) if options else None,
            exc_info=True)


def _retain_observed_usage(event, final, partial) -> None:
    """Fill missing terminal counters and price independently.

    An explicit zero wins for its own field. Job and Goal settlement
    requires a terminal receipt and never merges partial observations.
    """
    if partial is None:
        return
    usage = final.usage
    seen = partial.usage
    fill_price = usage.provider_cost_usd is None and seen.provider_cost_usd is not None
    fill_tokens = not (usage.tokens_reported or _usage_seen(final)) and (
        seen.tokens_reported or _usage_seen(partial) > 0
    )
    if not (fill_tokens or fill_price):
        return
    if fill_price:
        usage.provider_cost_usd = seen.provider_cost_usd
    if fill_tokens:
        for name in ("input", "output", "cache_read", "cache_write", "total_tokens", "tokens_reported"):
            setattr(usage, name, getattr(seen, name))
    if isinstance(event, dict):
        payload = event["message" if event["type"] == "done" else "error"]
        if isinstance(payload, dict):
            payload["usage"] = usage.model_dump()


def _extract_final(event) -> AssistantMessage | None:
    """
    Pull the AssistantMessage out of a terminal event.
    Provider implementations sometimes yield dicts rather than BaseModel
    instances — normalize both shapes.
    """
    etype = event["type"] if isinstance(event, dict) else getattr(event, "type", None)
    if etype == "done":
        payload = event["message"] if isinstance(event, dict) else event.message
    elif etype == "error":
        payload = event["error"] if isinstance(event, dict) else event.error
    else:
        return None

    if isinstance(payload, AssistantMessage):
        return _typed_blocks(payload)
    if isinstance(payload, dict):
        return AssistantMessage.model_validate(payload)
    return payload


#: What an adapter keeps on a block it is still filling, beside the block's own fields.
_WORKING_KEYS = ("index", "partial_json")
_BLOCK_TYPES = {"text": TextContent, "thinking": ThinkingContent}


def _typed_blocks(message: AssistantMessage) -> AssistantMessage:
    """``message`` with the text and thinking a reply ended inside as content blocks.

    An adapter fills a block as a plain dict and types it when the block
    ends. A reply cut off mid-block (a stop the adapter answers itself, a
    transport error after content) ends with that dict still in its final
    message, where every reader expects a content block and serializing it
    warns. The text is the same; only its type is settled here, in place,
    for the event's message and every consumer of it. An unfinished tool
    call is left as the adapter left it: it was never a call to dispatch.
    """
    for position, block in enumerate(message.content):
        if not isinstance(block, dict):
            continue
        block_type = _BLOCK_TYPES.get(block.get("type"))
        if block_type is None:
            continue
        fields = {key: value for key, value in block.items() if key not in _WORKING_KEYS}
        try:
            message.content[position] = block_type.model_validate(fields)
        except ValueError:
            _log.debug("unfinished %s block left as the adapter's dict", block.get("type"), exc_info=True)
    return message
