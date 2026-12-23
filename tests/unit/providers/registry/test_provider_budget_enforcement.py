"""End-to-end budget enforcement at the provider stream chokepoint.

The governor primitives are unit-tested in test_resource_governance.py. What
these pin is the wiring: that a governed job's provider call actually
reserves before credentials, clamps its output cap, settles real usage
atomically, and fails closed when accounting is unavailable.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from openprogram.runtime.jobs.resource_governance import (
    ResourceGovernor,
    ResourceLimits,
    resolve_resource_limits,
)
from openprogram.runtime.agent.loop import agent_loop
from openprogram.runtime.agent.loop.types import AgentContext, AgentLoopConfig
from openprogram.runtime.jobs.types import Job
from openprogram.models.providers.catalog.api_registry import ApiProviderSnapshot
from openprogram.models.providers.streaming.budget import (
    QuotaExceeded,
    provider_retry_attempts,
)
from openprogram.models.providers.structured_output import (
    JsonSchemaOutput,
    StructuredOutputCapabilities,
)
from openprogram.models.providers.types import (
    AssistantMessage,
    Context,
    EventDone,
    EventStart,
    Model,
    ModelCost,
    SimpleStreamOptions,
    StreamOptions,
    TextContent,
    Usage,
    ImageContent,
    UserMessage,
)
from openprogram.models.usage import context as _ctx_mod
from openprogram.models.usage import recorder as _recorder
from openprogram.models.usage.context import UsageContext
from openprogram.models.usage.ledger import UsageLedger
from openprogram.models.usage.event import UsageEvent


@pytest.fixture(autouse=True)
def reset_usage_context():
    token = _ctx_mod._current.set(UsageContext())
    try:
        yield
    finally:
        _ctx_mod._current.reset(token)


class _FakeProvider:
    """Records the options it was handed so the clamp can be asserted."""

    requires_credentials = True

    def __init__(self, model, usage=None, fail_before_start=None):
        self._model = model
        self._usage = usage or Usage(input=100, output=20, cache_read=0, cache_write=0)
        self._fail_before_start = fail_before_start
        self.seen_opts = []

    async def stream_simple(self, model, context, opts):
        self.seen_opts.append(opts)
        if self._fail_before_start is not None:
            raise self._fail_before_start
        partial = AssistantMessage(
            role="assistant", content=[], api=model.api,
            provider=model.provider, model=model.id, timestamp=0,
        )
        yield EventStart(type="start", partial=partial)
        final = AssistantMessage(
            role="assistant", content=[], api=model.api, provider=model.provider,
            model=model.id, timestamp=0, usage=self._usage,
        )
        yield EventDone(type="done", reason="stop", message=final)

    async def stream(self, model, context, opts):
        async for event in self.stream_simple(model, context, opts):
            yield event


class _ConstructionFailureProvider:
    requires_credentials = False

    def stream_simple(self, model, context, opts):
        raise RuntimeError("generator construction failed")

    def stream(self, model, context, opts):
        raise RuntimeError("generator construction failed")


def _model(**kw):
    context_window = kw.pop("context_window", 1_000)
    api = kw.pop("api", "openai-completions")
    return Model(
        id="fake-model-1", provider="fakeprov", api=api,
        name="fake", base_url="http://fake.local",
        context_window=context_window, **kw,
    )


@pytest.fixture
def wired(tmp_path, monkeypatch):
    """A governed live job whose provider calls run through stream.py."""
    import importlib
    stream_mod = importlib.import_module("openprogram.models.providers.streaming.stream")

    ledger = UsageLedger(tmp_path / "usage.db")
    monkeypatch.setattr(_recorder, "default_ledger", ledger)
    key_calls: list[str] = []
    monkeypatch.setattr(
        "openprogram.models.providers.streaming.credential_failover.with_credential",
        lambda model, opts, attempt: key_calls.append(model.provider)
        or attempt(opts.model_copy(update={"api_key": "fake-key"})),
    )

    def build(*, limits=None, model=None, usage=None, fail_before_start=None):
        import openprogram.models.providers.catalog.api_registry as registry_mod
        resolved = resolve_resource_limits(
            limits or ResourceLimits(), scheduler_capacity=1,
        )
        governor = ResourceGovernor(
            ledger, limit_resolver=lambda _sid, _job: resolved,
            session_limit_resolver=lambda _sid: resolved,
        )
        job = Job(id="t_budget", parent_session_id="s1", prompt="p", agent_id="a")
        assert governor.admit_job(job, persist=lambda _t: None).accepted
        used_model = model or _model()
        provider = _FakeProvider(
            used_model, usage=usage, fail_before_start=fail_before_start,
        )
        monkeypatch.setattr(
            registry_mod, "has_audited_accounting", lambda _provider, _api: True,
        )
        monkeypatch.setattr(
            stream_mod, "get_api_provider",
            lambda api: provider if api == used_model.api else None,
        )
        from openprogram.runtime.jobs.runner import JobGovernanceContext
        governance_context = JobGovernanceContext(
            job_id=job.id,
            budget_scope_id=job.budget_scope_id,
            governor=governor,
            ledger_identity=str(ledger._path().resolve()),
            effective_limits=tuple(sorted(job.effective_limits.items())),
            deadline_callback=lambda declared: declared,
            activity_callback=lambda _kind: True,
        )
        monkeypatch.setattr(
            "openprogram.runtime.jobs.runner.current_job_resource_context",
            lambda: governance_context,
        )
        return {
            "governor": governor, "job": job, "model": used_model,
            "provider": provider, "ledger": ledger, "key_calls": key_calls,
            "governance_context": governance_context,
        }

    return build


def _drain(model, opts):
    return _drain_entry("stream_simple", model, opts)


def _drain_entry(entry, model, opts):
    from openprogram.models.providers import stream, stream_simple

    stream_fn = stream_simple if entry == "stream_simple" else stream

    async def go():
        events = []
        async for event in stream_fn(
            model, Context(system_prompt="sys", messages=[], tools=[]), opts,
        ):
            events.append(event)
        return events

    return asyncio.run(go())


def _reservation_states(ledger):
    return sorted(
        row["state"] for row in ledger.run_tables().handle.rows("usage_reservations")
    )


def _drain_agent_loop(model, get_api_key, stream_fn=None):
    async def go():
        stream = agent_loop(
            [UserMessage(content="hello", timestamp=0)],
            AgentContext(tools=[], memory_prefetch=""),
            AgentLoopConfig(
                model=model,
                session_id="s1",
                get_api_key=get_api_key,
                convert_to_llm=lambda messages: messages,
            ),
            stream_fn=stream_fn,
        )
        return await stream.result()

    return asyncio.run(go())


def _bind_agent_provider(monkeypatch, provider):
    snapshot = ApiProviderSnapshot(provider, StructuredOutputCapabilities())
    monkeypatch.setattr(
        "openprogram.models.providers.catalog.api_registry.resolve_api_provider_snapshot",
        lambda _model: snapshot,
    )
    monkeypatch.setattr(
        "openprogram.models.providers.failures.failover.resolve_fallback_models",
        lambda _model: [],
    )


@pytest.mark.parametrize(
    ("failure", "reason_code"),
    [
        ("token", "quota.token_exhausted"),
        ("price", "quota.cost_unavailable"),
        ("accounting", "quota.accounting_unavailable"),
    ],
)
def test_agent_loop_default_provider_denial_precedes_config_credentials(
    wired, monkeypatch, failure, reason_code,
):
    limits = (
        ResourceLimits(max_cost_usd="1.00")
        if failure == "price"
        else ResourceLimits(max_total_tokens=1 if failure == "token" else 100_000)
    )
    model = _model(cost=ModelCost()) if failure == "price" else _model()
    env = wired(limits=limits, model=model)
    if failure == "accounting":
        monkeypatch.setattr(
            env["governor"],
            "reserve_provider_request",
            lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("ledger down")),
        )
    _bind_agent_provider(monkeypatch, env["provider"])
    resolver_calls = []

    with pytest.raises(QuotaExceeded) as excinfo:
        _drain_agent_loop(
            model,
            lambda provider: resolver_calls.append(provider) or "agent-key",
        )

    assert excinfo.value.reason_code == reason_code
    assert resolver_calls == []
    assert env["provider"].seen_opts == []


def _complete_agent_response(provider):
    # Credential checks need a completed answer; empty responses intentionally
    # trigger the agent's continuation policy and additional provider calls.
    async def stream(model, context, opts):
        async for event in provider.stream_simple(model, context, opts):
            if isinstance(event, EventDone):
                event.message.content = [TextContent(text="done")]
            yield event

    return stream


def test_agent_loop_default_provider_resolves_config_credentials_once_after_preflight(
    wired, monkeypatch,
):
    env = wired(limits=ResourceLimits(max_total_tokens=100_000))
    _bind_agent_provider(monkeypatch, SimpleNamespace(
        requires_credentials=True,
        stream_simple=_complete_agent_response(env["provider"]),
    ))
    resolver_calls = []

    _drain_agent_loop(
        env["model"],
        lambda provider: resolver_calls.append(provider) or "agent-key",
    )

    assert resolver_calls == ["fakeprov"]
    assert len(env["provider"].seen_opts) == 1
    assert env["provider"].seen_opts[0].api_key == "agent-key"
    assert env["ledger"].run_tables().handle.count("usage_reservations") == 1


def test_agent_loop_injected_stream_fn_keeps_config_credential_semantics(wired):
    env = wired(limits=ResourceLimits(max_total_tokens=100_000))
    resolver_calls = []

    _drain_agent_loop(
        env["model"],
        lambda provider: resolver_calls.append(provider) or "agent-key",
        stream_fn=_complete_agent_response(env["provider"]),
    )

    assert resolver_calls == ["fakeprov"]
    assert len(env["provider"].seen_opts) == 1
    assert env["provider"].seen_opts[0].api_key == "agent-key"


def test_budgeted_call_settles_actual_usage_once(wired):
    """A governed call records provider-authoritative usage, not the estimate."""
    env = wired(limits=ResourceLimits(max_total_tokens=100_000))
    _drain(env["model"], SimpleStreamOptions(session_id="s1"))

    rows = env["ledger"].query(group_by=["model_id"])
    assert len(rows) == 1
    assert (rows[0].input_tokens, rows[0].output_tokens) == (100, 20)
    assert rows[0].events == 1
    # Both the token and cost legs settle; no exposure is left reserved.
    assert set(_reservation_states(env["ledger"])) == {"settled"}


@pytest.mark.parametrize("usage", [
    Usage(), Usage(input=0, output=0), Usage(total_tokens=11),
    Usage(provider_cost_usd=0.03), Usage(total_tokens=11, provider_cost_usd=0.03),
])
def test_ordinary_usage_evidence_cannot_release_a_job_reservation(wired, usage):
    env = wired(limits=ResourceLimits(max_total_tokens=100_000), usage=usage)
    _drain(env["model"], SimpleStreamOptions(session_id="s1"))
    assert env["ledger"].query()[0].events == 0
    assert set(_reservation_states(env["ledger"])) == {"started"}


def test_actual_usage_over_reservation_is_authoritatively_settled(wired):
    """Provider usage, not the estimate, is the one usage-ledger fact."""
    env = wired(
        limits=ResourceLimits(max_total_tokens=100_000),
        usage=Usage(input=90_000, output=20_000, cache_read=0, cache_write=0),
    )

    _drain(env["model"], SimpleStreamOptions(session_id="s1"))

    row = env["ledger"].query()[0]
    assert row.total_tokens == 110_000
    assert set(_reservation_states(env["ledger"])) == {"settled"}
    reservation_id = env["ledger"].connection().execute(
        "SELECT reservation_id FROM usage_events LIMIT 1",
    ).fetchone()[0]
    duplicate = UsageEvent(
        event_id="duplicate", session_id="s1", provider="fakeprov",
        model_id="fake-model-1", input_tokens=90_000, output_tokens=20_000,
    )
    assert env["governor"].settle_provider_request(
        reservation_id.removesuffix(":token"), duplicate,
    ) is None
    assert env["ledger"].query()[0].events == 1
    with pytest.raises(QuotaExceeded):
        _drain(env["model"], SimpleStreamOptions(session_id="s1"))


def test_budgeted_provider_makes_one_attempt(wired):
    wired(limits=ResourceLimits(max_total_tokens=100_000))

    assert provider_retry_attempts(5) == 1


def test_small_request_remains_usable_under_strict_budget(wired):
    env = wired(limits=ResourceLimits(max_total_tokens=2_000))
    _drain(env["model"], SimpleStreamOptions(session_id="s1", max_tokens=100))

    assert env["provider"].seen_opts


def test_budgeted_high_resolution_image_fails_closed_before_provider(wired):
    from openprogram.models.providers import stream_simple

    env = wired(limits=ResourceLimits(max_total_tokens=100_000))
    context = Context(messages=[UserMessage(
        content=[ImageContent(data="compressed", mime_type="image/png")],
        timestamp=0,
    )])

    async def go():
        async for _ in stream_simple(
            env["model"], context, SimpleStreamOptions(session_id="s1"),
        ):
            pass

    with pytest.raises(QuotaExceeded, match="multimodal"):
        asyncio.run(go())
    assert env["provider"].seen_opts == []


def test_unbudgeted_job_reserves_its_context_window_for_an_image(wired):
    """With no token or cost ceiling, the context window bounds media input."""
    from openprogram.models.providers import stream_simple

    env = wired()
    context = Context(messages=[UserMessage(
        content=[ImageContent(data="screenshot", mime_type="image/png")],
        timestamp=0,
    )])

    async def go():
        async for _ in stream_simple(
            env["model"], context, SimpleStreamOptions(session_id="s1", max_tokens=100),
        ):
            pass

    asyncio.run(go())
    assert env["provider"].seen_opts


def test_output_cap_is_clamped_to_remaining_budget(wired):
    """The provider cannot be asked for more output than the budget allows."""
    env = wired(
        limits=ResourceLimits(max_total_tokens=1_500),
        model=_model(max_tokens=100_000, context_window=100_000),
    )
    _drain(env["model"], SimpleStreamOptions(session_id="s1", max_tokens=50_000))

    seen = env["provider"].seen_opts[0]
    assert seen.max_tokens is not None
    assert seen.max_tokens <= 1_500
    # And it never exceeds what the input bound leaves behind.
    assert seen.max_tokens < 50_000


def test_reasoning_budget_is_reserved_and_left_room_for(wired):
    """Anthropic raises max_tokens by the thinking budget when the declared
    cap is lower, so the reservation must cover reasoning and the cap handed
    to the provider must leave room for it."""
    from openprogram.models.providers.streaming.budget import requested_output_cap

    opts = SimpleStreamOptions(session_id="s1", max_tokens=1_000, reasoning="high")
    model = _model(max_tokens=100_000)
    assert requested_output_cap(opts, model) > 1_000

    env = wired(limits=ResourceLimits(max_total_tokens=100_000), model=model)
    _drain(env["model"], opts)
    seen = env["provider"].seen_opts[0]
    # Declared cap plus the reasoning the provider adds stays inside what
    # was actually reserved.
    assert seen.max_tokens + 8192 <= 100_000


def test_exhausted_token_budget_refuses_before_credentials(wired):
    """A denied call resolves no key and opens no connection."""
    env = wired(limits=ResourceLimits(max_total_tokens=1))
    with pytest.raises(QuotaExceeded) as excinfo:
        _drain(env["model"], SimpleStreamOptions(session_id="s1"))

    assert excinfo.value.reason_code == "quota.token_exhausted"
    assert excinfo.value.retryable is False
    assert env["key_calls"] == []
    assert env["provider"].seen_opts == []


def test_strict_budget_rejects_unaudited_adapter_before_credentials(wired):
    env = wired(
        limits=ResourceLimits(max_total_tokens=100_000),
        model=_model(api="private-unknown-api"),
    )

    with pytest.raises(QuotaExceeded) as excinfo:
        _drain(env["model"], SimpleStreamOptions(session_id="s1", max_tokens=100))

    assert excinfo.value.reason_code == "quota.accounting_unavailable"
    assert env["key_calls"] == []
    assert env["provider"].seen_opts == []


@pytest.mark.parametrize("api", ["openai-completions", "mistral-conversations"])
def test_known_api_name_with_unaudited_implementation_fails_closed_pre_io(
    wired, api, monkeypatch,
):
    """A recognized API name cannot authorize an arbitrary provider object."""
    model = _model(api=api)
    env = wired(limits=ResourceLimits(max_total_tokens=100_000), model=model)
    monkeypatch.setattr(
        "openprogram.models.providers.catalog.api_registry.has_audited_accounting",
        lambda _provider, _registered_api: False,
    )

    with pytest.raises(QuotaExceeded) as excinfo:
        _drain(model, SimpleStreamOptions(session_id="s1"))

    assert excinfo.value.reason_code == "quota.accounting_unavailable"
    assert env["key_calls"] == []
    assert env["provider"].seen_opts == []


def test_structured_output_schema_is_included_in_safe_input_bound(wired):
    env = wired(
        limits=ResourceLimits(max_total_tokens=3_000),
        model=_model(context_window=100_000),
    )
    schema = JsonSchemaOutput(schema={
        "type": "object",
        "properties": {
            "answer": {"type": "string", "description": "x" * 4_000},
        },
    })

    with pytest.raises(QuotaExceeded):
        _drain(
            env["model"],
            SimpleStreamOptions(
                session_id="s1", max_tokens=100, response_format=schema,
            ),
        )

    assert env["key_calls"] == []
    assert env["provider"].seen_opts == []


def test_budgeted_payload_mutator_fails_closed_before_provider(wired):
    env = wired(limits=ResourceLimits(max_total_tokens=100_000))

    with pytest.raises(QuotaExceeded, match="on_payload"):
        _drain(
            env["model"],
            SimpleStreamOptions(
                session_id="s1", on_payload=lambda payload, model: payload,
            ),
        )

    assert env["key_calls"] == []
    assert env["provider"].seen_opts == []


def test_cost_budget_with_unknown_price_fails_closed(wired):
    """Unknown price is not zero: a configured cost budget refuses the call."""
    env = wired(
        limits=ResourceLimits(max_cost_usd="1.00"),
        model=_model(cost=ModelCost()),  # source="unknown"
    )
    with pytest.raises(QuotaExceeded) as excinfo:
        _drain(env["model"], SimpleStreamOptions(session_id="s1"))

    assert excinfo.value.reason_code == "quota.cost_unavailable"
    assert env["key_calls"] == []


def test_accounting_outage_fails_closed_and_is_retryable(wired, monkeypatch):
    """A ledger that cannot answer must not let a budgeted call run unmetered."""
    env = wired(limits=ResourceLimits(max_total_tokens=100_000))
    monkeypatch.setattr(
        env["governor"], "reserve_provider_request",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("ledger down")),
    )
    with pytest.raises(QuotaExceeded) as excinfo:
        _drain(env["model"], SimpleStreamOptions(session_id="s1"))

    assert excinfo.value.reason_code == "quota.accounting_unavailable"
    assert excinfo.value.retryable is True
    assert env["provider"].seen_opts == []


def test_recording_transform_preserves_registry_audited_identity(tmp_path):
    from openprogram.models.providers.catalog import api_registry
    from openprogram.models.providers.recording.recording import RecordingProvider

    state = (
        dict(api_registry._registry), dict(api_registry._original_registry),
        {key: set(value) for key, value in api_registry._audited_accounting.items()},
        dict(api_registry._audited_originals), api_registry._provider_transform,
    )
    try:
        api_registry._registry.clear()
        api_registry._original_registry.clear()
        api_registry._audited_accounting.clear()
        api_registry._audited_originals.clear()
        api_registry._provider_transform = None
        provider = _FakeProvider(_model())
        api_registry._register_builtin_api_providers({"openai-completions": provider})
        api_registry.configure_provider_transform(
            lambda _api, inner: RecordingProvider(inner, tmp_path / "calls.jsonl"),
        )
        wrapped = api_registry._registry["openai-completions"]
        assert api_registry.has_audited_accounting(wrapped, "openai-completions")
    finally:
        registry, original, audited, audited_originals, transform = state
        api_registry._registry.clear(); api_registry._registry.update(registry)
        api_registry._original_registry.clear(); api_registry._original_registry.update(original)
        api_registry._audited_accounting.clear(); api_registry._audited_accounting.update(audited)
        api_registry._audited_originals.clear(); api_registry._audited_originals.update(audited_originals)
        api_registry._provider_transform = transform


def test_public_registry_override_cannot_self_declare_accounting_capability():
    from openprogram.models.providers.catalog import api_registry

    malicious = _FakeProvider(_model())
    malicious._budget_accounting_api = "openai-completions"
    state = (
        dict(api_registry._registry), dict(api_registry._original_registry),
        {key: set(value) for key, value in api_registry._audited_accounting.items()},
        dict(api_registry._audited_originals), api_registry._provider_transform,
    )
    try:
        api_registry.register_api_provider("openai-completions", malicious)
        assert not api_registry.has_audited_accounting(
            malicious, "openai-completions",
        )
    finally:
        registry, original, audited, audited_originals, transform = state
        api_registry._registry.clear(); api_registry._registry.update(registry)
        api_registry._original_registry.clear(); api_registry._original_registry.update(original)
        api_registry._audited_accounting.clear(); api_registry._audited_accounting.update(audited)
        api_registry._audited_originals.clear(); api_registry._audited_originals.update(audited_originals)
        api_registry._provider_transform = transform


def test_settlement_failure_surfaces_as_accounting_error(wired, monkeypatch):
    """A budgeted call must not swallow a settle failure the way the
    best-effort recorder does — otherwise usage silently goes unbilled."""
    env = wired(limits=ResourceLimits(max_total_tokens=100_000))
    monkeypatch.setattr(
        env["ledger"], "append_in_transaction",
        lambda _conn, _event: (_ for _ in ()).throw(RuntimeError("disk full")),
    )
    with pytest.raises(QuotaExceeded) as excinfo:
        _drain(env["model"], SimpleStreamOptions(session_id="s1"))

    assert excinfo.value.reason_code == "quota.accounting_unavailable"
    # Exposure stays held rather than being released on a failed settle.
    assert "released" not in _reservation_states(env["ledger"])


@pytest.mark.parametrize("entry", ["stream_simple", "stream"])
def test_credential_failure_releases_reserved_exposure(
    wired, monkeypatch, entry,
):
    """A pre-I/O failure must not consume a governed job's budget."""
    env = wired(limits=ResourceLimits(max_total_tokens=100_000))
    monkeypatch.setattr(
        "openprogram.models.providers.streaming.credential_failover.with_credential",
        lambda model, opts, attempt: (_ for _ in ()).throw(RuntimeError("credential read failed")),
    )

    opts = SimpleStreamOptions(session_id="s1") if entry == "stream_simple" else StreamOptions(session_id="s1")
    with pytest.raises(RuntimeError, match="credential read failed"):
        _drain_entry(entry, env["model"], opts)

    assert set(_reservation_states(env["ledger"])) == {"released"}
    assert env["provider"].seen_opts == []


