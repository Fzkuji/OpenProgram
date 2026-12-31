"""Unit tests for 429 fast failover handoff, SpendCircuitBreaker stream wiring,
lazy CLI parser coverage, and decoupled SDK middleware helpers.
"""
from __future__ import annotations

import argparse
import asyncio
import time
from types import SimpleNamespace

import pytest

from openprogram.models.auth.selection import clear as clear_credential, mark as mark_credential
from openprogram.models.auth.store import AuthStore
from openprogram.models.auth.types import Credential, CredentialPayload
from openprogram.models.providers.failures.errors import ErrorReason, LLMError
from openprogram.models.providers.failures.failover import stream_with_failover
from openprogram.models.providers.streaming import budget as budget_mod
from openprogram.models.providers.streaming import credential_failover as cf_mod
from openprogram.models.providers.streaming import stream as stream_mod
from openprogram.models.providers.streaming.budget import (
    BudgetExhaustedError,
    SpendCircuitBreaker,
    reset_spend_circuit_breaker,
)
from openprogram.models.providers.types import (
    AssistantMessage,
    Context,
    EventDone,
    EventStart,
    EventTextDelta,
    Model,
    SimpleStreamOptions,
    TextContent,
    Usage,
)
from openprogram.models.usage.event import UsageEvent
from openprogram.models.usage.ledger import UsageLedger


def _make_model(provider: str, model_id: str, api: str = "openai-completions") -> Model:
    return Model(
        id=model_id,
        name=model_id,
        provider=provider,
        api=api,
        base_url="https://example.invalid/v1",
        context_window=128_000,
        max_tokens=4096,
    )


def _done_message(model: Model, text: str = "ok") -> AssistantMessage:
    return AssistantMessage(
        content=[TextContent(text=text)],
        api=model.api,
        provider=model.provider,
        model=model.id,
        usage=Usage(input=10, output=5, total_tokens=15),
        timestamp=1,
    )


def _install_temp_store(tmp_path, monkeypatch, providers: list[str]) -> AuthStore:
    store = AuthStore(tmp_path / "auth", carry_over=False)
    for prov in providers:
        store.add_credential(
            Credential(
                id=f"{prov}-key-1",
                provider_id=prov,
                kind="api_key",
                label=f"{prov} primary",
                payload=CredentialPayload(kind="api_key", auth_value=f"sk-{prov}-test"),
            ),
        )
    monkeypatch.setattr("openprogram.models.auth.store.get_store", lambda: store)
    monkeypatch.setattr("openprogram.models.auth.selection.get_store", lambda: store)
    monkeypatch.setattr(cf_mod, "get_store", lambda: store)
    # Bypass credential_provider.prepare refresh logic (pure API keys).
    monkeypatch.setattr(
        "openprogram.models.auth.credential_provider.get_credential_provider",
        lambda: SimpleNamespace(prepare=lambda cred: cred),
    )
    return store


# ---------------------------------------------------------------------------
# 1. 429 Failover stall elimination vs single-model recovery wait
# ---------------------------------------------------------------------------


def test_stream_with_failover_sets_has_fallback_candidates_only_on_non_final() -> None:
    primary = _make_model("prov-flag-a", "model-flag-a")
    secondary = _make_model("prov-flag-b", "model-flag-b")
    seen_flags: list[tuple[str, bool]] = []

    async def base_stream(model, _context, options):
        seen_flags.append((model.id, bool(getattr(options, "has_fallback_candidates", False))))
        yield EventStart(partial=AssistantMessage.empty(model))
        if model is primary:
            raise LLMError(
                message="HTTP 429 rate limited",
                reason=ErrorReason.RATE_LIMIT,
                retryable=True,
                provider=model.provider,
                model=model.id,
            )
        yield EventDone(reason="stop", message=_done_message(model, "from-fallback"))

    async def run() -> list:
        stream = stream_with_failover(base_stream, primary, Context(), SimpleStreamOptions(), [secondary])
        return [ev async for ev in stream]

    events = asyncio.run(run())
    assert seen_flags == [("model-flag-a", True), ("model-flag-b", False)]
    assert events[-1].type == "done"
    assert events[-1].message.model == "model-flag-b"


