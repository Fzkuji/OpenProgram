"""What one turn's agent events add up to: the reply text, usage and tool calls."""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
import json
from typing import Any
from openprogram.runtime.conversation.event_parsing import (
    extract_text as _extract_text,
    extract_usage as _extract_usage,
)
from openprogram.runtime.conversation.turn_runtime.continuation import (
    _seed_continuation_cards,
)
from openprogram.runtime.execution.turn_record import block_of_item
from openprogram.state.messages.reply_text import ReplyText

_log = logging.getLogger(__name__)


@dataclass
class _TurnTally:
    """What the drain accumulates from the event stream for the turn's result."""

    # The turn's flat text so far (``reply_text``): every response's blocks
    # in order, so passages a tool call, reasoning or a steering message
    # came between are a blank line apart.
    reply: ReplyText = field(default_factory=ReplyText)
    usage_total: dict = field(default_factory=lambda: {
        "input_tokens": 0, "output_tokens": 0,
        "cache_read_tokens": 0, "cache_write_tokens": 0,
        "provider_request_count": 0, "agent_iteration_count": 0,
        "context_tokens": 0,
    })
    tool_calls: list[dict] = field(default_factory=list)
    seen_tool_ids: set[str] = field(default_factory=set)
    # Capture tool_use inputs so we can rebuild the same
    # collapsible scaffold on reload. tool_execution_end events
    # don't carry the input args, so we stash them at start time.
    tool_inputs_by_id: dict[str, dict] = field(default_factory=dict)
    # The provider response streaming now (``open_response``) and the one
    # that ended but whose tools have not all returned (``ended_response``):
    # a Stop keeps what they hold (``_keep_stopped_response``).
    open_response: Any = None
    ended_response: Any = None
    # The text and reasoning of the response streaming now that were sent
    # on as stream frames, one entry per content block. A provider adds a
    # delta to its partial message before the loop reads the delta's event,
    # so the partial can hold text nobody was sent; a cut response keeps
    # this, never the partial.
    forwarded: list[dict] = field(default_factory=list)
    # Synthetic runtime notes injected after the previous round, waiting to be
    # attached to the next response so non-durable turns replay them in order.
    pending_notes: list[str] = field(default_factory=list)


_TOKEN_KEYS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens")


def _seed_tally_from_continuation(tally: _TurnTally, continuation, ordered_blocks_out) -> None:
    """Carry the turn's cards, tool calls and usage from before the pause into the tally.

    A turn that paused and went on is one reply: its usage, like its text,
    covers every provider response the turn got, each counted the way a live
    response is (``_record_turn_end``). The record holds one decision per
    response; the last is the one the turn paused on. This is the reply
    row's own count; what a Goal or a budget is charged comes from the
    ledger's receipt of each request, written when that request ended, so
    nothing is charged again here.
    """
    tally.seen_tool_ids = _seed_continuation_cards(
        continuation,
        ordered_blocks_out=ordered_blocks_out,
        tool_calls=tally.tool_calls,
        reply=tally.reply,
    )
    state = getattr(continuation, "state", None)
    responses = [decision.message for decision in getattr(state, "decisions", None) or ()]
    if not responses:
        responses = [continuation.assistant_message]
    tiers: list = []
    totals = dict.fromkeys(_TOKEN_KEYS, 0)
    for response in responses:
        usage = _extract_usage(response)
        tiers.extend(usage.get("service_tiers") or ())
        for key in _TOKEN_KEYS:
            totals[key] += int(usage.get(key) or 0)
    if tiers:
        tally.usage_total["service_tiers"] = tiers
    tally.usage_total.update(
        totals,
        provider_request_count=len(responses),
        agent_iteration_count=len(responses),
    )


def _raise_provider_error(msg) -> None:
    """Re-raise a stream-level provider failure as LLMError."""
    # Stream-level provider failure (HTTP 4xx/5xx
    # surfaced as an error event, not an exception).
    # Without this the turn "succeeds" with empty
    # text — a blank assistant bubble. Re-raise as
    # LLMError so the dispatcher's exception path
    # renders the red error bubble with taxonomy,
    # same as a synchronously-raised failure.
    from openprogram.models.providers.failures.errors import LLMError
    raise LLMError.of_reply(msg, getattr(msg, "error_message", "") or "provider returned an error")


