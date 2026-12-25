"""A summary request that reuses the conversation's cached prefix.

Right after a turn's request, its prefix sits in the provider's prompt
cache. A compaction that sends that same request again, with the summary
prompt as one more user message, reads it at the cache price instead of
paying for the conversation a second time (OpenCode's compaction request,
Claude Code's forked summary agent, Codex's local compaction). Same system
prompt, same tools, same cache key; a tool call in the reply is never run,
it only counts as a reply without the summary.

The summary covers everything up to the tip; the kept tail still renders
raw after it, so a few thousand tokens appear twice and the summary request
hits the cache almost entirely.

A fork is used only when:

- the conversation's last request is known for this chain (a turn's own
  request, recorded by ``remember_request``; its message is on the chain
  being compacted), and it showed the whole conversation: one cut to fit the
  window is not recorded, so a summary never covers what it did not read;
- the summary is written with the model that request went to;
- that request, the prompt and the summary's output cap fit the window;
- the compaction is not recovering from an overflow (that request is what
  did not fit).

Otherwise the summary reads the conversation as text
(``Summarizer._llm_summary``).

What is remembered is a whole request with its images and the credential it
was sent with (another one would miss the cache), so it is bounded: a
branch's latest request only, and while its turn runs also the last one of
the turn before, which a compaction between the turn's steps forks (that
turn's own message is not on the chain it covers); :data:`_MAX_BYTES` in all
with the least recently sent dropped first; and :data:`_MAX_AGE_S` of age. A
deleted conversation, and a chain that was just compacted, drop theirs at
once.
"""
from __future__ import annotations

import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, replace
from typing import Any, Iterable, Optional

from openprogram.runtime.context import request_history

#: Requests remembered per conversation, its latest branches' first.
_PER_SESSION = 4
#: Requests remembered at once.
_ENTRIES = 64
#: Text and media remembered at once. The latest request is kept whatever its
#: size: it is the one a compaction asks for next.
_MAX_BYTES = 128 * 1024 * 1024
#: Twice the longest prompt-cache lifetime (Anthropic's 1h): past it a fork
#: reads nothing from the cache.
_MAX_AGE_S = 2 * 60 * 60.0
#: Output a summary request may think with, beside the summary itself.
_THINKING_TOKENS = 16_000


@dataclass(frozen=True)
class ForkSource:
    """A turn's last request: what the summary request sends again."""

    anchor_id: str
    model_key: str
    context: Any
    session_id: Optional[str]
    recorded_at: float
    options: Any = None
    size: int = 0
    # The model and every option it was sent with, and when it went out: what
    # sending the same request again to keep its cache needs
    # (``conversation/cache_refresh.py``).
    model: Any = None
    sent: Any = None
    sent_at: float = 0.0


_lock = threading.Lock()
#: By conversation, branch and turn, least recently sent first.
_requests: "OrderedDict[tuple[str, str, str], ForkSource]" = OrderedDict()


def _request_bytes(context: Any) -> int:
    """About what a request's text and media hold in memory."""
    return (len(getattr(context, "system_prompt", None) or "")
            + request_history.history_bytes(getattr(context, "messages", None) or []))


def drop_expired(now: Optional[float] = None) -> int:
    """Drop the requests past :data:`_MAX_AGE_S`; how many were dropped.

    Every use does it, and the Worker's idle reaper for one that is idle.
    """
    oldest = (time.time() if now is None else now) - _MAX_AGE_S
    with _lock:
        expired = [key for key, source in _requests.items() if source.recorded_at < oldest]
        for key in expired:
            del _requests[key]
    request_history.drop_unused()
    return len(expired)


def model_key(model: Any) -> str:
    return f"{getattr(model, 'provider', '')}/{getattr(model, 'id', '') or model}"


def _fork_option_snapshot(options: Any) -> Optional[dict[str, Any]]:
    if options is None:
        return None
    if isinstance(options, dict):
        src = options
    else:
        src = {
            key: getattr(options, key, None)
            for key in ("api_key", "headers", "transport", "max_retry_delay_ms")
        }
    snap = {k: v for k, v in src.items() if v is not None}
    return snap or None