def test_429_hands_off_immediately_to_fallback_without_60s_sleep(tmp_path, monkeypatch) -> None:
    _install_temp_store(tmp_path, monkeypatch, ["prov-429-a", "prov-429-b"])
    sleeps: list[float] = []

    async def fake_sleep(seconds: float, _is_aborted=None) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr("openprogram.models.providers.streams.stream_retry._sleep_unless_aborted", fake_sleep)

    primary = _make_model("prov-429-a", "model-429-a")
    fallback = _make_model("prov-429-b", "model-429-b")
    attempts: list[str] = []

    def credentialed_stream(model, _context, options):
        async def _attempt(_chosen_opts):
            attempts.append(model.id)
            if model is primary:
                raise LLMError(
                    message="HTTP 429: too many requests",
                    reason=ErrorReason.RATE_LIMIT,
                    retryable=True,
                    provider=model.provider,
                    model=model.id,
                )
            msg = _done_message(model, "backup answered")
            yield EventStart(partial=AssistantMessage.empty(model))
            yield EventTextDelta(content_index=0, delta="backup answered", partial=msg)
            yield EventDone(reason="stop", message=msg)

        return cf_mod.with_credential(model, options, _attempt)

    async def run() -> list:
        stream = stream_with_failover(
            credentialed_stream, primary, Context(), SimpleStreamOptions(), [fallback],
        )
        return [ev async for ev in stream]

    events = asyncio.run(run())
    assert sleeps == [], f"expected immediate failover with zero cooldown sleep, got {sleeps}"
    assert attempts == ["model-429-a", "model-429-b"]
    assert events[-1].type == "done"
    assert events[-1].message.model == "model-429-b"
    assert events[-1].message.failover == [
        {"provider": "prov-429-a", "model": "model-429-a", "reason": "rate_limit"},
    ]


def test_preexisting_long_cooldown_hands_off_immediately_when_fallback_ready(tmp_path, monkeypatch) -> None:
    _install_temp_store(tmp_path, monkeypatch, ["prov-pre-a", "prov-pre-b"])
    # Put primary's only key into a 45s cooldown before the request starts.
    mark_credential(
        "prov-pre-a",
        "prov-pre-a-key-1",
        "cooling",
        until_ms=int(time.time() * 1000) + 45_000,
    )
    sleeps: list[float] = []

    async def fake_sleep(seconds: float, _is_aborted=None) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr("openprogram.models.providers.streams.stream_retry._sleep_unless_aborted", fake_sleep)

    primary = _make_model("prov-pre-a", "model-pre-a")
    fallback = _make_model("prov-pre-b", "model-pre-b")
    attempts: list[str] = []

    def credentialed_stream(model, _context, options):
        async def _attempt(_chosen_opts):
            attempts.append(model.id)
            msg = _done_message(model, "backup answered")
            yield EventStart(partial=AssistantMessage.empty(model))
            yield EventDone(reason="stop", message=msg)

        return cf_mod.with_credential(model, options, _attempt)

    async def run() -> list:
        stream = stream_with_failover(
            credentialed_stream, primary, Context(), SimpleStreamOptions(), [fallback],
        )
        return [ev async for ev in stream]

    events = asyncio.run(run())
    assert sleeps == []
    assert attempts == ["model-pre-b"]
    assert events[-1].type == "done"
    assert events[-1].message.model == "model-pre-b"


