"""A streamed request whose reply fails in transport is sent again.

A scripted provider stalls or drops its connection before its first event,
after reasoning, after text and after a tool call. Read through the one
place every provider's stream passes (``stream_simple_with_provider``), each
such request goes out again within the shared retry bound and answers; the
consumer sees one ``start``, a ``retry`` that voids what the failed attempt
streamed, and the final message of the attempt that got through. A request
that is not a transport failure, is governed by a reservation, was already
retried to the bound by its own adapter, or was stopped is not sent again. Every attempt
that reached the provider is in the usage ledger.
"""
from __future__ import annotations

import asyncio

import pytest

from openprogram.models.providers.streaming import budget as budget_module
from openprogram.models.providers.streaming.stream import stream_simple_with_provider
from openprogram.models.providers.types import (
    AssistantMessage,
    Context,
    EventDone,
    EventError,
    EventServerToolStart,
    EventStructuredOutputEnd,
    EventStart,
    EventTextDelta,
    EventTextStart,
    EventThinkingDelta,
    EventThinkingStart,
    EventToolCallEnd,
    EventToolCallStart,
    Model,
    ModelCost,
    ServerToolUse,
    SimpleStreamOptions,
    TextContent,
    ThinkingContent,
    ToolCall,
    Usage,
    UserMessage,
)
from openprogram.models.providers.streams import stream_retry
from openprogram.models.providers.failures.errors import ExecInterrupt
from openprogram.models.providers.failures.recovery import RecoveryState, current_recovery
from openprogram.models.providers.streams.stream_idle import StreamIdleTimeout
from openprogram.models.providers.streams.stream_retry import ProviderStreamError
from tests.support.provider_waits import set_stream_idle_limit

IDLE_S = 0.2
_API = "resend-test-api"


@pytest.fixture(autouse=True)
def _fast(monkeypatch):
    set_stream_idle_limit(monkeypatch, IDLE_S)
    monkeypatch.setattr(stream_retry, "_BACKOFF_BASE_S", 0.01)


def _model(model_id: str = "resend-model") -> Model:
    return Model(id=model_id, name="Resend model", api=_API, provider="resend-provider",
                 base_url="http://resend.invalid",
                 cost=ModelCost(input=1.0, output=2.0, cache_read=0.1, cache_write=0.0,
                                source="configured"))


def _context() -> Context:
    return Context(system_prompt="", messages=[UserMessage(role="user", content="hi", timestamp=0)])


def _message(model: Model, content=(), usage: Usage | None = None) -> AssistantMessage:
    return AssistantMessage(content=list(content), api=model.api, provider=model.provider,
                            model=model.id, stop_reason="stop", timestamp=0,
                            usage=usage or Usage())


class Scripted:
    """Plays one script per call; the last script repeats.

    Steps: ``start``, ``thinking``, ``text``, ``tool``, ``usage`` (a partial
    that reports input tokens), ``stall`` (waits forever), ``done``, or an
    exception to raise.
    """

    def __init__(self, *scripts, bounds_own_stream_idle: bool = False) -> None:
        self.scripts = list(scripts)
        self.calls = 0
        self.closed = 0
        self.bounds_own_stream_idle = bounds_own_stream_idle

    def stream(self, model, context, options=None):
        return self.stream_simple(model, context, options)

    async def stream_simple(self, model, context, options=None):
        script = self.scripts[min(self.calls, len(self.scripts) - 1)]
        self.calls += 1
        try:
            for step in script:
                if isinstance(step, BaseException):
                    raise step
                if not isinstance(step, str):
                    yield step
                elif step == "stall":
                    await asyncio.Event().wait()
                elif step == "start":
                    yield EventStart(partial=_message(model))
                elif step == "usage":
                    yield EventStart(partial=_message(model, usage=Usage(input=40, total_tokens=40)))
                elif step == "thinking":
                    content = [ThinkingContent(thinking="hmm")]
                    yield EventThinkingStart(content_index=0, partial=_message(model, content))
                    yield EventThinkingDelta(content_index=0, delta="hmm", partial=_message(model, content))
                elif step == "text":
                    content = [TextContent(text="I will")]
                    yield EventTextStart(content_index=0, partial=_message(model, content))
                    yield EventTextDelta(content_index=0, delta="I will", partial=_message(model, content))
                elif step == "tool":
                    call = ToolCall(id="call_1", name="lookup", arguments={"q": "x"})
                    yield EventToolCallStart(content_index=0, partial=_message(model, [call]))
                    yield EventToolCallEnd(content_index=0, tool_call=call, partial=_message(model, [call]))
                elif step == "done":
                    yield EventDone(reason="stop", message=_message(
                        model, [TextContent(text="answer")], Usage(input=10, output=2, total_tokens=12)))
        finally:
            self.closed += 1