def remember_request(
    session_id: Optional[str],
    anchor_id: Optional[str],
    model: Any,
    context: Any,
    options: Any = None,
    *,
    branch_id: Optional[str] = None,
    ended: bool = False,
) -> None:
    """Record the request a conversation turn (its message ``anchor_id``) just
    sent, in place of the turn's earlier one. ``ended``: the reply ended the
    turn, and what its branch sent before goes too."""
    if not session_id or not anchor_id or context is None:
        return
    from openprogram.models.providers.types import SimpleStreamOptions
    source = ForkSource(
        anchor_id,
        model_key(model),
        context,
        session_id,
        time.time(),
        options=_fork_option_snapshot(options),
        size=_request_bytes(context),
        model=model,
        sent=options.model_copy(update={"signal": None}) if isinstance(options, SimpleStreamOptions) else None,
        sent_at=time.time(),
    )
    drop_expired()
    branch = (session_id, branch_id or "")
    with _lock:
        begun = _requests.pop((*branch, anchor_id), None)
        if ended and begun is not None:  # The reply of the request recorded when it went out.
            source = replace(source, sent_at=begun.sent_at)
        before = [other for other in _requests if other[:2] == branch]
        for other in before if ended else before[:-1]:
            del _requests[other]
        _requests[(*branch, anchor_id)] = source
        mine = [other for other in _requests if other[0] == session_id]
        for other in mine[:-_PER_SESSION]:
            del _requests[other]
        held = sum(kept.size for kept in _requests.values())
        while len(_requests) > 1 and (len(_requests) > _ENTRIES or held > _MAX_BYTES):
            _, dropped = _requests.popitem(last=False)
            held -= dropped.size


def forget(session_id: Optional[str] = None, *, anchor_ids: Optional[Iterable[str]] = None) -> None:
    """Drop what is remembered: all, one conversation's, or of that one only
    the requests of the turns ``anchor_ids`` (a chain that was compacted)."""
    chain = None if anchor_ids is None else set(anchor_ids)
    with _lock:
        dropped = [_requests.pop(key) for key, source in list(_requests.items())
                   if session_id in (None, key[0]) and (chain is None or source.anchor_id in chain)]
    for source in dropped:
        request_history.forget(getattr(source.context, "messages", None) or [])


def _thinking_to_repeat(source: ForkSource, model: Any) -> dict[str, Any]:
    """The thinking setting the request was sent with, where a summary request
    must repeat it: it is part of what Claude caches, and a request without it
    reads none of the messages from the cache. A model that thinks to a budget
    is left out, because the budget depends on the output cap, which differs."""
    from openprogram.models.providers.shared.simple_options import claude_supports_adaptive_thinking
    from openprogram.models.providers.types import is_reasoning_enabled

    reasoning = getattr(source.sent, "reasoning", None)
    if not is_reasoning_enabled(reasoning) or not claude_supports_adaptive_thinking(model.id):
        return {}
    return {"reasoning": reasoning}


def _options_to_repeat(source: ForkSource, model: Any) -> dict[str, Any]:
    """The other options that are part of the cached prefix: a request without
    them is another prefix to the provider. The provider's own web search is a
    tool of the request; the tool choice and the speed belong to what Claude
    caches. A forced tool call is left out, since the summary is text."""
    sent, repeated = source.sent, {}
    if sent is None:
        return repeated
    if sent.web_search:
        repeated["web_search"] = True
    if model.api == "anthropic-messages":
        repeated["service_tier"] = sent.service_tier
        repeated["parallel_tool_calls"] = sent.parallel_tool_calls
        if sent.tool_choice in ("auto", "none"):
            repeated["tool_choice"] = sent.tool_choice
    return repeated


def last_request(session_id: str, anchor_id: str) -> Optional[ForkSource]:
    """The remembered request of the turn ``anchor_id``, while its branch has
    sent none since: None once a later turn has, or it was dropped."""
    with _lock:
        newest = {key[1]: key for key in _requests if key[0] == session_id}
        return next((_requests[key] for key in newest.values() if key[2] == anchor_id), None)