def test_short_cooldown_within_5s_still_waits_locally_even_with_fallback(tmp_path, monkeypatch) -> None:
    _install_temp_store(tmp_path, monkeypatch, ["prov-short-a", "prov-short-b"])
    mark_credential(
        "prov-short-a",
        "prov-short-a-key-1",
        "cooling",
        until_ms=int(time.time() * 1000) + 2_000,
    )
    sleeps: list[float] = []

    async def fake_sleep(seconds: float, _is_aborted=None) -> None:
        sleeps.append(seconds)
        # Simulate cooldown expiry during the short wait.
        mark_credential("prov-short-a", "prov-short-a-key-1", "ready", until_ms=0)

    monkeypatch.setattr("openprogram.models.providers.streams.stream_retry._sleep_unless_aborted", fake_sleep)

    primary = _make_model("prov-short-a", "model-short-a")
    fallback = _make_model("prov-short-b", "model-short-b")
    attempts: list[str] = []

    def credentialed_stream(model, _context, options):
        async def _attempt(_chosen_opts):
            attempts.append(model.id)
            msg = _done_message(model, "primary recovered")
            yield EventStart(partial=AssistantMessage.empty(model))
            yield EventDone(reason="stop", message=msg)

        return cf_mod.with_credential(model, options, _attempt)

    async def run() -> list:
        stream = stream_with_failover(
            credentialed_stream, primary, Context(), SimpleStreamOptions(), [fallback],
        )
        return [ev async for ev in stream]

    events = asyncio.run(run())
    assert len(sleeps) == 1
    assert sleeps[0] <= cf_mod.SHORT_RETRY_AFTER_S + 0.5
    assert attempts == ["model-short-a"]
    assert events[-1].message.model == "model-short-a"


def test_a_spent_model_falls_back_to_another_on_the_same_key(tmp_path, monkeypatch) -> None:
    _install_temp_store(tmp_path, monkeypatch, ["prov-one"])
    spent, spare = _make_model("prov-one", "model-pro"), _make_model("prov-one", "model-flash")
    sent: list[str] = []

    def _stream(model, _context, options):
        async def _attempt(_opts):
            sent.append(model.id)
            if model is spent:
                raise LLMError(message="HTTP 429: Quota exceeded for metric: requests, limit: 10, model: model-pro",
                               http_status=429)
            yield EventStart(partial=AssistantMessage.empty(model))
            yield EventDone(reason="stop", message=_done_message(model))
        return cf_mod.with_credential(model, options, _attempt)

    async def run() -> list:
        return [ev async for ev in stream_with_failover(
            _stream, spent, Context(messages=[]), SimpleStreamOptions(), [spare])]

    for _ in range(2):
        assert asyncio.run(run())[-1].message.model == "model-flash"
    assert sent == ["model-pro", "model-flash", "model-flash"], "the spent model is not asked again"


def test_single_model_preserves_full_60s_recovery_wait(tmp_path, monkeypatch) -> None:
    _install_temp_store(tmp_path, monkeypatch, ["prov-solo"])
    sleeps: list[float] = []

    async def fake_sleep(seconds: float, _is_aborted=None) -> None:
        sleeps.append(seconds)
        clear_credential("prov-solo", "prov-solo-key-1")

    monkeypatch.setattr("openprogram.models.providers.streams.stream_retry._sleep_unless_aborted", fake_sleep)

    solo = _make_model("prov-solo", "model-solo")
    calls = {"n": 0}

    async def _attempt(_chosen_opts):
        calls["n"] += 1
        if calls["n"] == 1:
            err = LLMError(
                message="HTTP 429 rate limited",
                reason=ErrorReason.RATE_LIMIT,
                retryable=True,
                provider=solo.provider,
                model=solo.id,
            )
            err.retry_after_s = 30.0
            raise err
        msg = _done_message(solo, "recovered after wait")
        yield EventStart(partial=AssistantMessage.empty(solo))
        yield EventDone(reason="stop", message=msg)

    async def run() -> list:
        return [ev async for ev in cf_mod.with_credential(solo, SimpleStreamOptions(), _attempt)]

    events = asyncio.run(run())
    assert len(sleeps) == 1
    assert 25.0 <= sleeps[0] <= 35.0
    assert calls["n"] == 2
    assert events[-1].type == "done"


# ---------------------------------------------------------------------------
# 2. SpendCircuitBreaker.evaluate_budget_action() wiring & ledger hydration
# ---------------------------------------------------------------------------


