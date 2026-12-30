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
#: Maximum window over which ``conversation/cache_refresh.py`` may keep a short
#: explicit prompt cache warm while resting (6 refreshes x 5 minutes).
_CACHE_REFRESH_MAX_WINDOW_S = 30 * 60.0
#: Wire APIs whose reasoning effort is an effort string (not tied to max_tokens).
_EFFORT_PARITY_APIS = frozenset({
    "openai-responses",
    "openai-codex",
    "azure-openai-responses",
})
#: Wire APIs where tool_choice and parallel_tool_calls are echoed on forked
#: summaries to preserve cached wire prefix parity. (``service_tier`` is part
#: of the cached prefix on Anthropic only.)
_OPTION_PARITY_APIS = frozenset({
    "anthropic-messages",
    "openai-responses",
    "openai-codex",
    "azure-openai-responses",
})
_XAI_PROVIDERS = frozenset({"xai", "xai-subscription"})


def _is_xai(model: Any) -> bool:
    return str(getattr(model, "provider", None) or "").strip().lower() in _XAI_PROVIDERS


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
    # Last time ``touch_cache`` recorded a successful cache refresh on this
    # remembered request (0.0 when no refresh has been recorded).
    cache_refreshed_at: float = 0.0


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
    now = time.time()
    source = ForkSource(
        anchor_id,
        model_key(model),
        context,
        session_id,
        now,
        options=_fork_option_snapshot(options),
        size=_request_bytes(context),
        model=model,
        sent=options.model_copy(update={"signal": None}) if isinstance(options, SimpleStreamOptions) else None,
        sent_at=now,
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
    must repeat it to reuse the cached wire prefix and preserve reasoning
    streaming behaviour.

    - Claude adaptive models: effort-based thinking is part of the cached
      prefix and independent of ``max_tokens``. Budget-thinking Claude models
      are left out because their budget follows the output cap, which differs.
    - OpenAI Responses, OpenAI Codex, Azure Responses and xAI reasoning models:
      effort is an effort string independent of ``max_tokens``; omitting it can
      break prefix parity and drop ``summary: "auto"`` reasoning deltas.
    """
    from openprogram.models.providers.shared.simple_options import claude_supports_adaptive_thinking
    from openprogram.models.providers.types import is_reasoning_enabled

    reasoning = getattr(source.sent, "reasoning", None)
    if reasoning is None:
        return {}
    if claude_supports_adaptive_thinking(getattr(model, "id", None)):
        return {"reasoning": reasoning} if is_reasoning_enabled(reasoning) else {}
    api = getattr(model, "api", None)
    if getattr(model, "reasoning", False) and (api in _EFFORT_PARITY_APIS or _is_xai(model)):
        if is_reasoning_enabled(reasoning) or str(reasoning).strip().lower() in ("off", "none"):
            return {"reasoning": reasoning}
    return {}


def touch_cache(
    session_id: str,
    anchor_id: str,
    *,
    refreshed_at: Optional[float] = None,
) -> bool:
    """Record that the cached prefix of ``(session_id, anchor_id)`` was refreshed.

    Called by ``conversation/cache_refresh.py`` after a successful keep-alive
    read so :func:`fork_source` knows the cache TTL restarted without mutating
    ``sent_at``. Returns ``True`` if a remembered request was updated.
    """
    stamp = time.time() if refreshed_at is None else float(refreshed_at)
    updated = False
    with _lock:
        for key, source in list(_requests.items()):
            if key[0] == session_id and key[2] == anchor_id:
                _requests[key] = replace(
                    source,
                    cache_refreshed_at=max(source.cache_refreshed_at, stamp),
                )
                updated = True
    return updated


def _options_to_repeat(source: ForkSource, model: Any) -> dict[str, Any]:
    """The other options that are part of the cached prefix: a request without
    them risks a prefix break.

    ``web_search`` adds the provider's search tool; ``cache_retention`` sets
    cache lifetime/retention; ``parallel_tool_calls`` and non-forced
    ``tool_choice`` (``"auto"`` / ``"none"``) are mirrored across Anthropic,
    OpenAI Responses, OpenAI Codex, Azure Responses and xAI. ``service_tier``
    is mirrored on Anthropic only (where speed belongs to the cached prefix;
    OpenAI summaries do not pay priority pricing for no cache benefit). A
    forced tool call (``"required"`` or a named function) is left out since
    the summary must be text.
    """
    sent, repeated = source.sent, {}
    if sent is None:
        return repeated
    if sent.web_search:
        repeated["web_search"] = True
    if getattr(sent, "cache_retention", None) is not None:
        repeated["cache_retention"] = sent.cache_retention
    api = getattr(model, "api", None)
    if api == "anthropic-messages" and sent.service_tier is not None:
        repeated["service_tier"] = sent.service_tier
    if api in _OPTION_PARITY_APIS or _is_xai(model):
        if sent.parallel_tool_calls is not None:
            repeated["parallel_tool_calls"] = sent.parallel_tool_calls
        if sent.tool_choice in ("auto", "none"):
            repeated["tool_choice"] = sent.tool_choice
    return repeated


def _may_be_kept_warm_by_refresh(source: ForkSource, model: Any, provider: str, effective: str) -> bool:
    """Whether ``conversation/cache_refresh.py`` may be keeping a short explicit
    cache warm without having explicitly called :func:`touch_cache` yet."""
    from openprogram.models.providers.settings.cache_spec import cache_mode
    from openprogram.models.providers.shared.simple_options import claude_supports_adaptive_thinking
    from openprogram.models.providers.types import is_reasoning_enabled

    if source.cache_refreshed_at > 0 or effective != "short" or cache_mode(provider) != "explicit":
        return False
    sent = source.sent
    if sent is not None:
        if getattr(sent, "response_format", None) is not None:
            return False
        if is_reasoning_enabled(getattr(sent, "reasoning", None)) and not claude_supports_adaptive_thinking(
            getattr(model, "id", None)
        ):
            return False
    try:
        from openprogram.state.settings import setting_value
        return bool(setting_value("models.prompt_cache_refresh"))
    except Exception:
        return False


def _cache_ttl_seconds(source: ForkSource, model: Any) -> Optional[float]:
    """Known prompt-cache TTL in seconds for ``(source, model)``, or None when
    the provider does not declare a fixed short TTL.

    Returns ``0.0`` when the original request explicitly disabled caching
    (``cache_retention="none"``). When ``models.prompt_cache_refresh`` is on
    for a short explicit cache and :func:`touch_cache` has not been recorded
    yet, bounds freshness to :data:`_CACHE_REFRESH_MAX_WINDOW_S` (30 minutes)
    so resting caches kept warm by ``cache_refresh`` are not falsely expired
    at 5 minutes.
    """
    from openprogram.models.providers.settings.cache_spec import (
        cache_mode, get_cache_spec, ttl_for_retention, with_lifetime_setting,
    )

    sent_retention = getattr(source.sent, "cache_retention", None)
    if sent_retention == "none":
        return 0.0
    provider = getattr(model, "provider", None) or ""
    spec = get_cache_spec(provider)
    lifetime = spec.get("lifetime_seconds")
    if not lifetime:
        return None
    effective = with_lifetime_setting(sent_retention)
    if effective == "long" and cache_mode(provider) == "explicit":
        ttl_label = ttl_for_retention(provider, "long")
        if ttl_label == "1h":
            return 3600.0
        if ttl_label == "24h":
            return 86400.0
    ttl = float(lifetime)
    if _may_be_kept_warm_by_refresh(source, model, provider, effective):
        return max(ttl, _CACHE_REFRESH_MAX_WINDOW_S)
    return ttl


def _is_cache_fresh(source: ForkSource, model: Any, *, now: Optional[float] = None) -> bool:
    """Whether ``source`` is still within the provider's declared prompt-cache TTL."""
    ttl = _cache_ttl_seconds(source, model)
    if ttl is None:
        return True
    if ttl <= 0:
        return False
    current = time.time() if now is None else now
    written_at = max(source.cache_refreshed_at, source.sent_at or source.recorded_at)
    return (current - written_at) <= ttl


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
    now = time.time()
    drop_expired(now=now)
    with _lock:
        per = [source for key, source in _requests.items() if key[0] == session_id]
    candidates = [
        s for s in per
        if s.anchor_id in chain
        and s.model_key == model_key(model)
        and (min_pos < 0 or pos.get(s.anchor_id, -1) >= min_pos)
        and _is_cache_fresh(s, model, now=now)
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

    from openprogram.models.providers.types import (
        SimpleStreamOptions, TextContent, ToolCall, UserMessage, is_reasoning_enabled,
    )
    from openprogram.models.usage import usage_scope
    from openprogram.runtime.context.compaction.bounded_summary import (
        SummaryIncomplete,
        SummaryTruncated,
        summary_reply,
    )
    from openprogram.runtime.context.compaction.prompts import missing_sections

    opts_extra = dict(source.options) if isinstance(source.options, dict) else {}
    thinking = _thinking_to_repeat(source, model)
    # Active thinking counts towards the output cap, so the summary keeps its own share.
    thinking_active = is_reasoning_enabled(thinking.get("reasoning"))
    output = min(max_tokens + (_THINKING_TOKENS if thinking_active else 0), model.max_tokens)
    session_key = getattr(source.sent, "session_id", None) or source.session_id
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
            session_id=session_key,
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


__all__ = [
    "ForkSource", "remember_request", "touch_cache", "forget", "drop_expired",
    "last_request", "fork_source", "summarize_by_fork", "model_key",
]
