"""Summary streams split initial TTFT waiting from inter-event stall detection.

Large 200K-800K prompts can spend >60s in prefill and reasoning startup before
the first streamed content event arrives, while a stream that stalls mid-reply
should still abort promptly at 60s.
"""
from __future__ import annotations

import asyncio
import threading

import pytest

from openprogram.models.providers.types import (
    AssistantMessage, Context, Model, SimpleStreamOptions, TextContent, UserMessage,
)
from openprogram.runtime.context.compaction import bounded_summary

MODEL = Model(
    id="gpt-6.1-terra",
    name="gpt-6.1-terra",
    api="openai-responses",
    provider="openai",
    base_url="https://example.invalid",
    context_window=1_000_000,
    max_tokens=64_000,
)


def _done_msg(text: str = "summary text") -> AssistantMessage:
    return AssistantMessage(
        content=[TextContent(text=text)],
        api=MODEL.api,
        provider=MODEL.provider,
        model=MODEL.id,
        timestamp=0,
    )


class _VirtualClockLoop:
    """Delegate every loop attribute to the real loop while controlling ``time()``."""

    def __init__(self, real_loop, clock: list[float]) -> None:
        self._real = real_loop
        self._clock = clock

    def time(self) -> float:
        return self._clock[0]

    def __getattr__(self, name: str):
        return getattr(self._real, name)


def _run_with_virtual_clock(monkeypatch, coro_fn, clock: list[float]):
    """Run ``coro_fn()`` under a deterministic virtual clock (zero real sleeps)."""
    monkeypatch.setattr(bounded_summary, "_POLL_S", 0.0)

    async def _driver():
        real_loop = asyncio.get_running_loop()
        proxy = _VirtualClockLoop(real_loop, clock)
        monkeypatch.setattr(bounded_summary.asyncio, "get_running_loop", lambda: proxy)
        try:
            return await coro_fn()
        finally:
            monkeypatch.setattr(bounded_summary.asyncio, "get_running_loop", lambda: real_loop)

    return asyncio.run(_driver())


def test_backwards_compatible_exports_and_ttft_scaling():
    assert bounded_summary.SUMMARY_IDLE_S == 60.0
    assert bounded_summary.SUMMARY_INTER_EVENT_IDLE_S == 60.0
    assert bounded_summary.SUMMARY_FIRST_EVENT_MIN_S == 90.0
    assert bounded_summary.SUMMARY_FIRST_EVENT_MAX_S == 240.0

    # Small prompts clamp at 90s; 825K prompt gets 225s; huge prompts clamp at 240s.
    assert bounded_summary.first_event_idle_s(0) == 90.0
    assert bounded_summary.first_event_idle_s(100_000) == 90.0
    assert bounded_summary.first_event_idle_s(150_000) == 90.0
    assert bounded_summary.first_event_idle_s(200_000) == 100.0
    assert bounded_summary.first_event_idle_s(400_000) == 140.0
    assert bounded_summary.first_event_idle_s(825_000) == 225.0
    assert bounded_summary.first_event_idle_s(1_200_000) == 240.0
    assert bounded_summary.first_event_idle_s(-50) == 90.0


def test_large_prompt_waits_past_60s_before_first_event(monkeypatch):
    """An 825K-token fork whose first event arrives at 75s (>60s) succeeds
    under the scaled 225s first-event window instead of aborting at 60s.

    Also verifies that a local ``start`` prelude event emitted before HTTP I/O
    does not prematurely shrink the watchdog down to 60s.
    """
    clock = [0.0]
    ctx = Context(messages=[UserMessage(content="summarize", timestamp=1)])

    async def stream(_model, _context, _options=None):
        yield {"type": "start", "partial": _done_msg("")}
        # Advance clock to 75s (> 60s old idle limit, < 225s TTFT limit) and yield to watchdog.
        clock[0] = 75.0
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        yield {"type": "thinking_delta", "delta": "reasoning..."}
        clock[0] = 120.0  # +45s < 60s inter-event
        await asyncio.sleep(0)
        yield {"type": "text_delta", "delta": "summary text"}
        yield {"type": "done", "message": _done_msg("summary text")}

    monkeypatch.setattr("openprogram.models.providers.stream_simple", stream)
    reply = _run_with_virtual_clock(
        monkeypatch,
        lambda: bounded_summary.summary_reply(MODEL, ctx, SimpleStreamOptions(), input_tokens=825_000),
        clock,
    )
    assert reply.content[0].text == "summary text"


