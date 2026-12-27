"""Every streamed model request is read under an idle bound.

A scripted provider stalls before its first event, mid-stream and after a
tool call. With the bound shortened to a fraction of a second, each stall
ends as a retryable ``StreamIdleTimeout`` and the stalled provider stream is
closed; a slow but live stream and a provider that bounds itself are left
alone; a cancelled request stops at once; and a turn whose first reply
stalls is sent again and answers (the re-send itself is covered in
``test_stream_resend.py``).
"""
from __future__ import annotations

import asyncio
import time
from collections.abc import Iterator

import pytest

from openprogram.models.providers.catalog.api_registry import get_api_provider, register_api_provider
from openprogram.models.providers.streaming.stream import stream_simple_with_provider
from openprogram.models.providers.types import (
    AssistantMessage,
    Context,
    EventDone,
    EventStart,
    EventTextDelta,
    EventTextStart,
    EventToolCallEnd,
    EventToolCallStart,
    Model,
    SimpleStreamOptions,
    TextContent,
    ToolCall,
    UserMessage,
)
from openprogram.models.providers.failures.errors import ErrorReason, classify_error
from openprogram.models.providers.streams.stream_idle import StreamIdleTimeout
from tests.support.provider_waits import set_stream_idle_limit

IDLE_S = 0.3
_API = "idle-bound-test-api"


@pytest.fixture(autouse=True)
def _short_bound(monkeypatch):
    set_stream_idle_limit(monkeypatch, IDLE_S)


def _model() -> Model:
    return Model(id="idle-model", name="Idle model", api=_API, provider="idle-provider",
                 base_url="http://idle.invalid")


def _context() -> Context:
    return Context(system_prompt="", messages=[UserMessage(role="user", content="hi", timestamp=0)])


def _message(model: Model, content=(), stop_reason="stop") -> AssistantMessage:
    return AssistantMessage(content=list(content), api=model.api, provider=model.provider,
                            model=model.id, stop_reason=stop_reason, timestamp=0)


class StallingProvider:
    """Yields its script; ``"stall"`` waits forever, ``("pause", s)`` waits ``s`` seconds."""

    def __init__(self, *scripts, bounds_own_stream_idle: bool = False) -> None:
        self.scripts = list(scripts)
        self.closed = 0
        self.calls = 0
        self.first_call_at: float | None = None
        self.bounds_own_stream_idle = bounds_own_stream_idle

    def stream(self, model, context, options=None):
        return self.stream_simple(model, context, options)

    async def stream_simple(self, model, context, options=None):
        script = self.scripts[min(self.calls, len(self.scripts) - 1)]
        self.calls += 1
        if self.first_call_at is None:
            self.first_call_at = time.monotonic()
        try:
            for step in script:
                if step == "stall":
                    await asyncio.Event().wait()
                elif isinstance(step, tuple) and step[0] == "pause":
                    await asyncio.wait({asyncio.ensure_future(asyncio.Event().wait())}, timeout=step[1])
                elif step == "start":
                    yield EventStart(partial=_message(model))
                elif step == "text":
                    content = [TextContent(text="hello")]
                    yield EventTextStart(content_index=0, partial=_message(model, content))
                    yield EventTextDelta(content_index=0, delta="hello", partial=_message(model, content))
                elif step == "tool":
                    call = ToolCall(id="call_1", name="lookup", arguments={"q": "x"})
                    yield EventToolCallStart(content_index=0, partial=_message(model, [call]))
                    yield EventToolCallEnd(content_index=0, tool_call=call, partial=_message(model, [call]))
                elif step == "done":
                    content = [TextContent(text="answer")]
                    yield EventDone(reason="stop", message=_message(model, content))
        finally:
            self.closed += 1