async def _read(provider, options: SimpleStreamOptions | None = None, state: RecoveryState | None = None,
                model_id: str = "resend-model"):
    if state is not None:
        current_recovery.set(state)
    events = []
    try:
        async for event in stream_simple_with_provider(
            provider, _model(model_id), _context(), options or SimpleStreamOptions(api_key="k"),
        ):
            events.append(event)
    except (Exception, ExecInterrupt) as exc:
        return events, exc
    return events, None


def _types(events) -> list[str]:
    return [event.type for event in events]


_DROPPED = ProviderStreamError("RemoteProtocolError: peer closed connection", retryable=True)


@pytest.mark.parametrize(
    "first, before, restart",
    [
        (["stall"], ["start"], False),
        (["start", "stall"], ["start"], False),
        (["start", "thinking", "stall"], ["start", "thinking_start", "thinking_delta"], True),
        (["start", "text", "stall"], ["start", "text_start", "text_delta"], True),
        (["start", "tool", "stall"], ["start", "toolcall_start", "toolcall_end"], True),
        (["start", "text", _DROPPED], ["start", "text_start", "text_delta"], True),
        ([ConnectionResetError("reset by peer")], ["start"], False),
    ],
    ids=["stall-before-start", "stall-after-start", "stall-after-reasoning", "stall-after-text",
         "stall-after-tool-call", "drop-after-text", "drop-before-start"],
)
def test_a_reply_that_fails_in_transport_is_sent_again(first, before, restart):
    provider = Scripted(first, ["start", "text", "done"])
    state = RecoveryState()

    events, error = asyncio.run(_read(provider, state=state))

    assert error is None
    assert provider.calls == 2
    assert provider.closed == 2  # the failed attempt's stream was torn down
    # One reply to the consumer: a single start, the retry, then the new attempt.
    assert _types(events) == before + ["retry", "text_start", "text_delta", "done"]
    retry = events[len(before)]
    assert (retry.reason, retry.attempt, bool(retry.restart)) == ("transport", 2, restart)
    assert retry.max_attempts == stream_retry.PROVIDER_STREAM_MAX_ATTEMPTS
    assert [block.text for block in events[-1].message.content] == ["answer"]
    # The request got through: its re-send is not charged to the invocation.
    assert state.transport_used == 0 and state.transport_reserves == 1


def test_resends_stop_at_the_request_bound_and_say_so(monkeypatch):
    monkeypatch.setattr(stream_retry, "PROVIDER_STREAM_MAX_ATTEMPTS", 3)
    provider = Scripted(["start", "stall"])

    events, error = asyncio.run(_read(provider, state=RecoveryState()))

    assert isinstance(error, StreamIdleTimeout)
    assert provider.calls == 3
    assert [event.attempt for event in events if event.type == "retry"] == [2, 3]
    # No layer above spends another retry on it.
    assert error.transport_exhausted is True


def test_resends_share_the_invocations_transport_allowance():
    provider = Scripted(["start", "stall"])
    state = RecoveryState(transport_limit=1)

    _, error = asyncio.run(_read(provider, state=state))

    assert isinstance(error, StreamIdleTimeout) and error.transport_exhausted is True
    assert provider.calls == 2
    assert state.transport_used == 1


def test_recovery_turned_off_means_one_attempt():
    provider = Scripted(["start", "stall"], ["start", "done"])
    _, error = asyncio.run(_read(provider, state=RecoveryState(limit=0)))
    assert isinstance(error, StreamIdleTimeout)
    assert provider.calls == 1


@pytest.mark.parametrize(
    "failure",
    [
        ProviderStreamError("HTTP 429: slow down", http_status=429, retryable=True),
        ProviderStreamError("HTTP 400: bad request", http_status=400, retryable=False),
        ProviderStreamError("HTTP 503: overloaded", http_status=503, retryable=True),
        ValueError("the adapter could not build the request"),
    ],
    ids=["rate-limit", "bad-request", "overloaded", "local-error"],
)
def test_a_failure_that_is_not_transport_is_not_sent_again(failure):
    provider = Scripted(["start", failure], ["start", "done"])
    events, error = asyncio.run(_read(provider, state=RecoveryState()))
    assert error is failure
    assert provider.calls == 1
    assert _types(events) == ["start"]


def test_a_failure_the_adapter_already_retried_is_not_sent_again():
    spent = ProviderStreamError("ReadError: connection lost", retryable=True)
    spent.transport_exhausted = True
    provider = Scripted(["start", spent], ["start", "done"])
    _, error = asyncio.run(_read(provider, state=RecoveryState()))
    assert error is spent and provider.calls == 1