@pytest.mark.parametrize("block_open_event", ["thinking_start", "text_start"])
def test_thinking_start_and_text_start_do_not_shrink_ttft_window(monkeypatch, block_open_event):
    """Providers emit ``thinking_start`` / ``text_start`` as soon as an output
    item opens (before any deltas stream). Silent encrypted reasoning lasting
    past 60s after ``thinking_start`` must remain under the scaled TTFT window."""
    clock = [0.0]
    ctx = Context(messages=[UserMessage(content="summarize", timestamp=1)])

    async def stream(_model, _context, _options=None):
        yield {"type": "start", "partial": _done_msg("")}
        clock[0] = 2.0
        yield {"type": block_open_event, "content_index": 0, "partial": _done_msg("")}
        # 75s silent encrypted reasoning after block open (> 60s inter-event, < 225s TTFT).
        clock[0] = 77.0
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        yield {"type": "text_delta", "delta": "summary after silent reasoning"}
        yield {"type": "done", "message": _done_msg("summary after silent reasoning")}

    monkeypatch.setattr("openprogram.models.providers.stream_simple", stream)
    reply = _run_with_virtual_clock(
        monkeypatch,
        lambda: bounded_summary.summary_reply(MODEL, ctx, SimpleStreamOptions(), input_tokens=825_000),
        clock,
    )
    assert reply.content[0].text == "summary after silent reasoning"


def test_keepalive_and_thinking_events_reset_idle_watchdog(monkeypatch):
    """Continuous response.created, keepalive, and thinking_delta events keep
    the summary stream alive across 400+ virtual seconds."""
    clock = [0.0]
    ctx = Context(messages=[UserMessage(content="summarize", timestamp=1)])

    async def stream(_model, _context, _options=None):
        yield {"type": "start", "partial": _done_msg("")}
        clock[0] = 80.0
        await asyncio.sleep(0)
        yield {"type": "response.created"}
        clock[0] = 180.0  # +100s < 225s TTFT (response.created keeps first-event phase)
        await asyncio.sleep(0)
        yield {"type": "thinking_delta", "delta": "step 1"}
        for step in range(4):
            clock[0] += 50.0  # each gap 50s < 60s inter-event; total +200s
            await asyncio.sleep(0)
            yield {"type": "keepalive" if step % 2 == 0 else "thinking_delta", "delta": "..."}
        clock[0] += 40.0
        await asyncio.sleep(0)
        yield {"type": "text_delta", "delta": "final recap"}
        yield {"type": "done", "message": _done_msg("final recap")}

    monkeypatch.setattr("openprogram.models.providers.stream_simple", stream)
    reply = _run_with_virtual_clock(
        monkeypatch,
        lambda: bounded_summary.summary_reply(MODEL, ctx, SimpleStreamOptions(), input_tokens=825_000),
        clock,
    )
    assert reply.content[0].text == "final recap"


def test_stalling_after_streaming_starts_aborts_at_inter_event_timeout(monkeypatch):
    """Once streaming content starts, a 61s stall aborts at the 60s inter-event
    bound without waiting for the 225s first-event bound."""
    clock = [0.0]
    ctx = Context(messages=[UserMessage(content="summarize", timestamp=1)])

    async def stalled_mid_stream(_model, _context, _options=None):
        yield {"type": "start", "partial": _done_msg("")}
        clock[0] = 10.0
        yield {"type": "text_delta", "delta": "half"}
        await asyncio.sleep(0)
        # Stall for 61s (> 60s inter-event, << 225s first-event).
        clock[0] = 71.0
        await asyncio.Future()  # never completes; watchdog must cancel
        yield {"type": "done", "message": _done_msg()}

    monkeypatch.setattr("openprogram.models.providers.stream_simple", stalled_mid_stream)
    with pytest.raises(TimeoutError, match=r"60s \(between stream events\)"):
        _run_with_virtual_clock(
            monkeypatch,
            lambda: bounded_summary.summary_reply(MODEL, ctx, SimpleStreamOptions(), input_tokens=825_000),
            clock,
        )


def test_stalling_before_first_event_aborts_at_first_event_timeout(monkeypatch):
    clock = [0.0]
    ctx = Context(messages=[UserMessage(content="summarize", timestamp=1)])

    async def silent_stream(_model, _context, _options=None):
        yield {"type": "start", "partial": _done_msg("")}
        clock[0] = 220.0  # < 225s: still alive
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        clock[0] = 226.0  # > 225s: must abort
        await asyncio.Future()
        yield {"type": "done", "message": _done_msg()}

    monkeypatch.setattr("openprogram.models.providers.stream_simple", silent_stream)
    with pytest.raises(TimeoutError, match=r"225s \(before first event\)"):
        _run_with_virtual_clock(
            monkeypatch,
            lambda: bounded_summary.summary_reply(MODEL, ctx, SimpleStreamOptions(), input_tokens=825_000),
            clock,
        )