def _record_turn_end(ev, tally: _TurnTally, *, req, on_event, ordered_blocks_out,
                     model=None) -> None:
    """Fold one provider call's message into the turn's text, usage and ordered cards.

    ``model`` is the Model the turn resolved. The context-usage report names
    it and its window, or those of the backup that answered in its place.
    """
    tally.usage_total["provider_request_count"] += 1
    tally.usage_total["agent_iteration_count"] += 1
    msg = getattr(ev, "message", None)
    if getattr(msg, "structured_output_mode", None) is not None:
        req.structured_output = getattr(msg, "structured_output", None)
        req.structured_output_mode = msg.structured_output_mode
        req.structured_output_attempt = getattr(
            msg, "structured_output_attempt", None
        )
    if getattr(msg, "stop_reason", None) == "error":
        _raise_provider_error(msg)
    _note_switch(req, msg, model)
    model = _answering_model(req, msg, model)
    text = _extract_text(msg)
    _add_response_text(tally, msg)
    if text:
        req.last_round_text = text
    usage = _extract_usage(msg)
    if usage.get("service_tiers"):
        tally.usage_total.setdefault("service_tiers", []).extend(usage["service_tiers"])
    for k in ("input_tokens", "output_tokens",
              "cache_read_tokens", "cache_write_tokens"):
        tally.usage_total[k] += usage.get(k, 0)
    # The context in use is the prompt of the last request (input, cache
    # reads and writes), by the one rule of ``token_accounting.measure``.
    # A reply that ran provider-side tools reports several passes summed,
    # and an implausible count measured no single request: either leaves
    # the previous reading in place. Summed over a turn, inputs are billing.
    from openprogram.runtime.context.token_accounting import measure as _measure
    from openprogram.runtime.context.token_accounting.tokens import known_context_window
    prompt_tokens = (
        usage.get("input_tokens", 0)
        + usage.get("cache_read_tokens", 0)
        + usage.get("cache_write_tokens", 0)
    )
    if prompt_tokens > 0 and not (
        _measure.single_pass(msg)
        and _measure.plausible(prompt_tokens, int(usage.get("request_input_estimate") or 0),
                               known_context_window(model) if model is not None else None)):
        prompt_tokens = 0
    # Empty terminal events must not erase the last request.
    if prompt_tokens > 0:
        tally.usage_total["context_tokens"] = prompt_tokens
        tally.usage_total["request_input_estimate"] = usage.get("request_input_estimate", 0)
    if prompt_tokens > 0:
        report = {
            "type": "context_usage",
            "session_id": req.session_id,
            "msg_id": req.user_msg_id,
            "usage": usage,
        }
        if model is not None and getattr(model, "provider", None) and getattr(model, "id", None):
            from openprogram.runtime.context.token_accounting.tokens import known_context_window
            report["model"] = f"{model.provider}/{model.id}"
            report["context_window"] = known_context_window(model)
        on_event({"type": "chat_response", "data": report})
    # Build ordered blocks from msg.content so the
    # webui can render thinking / text / tool cards
    # interleaved in their original LLM emission
    # order. Without this the bubble shows all LLM
    # text first and then every tool card stacked at
    # the bottom — wrong when the LLM said something,
    # called a tool, then kept narrating.
    if ordered_blocks_out is not None and msg is not None:
        _append_response_blocks(msg, tally, ordered_blocks_out)


def _note_switch(req, msg, model=None) -> None:
    """Keep which models failed before this response and which one wrote it, for the reply's row.

    A turn on a model picked by name asks that ``model`` first in every round, so it may write
    the later responses after a backup wrote an earlier one."""
    tried = getattr(msg, "failover", None)
    if not tried:
        switch, wrote = getattr(req, "model_switch", None), (getattr(msg, "provider", None), getattr(msg, "model", None))
        if switch and model is not None and wrote == (getattr(model, "provider", ""), getattr(model, "id", "")):
            req.model_switch = {**switch, "answered": f"{wrote[0]}/{wrote[1]}"}
        return
    before = (getattr(req, "model_switch", None) or {}).get("tried") or []
    now = [{"model": f"{item.get('provider')}/{item.get('model')}", "reason": str(item.get("reason") or "")}
           for item in tried]
    req.model_switch = {"tried": [*before, *(item for item in now if item not in before)],
                        "answered": f"{msg.provider}/{msg.model}"}