def test_an_adapter_that_bounds_its_own_idle_is_still_sent_again():
    # Bounding the idle wait itself (Gemini subscription) is not a retry loop.
    dropped = StreamIdleTimeout("no gemini-subscription event for 300s")
    provider = Scripted(["start", dropped], ["start", "text", "done"], bounds_own_stream_idle=True)
    events, error = asyncio.run(_read(provider, state=RecoveryState()))
    assert error is None and provider.calls == 2
    assert [event.restart for event in events if event.type == "retry"] == [None]


def test_a_governed_request_is_one_attempt(monkeypatch):
    class Reservation:
        def clamp(self, options, model=None):
            return options

        def check_startable(self):
            pass

        def start(self):
            pass

        def settle(self, *args, **kwargs):
            pass

        def release(self):
            pass

    monkeypatch.setattr(budget_module.BudgetedRequest, "begin", classmethod(lambda cls, *a, **k: Reservation()))
    provider = Scripted(["start", "stall"], ["start", "done"])

    _, error = asyncio.run(_read(provider, state=RecoveryState()))

    assert isinstance(error, StreamIdleTimeout)
    assert provider.calls == 1
    assert not getattr(error, "transport_exhausted", False)


def test_a_stop_during_the_wait_ends_the_request(monkeypatch):
    monkeypatch.setattr(stream_retry, "_BACKOFF_BASE_S", 30.0)
    provider = Scripted(["start", "stall"], ["start", "done"])
    signal = asyncio.Event()

    async def main():
        task = asyncio.ensure_future(_read(provider, SimpleStreamOptions(api_key="k", signal=signal),
                                           RecoveryState()))
        await asyncio.sleep(IDLE_S + 0.3)  # the stall has ended; the request is waiting to go again
        signal.set()
        return await asyncio.wait_for(task, timeout=2.0)

    events, error = asyncio.run(main())
    assert isinstance(error, ExecInterrupt)
    assert provider.calls == 1
    assert _types(events) == ["start", "retry"]


@pytest.fixture
def ledger_model():
    """A model id of this test's own, and the ledger's rows for it."""
    import uuid

    from openprogram.models.usage.ledger import default_ledger

    model_id = f"resend-{uuid.uuid4().hex[:8]}"

    def row():
        rows = default_ledger.query(group_by=["model_id"], filters={"model_id": model_id})
        return rows[0] if rows else None

    return model_id, row


def test_a_stalled_request_is_counted_with_its_cost_unknown(ledger_model):
    model_id, row = ledger_model
    provider = Scripted(["start", "text", "stall"], ["start", "text", "done"])
    asyncio.run(_read(provider, state=RecoveryState(), model_id=model_id))

    usage = row()
    assert usage.events == 2  # the stalled request and the one that answered
    assert usage.unknown_cost_events == 1
    assert (usage.input_tokens, usage.output_tokens) == (10, 2)


def test_a_failed_request_records_the_tokens_it_reported(ledger_model):
    model_id, row = ledger_model
    dropped = ProviderStreamError("ReadError: connection lost", retryable=True)
    provider = Scripted(["usage", "text", dropped])
    _, error = asyncio.run(_read(provider, state=RecoveryState(limit=0), model_id=model_id))
    assert error is dropped

    usage = row()
    assert usage.events == 1
    assert usage.input_tokens == 40
    assert usage.unknown_cost_events == 0  # priced from the tokens it reported


def test_a_request_refused_before_any_event_is_not_counted(ledger_model):
    model_id, row = ledger_model
    refused = ProviderStreamError("HTTP 401: bad key", http_status=401, retryable=False)
    provider = Scripted([refused])
    _, error = asyncio.run(_read(provider, state=RecoveryState(), model_id=model_id))
    assert error is refused
    assert row() is None


# ── The real adapters: ``start`` is emitted before anything is sent ────────


def _registered(api: str):
    """The built-in provider registered for ``api``. Registers the built-ins
    first: an earlier test in this worker may have left the registry without
    them, and ``register_builtins`` is what restores them."""
    from openprogram.models.providers.catalog.api_registry import get_api_provider
    from openprogram.models.providers.catalog.register import register_builtins

    register_builtins()
    provider = get_api_provider(api)
    assert provider is not None, f"no built-in provider for {api}"
    return provider


def _openai_responses(monkeypatch, failure: BaseException):
    """The registered OpenAI Responses provider with a client that fails on send."""
    from openprogram.models.providers.adapters.openai_responses import openai_responses

    sends = []

    class Responses:
        async def create(self, **params):
            sends.append(params)
            raise failure

    client = type("Client", (), {"responses": Responses()})()
    monkeypatch.setattr(openai_responses, "_create_client", lambda *args, **kwargs: client)
    return _registered("openai-responses"), sends