async def _read(provider, options: SimpleStreamOptions | None = None):
    # Recovery off: the request is one attempt, so the bound's own outcome shows.
    from openprogram.models.providers.failures.recovery import RecoveryState, current_recovery

    current_recovery.set(RecoveryState(limit=0))
    seen = []
    started = time.monotonic()
    try:
        async for event in stream_simple_with_provider(
            provider, _model(), _context(), options or SimpleStreamOptions(api_key="k"),
        ):
            seen.append(event.type)
    except Exception as exc:
        return seen, exc, time.monotonic() - started
    return seen, None, time.monotonic() - started


@pytest.mark.parametrize(
    "script, before_stall",
    [
        (["stall"], []),
        (["start", "text", "stall", "done"], ["start", "text_start", "text_delta"]),
        (["start", "tool", "stall", "done"], ["start", "toolcall_start", "toolcall_end"]),
    ],
    ids=["before-first-event", "mid-stream", "after-tool-call"],
)
def test_a_stalled_stream_ends_as_a_retryable_idle_timeout(script, before_stall):
    provider = StallingProvider(script)
    seen, error, took = asyncio.run(_read(provider))
    assert seen == before_stall
    assert isinstance(error, StreamIdleTimeout), error
    assert IDLE_S <= took < IDLE_S + 1.0, took
    assert provider.closed == 1  # the stalled provider stream was torn down
    assert classify_error(error) == (ErrorReason.TRANSPORT, True)


def test_a_slow_but_live_stream_is_not_cut():
    script = ["start"] + [("pause", IDLE_S * 0.6), "text"] * 4 + ["done"]
    seen, error, took = asyncio.run(_read(StallingProvider(script)))
    assert error is None
    assert seen[-1] == "done"
    assert took > IDLE_S * 2


def test_a_provider_with_its_own_bound_is_not_bounded_again():
    provider = StallingProvider(["start", ("pause", IDLE_S * 2), "done"], bounds_own_stream_idle=True)
    seen, error, _ = asyncio.run(_read(provider))
    assert error is None
    assert seen == ["start", "done"]


def test_a_cancelled_request_stops_at_once_during_a_stall():
    provider = StallingProvider(["start", "stall"])

    async def main():
        task = asyncio.ensure_future(_read(provider))
        await asyncio.wait({asyncio.ensure_future(asyncio.Event().wait())}, timeout=0.05)
        cancelled_at = time.monotonic()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return time.monotonic() - cancelled_at

    stopped_in = asyncio.run(main())
    assert stopped_in < 0.1, stopped_in
    assert provider.closed == 1


@pytest.fixture
def registered() -> Iterator[StallingProvider]:
    previous = get_api_provider(_API)
    provider = StallingProvider(["start", "stall"], ["start", "text", "done"])
    register_api_provider(_API, provider)
    try:
        yield provider
    finally:
        from openprogram.models.providers.catalog.api_registry import unregister_api_provider

        if previous is None:
            unregister_api_provider(_API)
        else:
            register_api_provider(_API, previous)


def test_a_turn_whose_reply_stalls_is_retried_and_answers(registered, monkeypatch):
    from openprogram.models.providers.streams import stream_retry
    from openprogram.runtime.agent.loop.retry import RetrySettings
    from openprogram.runtime.agent.loop.session import AgentSession

    monkeypatch.setattr(stream_retry, "_BACKOFF_BASE_S", 0.01)
    resends = []

    def watch(event):
        inner = getattr(event, "assistant_message_event", None)
        if getattr(inner, "type", None) == "retry":
            resends.append(inner)

    session = AgentSession(_model(), api_key="k", retry=RetrySettings(base_delay_ms=1))
    session.agent.subscribe(watch)
    final = asyncio.run(session.run("hi"))
    # From the first request, so a cold import of the agent loop is not timed.
    took = time.monotonic() - registered.first_call_at
    assert registered.calls == 2
    assert final is not None and final.stop_reason == "stop"
    assert [block.text for block in final.content] == ["answer"]
    assert IDLE_S <= took < IDLE_S + 2.0, took
    # The request layer sent it again; the session did not retry on top.
    assert session._retry_attempt == 0
    assert len(resends) == 1 and "StreamIdleTimeout" in resends[0].error
    assert len([m for m in session.messages if m.role == "assistant"]) == 1


