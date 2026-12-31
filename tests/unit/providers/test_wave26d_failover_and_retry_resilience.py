"""Wave 26D Tests: failover across keys and models before content & Retry-After / jittered backoff."""
from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest

from openprogram.models.auth import selection
from openprogram.models.auth.credential_provider import CredentialProvider, set_credential_provider_for_testing
from openprogram.models.auth.store import AuthStore, set_store_for_testing
from openprogram.models.auth.types import Credential, CredentialData
from openprogram.models.providers.failures.errors import ErrorReason, LLMError
from openprogram.models.providers.failures.failover import stream_with_failover
from openprogram.models.providers.streaming.credential_failover import with_credential
from openprogram.models.providers.types import (
    AssistantMessage,
    Context,
    EventDone,
    EventError,
    EventStart,
    Model,
    ModelCost,
    SimpleStreamOptions,
    TextContent,
)
from openprogram.runtime.agent.loop.retry import (
    RetrySettings,
    compute_backoff_ms,
    compute_retry_delay_ms,
    extract_retry_after_ms,
    is_retryable_error,
)
from openprogram.runtime.agent.loop.session import AgentSession
from tests.support.provider_waits import no_provider_waits


def _model(provider: str = "ollama", model_id: str = "llama3:8b") -> Model:
    return Model(
        id=model_id,
        name=model_id,
        api="openai-completions",
        provider=provider,
        base_url="https://api.example.invalid/v1",
        reasoning=False,
        input=["text"],
        cost=ModelCost(input=0.0, output=0.0, cache_read=0.0, cache_write=0.0),
        context_window=32768,
        max_tokens=4096,
    )


@pytest.fixture
def keys(tmp_path, monkeypatch):
    """The stored keys: ``keys(provider, label)`` adds one."""
    store = AuthStore(root=tmp_path / "auth")
    set_store_for_testing(store)
    set_credential_provider_for_testing(CredentialProvider(store=store))
    no_provider_waits(monkeypatch)
    selection.forget_bindings()

    def add(provider: str, label: str) -> Credential:
        return store.add_credential(Credential(
            provider_id=provider, kind="api_key", label=label,
            payload=CredentialData(kind="api_key", auth_value=f"sk-{label}-0123456789")))

    add.store = store
    yield add
    selection.forget_bindings()
    set_store_for_testing(None)
    set_credential_provider_for_testing(None)


def _requests(failures: dict[str, BaseException], attempts: list[str]):
    """A stream function whose request with key ``label`` starts and then fails with ``failures[label]``, else answers."""
    def stream(model, _context, options):
        async def attempt(opts: SimpleStreamOptions):
            label = opts.credential.label
            attempts.append(label)
            message = AssistantMessage.empty(model)
            yield EventStart(partial=message)
            if label in failures:
                raise failures[label]
            message = message.model_copy(update={
                "content": [TextContent(text=f"answered on {label}")], "stop_reason": "stop"})
            yield EventDone(reason="stop", message=message)

        return with_credential(model, options, attempt)

    return stream


def test_a_lost_connection_and_a_rate_limit_fail_over_before_content(keys):
    first, second = _model("prov-lost", "m-lost"), _model("prov-limited", "m-limited")
    keys("prov-lost", "lost-1")
    limited = keys("prov-limited", "limited-1")
    answering = keys("prov-limited", "limited-2")
    attempts: list[str] = []
    stream_fn = _requests({
        "lost-1": LLMError(message="dial tcp timed out", reason=ErrorReason.TRANSPORT, retryable=True),
        "limited-1": LLMError(message="429 Too Many Requests", reason=ErrorReason.RATE_LIMIT, retryable=True,
                              retry_after_s=120.0),
    }, attempts)

    async def _run():
        stream = stream_with_failover(stream_fn, first, Context(), SimpleStreamOptions(), [second])
        return [event async for event in stream]

    events = asyncio.run(_run())
    # The address is lost for every key of it, so the next model is asked; a limit is one key's.
    assert attempts == ["lost-1", "limited-1", "limited-2"]
    held = keys.store.find("prov-limited", limited.id)
    assert held.blocked_models["m-limited"] > time.time() * 1000 + 100_000
    assert sum(1 for event in events if isinstance(event, EventStart)) == 1
    assert not any(isinstance(event, EventError) for event in events)
    assert isinstance(events[-1], EventDone)
    assert events[-1].message.content[0].text == "answered on limited-2"
    assert events[-1].message.credential_id == answering.id
    assert [item["model"] for item in events[-1].message.failover] == ["m-lost"]