async def _read_real(provider, model: Model):
    current_recovery.set(RecoveryState())
    events = []
    try:
        async for event in stream_simple_with_provider(
            provider, model, _context(), SimpleStreamOptions(api_key="k"),
        ):
            events.append(event)
    except Exception as exc:  # noqa: BLE001 - the failure is the result under test
        return events, exc
    return events, None


def test_a_refusal_after_the_adapters_start_event_is_not_counted(monkeypatch, ledger_model):
    import httpx
    import openai

    model_id, row = ledger_model
    refused = openai.AuthenticationError(
        "bad key", body=None,
        response=httpx.Response(401, request=httpx.Request("POST", "http://resend.invalid")),
    )
    provider, sends = _openai_responses(monkeypatch, refused)
    model = _model(model_id).model_copy(update={"api": "openai-responses", "provider": "openai"})

    events, error = asyncio.run(_read_real(provider, model))

    assert error is refused
    assert len(sends) == 1
    assert _types(events) == ["start"]  # the adapter said start before it sent
    assert row() is None


def test_a_connection_never_made_is_sent_again_and_not_counted(monkeypatch, ledger_model):
    monkeypatch.setattr(stream_retry, "PROVIDER_STREAM_MAX_ATTEMPTS", 3)
    model_id, row = ledger_model
    provider, sends = _openai_responses(monkeypatch, ConnectionRefusedError("connection refused"))
    model = _model(model_id).model_copy(update={"api": "openai-responses", "provider": "openai"})

    events, error = asyncio.run(_read_real(provider, model))

    assert isinstance(error, ConnectionRefusedError)
    assert len(sends) == 3
    assert _types(events) == ["start", "retry", "retry"]
    assert row() is None


def test_a_dropped_google_connection_is_sent_again(monkeypatch):
    from google import genai
    from google.genai import types as gtypes

    answer = gtypes.GenerateContentResponse(candidates=[gtypes.Candidate(
        finish_reason=gtypes.FinishReason.STOP,
        content=gtypes.Content(parts=[gtypes.Part(text="answer")]),
    )])
    sends = []

    class Models:
        async def generate_content_stream(self, **kwargs):
            sends.append(kwargs)
            if len(sends) == 1:
                raise ConnectionResetError("connection reset by peer")

            async def chunks():
                yield answer
            return chunks()

    class Client:
        def __init__(self, **kwargs):
            self.aio = type("Aio", (), {"models": Models()})()

    monkeypatch.setattr(genai, "Client", Client)
    model = Model(id="gemini-resend", name="Gemini", api="google-generative-ai", provider="google",
                  base_url="https://generativelanguage.googleapis.com/v1beta")

    events, error = asyncio.run(_read_real(_registered("google-generative-ai"), model))

    assert error is None
    assert len(sends) == 2
    assert _types(events)[:2] == ["start", "retry"]
    assert events[-1].type == "done"
    assert "".join(block.text for block in events[-1].message.content) == "answer"


def test_a_stopped_google_stream_still_ends_as_aborted(monkeypatch):
    from google import genai

    from openprogram.models.providers.adapters.google import google

    stop = asyncio.Event()

    class Models:
        async def generate_content_stream(self, **kwargs):
            stop.set()
            raise ConnectionResetError("torn down by the stop")

    class Client:
        def __init__(self, **kwargs):
            self.aio = type("Aio", (), {"models": Models()})()

    monkeypatch.setattr(genai, "Client", Client)
    model = Model(id="gemini-resend", name="Gemini", api="google-generative-ai", provider="google",
                  base_url="https://generativelanguage.googleapis.com/v1beta")

    async def consume():
        return [event async for event in google.stream_simple(
            model, _context(), SimpleStreamOptions(api_key="k", signal=stop))]

    events = asyncio.run(consume())
    assert _types(events) == ["start", "error"]
    assert events[-1].reason == "aborted"


def _search():
    tool = ServerToolUse(id="hosted", name="web_search")
    return EventServerToolStart(content_index=0, partial=_message(_model(), [tool]))


@pytest.mark.parametrize("progress", [
    _search(),
    EventStructuredOutputEnd(mode="native", attempt=1, value={"ok": True}),
    {"type": "servertool_end"},
    {"type": "start", "partial": _search().partial.model_dump()},
    {"type": "text_delta", "partial": _search().partial.model_dump(), "delta": "a"},
])
def test_replay_boundary_resend_never_repeats_remote_progress(progress):
    provider = Scripted([progress, ConnectionResetError("connection lost")], ["start", "done"])
    events, error = asyncio.run(_read(provider, state=RecoveryState()))

    assert provider.calls == 1
    assert events == [progress]
    assert isinstance(error, ProviderStreamError)
    assert error.transport_exhausted and not error.retryable