def test_replay_boundary_deadline_does_not_wait_for_a_stuck_producer_close():
    from openprogram.models.providers.http_transport.deadline import reset_deadline, set_deadline
    from openprogram.models.providers.streams.event_stream import AssistantMessageEventStream, settle_unwinding
    from openprogram.models.providers.streams.stream_retry import ProviderStreamError

    release = asyncio.Event()
    cleaned = asyncio.Event()

    class SlowClose:
        bounds_own_stream_idle = True

        def stream_simple(self, model, context, options):
            stream = AssistantMessageEventStream()

            async def produce():
                try:
                    stream.push(EventStart(partial=_message(model)))
                    await asyncio.Event().wait()
                finally:
                    await release.wait()
                    cleaned.set()

            stream.attach_producer(asyncio.create_task(produce()))
            return stream

    async def read():
        token = set_deadline(time.monotonic() + 0.15)
        try:
            events, error, _ = await asyncio.wait_for(_read(SlowClose()), timeout=1.5)
            assert events == ["start"]
            assert isinstance(error, ProviderStreamError) and not error.retryable
            assert not cleaned.is_set()
        finally:
            reset_deadline(token)
            release.set()
            await settle_unwinding()
        assert cleaned.is_set()

    asyncio.run(read())


def test_stop_during_openai_stream_exit_releases_the_reader_and_finishes_the_close(monkeypatch):
    """The SDK has entered its async exit while the turn cancels the pending read."""
    import httpx

    from openprogram.models.providers.adapters.openai_completions import openai_completions
    from openprogram.models.providers.http_transport import http_client
    from openprogram.models.providers.streams.event_stream import settle_unwinding

    signal, closing, release, closed = (asyncio.Event() for _ in range(4))
    seen = []

    class Response(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield (
                b'data: {"id":"fixture","object":"chat.completion.chunk","created":0,"model":"fixture",'
                b'"choices":[{"index":0,"delta":{"content":"ok"},"finish_reason":"stop"}],'
                b'"usage":{"completion_tokens":1,"prompt_tokens":1,"total_tokens":2}}\n\n'
            )
            await asyncio.Event().wait()

        async def aclose(self):
            closing.set()
            await release.wait()
            closed.set()

    async def read():
        model = Model(id="fixture", name="Fixture", api="openai-completions", provider="openai",
                      base_url="https://api.openai.com/v1")
        opts = SimpleStreamOptions(api_key="fixture", signal=signal)
        async for event in stream_simple_with_provider(openai_completions, model, _context(), opts):
            seen.append(event.type)

    async def scenario():
        def respond(request):
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=Response())

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            # Resolve the SDK's lazy chat imports before the 300 ms idle
            # window. The test times the stream and its close, not imports.
            sdk = openai_completions._sdk()
            _ = sdk.AsyncOpenAI(api_key="fixture", http_client=client).chat.completions
            monkeypatch.setattr(http_client, "get_shared_async_client", lambda *args, **kwargs: client)
            task = asyncio.create_task(read())
            try:
                await asyncio.wait_for(closing.wait(), 3)
                signal.set()
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(task, 0.1)
                assert not closed.is_set()
            finally:
                release.set()
                await settle_unwinding()
            assert closed.is_set(), "Stop interrupted the OpenAI stream's asynchronous exit"
            assert "text_delta" in seen and "done" not in seen

    asyncio.run(scenario())


