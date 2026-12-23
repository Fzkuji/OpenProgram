"""Bound text summarization without dropping any source on overflow.

A summary request runs as long as its stream keeps producing: it fails
only after :data:`SUMMARY_IDLE_S` seconds without an event, so a slow model
on a large conversation finishes while a stalled stream does not hold the
caller. A set ``signal`` closes the stream at once instead of waiting for
the next event.
"""
from __future__ import annotations

import asyncio
import contextlib
from functools import partial

from openprogram.runtime.context.token_accounting.tokens import _text_tokens, estimate_history_tokens, real_context_window
from openprogram.models.providers.types import Context, SimpleStreamOptions, TextContent, UserMessage
from openprogram.models.providers.failures.overflow import is_context_overflow

#: Seconds a summary stream may go without an event before it fails.
SUMMARY_IDLE_S = 60.0


#: Output-cap retries before giving up (Claude Code pattern: ask for a
#: shorter summary up to three times before failing).
MAX_TRUNCATION_RETRIES = 3
_SHORTER_SUMMARY_INSTRUCTION = (
    "\n\nYour previous summary reached the output token limit before ending. "
    "Write a tighter, more concise summary that preserves all required sections "
    "and finishes well below the output limit."
)
_FINAL_SHORT_SUMMARY_INSTRUCTION = (
    "\n\nFINAL ATTEMPT: Previous summaries hit the output token limit. "
    "Be drastically more concise—keep only essential decisions, file paths, "
    "open errors, and next steps so the response finishes cleanly."
)


class SummaryTruncated(ValueError):
    """The summary stopped at its output cap: it is incomplete, so it fails."""


class SummaryIncomplete(ValueError):
    """A summary reply left out a required section, after one reminder."""
_POLL_S = 0.05


async def summary_reply(model, context, options: SimpleStreamOptions, *,
                        idle_s: float = SUMMARY_IDLE_S):
    """One summary request's final message, read off its stream.

    The stream is read in one task (its context variables are set and reset
    there) and that task is cancelled, closing the stream, as soon as
    ``options.signal`` is set or no event has arrived for ``idle_s`` seconds.
    """
    from openprogram.models import providers
    from openprogram.models.providers.streaming.stream import _extract_final

    loop = asyncio.get_running_loop()
    last_event = [loop.time()]

    async def read():
        final = None
        async for event in providers.stream_simple(model, context, options):
            last_event[0] = loop.time()
            final = _extract_final(event) or final
        return final

    reader = asyncio.ensure_future(read())
    signal = options.signal
    try:
        while not reader.done():
            await asyncio.wait([reader], timeout=_POLL_S)
            if reader.done():
                break
            if signal is not None and signal.is_set():
                raise asyncio.CancelledError()
            if loop.time() - last_event[0] > idle_s:
                raise TimeoutError(f'Summary stream produced nothing for {idle_s:.0f}s')
    finally:
        if not reader.done():
            reader.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await reader
    final = reader.result()
    if final is None:
        raise RuntimeError('Stream completed without a final message')
    return final


#: Counts after which the longest prefix found so far is taken.
_CUT_COUNTS = 4