class _FakeProvider:
    requires_credentials = False

    def __init__(self) -> None:
        self.seen_models: list[str] = []

    async def stream_simple(self, model: Model, context: Context, opts: SimpleStreamOptions):
        self.seen_models.append(f"{model.provider}/{model.id}")
        msg = _done_message(model, f"reply from {model.id}")
        yield EventStart(partial=AssistantMessage.empty(model))
        yield EventTextDelta(content_index=0, delta=f"reply from {model.id}", partial=msg)
        yield EventDone(reason="stop", message=msg)


@pytest.fixture
def clean_spend_breaker(monkeypatch):
    reset_spend_circuit_breaker()
    for var in (
        "OPENPROGRAM_SPEND_CAP_USD",
        "OPENPROGRAM_TENANT_SPEND_CAP_USD",
        "OPENPROGRAM_SESSION_SPEND_CAP_USD",
        "OPENPROGRAM_SPEND_HYDRATE_FROM_LEDGER",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(budget_mod, "_USAGE_CONTEXT_GETTER", None)
    yield
    reset_spend_circuit_breaker()


def test_stream_simple_is_noop_when_no_budget_configured(clean_spend_breaker, monkeypatch) -> None:
    provider = _FakeProvider()
    monkeypatch.setattr(stream_mod, "get_api_provider", lambda _api: provider)
    monkeypatch.setattr("openprogram.models.auth.provider_policy.require_supported_provider", lambda _p: None)
    monkeypatch.setattr(
        budget_mod,
        "evaluate_stream_budget_action",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("must not run when no budget active")),
    )

    model = _make_model("fakeprov", "gpt-5")

    async def run() -> list:
        return [ev async for ev in stream_mod.stream_simple(model, Context(), SimpleStreamOptions(session_id="s-off"))]

    events = asyncio.run(run())
    assert [ev.type for ev in events] == ["start", "text_delta", "done"]
    assert provider.seen_models == ["fakeprov/gpt-5"]


def test_stream_simple_soft_budget_warn_emits_notice_and_keeps_model(clean_spend_breaker, monkeypatch) -> None:
    provider = _FakeProvider()
    monkeypatch.setattr(stream_mod, "get_api_provider", lambda _api: provider)
    monkeypatch.setattr("openprogram.models.auth.provider_policy.require_supported_provider", lambda _p: None)

    breaker = budget_mod.get_spend_circuit_breaker()
    breaker.set_caps(session_cap_usd=1.0)
    breaker.configure_soft_budget(soft_budget_ratio=0.80)
    breaker.record_spend(0.85, session_id="s-warn")

    model = _make_model("fakeprov", "gpt-5")

    async def run() -> list:
        return [ev async for ev in stream_mod.stream_simple(model, Context(), SimpleStreamOptions(session_id="s-warn"))]

    events = asyncio.run(run())
    assert [ev.type for ev in events] == ["start", "retry", "text_delta", "done"]
    assert events[1].reason == "budget_warning"
    assert "85%" in (events[1].error or "")
    assert provider.seen_models == ["fakeprov/gpt-5"]


@pytest.mark.parametrize(
    "downgrade_map",
    [
        {"fakeprov/gpt-5": "fakeprov/gpt-5-mini"},
        {"gpt-5": "gpt-5-mini"},
    ],
)
def test_stream_simple_soft_budget_downgrade_switches_model(
    clean_spend_breaker, monkeypatch, downgrade_map
) -> None:
    provider = _FakeProvider()
    monkeypatch.setattr(stream_mod, "get_api_provider", lambda _api: provider)
    monkeypatch.setattr("openprogram.models.auth.provider_policy.require_supported_provider", lambda _p: None)

    breaker = budget_mod.get_spend_circuit_breaker()
    breaker.set_caps(session_cap_usd=1.0)
    breaker.configure_soft_budget(soft_budget_ratio=0.80, downgrade_model_map=downgrade_map)
    breaker.record_spend(0.85, session_id="s-down")

    model = _make_model("fakeprov", "gpt-5")

    async def run() -> list:
        return [ev async for ev in stream_mod.stream_simple(model, Context(), SimpleStreamOptions(session_id="s-down"))]

    events = asyncio.run(run())
    assert [ev.type for ev in events] == ["start", "retry", "text_delta", "done"]
    assert events[1].reason == "budget_downgrade"
    assert "gpt-5-mini" in (events[1].error or "")
    assert provider.seen_models == ["fakeprov/gpt-5-mini"]
    assert events[-1].message.model == "gpt-5-mini"