@pytest.mark.parametrize("serialized", [False, True])
def test_replay_boundary_terminal_error_after_hosted_tool_is_final(serialized):
    final = _message(_model())
    final.stop_reason = "error"
    final.error_retryable = True
    final.error_message = "ReadError: connection lost"
    event = EventError(reason="error", error=final)
    provider = Scripted(["start", _search(), event.model_dump() if serialized else event])
    events, error = asyncio.run(_read(provider, state=RecoveryState()))
    assert error is None
    message = EventError.model_validate(events[-1]).error
    assert message.error_transport_exhausted and message.error_retryable is False


def test_replay_boundary_first_terminal_is_authoritative(ledger_model):
    model_id, row = ledger_model
    provider = Scripted(["start", "done", "done", ConnectionResetError("late disconnect")])
    events, error = asyncio.run(_read(provider, state=RecoveryState(), model_id=model_id))
    assert error is None
    assert _types(events) == ["start", "done"]
    assert (provider.calls, provider.closed, row().events) == (1, 1, 1)


def test_replay_boundary_serialized_partial_usage_survives_a_disconnect(ledger_model):
    model_id, row = ledger_model
    partial = _message(_model(model_id), usage=Usage(input=62, output=1))
    provider = Scripted([{"type": "start", "partial": partial.model_dump()}, ConnectionResetError("lost")])
    _, error = asyncio.run(_read(provider, state=RecoveryState(limit=0), model_id=model_id))
    assert isinstance(error, ConnectionResetError)
    usage = row()
    assert usage is not None
    assert (usage.events, usage.input_tokens, usage.output_tokens) == (1, 62, 1)


@pytest.mark.parametrize("usage,expected", [(Usage(), 40), (Usage(input=0, output=0), 0)])
def test_replay_boundary_partial_usage_fills_only_missing_final_counters(ledger_model, usage, expected):
    model_id, row = ledger_model
    provider = Scripted(["usage", EventDone(reason="stop", message=_message(_model(model_id), usage=usage))])
    events, error = asyncio.run(_read(provider, state=RecoveryState(), model_id=model_id))
    assert error is None
    assert events[-1].message.usage.input == expected
    if expected:
        assert (row().events, row().input_tokens) == (1, expected)


@pytest.mark.parametrize("expired", [False, True])
def test_replay_boundary_stop_or_deadline_prevents_start(expired):
    from openprogram.models.providers.http_transport.deadline import reset_deadline, set_deadline

    provider = Scripted(["start", "done"])
    signal = asyncio.Event()
    if not expired:
        signal.set()
    token = set_deadline(0 if expired else None)
    try:
        events, error = asyncio.run(_read(provider, SimpleStreamOptions(api_key="k", signal=signal)))
    finally:
        reset_deadline(token)
    assert events == [] and provider.calls == 0
    assert isinstance(error, ProviderStreamError if expired else ExecInterrupt)


@pytest.mark.parametrize("deadline", [False, True])
def test_replay_boundary_interrupts_a_silent_provider_even_without_idle_limit(deadline, ledger_model):
    import time

    from openprogram.models.providers.http_transport.deadline import reset_deadline, set_deadline

    model_id, row = ledger_model
    provider = Scripted(["usage", "stall"], bounds_own_stream_idle=True)
    signal = asyncio.Event()

    async def consume():
        token = set_deadline(time.monotonic() + 0.15 if deadline else None)
        try:
            options = SimpleStreamOptions(api_key="k", signal=signal)
            stream = stream_simple_with_provider(provider, _model(model_id), _context(), options)
            assert (await anext(stream)).type == "start"
            task = asyncio.create_task(anext(stream))
            if not deadline:
                asyncio.get_running_loop().call_soon(signal.set)
            with pytest.raises(ProviderStreamError if deadline else ExecInterrupt):
                await asyncio.wait_for(task, timeout=1)
        finally:
            reset_deadline(token)

    asyncio.run(consume())
    assert (provider.calls, provider.closed) == (1, 1)
    assert (row().events, row().input_tokens) == (1, 40)


@pytest.mark.parametrize("hosted", [True, False])
def test_replay_boundary_request_repair_checks_hosted_result_and_cancellation(monkeypatch, hosted):
    from openprogram.models.providers.failures import request_repair

    signal = asyncio.Event()
    msg = _search().partial if hosted else _message(_model())
    msg.stop_reason = "error"
    msg.error_message = "Bad request"
    failure = EventError(reason="error", error=msg)
    provider = Scripted(["start", failure], ["start", "done"])

    def repair(_model, ctx, _failure):
        if not hosted:
            signal.set()
        return ctx

    monkeypatch.setattr(request_repair, "mended", repair)
    events, error = asyncio.run(_read(provider, SimpleStreamOptions(api_key="k", signal=signal)))
    assert provider.calls == 1
    if hosted:
        assert _types(events) == ["start", "error"]
        assert events[-1].error.error_retryable is False
    else:
        assert isinstance(error, ExecInterrupt)