def _answering_model(req, msg, model):
    """The Model that wrote this response: ``model``, or the backup the turn went on to."""
    switch = getattr(req, "model_switch", None)
    if not switch or switch["answered"] != f"{getattr(msg, 'provider', '')}/{getattr(msg, 'model', '')}":
        return model
    from openprogram.models.providers.catalog.models import get_model
    return get_model(msg.provider, msg.model) or model


def _add_response_text(tally: _TurnTally, msg) -> None:
    """Add one provider response's blocks to the turn's flat text."""
    content = getattr(msg, "content", None)
    if isinstance(content, str):
        tally.reply.add({"type": "text", "text": content})
        return
    for blk in content or []:
        ordered = block_of_item(blk)
        if ordered is not None:
            tally.reply.add(ordered)


def _append_response_blocks(msg, tally: _TurnTally, ordered_blocks_out: list[dict]) -> None:
    """Add one provider response's cards to the turn's ordered blocks."""
    try:
        # The first card of each provider response says so: a later
        # render sends this response back as the one message it was
        # (context/session_dag/render.py), its calls together and its text before them.
        round_start = True
        aborted = getattr(msg, "stop_reason", None) == "aborted"
        for blk in getattr(msg, "content", None) or []:
            ordered = block_of_item(blk)
            if ordered is None:
                continue
            tool_id = ordered.get("tool_call_id")
            if (
                ordered.get("type") == "tool"
                and tool_id
                and str(tool_id) in tally.seen_tool_ids
            ):
                continue
            if round_start:
                ordered["round_start"] = True
                if tally.pending_notes:
                    ordered["runtime_notes"] = list(tally.pending_notes)
                    tally.pending_notes.clear()
                round_start = False
            if aborted and ordered.get("type") in ("text", "tool"):
                ordered["aborted"] = True
            ordered_blocks_out.append(ordered)
            if ordered.get("type") == "tool" and tool_id:
                tally.seen_tool_ids.add(str(tool_id))
    except Exception:
        # Provider block shapes vary; a normalisation miss
        # costs one rendered block, not the turn.
        _log.debug(
            "provider block normalisation failed",
            exc_info=True,
        )


def _keep_stopped_response(tally: _TurnTally, ordered_blocks_out: list[dict] | None) -> None:
    """What a Stop keeps of the response it cut (OpenCode ``to-llm-message``).

    Responses that ended are already in the ordered blocks, signatures and
    all. A response that ended while its tools ran goes in whole: its calls
    are complete and each gets a result (``persistence``). A response cut
    while streaming keeps the text that was sent on (``tally.forwarded``)
    as one last unsigned response (``partial``); its reasoning is shown but
    never sent (an unsigned thinking block is left out of a request,
    ``context.session_dag.render``) and a call whose arguments had not all arrived is
    dropped. The kept text joins the turn's text, so the reply's content,
    its result frame and its blocks say the same.
    """
    ended, cut = tally.ended_response, tally.open_response
    if ended is not None and getattr(ended, "stop_reason", None) not in ("aborted", "error"):
        _add_response_text(tally, ended)
        if ordered_blocks_out is not None:
            _append_response_blocks(ended, tally, ordered_blocks_out)
        return
    if cut is None and ended is None:
        return
    kept = [
        {"type": block["type"], "text": block["text"], "partial": True}
        for block in tally.forwarded if block["text"] and block["type"] in ("text", "thinking")
    ]
    tally.reply.extend(tally.forwarded)
    if kept and ordered_blocks_out is not None:
        kept[0]["round_start"] = True
        if tally.pending_notes:
            kept[0]["runtime_notes"] = list(tally.pending_notes)
            tally.pending_notes.clear()
        ordered_blocks_out.extend(kept)


def _note_forwarded(tally: _TurnTally, inner) -> None:
    """Record one delta of the open response that went out as a stream frame."""
    kind = {"text_delta": "text", "thinking_delta": "thinking"}.get(getattr(inner, "type", None))
    if kind is None:
        if getattr(inner, "type", None) == "retry" and getattr(inner, "restart", None):
            # The request goes out again; what it streamed is void.
            tally.forwarded.clear()
        elif getattr(inner, "type", None) == "servertool_start":
            # A search the provider runs was shown as a card: the text
            # after it is another passage (``reply_text``).
            tally.forwarded.append({"type": "tool", "index": getattr(inner, "content_index", None), "text": ""})
        return
    delta = getattr(inner, "delta", None)
    if not isinstance(delta, str) or not delta:
        return
    index = getattr(inner, "content_index", None)
    last = tally.forwarded[-1] if tally.forwarded else None
    if last is not None and last["type"] == kind and last["index"] == index:
        last["text"] += delta
    else:
        tally.forwarded.append({"type": kind, "index": index, "text": delta})


