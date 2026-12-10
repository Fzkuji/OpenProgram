"""Unit tests for Wave 8B: ingress TPM enforcement, spend circuit breaker, gateway failover, persistent teams."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from openprogram.interfaces.server.rate_limit import TenantQuotaPolicy, TenantRateLimiter
from openprogram.models.gateway.stream import UpstreamCall
from openprogram.models.providers.streaming.budget import (
    BudgetExhaustedError,
    BudgetedRequest,
    get_spend_circuit_breaker,
    reset_spend_circuit_breaker,
)
from openprogram.runtime.conversation.peer_agents.team_coordinator import (
    TeamCoordinator,
    TeamMember,
)
from openprogram.state.store.project.work_board import ProjectWorkBoard


def test_rate_limiter_acquire_enforces_tpm_quota():
    now = 100.0
    limiter = TenantRateLimiter(
        default_policy=TenantQuotaPolicy(rpm=100, burst=100, max_concurrent=10, tpm=500),
        clock=lambda: now,
    )
    d1 = limiter.acquire("t1")
    assert d1.allowed is True
    limiter.release("t1")

    charge = limiter.consume_tokens("t1", 500)
    assert charge.allowed is True

    # Rolling 60s token usage is at limit -> subsequent acquire() must fail closed with tpm_exceeded!
    d2 = limiter.acquire("t1")
    assert d2.allowed is False
    assert d2.reason == "tpm_exceeded"
    assert d2.retry_after_s >= 1.0

    # Advancing past the 60s window expires prior token usage and re-admits traffic.
    now = 161.0
    d3 = limiter.acquire("t1")
    assert d3.allowed is True
    limiter.release("t1")


def test_spend_circuit_breaker_trips_before_provider_call(monkeypatch):
    reset_spend_circuit_breaker()
    try:
        breaker = get_spend_circuit_breaker()
        breaker.set_caps(global_cap_usd=1.0, tenant_cap_usd=0.6, session_cap_usd=0.4)

        opts = SimpleNamespace(session_id="sess-spend", tenant_id="tenant-a")
        assert BudgetedRequest.begin(SimpleNamespace(api="openai"), None, opts) is None

        breaker.record_spend(0.45, tenant_id="tenant-a", session_id="sess-spend")
        with pytest.raises(BudgetExhaustedError):
            BudgetedRequest.begin(SimpleNamespace(api="openai"), None, opts)

        snap = breaker.snapshot(tenant_id="tenant-a", session_id="sess-spend")
        assert snap["session_spend_usd"] == pytest.approx(0.45)

        # Different session & tenant stays under session/tenant caps and under global cap ($1.0).
        other_opts = SimpleNamespace(session_id="sess-other", tenant_id="tenant-b")
        assert BudgetedRequest.begin(SimpleNamespace(api="openai"), None, other_opts) is None

        # Exceeding global cap trips even fresh tenants.
        breaker.record_spend(0.60, tenant_id="tenant-b", session_id="sess-other")
        fresh_opts = SimpleNamespace(session_id="sess-fresh", tenant_id="tenant-c")
        with pytest.raises(BudgetExhaustedError):
            BudgetedRequest.begin(SimpleNamespace(api="openai"), None, fresh_opts)
    finally:
        reset_spend_circuit_breaker()


def test_gateway_upstream_call_uses_failover_models_when_configured(monkeypatch):
    import openprogram.models.providers as providers_pkg

    attempts: list[str] = []

    def _mock_stream_simple(model, context, options):
        attempts.append(model.id)

        async def _gen():
            if model.id == "primary-model":
                raise RuntimeError("503 upstream overloaded")
            yield SimpleNamespace(type="text_delta", text="recovered-from-fallback")
            yield SimpleNamespace(type="done", message=SimpleNamespace())

        return _gen()

    monkeypatch.setattr(providers_pkg, "stream_simple", _mock_stream_simple)

    primary = SimpleNamespace(provider="openai", id="primary-model")
    fallback = SimpleNamespace(provider="anthropic", id="backup-model")
    opts = SimpleNamespace(fallback_models=[fallback])

    async def _run():
        call = await UpstreamCall._open(primary, {}, opts, harness="test")
        ev_list = [ev async for ev in call.events()]
        await call.close()
        return ev_list

    events = asyncio.run(_run())
    assert attempts == ["primary-model", "backup-model"]
    assert any(getattr(e, "text", None) == "recovered-from-fallback" for e in events)


def test_team_coordinator_persists_members_and_messages_across_restarts(tmp_path):
    db_path = tmp_path / "board.sqlite"
    board1 = ProjectWorkBoard(db_path)
    coord1 = TeamCoordinator("team-alpha", board1)
    coord1.register_member(TeamMember(member_id="coder", role="engineer", skills=("python",), max_concurrent=2))
    coord1.register_member(TeamMember(member_id="reviewer", role="qa", skills=("pytest",), max_concurrent=1))
    m1 = coord1.post_message("coder", "Ready for review", recipient_id="reviewer")
    board1.close()

    # Re-open fresh WorkBoard + TeamCoordinator simulating worker restart!
    board2 = ProjectWorkBoard(db_path)
    try:
        coord2 = TeamCoordinator("team-alpha", board2)
        members = {m.member_id: m for m in coord2.list_members()}
        assert set(members) == {"coder", "reviewer"}
        assert members["coder"].max_concurrent == 2

        inbox = coord2.read_messages(recipient_id="reviewer")
        assert len(inbox) == 1
        assert inbox[0].seq == m1.seq
        assert inbox[0].body == "Ready for review"

        m2 = coord2.post_message("reviewer", "LGTM", recipient_id="coder")
        assert m2.seq > m1.seq
    finally:
        board2.close()
