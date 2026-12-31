"""Regression tests for transport, streaming, failover, and Responses WS edge cases."""
from __future__ import annotations

import asyncio
import math
from types import SimpleNamespace

import pytest

from openprogram.models.auth.store import AuthStore, set_store_for_testing
from openprogram.models.auth.credential_provider import (
    CredentialProvider,
    set_credential_provider_for_testing,
)
from openprogram.models.auth.types import Credential, CredentialData
from openprogram.models.providers.failures.recovery import RecoveryState, current_recovery
from openprogram.models.providers.http_transport.deadline import reset_deadline, set_deadline
from openprogram.models.providers.shared import responses_ws
from openprogram.models.providers.streaming import credential_failover
from openprogram.models.providers.streams import cancelable_stream, stream_idle, stream_retry
from openprogram.models.providers.streams.event_stream import AssistantMessageEventStream, close_stream
from openprogram.models.providers.types import (
    AssistantMessage,
    EventDone,
    EventStart,
    Model,
    SimpleStreamOptions,
)


def test_stream_idle_treats_nonfinite_timeout_as_unbounded():
    async def _gen():
        yield "a"
        yield "b"

    async def _run():
        inf_items = [x async for x in stream_idle.idle_bounded(_gen(), float("inf"))]
        nan_items = [x async for x in stream_idle.idle_bounded(_gen(), float("nan"))]

        async def _val():
            return 42

        open_inf = await stream_idle.idle_bounded_open(_val(), float("inf"))
        open_nan = await stream_idle.idle_bounded_open(_val(), float("nan"))
        return inf_items, nan_items, open_inf, open_nan

    inf_items, nan_items, open_inf, open_nan = asyncio.run(_run())
    assert inf_items == ["a", "b"]
    assert nan_items == ["a", "b"]
    assert open_inf == 42
    assert open_nan == 42


def test_stream_retry_handles_529_large_attempts_and_deadline_refund(monkeypatch):
    assert stream_retry.is_retryable_status(529) is True
    assert stream_retry.is_retryable_status(529, "credit balance is too low") is False

    delay_huge = stream_retry.stream_backoff_seconds(10_000)
    assert math.isfinite(delay_huge)
    assert delay_huge <= stream_retry._BACKOFF_MAX_S * 1.25

    delay_nan = stream_retry.stream_backoff_seconds(0, float("nan"))
    assert math.isfinite(delay_nan)
    assert delay_nan <= stream_retry._BACKOFF_BASE_S * 1.25

    monkeypatch.setattr(stream_retry, "_BACKOFF_BASE_S", 5.0)
    state = RecoveryState(transport_limit=2)
    rec_tok = current_recovery.set(state)
    try:
        async def _attempt():
            raise ConnectionResetError("reset")

        async def _run():
            import time

            tok = set_deadline(time.monotonic() + 0.05)
            try:
                with pytest.raises(stream_retry.ProviderStreamError):
                    await stream_retry.retry_stream(
                        _attempt, is_committed_fn=lambda: False, max_attempts=3
                    )
            finally:
                reset_deadline(tok)

        asyncio.run(_run())
    finally:
        current_recovery.reset(rec_tok)
    assert state.transport_used == 0


def test_cancelable_stream_skips_anext_when_already_cancelled_and_retrieves_errors():
    calls = 0

    class _CountingStream:
        def __aiter__(self):
            return self

        async def __anext__(self):
            nonlocal calls
            calls += 1
            return "item"

    sig = asyncio.Event()
    sig.set()

    async def _run_cancelled():
        return [x async for x in cancelable_stream.iter_until_cancelled(_CountingStream(), sig.is_set)]

    assert asyncio.run(_run_cancelled()) == []
    assert calls == 0

    class _FailSecondStream:
        def __init__(self):
            self.n = 0

        def __aiter__(self):
            return self

        async def __anext__(self):
            self.n += 1
            if self.n == 1:
                return "first"
            raise RuntimeError("boom on second")

    async def _run_break():
        agen = cancelable_stream.iter_until_cancelled(_FailSecondStream(), lambda: False, poll_s=0.01)
        async for item in agen:
            assert item == "first"
            break
        await agen.aclose()

    asyncio.run(_run_break())