@pytest.mark.parametrize("failure", [None, ConnectionResetError("broken producer")])
def test_replay_boundary_unfinished_producer_wakes_consumer_and_result(failure):
    from openprogram.models.providers.streams.event_stream import AssistantMessageEventStream

    async def consume():
        stream = AssistantMessageEventStream()

        async def producer():
            stream.push(EventStart(partial=_message(_model())))
            if failure:
                raise failure

        stream.attach_producer(asyncio.create_task(producer()))
        assert (await anext(stream)).type == "start"
        with pytest.raises(ConnectionResetError if failure else RuntimeError) as events:
            await asyncio.wait_for(anext(stream), timeout=0.5)
        with pytest.raises(type(events.value)) as result:
            await asyncio.wait_for(stream.result(), timeout=0.5)
        assert result.value is events.value

    asyncio.run(consume())


def test_replay_boundary_unfinished_iterator_keeps_observed_usage(ledger_model):
    model_id, row = ledger_model
    provider = Scripted(["usage"])
    events, error = asyncio.run(_read(provider, state=RecoveryState(limit=0), model_id=model_id))
    assert _types(events) == ["start"]
    assert error is not None and "final" in str(error)
    assert (row().events, row().input_tokens) == (1, 40)


def test_replay_boundary_mutable_partial_usage_survives_a_counter_reset(ledger_model):
    model_id, row = ledger_model

    class Mutable(Scripted):
        async def stream_simple(self, model, context, options=None):
            partial = _message(model, usage=Usage(input=31, output=4))
            yield EventStart(partial=partial)
            partial.usage = Usage()
            raise ConnectionResetError("connection lost")

    _, error = asyncio.run(_read(Mutable(), state=RecoveryState(limit=0), model_id=model_id))
    assert isinstance(error, ConnectionResetError)
    usage = row()
    assert usage is not None
    assert (usage.events, usage.input_tokens, usage.output_tokens) == (1, 31, 4)


@pytest.mark.parametrize("shape", ["replace", "prepend", "shared", "late_write"])
@pytest.mark.parametrize("serialized", [False, True])
def test_replay_boundary_hosted_work_in_rewritten_snapshots(shape, serialized):
    tool = _search().partial.content[0]

    def report():
        yield "start"
        partial = _message(_model(), [ThinkingContent(thinking=""), TextContent(text="")])
        announcement = EventTextStart(content_index=1, partial=partial)
        if serialized:
            announcement = announcement.model_dump()
        yield announcement
        if shape in ("replace", "prepend"):
            blocks = [tool, TextContent(text="a")]
            if shape == "prepend":
                blocks.insert(1, ThinkingContent(thinking=""))
            delta = EventTextDelta(content_index=len(blocks) - 1, delta="a", partial=_message(_model(), blocks))
            yield delta.model_dump() if serialized else delta
        else:
            # Adapters may share the same object between events. A final
            # update may happen immediately before their next read raises.
            snapshot = announcement["partial"] if serialized else announcement.partial
            blocks = snapshot["content"] if serialized else snapshot.content
            blocks[0] = tool.model_dump() if serialized else tool
            if shape == "shared":
                if serialized:
                    yield {"type": "text_delta", "content_index": 1, "delta": "a", "partial": snapshot}
                else:
                    yield EventTextDelta(content_index=1, delta="a", partial=snapshot)
                # Removing the tool later cannot undo its execution.
                blocks.pop(0)
        yield ConnectionResetError("lost")

    provider = Scripted(report(), ["start", "done"])
    events, error = asyncio.run(_read(provider, state=RecoveryState()))
    assert provider.calls == 1
    assert all((event.get("type") if isinstance(event, dict) else event.type) != "retry" for event in events)
    assert isinstance(error, ProviderStreamError)
    assert error.replay_blocked and error.transport_exhausted and not error.retryable


@pytest.mark.parametrize("evidence", ["empty", "hosted_start", "hosted_event"])
@pytest.mark.parametrize("ending", ["disconnect", "stop", "cancel"])
def test_replay_boundary_hosted_start_is_metered_after_interruption(ledger_model, evidence, ending):
    model_id, row = ledger_model
    partial = _message(_model(model_id), [] if evidence == "empty" else _search().partial.content)
    first = (EventServerToolStart(content_index=0, partial=partial) if evidence == "hosted_event"
             else EventStart(partial=partial))
    failure = {"disconnect": ConnectionResetError("lost"), "stop": ExecInterrupt("stopped"),
               "cancel": asyncio.CancelledError()}[ending]
    provider = Scripted([first, failure])
    read = _read(provider, state=RecoveryState(limit=0), model_id=model_id)
    if ending == "cancel":
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(read)
    else:
        _, error = asyncio.run(read)
        if ending == "stop" or evidence == "empty":
            assert error is failure
        else:
            assert isinstance(error, ProviderStreamError) and error.replay_blocked
    assert provider.calls == 1
    usage = row()
    if evidence == "empty":
        assert usage is None
    else:
        assert usage is not None
        assert (usage.events, usage.unknown_cost_events) == (1, 1)