def _record_agent_event(ev, tally: _TurnTally, *, req, on_event, ordered_blocks_out,
                        model=None) -> None:
    """Record the side effects of one agent event that the turn's result needs."""
    # Side-effects we care about for the final result.
    # Approval is gated INSIDE the wrapped tool execute (see
    # _wrap_with_approval) — by the time tool_execution_start
    # fires, the user has already approved (or the wrapper
    # short-circuited with a denial result).
    if hasattr(ev, "type"):
        if ev.type == "tool_execution_start":
            _tid = getattr(ev, "tool_call_id", None)
            _args = getattr(ev, "args", None)
            if _tid is not None:
                tally.tool_inputs_by_id[_tid] = {
                    "tool": getattr(ev, "tool_name", None),
                    "input": json.dumps(_args, default=str)
                             if _args is not None else None,
                }
        if ev.type == "tool_execution_end":
            _tid = getattr(ev, "tool_call_id", None)
            _meta = tally.tool_inputs_by_id.get(_tid, {})
            # The card shows the tool's own output (``event_parsing.card_text``).
            from openprogram.runtime.conversation.event_parsing import app_view, card_text
            from openprogram.runtime.tool_calls.record import text_to_keep
            _details = getattr(getattr(ev, "result", None), "details", None)
            _shown, _truncated = card_text(text_to_keep(getattr(ev, "result", "")), _details)
            _tc = {
                "id": _tid,
                "tool_call_id": _tid,
                "tool": getattr(ev, "tool_name", None) or _meta.get("tool"),
                "input": _meta.get("input"),
                "result": _shown,
                "is_error": bool(getattr(ev, "is_error", False)),
                "outcome": getattr(ev, "outcome", None),
            }
            if _truncated:
                _tc["full_output"] = _truncated
            _app = app_view(_details)
            if _app is not None:
                # The call's MCP App view: the reply's final blocks keep it
                # (``persistence``), so the card still draws it after the turn.
                _tc["mcp_app"] = _app
            tally.tool_calls.append(_tc)
        if ev.type == "message_update":
            # A request sent again after a transport failure is one more
            # provider request of this turn; its reply's turn_end counts one.
            _inner = getattr(ev, "assistant_message_event", None)
            if (getattr(_inner, "type", None) == "retry"
                    and getattr(_inner, "reason", None) in ("transport", "network_wait")):
                tally.usage_total["provider_request_count"] += 1
            # Another of the provider's credentials took over: the line the
            # chat shows over the reply is kept with it
            # (``persistence.persist_assistant`` stores ``credential_notices``).
            _switch = getattr(_inner, "credential", None)
            if (getattr(_inner, "type", None) == "retry" and getattr(_inner, "reason", None) == "credential"
                    and isinstance(_switch, dict) and _switch.get("to")):
                tally.usage_total.setdefault("credential_notices", []).append({
                    "to": str(_switch["to"]), "from": str(_switch.get("from") or ""),
                    **({"cause": str(_switch["cause"])} if _switch.get("cause") else {}),
                })
        if ev.type in ("message_start", "message_update", "message_end"):
            _msg = getattr(ev, "message", None)
            if getattr(_msg, "role", None) == "assistant":
                if ev.type == "message_end":
                    tally.open_response, tally.ended_response = None, _msg
                else:
                    tally.open_response = _msg
                    if ev.type == "message_start":
                        tally.forwarded = []
                    else:
                        _note_forwarded(tally, getattr(ev, "assistant_message_event", None))
        if ev.type == "runtime_note":
            note_text = getattr(ev, "text", None)
            if isinstance(note_text, str) and note_text:
                tally.pending_notes.append(note_text)
        if ev.type == "turn_end":
            tally.ended_response = None
            _record_turn_end(
                ev, tally, req=req, on_event=on_event,
                ordered_blocks_out=ordered_blocks_out, model=model,
            )