def fork_source(session_id: str, chain_ids: Iterable[str], model: Any, *,
                prompt: str, output_tokens: int,
                covered_ids: Optional[Iterable[str]] = None) -> Optional[ForkSource]:
    """The remembered request a summary of this chain may fork, or None."""
    from openprogram.runtime.context.scope import memory_readable
    if not memory_readable():
        # The forked request carries recalled memory; with memory off the
        # summary is built from a render that leaves it out.
        return None
    chain_list = list(chain_ids)
    chain = set(chain_list)
    pos = {nid: idx for idx, nid in enumerate(chain_list)}
    min_pos = -1
    if covered_ids is not None:
        covered_positions = [pos[cid] for cid in covered_ids if cid in pos]
        if covered_positions:
            min_pos = max(covered_positions)
    drop_expired()
    with _lock:
        per = [source for key, source in _requests.items() if key[0] == session_id]
    candidates = [
        s for s in per
        if s.anchor_id in chain
        and s.model_key == model_key(model)
        and (min_pos < 0 or pos.get(s.anchor_id, -1) >= min_pos)
    ]
    if not candidates:
        return None
    source = max(candidates, key=lambda s: s.recorded_at)
    from openprogram.runtime.context.token_accounting import measure
    from openprogram.runtime.context.token_accounting.budget import BudgetAllocator
    from openprogram.runtime.context.token_accounting.tokens import _text_tokens, real_context_window
    window = real_context_window(model)
    messages = getattr(source.context, "messages", None) or []
    used = BudgetAllocator().allocate(
        context_window=window,
        system_prompt=getattr(source.context, "system_prompt", None) or "",
        history=messages,
        tools=list(getattr(source.context, "tools", None) or []),
        history_tokens=request_history.history_tokens(messages),
    ).input_used
    used = measure.request_size(used, measure.latest(session_id, model))
    if used + _text_tokens(prompt) + output_tokens > window - max(256, window // 20):
        return None
    return source


async def summarize_by_fork(source: ForkSource, model: Any, *, prompt: str, nudge: str,
                            max_tokens: int, cancel_event: Optional[threading.Event]) -> str:
    """The summary written as one more turn of ``source``'s request.

    A reply without every section (a tool call counts as one) is asked once
    more with ``nudge``; still without them, it fails. A reply that reaches
    its cap fails (``SummaryTruncated``).
    """
    import asyncio

    from openprogram.models.providers.types import SimpleStreamOptions, TextContent, ToolCall, UserMessage
    from openprogram.models.usage import usage_scope
    from openprogram.runtime.context.compaction.bounded_summary import (
        SummaryIncomplete,
        SummaryTruncated,
        summary_reply,
    )
    from openprogram.runtime.context.compaction.prompts import missing_sections

    opts_extra = dict(source.options) if isinstance(source.options, dict) else {}
    thinking = _thinking_to_repeat(source, model)
    # The thinking counts towards the output cap, and the summary keeps its own share.
    output = min(max_tokens + (_THINKING_TOKENS if thinking else 0), model.max_tokens)
    asks = [prompt, prompt + "\n\n" + nudge]
    text = ""
    for ask in asks:
        if cancel_event is not None and cancel_event.is_set():
            raise asyncio.CancelledError()
        context = source.context.model_copy(update={"messages": [
            *source.context.messages,
            UserMessage(content=[TextContent(text=ask)], timestamp=int(time.time() * 1000)),
        ]})
        options = SimpleStreamOptions(
            max_tokens=output,
            signal=cancel_event,
            session_id=source.session_id,
            **{**opts_extra, **thinking, **_options_to_repeat(source, model)},
        )
        with usage_scope(call_kind="summarize"):
            response = await summary_reply(model, context, options)
        if response.stop_reason == "aborted" or (cancel_event is not None and cancel_event.is_set()):
            raise asyncio.CancelledError()
        if response.stop_reason == "length":
            raise SummaryTruncated("Summary reached its output cap before it ended")
        if response.stop_reason == "error":
            raise RuntimeError(response.error_message or "summary request failed")
        called = any(isinstance(block, ToolCall) for block in response.content)
        text = "\n".join(b.text for b in response.content if isinstance(b, TextContent)).strip()
        if text and not called and not missing_sections(text):
            return text
    raise SummaryIncomplete("Summary is missing sections after a reminder")


__all__ = ["ForkSource", "remember_request", "forget", "drop_expired", "last_request", "fork_source", "summarize_by_fork", "model_key"]