async def _fitting_prefix(count, length: int, limit: int, fixed: int, signal) -> int:
    """How many characters of a source fit in ``limit`` tokens, 0 for none.

    ``count(size)`` is the tokens of a request with the first ``size`` of the
    source's ``length`` characters, ``fixed`` of them without any. Every
    count encodes its prefix anew, so the cut is worked out from the tokens
    per character measured so far, and one within a tenth of the limit is
    taken. A count runs off the event loop, and a stop is seen after it.
    """
    size = min(length, 8 * limit)  # few texts hold more characters per token
    fits, fits_tokens, over, over_tokens, counted = 0, min(fixed, limit), None, 0, 0
    while size > fits:
        tokens = await asyncio.to_thread(count, size)
        counted += 1
        if signal is not None and signal.is_set():
            raise asyncio.CancelledError()
        if tokens <= limit:
            fits, fits_tokens = size, tokens
        else:
            over, over_tokens = size, tokens
        if fits and (counted >= _CUT_COUNTS or fits_tokens >= 0.9 * limit):
            break
        if over is None:
            size = min(length, 4 * size)
            continue
        share = max(0.0, 0.96 * limit - fits_tokens) / max(1, over_tokens - fits_tokens)
        size = fits + min(over - fits - 1, max(1, int((over - fits) * share)))
        if counted >= _CUT_COUNTS - 1 and not fits:
            size = min(size, over // 2)
    return fits


async def summarize_text(text, model, options: SimpleStreamOptions, *, instruction: str,
                         max_tokens: int, remaining: list[int] | None = None) -> str:
    """Roll a bounded summary over every character; commit only on success.

    The mutable call allowance lets a request share one budget across evidence
    summaries and its final checkpoint. Provider overflow retries consume that
    same allowance. Authentication and other provider errors are not retried.
    Each request may run as long as its stream keeps producing
    (:func:`summary_reply`).
    """
    from openprogram.models.providers.failures.overflow import is_overflow_error
    from openprogram.models.usage import usage_scope

    window = real_context_window(model)
    # The caller's cap within the model's output cap, and never more than a
    # quarter of the window, so the source keeps room in a small window.
    output = min(max_tokens, model.max_tokens, max(1, window // 4))
    remaining = remaining if remaining is not None else [32]
    summary = ''
    position = 0
    source_cap = len(text)
    truncation_retries = 0

    def _active_instruction() -> str:
        if truncation_retries <= 0:
            return instruction
        if truncation_retries >= MAX_TRUNCATION_RETRIES:
            return instruction + _FINAL_SHORT_SUMMARY_INSTRUCTION
        return instruction + _SHORTER_SUMMARY_INSTRUCTION

    def context_for(chunk, active_instruction: str):
        # Prior output is data too: never upgrade a generated summary to system.
        prompt = (f'<previous-summary>\n{summary}\n</previous-summary>\n'
                  f'<source>\n{chunk}\n</source>')
        return Context(system_prompt=active_instruction, messages=[UserMessage(
            content=[TextContent(text=prompt)], timestamp=0)])

    def prefix_tokens(start: int, active_instruction: str, size: int) -> int:
        return estimate_history_tokens(context_for(text[start:start + size], active_instruction).messages)

    while position < len(text):
        if options.signal is not None and options.signal.is_set():
            raise asyncio.CancelledError()
        active_instruction = _active_instruction()
        limit = window - output - max(256, window // 20) - _text_tokens(active_instruction)
        lo = await _fitting_prefix(
            partial(prefix_tokens, position, active_instruction),
            min(len(text) - position, source_cap), limit, _text_tokens(summary) + 32, options.signal,
        )
        if lo == 0:
            raise ValueError('No input capacity for summarization')
        if remaining[0] <= 0:
            raise ValueError('Summary request budget exhausted')
        remaining[0] -= 1
        chunk = text[position:position + lo]
        context = context_for(chunk, active_instruction)
        summary_options = SimpleStreamOptions(
            max_tokens=output, signal=options.signal, api_key=options.api_key,
            headers=options.headers, transport=options.transport,
            max_retry_delay_ms=options.max_retry_delay_ms,
        )
        try:
            with usage_scope(call_kind='summarize'):
                response = await summary_reply(model, context, summary_options)
        except Exception as exc:
            if not is_overflow_error(exc) or lo <= 1:
                raise
            source_cap = lo // 2
            continue
        if response.stop_reason == 'aborted' or (options.signal is not None and options.signal.is_set()):
            raise asyncio.CancelledError()
        if is_context_overflow(response):
            if lo <= 1:
                raise ValueError('Summary input exceeds provider context window')
            source_cap = lo // 2
            continue
        result = '\n'.join(b.text for b in response.content if isinstance(b, TextContent))
        if response.stop_reason == 'length':
            truncation_retries += 1
            if truncation_retries <= MAX_TRUNCATION_RETRIES and remaining[0] > 0:
                continue
            raise SummaryTruncated('Summary reached its output cap before it ended')
        if response.stop_reason in {'error', 'toolUse'} or not result.strip():
            raise ValueError('Summarizer did not produce a complete bounded result')
        summary = result
        position += lo
        truncation_retries = 0
    return summary