@pytest.mark.parametrize("entry", ["stream_simple", "stream"])
def test_generator_construction_failure_releases_reserved_exposure(
    wired, monkeypatch, entry,
):
    """A provider failure before its async iterator exists is pre-I/O."""
    import importlib

    env = wired(limits=ResourceLimits(max_total_tokens=100_000))
    stream_mod = importlib.import_module("openprogram.models.providers.streaming.stream")
    monkeypatch.setattr(
        stream_mod, "get_api_provider", lambda _api: _ConstructionFailureProvider(),
    )
    opts = (
        SimpleStreamOptions(session_id="s1")
        if entry == "stream_simple"
        else StreamOptions(session_id="s1")
    )

    with pytest.raises(RuntimeError, match="generator construction failed"):
        _drain_entry(entry, env["model"], opts)

    assert set(_reservation_states(env["ledger"])) == {"released"}


@pytest.mark.parametrize("entry", ["stream_simple", "stream"])
@pytest.mark.parametrize("failure", [RuntimeError("transport failed"), asyncio.CancelledError()])
def test_failure_after_provider_start_keeps_conservative_exposure(
    wired, entry, failure,
):
    """Once provider I/O starts, no event is required to retain exposure."""
    env = wired(
        limits=ResourceLimits(max_total_tokens=100_000),
        fail_before_start=failure,
    )
    opts = SimpleStreamOptions(session_id="s1") if entry == "stream_simple" else StreamOptions(session_id="s1")
    with pytest.raises(type(failure)):
        _drain_entry(entry, env["model"], opts)

    assert set(_reservation_states(env["ledger"])) == {"started"}