@pytest.mark.parametrize("outcome", ["late_event", "late_error", "deadline", "stalled", "steer"])
def test_interrupted_provider_read_has_one_owner_until_closed(outcome):
    from openprogram.models.providers.http_transport.deadline import reset_deadline, set_deadline
    from openprogram.models.providers.streams.event_stream import settle_unwinding

    signal, started, release, ended = (asyncio.Event() for _ in range(4))
    order = []

    class Attempt:
        def stream_simple(self, model, context, options):
            return self

        def __aiter__(self):
            return self

        async def __anext__(self):
            started.set()
            try:
                await release.wait()
                order.append(outcome)
                if outcome == "late_error":
                    raise RuntimeError("late upstream error")
                return EventStart(partial=_message(_model()))
            except asyncio.CancelledError:
                order.append("cancelled")
                await asyncio.sleep(0)  # The adapter itself also awaits cleanup.
                raise
            finally:
                ended.set()

        async def aclose(self):
            order.append("closed" if ended.is_set() else "overlap")

    async def scenario():
        token = set_deadline(time.monotonic() + 0.3 if outcome == "deadline" else None)
        try:
            options = SimpleStreamOptions(api_key="fixture", signal=signal)
            task = asyncio.create_task(_read(Attempt(), options))
            await asyncio.wait_for(started.wait(), 1)
            if outcome != "steer":
                signal.set()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 0.1)
            if outcome.startswith("late_"):
                release.set()
            # Stop grants bounded cleanup time even without a request deadline.
            bound = {"deadline": 0.7, "stalled": 1.5}.get(outcome, 0.1)
            await asyncio.wait_for(ended.wait(), bound)
            await settle_unwinding()
        finally:
            release.set()
            reset_deadline(token)
        assert order == [outcome if outcome.startswith("late_") else "cancelled", "closed"]

    asyncio.run(scenario())


@pytest.mark.parametrize("read", [1, 2])
def test_a_reader_that_leaves_closes_every_layer_before_its_close_returns(read):
    """None is left to the collector: the loop would close the layers side by
    side at its end, and the second close of one is refused."""
    provider = StallingProvider(["start", "done"])

    async def leave():
        asyncio.get_running_loop().set_exception_handler(lambda _loop, context: reports.append(context["message"]))
        events = stream_simple_with_provider(provider, _model(), _context(), SimpleStreamOptions(api_key="k"))
        for _ in range(read):
            last = await anext(events)
        await events.aclose()
        return last.type, provider.closed

    reports: list[str] = []
    assert asyncio.run(leave()) == (("start", "done")[read - 1], 1)
    assert reports == []


def test_same_poll_stop_and_provider_output_do_not_deliver_a_late_delta():
    from openprogram.models.providers.failures.errors import ExecInterrupt
    from openprogram.models.providers.streams.event_stream import settle_unwinding

    signal = asyncio.Event()
    seen = []

    class Provider:
        async def stream_simple(self, model, context, options):
            signal.set()
            yield EventTextDelta(content_index=0, delta="late", partial=_message(model))

    async def scenario():
        options = SimpleStreamOptions(api_key="fixture", signal=signal)
        with pytest.raises(ExecInterrupt):
            async for event in stream_simple_with_provider(Provider(), _model(), _context(), options):
                seen.append(event.type)
        await settle_unwinding()

    asyncio.run(scenario())
    assert seen == []