def test_explicit_idle_s_overrides_both_windows(monkeypatch):
    """Callers passing explicit ``idle_s`` (e.g. cache_refresh) retain a single flat bound."""
    clock = [0.0]
    ctx = Context(messages=[UserMessage(content="ping", timestamp=1)])

    async def silent_stream(_model, _context, _options=None):
        yield {"type": "start", "partial": _done_msg("")}
        clock[0] = 61.0
        await asyncio.Future()
        yield {"type": "done", "message": _done_msg()}

    monkeypatch.setattr("openprogram.models.providers.stream_simple", silent_stream)
    with pytest.raises(TimeoutError, match=r"60s \(before first event\)"):
        _run_with_virtual_clock(
            monkeypatch,
            lambda: bounded_summary.summary_reply(
                MODEL, ctx, SimpleStreamOptions(), idle_s=60.0, input_tokens=825_000,
            ),
            clock,
        )


def test_retry_restart_restores_first_event_window(monkeypatch):
    """A transport retry with ``restart=True`` gives the new attempt the full TTFT window."""
    clock = [0.0]
    ctx = Context(messages=[UserMessage(content="summarize", timestamp=1)])

    async def retried_stream(_model, _context, _options=None):
        yield {"type": "text_delta", "delta": "partial"}
        clock[0] = 10.0
        yield {"type": "retry", "restart": True}
        clock[0] = 120.0  # +110s > 60s inter-event, < 225s first-event
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        yield {"type": "done", "message": _done_msg("recovered")}

    monkeypatch.setattr("openprogram.models.providers.stream_simple", retried_stream)
    reply = _run_with_virtual_clock(
        monkeypatch,
        lambda: bounded_summary.summary_reply(MODEL, ctx, SimpleStreamOptions(), input_tokens=825_000),
        clock,
    )
    assert reply.content[0].text == "recovered"


def test_default_summary_reply_scales_first_event_from_measured_prompt_size(monkeypatch):
    """Calling ``summary_reply(model, context, options)`` with 3 args automatically
    scales its TTFT window using context size and calibrated measure anchors."""
    from openprogram.runtime.context.token_accounting import measure

    measure.forget("s_big")
    ctx = Context(system_prompt="sys", messages=[UserMessage(content="x " * 100, timestamp=1)])
    base_est = bounded_summary._estimate_context_tokens(ctx, MODEL, SimpleStreamOptions(session_id="s_big"))
    measure.remember("s_big", MODEL, measure.Anchor(measured=825_000, estimate=base_est))
    try:
        est = bounded_summary._estimate_context_tokens(ctx, MODEL, SimpleStreamOptions(session_id="s_big"))
        assert est == 825_000
        assert bounded_summary.first_event_idle_s(est) == 225.0

        clock = [0.0]

        async def slow_825k_stream(_model, _context, _options=None):
            yield {"type": "start", "partial": _done_msg("")}
            clock[0] = 75.0  # > 60s old timeout, < 225s scaled TTFT
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            yield {"type": "thinking_delta", "delta": "thinking"}
            clock[0] = 110.0  # +35s < 60s inter-event
            await asyncio.sleep(0)
            yield {"type": "done", "message": _done_msg("ok after 75s TTFT")}

        monkeypatch.setattr("openprogram.models.providers.stream_simple", slow_825k_stream)
        reply = _run_with_virtual_clock(
            monkeypatch,
            lambda: bounded_summary.summary_reply(MODEL, ctx, SimpleStreamOptions(session_id="s_big")),
            clock,
        )
        assert reply.content[0].text == "ok after 75s TTFT"
    finally:
        measure.forget("s_big")


def test_cancel_signal_still_aborts_immediately(monkeypatch):
    clock = [0.0]
    ctx = Context(messages=[UserMessage(content="summarize", timestamp=1)])
    sig = threading.Event()

    async def waiting_stream(_model, _context, _options=None):
        sig.set()
        await asyncio.Future()
        yield {"type": "done", "message": _done_msg()}

    monkeypatch.setattr("openprogram.models.providers.stream_simple", waiting_stream)
    with pytest.raises(asyncio.CancelledError):
        _run_with_virtual_clock(
            monkeypatch,
            lambda: bounded_summary.summary_reply(
                MODEL, ctx, SimpleStreamOptions(signal=sig), first_event_s=200.0, inter_event_s=60.0,
            ),
            clock,
        )