def test_stream_simple_hard_budget_block_raises_before_provider_io(clean_spend_breaker, monkeypatch) -> None:
    provider = _FakeProvider()
    monkeypatch.setattr(stream_mod, "get_api_provider", lambda _api: provider)
    monkeypatch.setattr("openprogram.models.auth.provider_policy.require_supported_provider", lambda _p: None)

    breaker = budget_mod.get_spend_circuit_breaker()
    breaker.set_caps(session_cap_usd=1.0)
    breaker.record_spend(1.05, session_id="s-block")

    model = _make_model("fakeprov", "gpt-5")

    async def run() -> list:
        return [ev async for ev in stream_mod.stream_simple(model, Context(), SimpleStreamOptions(session_id="s-block"))]

    with pytest.raises(BudgetExhaustedError) as excinfo:
        asyncio.run(run())
    assert excinfo.value.reason_code == "budget.session_spend_cap_exceeded"
    assert provider.seen_models == []


def test_spend_circuit_breaker_opt_in_usage_ledger_hydration(tmp_path, clean_spend_breaker, monkeypatch) -> None:
    from openprogram.models.usage import recorder as usage_recorder

    ledger = UsageLedger(tmp_path / "usage.db")
    now_wall = time.time()
    # One recent event within the rolling window, one expired event outside it.
    ledger.append(
        UsageEvent(
            event_id="ev-recent-1",
            ts=now_wall - 60.0,
            session_id="s-hyd",
            provider="openai",
            model_id="gpt-5",
            cost_total=0.85,
        )
    )
    ledger.append(
        UsageEvent(
            event_id="ev-old-1",
            ts=now_wall - 7200.0,
            session_id="s-hyd",
            provider="openai",
            model_id="gpt-5",
            cost_total=5.00,
        )
    )
    monkeypatch.setattr(usage_recorder, "default_ledger", ledger)

    # Default breaker (hydrate_from_ledger=False) stays pure in-memory.
    default_breaker = SpendCircuitBreaker(session_cap_usd=1.0, window_seconds=3600.0)
    assert default_breaker.evaluate_budget_action(session_id="s-hyd", model="gpt-5")["action"] == "allow"

    # Opt-in hydration restores rolling spend across restarts and deduplicates event_id.
    hydrated = SpendCircuitBreaker(
        session_cap_usd=1.0,
        window_seconds=3600.0,
        soft_budget_ratio=0.80,
        downgrade_model_map={"gpt-5": "gpt-5-mini"},
        hydrate_from_ledger=True,
    )
    decision = hydrated.evaluate_budget_action(session_id="s-hyd", model="gpt-5")
    assert decision["action"] == "downgrade"
    assert decision["target_model"] == "gpt-5-mini"
    assert hydrated.snapshot(session_id="s-hyd")["session_spend_usd"] == pytest.approx(0.85, abs=1e-4)

    # Duplicate event_id recorded live after hydration must not double-count.
    hydrated.record_spend(0.85, session_id="s-hyd", dedupe_key="ev-recent-1")
    assert hydrated.snapshot(session_id="s-hyd")["session_spend_usd"] == pytest.approx(0.85, abs=1e-4)