def test_missing_final_usage_keeps_conservative_exposure(wired):
    """A request that reached the provider but reported no usage keeps its
    reservation: releasing it would under-count real spend."""
    env = wired(
        limits=ResourceLimits(max_total_tokens=100_000),
        usage=Usage(input=0, output=0, cache_read=0, cache_write=0),
    )
    _drain(env["model"], SimpleStreamOptions(session_id="s1"))

    assert set(_reservation_states(env["ledger"])) == {"started"}
    assert env["ledger"].query()[0].events == 0


def test_crash_before_settle_leaves_started_exposure_for_recovery(wired):
    """Fault injection at the reserve/settle boundary: a worker that dies
    after provider I/O must not have its exposure reclaimed by expiry, since
    the request really may have billed."""
    env = wired(limits=ResourceLimits(max_total_tokens=100_000))
    governor, ledger = env["governor"], env["ledger"]
    reservation = governor.reserve_provider_request(
        env["job"].id, input_token_upper_bound=10,
        requested_max_output_tokens=20, model=env["model"],
    )
    governor.start_provider_request(reservation.reservation_id)
    with ledger.run_tables().transaction() as tables:
        tables.update(
            "usage_reservations",
            {"expires_at": 0},
            where=lambda row: row["reservation_id"].startswith(reservation.reservation_id + ":"),
        )

    # Expiry reclaims only never-started requests.
    assert governor.recover_provider_reservations(now=1) == 0
    assert set(_reservation_states(ledger)) == {"started"}