def test_credential_failover_overloaded_without_status_and_closes_inner_on_aclose(tmp_path):
    from openprogram.models.providers.failures.errors import ErrorReason, LLMError

    err = LLMError(message="Service overloaded", reason=ErrorReason.RATE_LIMIT, retryable=True)
    outcome = credential_failover.classify(err)
    assert outcome.kind == "server"

    store = AuthStore(root=tmp_path / "state")
    set_store_for_testing(store)
    set_credential_provider_for_testing(CredentialProvider(store=store))
    try:
        store.add_credential(
            Credential(
                provider_id="openai",
                kind="api_key",
                label="k1",
                payload=CredentialData(kind="api_key", auth_value="sk-test-123"),
            )
        )
        producer_cancelled = asyncio.Event()

        def _attempt(_opts):
            ev_stream = AssistantMessageEventStream()
            model = Model(
                id="gpt-5",
                name="gpt-5",
                api="openai-responses",
                provider="openai",
                base_url="https://api.openai.com/v1",
            )
            msg = AssistantMessage.empty(model)

            async def _produce():
                ev_stream.push(EventStart(partial=msg))
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    producer_cancelled.set()
                    raise

            ev_stream.attach_producer(asyncio.ensure_future(_produce()))
            return ev_stream

        async def _run():
            model = Model(
                id="gpt-5",
                name="gpt-5",
                api="openai-responses",
                provider="openai",
                base_url="https://api.openai.com/v1",
            )
            it = credential_failover.with_credential(model, SimpleStreamOptions(), _attempt)
            first = await it.__anext__()
            assert getattr(first, "type", None) == "start"
            await close_stream(it)
            assert producer_cancelled.is_set()

        asyncio.run(_run())
    finally:
        set_store_for_testing(None)
        set_credential_provider_for_testing(None)


def test_responses_ws_skips_non_streaming_background_and_closed_pooled_sockets(monkeypatch):
    responses_ws._shunned_hosts.clear()

    async def _run():
        assert (
            await responses_ws.try_open_responses_ws_turn(
                base_url="https://api.openai.com/v1",
                api_key="k",
                headers=None,
                body={"model": "gpt-5", "input": [], "stream": False},
            )
            is None
        )
        assert (
            await responses_ws.try_open_responses_ws_turn(
                base_url="https://api.openai.com/v1",
                api_key="k",
                headers=None,
                body={"model": "gpt-5", "input": [], "background": True},
            )
            is None
        )

        # A closed pooled socket is discarded without attempting send().
        closed_called = {"close": 0}

        class _ClosedConn:
            close_code = 1000

            def close_soon(self):
                closed_called["close"] += 1

        kept = responses_ws._KeptSocket(
            connection=_ClosedConn(),
            key="k1",
            host="api.openai.com",
            opened=1e12,
            used=1e12,
        )
        responses_ws._pool()._kept["k1"] = kept
        assert responses_ws._pool().take("k1") is None
        assert closed_called["close"] == 1

    asyncio.run(_run())


def test_replay_boundary_first_terminal_controls_events_and_result():
    async def read():
        model, other = (Model(id=x, name=x, api="openai-responses", provider="openai",
                              base_url="https://example.invalid") for x in ("one", "two"))
        done = EventDone(reason="stop", message=AssistantMessage.empty(model))
        stream = AssistantMessageEventStream()
        stream.push(done)
        stream.push(EventDone(reason="stop", message=AssistantMessage.empty(other)))
        stream.end(AssistantMessage.empty(other))
        stream.fail(ConnectionResetError("late disconnect"))
        assert [event async for event in stream] == [done]
        assert await stream.result() is done.message
        with pytest.raises(StopAsyncIteration):
            await asyncio.wait_for(anext(stream), timeout=1)

    asyncio.run(read())


@pytest.mark.parametrize("during_selection", [False, True])
def test_replay_boundary_stop_during_credential_selection_never_starts_request(monkeypatch, during_selection):
    import threading

    from openprogram.models.providers.failures.errors import ExecInterrupt

    stop = threading.Event()
    calls = []
    options = SimpleNamespace(signal=stop, credential=None if during_selection else object())
    if not during_selection:
        stop.set()

    def select(self):
        stop.set()
        return False

    monkeypatch.setattr(credential_failover._Run, "_init_sync", select)

    def attempt(opts):
        calls.append(opts)

        async def empty():
            yield None

        return empty()

    async def read():
        model = SimpleNamespace(provider="local", id="test")
        async for _ in credential_failover.with_credential(model, options, attempt):
            pass

    with pytest.raises(ExecInterrupt):
        asyncio.run(read())
    assert not calls