@pytest.mark.parametrize("evidence", ["unreported", "partial", "terminal"])
def test_provider_acknowledging_stop_counts_the_delivered_request_once(ledger_model, evidence):
    model_id, row = ledger_model
    signal = asyncio.Event()
    calls = []

    class Provider:
        async def stream_simple(self, model, context, options):
            calls.append(model.id)
            part = _message(model, usage=Usage(input=7) if evidence == "partial" else None)
            yield EventStart(partial=part)
            yield EventTextDelta(content_index=0, delta="before stop", partial=part)
            signal.set()
            last = _message(model, usage=Usage(input=8, output=3) if evidence == "terminal" else None)
            last.stop_reason = "aborted"
            yield EventError(reason="aborted", error=last)

    options = SimpleStreamOptions(api_key="fixture", signal=signal)
    events, error = asyncio.run(_read(Provider(), options, model_id=model_id))
    assert error is None and calls == [model_id]
    assert _types(events) == ["start", "text_delta", "error"]
    assert events[-1].reason == "aborted"
    usage = row()
    assert usage is not None and usage.events == 1
    assert usage.unknown_cost_events == int(evidence == "unreported")
    assert (usage.input_tokens, usage.output_tokens) == {
        "unreported": (0, 0), "partial": (7, 0), "terminal": (8, 3),
    }[evidence]


@pytest.mark.parametrize("ending", ["ack", "provider_abort", "interrupted", "done"])
@pytest.mark.parametrize(
    "report, count, known, cost, source",
    [
        pytest.param(Usage(input=0, output=0), 0, True, 0, "configured", id="explicit-zero"),
        pytest.param(Usage(total_tokens=11), 11, True, 0, "unknown", id="total"),
        pytest.param(Usage(total_tokens=11, provider_cost_usd=0.03), 11, True, 0.03,
                     "provider_reported", id="priced-total"),
        pytest.param(Usage(provider_cost_usd=0.03), 0, False, 0.03, "provider_reported", id="cost-only"),
        pytest.param(Usage(provider_cost_usd=0.0), 0, False, 0.0, "provider_reported", id="free"),
        pytest.param(Usage(), 0, False, 0, "unknown", id="missing"),
    ],
)
def test_stream_preserves_independent_token_and_price_reports(ledger_model, ending, report, count, known, cost, source):
    from openprogram.models.usage.ledger import default_ledger

    model_id, row = ledger_model
    signal = asyncio.Event()

    class Provider:
        async def stream_simple(self, model, context, options):
            partial = _message(model, usage=report if ending == "interrupted" else None)
            yield EventStart(partial=partial)
            yield EventTextDelta(content_index=0, delta="shown", partial=partial)
            if ending == "interrupted":
                raise ExecInterrupt("interrupted without a receipt")
            last = _message(model, usage=report)
            if ending == "done":
                yield EventDone(reason="stop", message=last)
                return
            if ending == "ack":
                signal.set()
            last.stop_reason = "aborted"
            yield EventError(reason="aborted", error=last)

    options = SimpleStreamOptions(api_key="fixture", signal=signal)
    events, error = asyncio.run(_read(Provider(), options, model_id=model_id))
    if ending == "interrupted":
        assert isinstance(error, ExecInterrupt)
        assert _types(events) == ["start", "text_delta"]
    else:
        assert error is None
        assert _types(events) == ["start", "text_delta", "done" if ending == "done" else "error"]
    if ending == "done" and source == "unknown" and not known:
        # No report on a normal, ungoverned completion retains its existing policy.
        assert row() is None
        return
    summary = row()
    assert summary is not None and summary.events == 1
    assert (summary.total_tokens, summary.input_tokens, summary.output_tokens) == (count, 0, 0)
    assert summary.unknown_cost_events == int(source == "unknown")
    assert summary.cost_total == pytest.approx(cost)
    [event] = [ev for ev in default_ledger.query_events() if ev["model_id"] == model_id]
    assert bool(event["tokens_known"]) is known
    assert event["cost_source"] == source
    assert event["request_id"] is None