def test_stream_simple_with_provider_soft_budget_warn(clean_spend_breaker, monkeypatch) -> None:
    provider = _FakeProvider()
    monkeypatch.setattr("openprogram.models.auth.provider_policy.require_supported_provider", lambda _p: None)

    breaker = budget_mod.get_spend_circuit_breaker()
    breaker.set_caps(session_cap_usd=1.0)
    breaker.configure_soft_budget(soft_budget_ratio=0.80)
    breaker.record_spend(0.86, session_id="s-wp-warn")

    model = _make_model("fakeprov", "gpt-5")

    async def run() -> list:
        return [
            ev
            async for ev in stream_mod.stream_simple_with_provider(
                provider, model, Context(), SimpleStreamOptions(session_id="s-wp-warn")
            )
        ]

    events = asyncio.run(run())
    assert [ev.type for ev in events] == ["start", "retry", "text_delta", "done"]
    assert events[1].reason == "budget_warning"
    assert provider.seen_models == ["fakeprov/gpt-5"]


def test_stream_simple_with_provider_cross_provider_downgrade_reresolves_provider_and_clears_stale_key(
    clean_spend_breaker, monkeypatch
) -> None:
    primary_provider = _FakeProvider()
    seen_opts: list[tuple[str, str | None, object | None]] = []

    class _TargetProvider:
        requires_credentials = False

        async def stream_simple(self, model: Model, context: Context, opts: SimpleStreamOptions):
            seen_opts.append((f"{model.provider}/{model.id}", opts.api_key, opts.only_credentials))
            msg = _done_message(model, f"target reply from {model.id}")
            yield EventStart(partial=AssistantMessage.empty(model))
            yield EventTextDelta(content_index=0, delta="ok", partial=msg)
            yield EventDone(reason="stop", message=msg)

    target_provider = _TargetProvider()
    target_model = _make_model("otherprov", "gpt-5-mini").model_copy(
        update={"api": "openai-responses", "baseUrl": "https://other.invalid/v1"}
    )
    monkeypatch.setattr("openprogram.models.auth.provider_policy.require_supported_provider", lambda _p: None)
    monkeypatch.setattr(
        stream_mod,
        "get_api_provider",
        lambda api: target_provider if api == "openai-responses" else primary_provider,
    )
    monkeypatch.setattr(
        "openprogram.models.providers.catalog.models.get_model",
        lambda prov, mid: target_model if (prov, mid) == ("otherprov", "gpt-5-mini") else None,
    )

    breaker = budget_mod.get_spend_circuit_breaker()
    breaker.set_caps(session_cap_usd=1.0)
    breaker.configure_soft_budget(
        soft_budget_ratio=0.80,
        downgrade_model_map={"fakeprov/gpt-5": "otherprov/gpt-5-mini"},
    )
    breaker.record_spend(0.90, session_id="s-wp-down")

    key_lookups: list[str] = []

    def fake_get_api_key(prov: str) -> str:
        key_lookups.append(prov)
        return f"key-for-{prov}"

    primary_model = _make_model("fakeprov", "gpt-5")
    opts = SimpleStreamOptions(
        session_id="s-wp-down",
        api_key="stale-primary-key",
        only_credentials={"old-cred"},
    )

    async def run() -> list:
        return [
            ev
            async for ev in stream_mod.stream_simple_with_provider(
                primary_provider,
                primary_model,
                Context(),
                opts,
                get_api_key=fake_get_api_key,
            )
        ]

    events = asyncio.run(run())
    assert [ev.type for ev in events] == ["start", "retry", "text_delta", "done"]
    assert events[1].reason == "budget_downgrade"
    assert primary_provider.seen_models == []
    assert key_lookups == ["otherprov"]
    assert seen_opts == [("otherprov/gpt-5-mini", "key-for-otherprov", None)]