@pytest.mark.parametrize("wire", [False, True])
def test_stop_acknowledgment_settles_usage_with_only_delivered_content(monkeypatch, wire):
    from openprogram.models.providers import usage_port
    from openprogram.models.providers.streams.event_stream import settle_unwinding
    from openprogram.models.providers.types import EventError, EventRetry, EventThinkingDelta, Usage

    signal = asyncio.Event()
    recorded, failed, closed = [], [], []
    monkeypatch.setattr(usage_port, "record_message", lambda m, reply, **kw: recorded.append(reply))
    monkeypatch.setattr(usage_port, "record_failed_request", lambda *a, **kw: failed.append(True))

    class Provider:
        async def stream_simple(self, model, context, options):
            try:
                draft = _message(model)
                yield EventStart(partial=draft)
                yield EventTextDelta(content_index=0, delta="old", partial=draft)
                yield EventRetry(attempt=1, reason="retry", restart=True)
                yield EventThinkingDelta(content_index=0, delta="note", partial=draft)
                yield EventTextDelta(content_index=1, delta="seen", partial=draft)
                # The adapter's mutable partial can be ahead of the event reader.
                draft.content = [TextContent(text="late"), ToolCall(id="late-id", name="later")]
                draft.structured_output = {"late": True}
                draft.stop_reason = "aborted"
                draft.usage = Usage(input=7, output=4, total_tokens=11)
                signal.set()
                ack = EventError(reason="aborted", error=draft)
                yield ack.model_dump() if wire else ack
                raise AssertionError("read after terminal acknowledgment")
            finally:
                # Closing the adapter must not alter the accepted counters.
                draft.usage.total_tokens = 0
                closed.append(True)

    async def scenario():
        options = SimpleStreamOptions(api_key="fixture", signal=signal)
        events = [e async for e in stream_simple_with_provider(Provider(), _model(), _context(), options)]
        await settle_unwinding()
        assert [e.type for e in events] == ["start", "text_delta", "retry", "thinking_delta", "text_delta", "error"]
        final = events[-1].error
        assert events[-1].reason == final.stop_reason == "aborted"
        assert [b.type for b in final.content] == ["thinking", "text"]
        assert final.content[0].thinking == "note" and final.content[1].text == "seen"
        assert final.structured_output is None and final.usage.total_tokens == 11
        assert recorded == [final] and not failed and closed == [True]

    asyncio.run(scenario())


@pytest.mark.parametrize("outcome", ["done", "tool", "error", "mismatch", "deadline", "cancelled"])
def test_stop_rejects_a_late_result_or_an_expired_acknowledgment(monkeypatch, outcome):
    from openprogram.models.providers.failures.errors import ExecInterrupt
    from openprogram.models.providers.failures.recovery import RecoveryState, current_recovery
    from openprogram.models.providers.http_transport import deadline
    from openprogram.models.providers.streams.event_stream import settle_unwinding
    from openprogram.models.providers.types import EventError

    signal = asyncio.Event()
    seen = []

    class Provider:
        async def stream_simple(self, model, context, options):
            signal.set()
            if outcome == "done":
                yield EventDone(reason="stop", message=_message(model, [TextContent(text="late")]))
            elif outcome == "tool":
                yield EventToolCallEnd(content_index=0, tool_call=ToolCall(id="a", name="late"),
                                       partial=_message(model))
            else:
                if outcome == "deadline":
                    monkeypatch.setattr(deadline, "remaining", lambda: -1)
                elif outcome == "cancelled":
                    current_recovery.get().phase = "cancelled"
                reason = "error" if outcome == "error" else "aborted"
                stop = "error" if outcome == "mismatch" else "aborted"
                yield EventError(reason=reason, error=_message(model, stop_reason=stop))

    async def scenario():
        current_recovery.set(RecoveryState())
        options = SimpleStreamOptions(api_key="fixture", signal=signal)
        with pytest.raises(ExecInterrupt):
            async for event in stream_simple_with_provider(Provider(), _model(), _context(), options):
                seen.append(event)
        await settle_unwinding()
        assert not seen

    asyncio.run(scenario())


def test_raw_chunk_cannot_acknowledge_a_stop():
    from openprogram.models.providers.failures.errors import ExecInterrupt
    from openprogram.models.providers.streams.event_stream import settle_unwinding
    from openprogram.models.providers.streams.stream_idle import idle_bounded

    signal = asyncio.Event()

    async def chunks():
        signal.set()
        yield {"type": "error", "reason": "aborted", "error": {"stop_reason": "aborted"}}

    async def scenario():
        with pytest.raises(ExecInterrupt):
            await anext(idle_bounded(chunks(), IDLE_S, signal=signal))
        await settle_unwinding()

    asyncio.run(scenario())