def test_an_invalid_request_does_not_fail_over(keys):
    first, second = _model("prov-invalid", "m-invalid"), _model("prov-other", "m-other")
    refused = keys("prov-invalid", "invalid-1")
    keys("prov-invalid", "invalid-2")
    keys("prov-other", "other-1")
    attempts: list[str] = []
    refusal = LLMError(message="400 invalid_request_error: unknown parameter", reason=ErrorReason.INVALID_REQUEST,
                       retryable=False)
    stream_fn = _requests({"invalid-1": refusal}, attempts)

    async def _run():
        async for _event in stream_with_failover(stream_fn, first, Context(), SimpleStreamOptions(), [second]):
            pass

    with pytest.raises(Exception, match="unknown parameter"):
        asyncio.run(_run())
    assert attempts == ["invalid-1"]
    assert keys.store.find("prov-invalid", refused.id).status == "ready"


def test_retry_patterns_retry_after_and_jittered_backoff(monkeypatch: pytest.MonkeyPatch):
    # New retryable error patterns + taxonomy override preserved.
    assert is_retryable_error(SimpleNamespace(stop_reason="error", error_message="HTTP 529 Overloaded", error_retryable=None)) is True
    assert is_retryable_error(SimpleNamespace(stop_reason="error", error_message="ECONNRESET by peer", error_retryable=None)) is True
    assert is_retryable_error(SimpleNamespace(stop_reason="error", error_message="httpx.RemoteProtocolError", error_retryable=None)) is True
    assert is_retryable_error(SimpleNamespace(stop_reason="error", error_message="529 Overloaded", error_retryable=False)) is False

    # Structured & text Retry-After extraction.
    assert extract_retry_after_ms(SimpleNamespace(error_retry_after_s=4.5, error_message="")) == 4500
    assert extract_retry_after_ms(SimpleNamespace(error_retry_after_s=float("nan"), error_message="Retry-After: 7")) == 7000
    assert extract_retry_after_ms(SimpleNamespace(error_message="Please try again in 1500 ms")) == 1500
    assert extract_retry_after_ms(SimpleNamespace(error_message="Retry-After: 999999")) == 300_000
    assert extract_retry_after_ms(SimpleNamespace(error_retry_after_s=True, error_message="")) is None

    # Deterministic compute_backoff_ms preserved; compute_retry_delay_ms adds cap + symmetric jitter + Retry-After floor.
    assert compute_backoff_ms(1, 2000) == 2000
    assert compute_backoff_ms(3, 2000) == 8000
    assert compute_retry_delay_ms(1, 2000, jitter_ratio=0.2, rng=lambda: 0.0) == 1600
    assert compute_retry_delay_ms(1, 2000, jitter_ratio=0.2, rng=lambda: 1.0) == 2400
    assert compute_retry_delay_ms(1, 2000, max_delay_ms=10_000, retry_after_ms=6500, jitter_ratio=0.2, rng=lambda: 0.0) == 6500
    assert compute_retry_delay_ms(6, 2000, max_delay_ms=10_000, retry_after_ms=25_000, jitter_ratio=0.0) == 10_000

    # AgentSession honors Retry-After cleanly without waiting in real time.
    recorded_delays: list[int] = []
    orig_delay_fn = compute_retry_delay_ms

    def _capture_delay(*args, **kwargs) -> int:
        recorded_delays.append(orig_delay_fn(*args, **kwargs))
        return 0

    monkeypatch.setattr("openprogram.runtime.agent.loop.session.compute_retry_delay_ms", _capture_delay)

    async def _run_session():
        call_count = 0

        async def _stream(_model_obj, _ctx, _opts=None):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                err = AssistantMessage(
                    content=[],
                    api="openai-completions",
                    provider="openai",
                    model="gpt-5",
                    stop_reason="error",
                    error_message="429 rate limited; Retry-After: 9",
                    error_retryable=True,
                    timestamp=1,
                )
                yield EventStart(partial=err)
                yield EventError(reason="error", error=err)
                return
            ok = AssistantMessage(
                content=[TextContent(text="done-after-retry")],
                api="openai-completions",
                provider="openai",
                model="gpt-5",
                stop_reason="stop",
                timestamp=2,
            )
            yield EventStart(partial=ok)
            yield EventDone(reason="stop", message=ok)

        sess = AgentSession(
            _model("openai", "gpt-5"),
            stream_fn=_stream,
            retry=RetrySettings(enabled=True, max_retries=2, base_delay_ms=1000, max_delay_ms=30_000, jitter_ratio=0.0),
        )
        final = await sess.run("hello")
        assert call_count == 2
        assert final is not None and final.content[0].text == "done-after-retry"
        assert recorded_delays == [9000]

    asyncio.run(_run_session())