def test_stream_simple_evaluates_budget_once_when_delegating_to_with_provider(
    clean_spend_breaker, monkeypatch
) -> None:
    provider = _FakeProvider()
    monkeypatch.setattr(stream_mod, "get_api_provider", lambda _api: provider)
    monkeypatch.setattr("openprogram.models.auth.provider_policy.require_supported_provider", lambda _p: None)

    calls = 0
    real_eval = budget_mod.evaluate_stream_budget_action

    def counting_eval(model, options=None):
        nonlocal calls
        calls += 1
        return real_eval(model, options)

    monkeypatch.setattr(stream_mod, "evaluate_stream_budget_action", counting_eval)

    breaker = budget_mod.get_spend_circuit_breaker()
    breaker.set_caps(session_cap_usd=1.0)
    breaker.configure_soft_budget(soft_budget_ratio=0.80)
    breaker.record_spend(0.85, session_id="s-once")

    model = _make_model("fakeprov", "gpt-5")

    async def run() -> list:
        return [ev async for ev in stream_mod.stream_simple(model, Context(), SimpleStreamOptions(session_id="s-once"))]

    events = asyncio.run(run())
    assert calls == 1
    assert [ev.type for ev in events] == ["start", "retry", "text_delta", "done"]


def test_stream_with_failover_recovers_after_soft_budget_downgrade_429(
    clean_spend_breaker, monkeypatch
) -> None:
    class _FailOnDowngradedThenSucceedProvider:
        requires_credentials = False

        def __init__(self) -> None:
            self.attempts: list[str] = []

        async def stream_simple(self, model: Model, context: Context, opts: SimpleStreamOptions):
            self.attempts.append(f"{model.provider}/{model.id}")
            if model.id == "gpt-5-mini":
                err = LLMError(
                    "rate limited",
                    reason=ErrorReason.RATE_LIMIT,
                    retryable=True,
                    provider=model.provider,
                    model=model.id,
                )
                err.retry_after_s = 30.0
                raise err
            msg = _done_message(model, f"backup ok {model.id}")
            yield EventStart(partial=AssistantMessage.empty(model))
            yield EventTextDelta(content_index=0, delta="backup ok", partial=msg)
            yield EventDone(reason="stop", message=msg)

    provider = _FailOnDowngradedThenSucceedProvider()
    monkeypatch.setattr("openprogram.models.auth.provider_policy.require_supported_provider", lambda _p: None)
    monkeypatch.setattr(stream_mod, "get_api_provider", lambda _api: provider)

    breaker = budget_mod.get_spend_circuit_breaker()
    breaker.set_caps(session_cap_usd=1.0)
    breaker.configure_soft_budget(
        soft_budget_ratio=0.80,
        downgrade_model_map={"fo-bud-a/gpt-5": "fo-bud-a/gpt-5-mini"},
    )
    breaker.record_spend(0.88, session_id="s-fo-bud")

    primary = _make_model("fo-bud-a", "gpt-5")
    backup = _make_model("fo-bud-b", "backup-fast")

    def base_stream_fn(cand, ctx, opts):
        return stream_mod.stream_simple_with_provider(provider, cand, ctx, opts)

    async def run() -> list:
        stream = stream_with_failover(
            base_stream_fn,
            primary,
            Context(),
            SimpleStreamOptions(session_id="s-fo-bud"),
            [backup],
        )
        return [ev async for ev in stream]

    events = asyncio.run(run())
    assert [ev.type for ev in events] == ["start", "retry", "retry", "text_delta", "done"] or (
        events[0].type == "start"
        and [ev.type for ev in events].count("start") == 1
        and events[-1].type == "done"
    )
    assert any(ev.type == "retry" and ev.reason == "budget_downgrade" for ev in events)
    assert provider.attempts == ["fo-bud-a/gpt-5-mini", "fo-bud-b/backup-fast"]
    assert events[-1].message.content[0].text == "backup ok backup-fast"