def test_stop_receipt_explicit_zero_wins_over_a_larger_partial(ledger_model):
    model_id, row = ledger_model
    last = _message(_model(model_id), usage=Usage(input=0, output=0))
    last.stop_reason = "aborted"
    provider = Scripted(["usage", "text", EventError(reason="aborted", error=last)])
    events, error = asyncio.run(_read(provider, model_id=model_id))
    assert error is None and events[-1].error.usage.input == 0
    assert (row().events, row().total_tokens, row().unknown_cost_events) == (1, 0, 0)


@pytest.mark.parametrize("ending", ["interrupted", "aborted"])
@pytest.mark.parametrize("placeholder", [Usage(), Usage(input=0, output=0)])
def test_empty_start_alone_cannot_confirm_a_request(ledger_model, ending, placeholder):
    model_id, row = ledger_model
    model = _model(model_id)
    start = EventStart(partial=_message(model, usage=placeholder))
    last = _message(model)
    last.stop_reason = "aborted"
    end = ExecInterrupt("before dispatch") if ending == "interrupted" else EventError(reason="aborted", error=last)
    events, error = asyncio.run(_read(Scripted([start, end]), model_id=model_id))
    if ending == "interrupted":
        assert isinstance(error, ExecInterrupt)
    else:
        assert error is None and events[-1].reason == "aborted"
    assert row() is None


@pytest.mark.parametrize("reported,expected", [(None, 0.03), (0.0, 0.0), (0.01, 0.01)])
def test_cumulative_price_survives_out_of_order_partials_until_terminal_report(ledger_model, reported, expected):
    model_id, row = ledger_model
    model = _model(model_id)
    latest = _message(model, usage=Usage(total_tokens=11, provider_cost_usd=0.03))
    stale = _message(model, usage=Usage(total_tokens=5, provider_cost_usd=0.02))
    last = _message(model, usage=Usage(provider_cost_usd=reported))
    last.stop_reason = "aborted"
    provider = Scripted([
        EventStart(partial=latest),
        EventTextDelta(content_index=0, delta="shown", partial=stale),
        EventError(reason="aborted", error=last),
    ])
    events, error = asyncio.run(_read(provider, model_id=model_id))
    assert error is None and events[-1].error.usage.total_tokens == 11
    summary = row()
    assert (summary.events, summary.total_tokens, summary.unknown_cost_events) == (1, 11, 0)
    assert summary.cost_total == pytest.approx(expected)


@pytest.mark.parametrize("ending", ["ack", "provider_abort", "done"])
@pytest.mark.parametrize("wire", [False, True])
@pytest.mark.parametrize(
    "observed,terminal,count,price",
    [
        pytest.param(Usage(provider_cost_usd=0.03), Usage(total_tokens=11), 11, 0.03, id="price-first"),
        pytest.param(Usage(total_tokens=11), Usage(provider_cost_usd=0.03), 11, 0.03, id="tokens-first"),
        pytest.param(Usage(provider_cost_usd=0.03), Usage(input=0, output=0), 0, 0.03, id="zero-tokens"),
        pytest.param(Usage(provider_cost_usd=0.03), Usage(total_tokens=11, provider_cost_usd=0.0),
                     11, 0.0, id="zero-price"),
    ],
)
def test_terminal_report_fills_only_the_missing_usage_dimension(ledger_model, ending, wire, observed, terminal,
                                                              count, price):
    from openprogram.models.usage.ledger import default_ledger

    model_id, row = ledger_model
    signal = asyncio.Event()

    class Provider:
        async def stream_simple(self, model, context, options):
            part = _message(model, usage=observed.model_copy())
            yield EventStart(partial=_message(model))
            delta = EventTextDelta(content_index=0, delta="shown", partial=part)
            yield delta.model_dump() if wire else delta
            last = _message(model, usage=terminal.model_copy())
            if ending == "done":
                event = EventDone(reason="stop", message=last)
            else:
                if ending == "ack":
                    signal.set()
                last.stop_reason = "aborted"
                event = EventError(reason="aborted", error=last)
            yield event.model_dump() if wire else event

    options = SimpleStreamOptions(api_key="fixture", signal=signal)
    events, error = asyncio.run(_read(Provider(), options, model_id=model_id))
    assert error is None and len(events) == 3
    summary = row()
    assert (summary.events, summary.total_tokens, summary.unknown_cost_events) == (1, count, 0)
    assert summary.cost_total == pytest.approx(price)
    [event] = [ev for ev in default_ledger.query_events() if ev["model_id"] == model_id]
    assert event["tokens_known"] and event["cost_source"] == "provider_reported"
    result = (EventDone.model_validate(events[-1]).message if ending == "done"
              else EventError.model_validate(events[-1]).error)
    assert result.usage.total_tokens == count
    assert result.usage.provider_cost_usd == pytest.approx(price)