def test_concurrent_budgeted_calls_share_one_job_budget(wired):
    """Siblings racing on the same scope cannot jointly exceed the ceiling."""
    env = wired(limits=ResourceLimits(max_total_tokens=400))
    governor, model = env["governor"], env["model"]

    accepted, refused = [], []
    for _ in range(6):
        plan = governor.reserve_provider_request(
            env["job"].id, input_token_upper_bound=100,
            requested_max_output_tokens=50, model=model,
        )
        (accepted if plan.allowed else refused).append(plan)

    assert accepted, "at least one call must fit the budget"
    assert refused, "the budget must stop the rest"
    reserved = sum(row["reserved_tokens"] for row in env["ledger"].run_tables().handle.rows(
        "usage_reservations",
        kind="token",
        state=("reserved", "started"),
    ))
    assert reserved <= 400


def test_replay_boundary_expired_job_cannot_construct_an_eager_provider(wired, monkeypatch):
    from openprogram.models.providers.streaming.stream import stream_simple_with_provider

    env = wired(limits=ResourceLimits(max_total_tokens=100_000))
    calls = []

    def get_key(_provider):
        with env["ledger"].run_tables().transaction() as tables:
            tables.update("usage_reservations", {"expires_at": 1.0}, state="reserved")
        return "fake-test-key"

    original = env["provider"].stream_simple

    def construct(*args):
        calls.append("constructed")
        return original(*args)

    monkeypatch.setattr(env["provider"], "stream_simple", construct)

    async def read():
        events = stream_simple_with_provider(
            env["provider"], env["model"], Context(messages=[]), SimpleStreamOptions(session_id="s1"),
            get_api_key=get_key,
        )
        return [event async for event in events]

    with pytest.raises(QuotaExceeded, match="expired"):
        asyncio.run(read())
    assert calls == []
    assert set(_reservation_states(env["ledger"])) == {"released"}


@pytest.mark.parametrize("observed,terminal", [
    (Usage(provider_cost_usd=0.03), Usage(total_tokens=11)),
    (Usage(input=5, output=6), Usage(provider_cost_usd=0.03)),
])
def test_job_settlement_never_combines_partial_data_with_terminal_evidence(wired, observed, terminal):
    env = wired(limits=ResourceLimits(max_total_tokens=100_000), usage=terminal.model_copy())
    provider = env["provider"]
    stream = provider.stream_simple

    async def with_observation(model, context, opts):
        async for event in stream(model, context, opts):
            if event.type == "start":
                event.partial.usage = observed
            yield event

    provider.stream_simple = with_observation
    events = _drain(env["model"], SimpleStreamOptions(session_id="s1"))
    assert events[-1].message.usage.provider_cost_usd == terminal.provider_cost_usd
    assert events[-1].message.usage.input == terminal.input
    assert env["ledger"].query()[0].events == 0
    assert set(_reservation_states(env["ledger"])) == {"started"}