def test_models_dev_lookup_speed_modes_cleans_up_unique_tmp_on_replace_error(
    tmp_path, monkeypatch
) -> None:
    import json
    from openprogram.models.providers.catalog.sources import models_dev

    cache_file = tmp_path / "cache" / "models_dev.json"
    cache_file.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "openai": {
            "models": {
                "gpt-5": {"experimental": {"modes": {"fast": {"provider": {"body": {"service_tier": "priority"}}}}}},
                **{f"filler-{i}": {"name": f"Filler model description {i}"} for i in range(1800)},
            }
        }
    }
    cache_file.write_text(json.dumps(payload), encoding="utf-8")
    assert cache_file.stat().st_size >= models_dev._SPEED_MODES_SIDECAR_MIN_BYTES

    seen_tmps: list[str] = []

    def fail_replace(src, dst):
        seen_tmps.append(src.name)
        raise OSError("simulated replace failure")

    monkeypatch.setattr(models_dev, "_disk_cache_path", lambda: cache_file)
    monkeypatch.setattr(models_dev, "replace_file", fail_replace)
    monkeypatch.setattr(models_dev, "_cache", {"data": None, "fetched_at": 0.0, "last_attempt_at": 0.0, "refreshing": False})
    monkeypatch.setattr(models_dev, "_speed_modes_cache", {"key": None, "modes": None})

    modes = models_dev.lookup_speed_modes("openai", "gpt-5")
    assert modes == [{"id": "fast", "service_tier": "priority"}]
    assert len(seen_tmps) == 1
    assert seen_tmps[0] != "models_dev_speed_modes.json.tmp"
    assert ".tmp" in seen_tmps[0]
    assert list(cache_file.parent.glob("*.tmp")) == []


# ---------------------------------------------------------------------------
# 3. Lazy CLI parser completeness and equivalence
# ---------------------------------------------------------------------------


def test_lazy_parser_command_builders_cover_every_full_parser_choice() -> None:
    from openprogram.interfaces.cli import parser as cli_parser

    full = cli_parser.build_parser()
    sub = next(a for a in full._actions if isinstance(a, argparse._SubParsersAction))
    assert set(cli_parser._COMMAND_BUILDERS) == set(sub.choices)


def test_lazy_parser_matches_full_parser_help_and_args() -> None:
    from openprogram.interfaces.cli.parser import build_parser

    full = build_parser()
    lazy_root = build_parser(["--help"])
    assert lazy_root.format_help() == full.format_help()

    sample_invocations = [
        ["-p", "hello", "--standalone"],
        ["--print", "summarize", "--output-format", "stream-json"],
        ["--profile", "work", "sessions", "list"],
        ["tui", "--resume", "local_123"],
        ["chat", "-p", "hi"],
        ["programs", "list", "--json"],
        ["providers", "status", "--json"],
        ["gateway", "quotas", "--kept", "--json"],
        ["projects", "list", "--json"],
    ]
    for argv in sample_invocations:
        expected = vars(full.parse_args(argv)).copy()
        actual = vars(build_parser(argv).parse_args(argv)).copy()
        expected.pop("_cmd_parser", None)
        actual.pop("_cmd_parser", None)
        assert actual == expected, f"mismatch for argv={argv}"


# ---------------------------------------------------------------------------
# 4. Decoupled SDK middleware helpers
# ---------------------------------------------------------------------------


def test_sdk_middleware_partial_parser_and_response_format_work_standalone() -> None:
    from openprogram.interfaces.sdk.middleware import (
        PartialObjectStreamParser,
        response_format_payload,
    )

    parser = PartialObjectStreamParser()
    assert parser.feed('```json\n{"a": 1, "b": "hel') == {"a": 1, "b": "hel"}
    assert parser.feed('lo",}\n```') is None or isinstance(parser.last_emitted, dict)
    assert parser.finalize() == {"a": 1, "b": "hello"}

    class _FakePydanticModel:
        @classmethod
        def model_json_schema(cls):
            return {"type": "object", "properties": {"x": {"type": "integer"}}}

        @classmethod
        def model_validate(cls, data):
            return ("validated", data)

    payload, model_cls = response_format_payload(_FakePydanticModel)
    assert model_cls is _FakePydanticModel
    assert payload == {
        "type": "json_schema",
        "name": "_FakePydanticModel",
        "schema": {"type": "object", "properties": {"x": {"type": "integer"}}},
    }
