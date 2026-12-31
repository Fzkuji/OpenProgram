"""An external handoff makes complete host accounting unavailable for its Job."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
import threading
from types import SimpleNamespace

import pytest

from openprogram.models.providers.failures.errors import LLMError
from openprogram.models.providers.streaming.budget import QuotaExceeded
from openprogram.runtime.harnesses import engine_for
from openprogram.runtime.jobs.agent_result import subtree_usage, usage_of
from openprogram.runtime.jobs.resource_governance import ResourceLimits, build_job_resource_view, resolve_resource_limits
from openprogram.runtime.jobs.runner import JobRunner
from openprogram.runtime.jobs.runner.shared import _current_job_governance
from openprogram.state.subagent_envelope import SubagentBudgetEnvelope, SubagentEnvelopeTracker, bind_subagent_envelope

from tests.component.agent.async_job_support import store_fixture as store_fixture
from tests.component.agent.jobs.test_async_job_limits import _await_canonical_terminal
from tests.component.agent.test_goal_request_budget import (
    bound, bounded_model, consume, runtime as runtime, transport as transport,
)

from ..test_resource_governance._support import _worker_lock_is_held as _worker_lock_is_held
from ..test_resource_governance.test_shared_budgets import _actual, _admit, _governor, _reload, _reserve
from .test_harness_capabilities import ENGINES, _request, _run, dispatched as dispatched


@contextmanager
def _claimed(governor, job, provider="codex-harness"):
    claim = governor.claim_next(only_job_id=job.id, owner_instance_id="worker")
    assert claim is not None
    runner = SimpleNamespace(
        _governor=governor, _lock=threading.Lock(), _jobs={job.id: {"lease_generation": claim.lease_generation}},
    )
    request = _request(provider, source="agent_spawn", advance_head=False)
    request.session_id = job.parent_session_id
    token = _current_job_governance.set(JobRunner._governance_context(runner, job))
    try:
        yield request
    finally:
        _current_job_governance.reset(token)


def _release(governor, job):
    return governor.release_job(
        job.id, "paused", owner_instance_id="worker", lease_generation=_current_job_governance.get().lease_generation,
    )


def _view(governor, job):
    return build_job_resource_view(
        job, ledger=governor.ledger, resolved=resolve_resource_limits(ResourceLimits()),
    ).budget


@pytest.mark.parametrize("provider", ENGINES)
def test_job_with_no_provider_events_changes_from_zero_to_unknown_at_dispatch(tmp_path, dispatched, provider):
    governor = _governor(tmp_path, {})
    job = _admit(governor, "helper", "A")
    with _claimed(governor, job, provider) as request:
        stop = threading.Event()
        stop.set()
        assert _run(request, cancel_event=stop)[1]["cancellation"] == "not_started"
        before = _view(governor, job)
        assert before["tokens"]["actual"] == 0 and before["cost_usd"]["known"] is True
        assert subtree_usage([job], governor.ledger) == {"tokens": 0, "cost_usd": "0.000000"}
        assert not dispatched
        for _ in range(2):
            _run(request)
            assert governor.ledger.job_resource_usage(job.id)["events"] == 0
            view = _view(governor, job)
            assert view["tokens"]["actual"] is None
            cost = view["cost_usd"]
            assert cost["known"] is False and cost["actual"] is None and cost["unknown_events"] == 1
        assert _release(governor, job)
    assert len(dispatched) == 2
    _reload(governor)
    assert _view(governor, job)["cost_usd"]["known"] is False
    usage = usage_of(job, ledger=governor.ledger)
    assert usage["tokens"] is None and usage["cost_usd"] is None


@pytest.mark.parametrize("reply", ["complete", "partial", "lost"])
def test_external_work_cannot_be_priced_from_the_hosts_own_requests(tmp_path, monkeypatch, reply):
    governor = _governor(tmp_path, {})
    job = _admit(governor, "helper", "A")
    provider = "claude-code-harness"

    def transport(**kwargs):
        if reply == "lost":
            raise ConnectionResetError("reply lost")
        receipt = {"input_tokens": 4, "output_tokens": 2, "tokens_known": True}
        if reply == "complete":
            receipt.update(cost_known=True, cost_usd=0.01)
        return "answer", receipt, []

    monkeypatch.setattr(engine_for(provider), "run_turn", transport)
    with _claimed(governor, job, provider) as request:
        reservation = _reserve(governor, job)
        governor.start_provider_request(reservation.reservation_id)
        governor.settle_provider_request(reservation.reservation_id, _actual("paid", "A"))
        assert subtree_usage([job], governor.ledger) == {"tokens": 6, "cost_usd": "0.000006"}
        assert _view(governor, job)["cost_usd"]["known"] is True
        if reply == "lost":
            with pytest.raises(ConnectionResetError):
                _run(request)
        else:
            _, usage, _ = _run(request)
            assert usage["tokens_known"] and usage["cost_known"] == (reply == "complete")
            if reply == "complete":
                assert usage["cost_usd"] == 0.01
        assert governor.ledger.job_resource_usage(job.id)["events"] == 1
        assert _view(governor, job)["cost_usd"]["actual"] is None
        assert subtree_usage([job], governor.ledger)["tokens"] is None


def test_a_cost_limit_never_keeps_an_outside_agent_from_running(tmp_path, dispatched):
    """What an outside agent spends is unknown, and an unknown cost blocks nothing."""
    settings = {"A": ResourceLimits(max_cost_usd="0.04")}
    governor = _governor(tmp_path, settings)
    parent = _admit(governor, "parent", "A")
    helper = _admit(governor, "helper", "B", parent=parent.id)
    with _claimed(governor, helper) as request:
        assert _run(request)[0] == "answer"
        assert _release(governor, helper)
    assert len(dispatched) == 1
    _reload(governor)
    sibling = _admit(governor, "peer", "A")
    assert _reserve(governor, sibling).allowed
    assert _view(governor, sibling)["shared_remaining"]["cost_unknown_events"] == 1


@pytest.mark.parametrize("limit, value", [("max_total_tokens", 400)])
def test_new_limit_on_ancestor_after_claim_cannot_be_bypassed(tmp_path, dispatched, limit, value):
    settings = {}
    governor = _governor(tmp_path, settings)
    parent = _admit(governor, "parent", "A")
    child = _admit(governor, "child", "B", parent=parent.id)
    with _claimed(governor, child) as request:
        settings["A"] = ResourceLimits(**{limit: value})
        with pytest.raises(LLMError, match=limit):
            _run(request)
    assert not dispatched and _view(governor, child)["cost_usd"]["known"] is True


@pytest.mark.parametrize("fence", ["stopped", "new_lease"])
def test_old_or_stopped_driver_cannot_start_an_external_request(tmp_path, dispatched, fence):
    governor = _governor(tmp_path, {})
    job = _admit(governor, "job", "A")
    with _claimed(governor, job) as request:
        if fence == "stopped":
            governor.request_stop(job.id, "cancel.requested")
        else:
            assert _release(governor, job)
            assert governor.queue_resume(job.id, admission_id=job.admission_id, command_id="resume")
            assert governor.claim_next(owner_instance_id="replacement")
        with pytest.raises(LLMError, match="Job"):
            _run(request)
    assert not dispatched and _view(governor, job)["cost_usd"]["known"] is True


def test_later_limit_cannot_treat_unmetered_work_as_zero_across_sessions(tmp_path, dispatched):
    limit, value, reason = "max_total_tokens", 400, "quota.accounting_unavailable"
    settings = {}
    governor = _governor(tmp_path, settings)
    parent = _admit(governor, "root", "A")
    helper = _admit(governor, "helper", "B", parent=parent.id)
    with _claimed(governor, helper) as request:
        _run(request)
        assert _release(governor, helper)
    assert len(dispatched) == 1
    _reload(governor)
    for owner in ("A", "B"):
        settings[owner] = ResourceLimits(**{limit: value})
        sibling = _admit(governor, "peer-" + owner, owner)
        assert _reserve(governor, sibling).reason_code == reason
        remaining = _view(governor, sibling)["shared_remaining"]
        assert remaining["tokens"] is None and remaining["cost_usd"] is None
        assert remaining["cost_unknown_events"] == 1
        assert governor.reserve_tokens(sibling.id, 1).reason_code == reason
        summary = governor.admit_job(sibling, persist=lambda _: None).usage
        assert summary["tokens"]["actual"] is None and summary["cost_usd"]["known"] is False
    assert subtree_usage([parent, helper], governor.ledger)["cost_usd"] is None
    other = _admit(governor, "unrelated", "C")
    settings["C"] = ResourceLimits(**{limit: value})
    assert _reserve(governor, other).allowed


@pytest.mark.parametrize("limits", [
    {"max_turns": 1}, {"max_tool_calls": 2}, {"read_only": True}, {"allowed_tools": ()},
    {"denied_tools": ("write",)}, {"max_wall_seconds": 70},
])
@pytest.mark.parametrize("durable", [False, True])
def test_external_dispatch_requires_enforceable_subagent_constraints(tmp_path, dispatched, limits, durable):
    tracker = SubagentEnvelopeTracker(SubagentBudgetEnvelope(**limits))
    if durable:
        governor = _governor(tmp_path, {})
        with bind_subagent_envelope(tracker):
            parent = _admit(governor, "parent", "A")
        child = _admit(governor, "child", "B", parent=parent.id)
        _reload(governor)
        with _claimed(governor, child) as request, pytest.raises(LLMError, match=next(iter(limits))):
            _run(request)
        assert _view(governor, child)["cost_usd"]["known"] is True
    else:
        with bind_subagent_envelope(tracker), pytest.raises(LLMError, match=next(iter(limits))):
            _run(_request("codex-harness"))
    assert not dispatched


def test_unrestricted_subagent_context_still_allows_external_work(tmp_path, dispatched):
    governor = _governor(tmp_path, {})
    with bind_subagent_envelope(SubagentEnvelopeTracker(SubagentBudgetEnvelope())):
        job = _admit(governor, "helper", "A")
        with _claimed(governor, job) as request:
            assert _run(request)[0] == "answer"
    assert len(dispatched) == 1


def test_later_goal_token_limit_needs_the_entire_usage_history(runtime, dispatched, transport):
    limit, value, reason = "max_tokens", 400, "quota.accounting_unavailable"
    goals, chat, _, goal = runtime
    provider, calls, _ = transport
    with bound(chat, goal):
        request = _request("codex-harness")
        request.session_id = "goal-usage"
        _run(request)
        saved = goals.load_goal(request.session_id)
        assert saved["external_usage_unavailable"] and len(dispatched) == 1
        saved["budget"][limit] = value
        goals.save_goal(request.session_id, saved)
        with pytest.raises(QuotaExceeded, match=reason):
            asyncio.run(consume(provider, bounded_model()))
    assert not calls


@pytest.mark.parametrize("refusal", ["goal", "job"])
def test_refused_dispatch_leaves_no_unknown_work_on_either_owner(runtime, tmp_path, dispatched, refusal):
    goals, chat, _, goal = runtime
    governor = _governor(tmp_path, {})
    job = _admit(governor, "helper", "goal-usage")
    with _claimed(governor, job) as request, bound(chat, goal):
        if refusal == "goal":
            goal["budget"]["max_tokens"] = 400
            goals.save_goal("goal-usage", goal)
        else:
            governor.request_stop(job.id, "cancel.requested")
        with pytest.raises(LLMError):
            _run(request)
    assert not dispatched and not goals.load_goal("goal-usage").get("external_usage_unavailable")
    assert _view(governor, job)["cost_usd"]["known"] is True


def test_unbound_caller_cannot_mark_a_claimed_job_as_dispatched(tmp_path):
    governor = _governor(tmp_path, {})
    job = _admit(governor, "helper", "A")
    assert governor.claim_next(owner_instance_id="worker")
    assert governor.start_external_turn(job.id, stopped=lambda: False) is not None
    assert _view(governor, job)["cost_usd"]["known"] is True


@pytest.mark.parametrize("outcome", ["stop", "unavailable"])
def test_limit_read_can_abort_dispatch_before_either_owner_is_marked(runtime, dispatched, tmp_path, monkeypatch, outcome):
    goals, chat, _, goal = runtime
    governor = _governor(tmp_path, {})
    job = _admit(governor, "helper", "goal-usage")
    stop = threading.Event()

    def read(_session_id):
        if outcome == "unavailable":
            raise OSError("cannot read current limits")
        stop.set()
        return resolve_resource_limits(ResourceLimits())

    with _claimed(governor, job) as request, bound(chat, goal):
        monkeypatch.setattr(governor, "_session_limit_resolver", read)
        if outcome == "stop":
            assert _run(request, cancel_event=stop)[1]["cancellation"] == "not_started"
        else:
            with pytest.raises(LLMError, match="Job accounting"):
                _run(request)
    assert not dispatched and not goals.load_goal("goal-usage").get("external_usage_unavailable")
    assert _view(governor, job)["cost_usd"]["known"] is True


@pytest.mark.parametrize("limited", [False, True])
def test_runner_propagates_the_bound_lease_into_the_canonical_job_result(
    store_fixture, dispatched, monkeypatch, tmp_path, limited,
):
    from openprogram.runtime.conversation.peer_agents.sub_agent_run import AgentTurnResult

    refusals = []

    def process(request, *, cancel_event):
        # Substitute message preparation and persistence, keeping production
        # Job activation, provider selection, dispatch and resource projection.
        request.user_msg_id = "helper-user"
        assert request.model_override == "codex-harness/probe"
        assert _current_job_governance.get() is not None
        try:
            text, _, _ = _run(request, cancel_event=cancel_event)
        except LLMError as error:
            refusals.append(error.message)
            return AgentTurnResult(head_id=None, final_text="", failed=True, error=error.message)
        return AgentTurnResult(head_id=None, final_text=text, failed=False, error=None)

    monkeypatch.setattr("openprogram.runtime.conversation.turn_runtime.process_user_turn", process)
    monkeypatch.setattr("openprogram.runtime.jobs.runner.shared._broadcast", lambda *a, **k: None)
    settings = {"p1": ResourceLimits(max_total_tokens=100)} if limited else {}
    runner = JobRunner(max_workers=1, governor=_governor(tmp_path, settings))
    try:
        job_id = runner.spawn_job(
            session_id="p1", prompt="hello", agent_id="main", model_override="codex-harness/probe",
        )
        finished = _await_canonical_terminal(runner, job_id)
        assert finished.status.value == ("failed" if limited else "completed")
        assert len(dispatched) == (0 if limited else 1)
        if limited:
            assert len(refusals) == 1 and "max_total_tokens" in refusals[0]
        usage = runner.get_job_resource_view(job_id).resource["usage"]
        assert usage["tokens"]["actual"] == (0 if limited else None)
        assert usage["cost_usd"]["known"] is limited
    finally:
        runner.shutdown()


def test_branch_cost_retains_unknown_after_a_metered_sibling_finishes(tmp_path, dispatched, monkeypatch):
    from collections import OrderedDict

    from openprogram.runtime.jobs import agent_status
    from openprogram.runtime.jobs.runner import shared
    from openprogram.runtime.jobs.types import JobStatus

    governor = _governor(tmp_path, {})
    helper = _admit(governor, "external", "A")
    empty = _admit(governor, "empty", "A")
    with _claimed(governor, helper) as request:
        _run(request)
        assert _release(governor, helper)
    assert len(dispatched) == 1
    assert governor.release_job(empty.id)
    monkeypatch.setattr(shared, "_runner", SimpleNamespace(_governor=governor))
    monkeypatch.setattr(agent_status, "_settled", OrderedDict())
    roster = agent_status.RosterFacts()
    for job in (helper, empty):
        job.status = JobStatus.COMPLETED
        job.completed_at = 1.0
    assert roster.cost_of([empty]) == "0.000000"
    assert roster.cost_of([helper, empty]) is None
    monkeypatch.setattr(governor.ledger, "job_resource_usage", lambda _: pytest.fail("terminal usage re-read"))
    assert roster.cost_of([helper, empty]) is None


@pytest.mark.parametrize("limit,value", [
    ("max_runtime_seconds", 100), ("idle_timeout_seconds", 100), ("max_total_tokens", 100),
])
def test_new_job_uses_current_session_limits_after_an_earlier_job_was_released(tmp_path, dispatched, limit, value):
    settings = {"A": ResourceLimits(**{limit: value})}
    governor = _governor(tmp_path, settings)
    earlier = _admit(governor, "earlier", "A")
    with _claimed(governor, earlier) as request:
        with pytest.raises(LLMError, match=limit):
            _run(request)
        assert _release(governor, earlier)
    settings.clear()
    later = _admit(governor, "later", "A")
    with _claimed(governor, later) as request:
        assert all(value is None for _, value in _current_job_governance.get().effective_limits)
        assert _run(request)[0] == "answer"
    assert len(dispatched) == 1


@pytest.mark.parametrize("limit", ["max_runtime_seconds", "idle_timeout_seconds"])
def test_removing_a_session_timeout_preserves_the_existing_parent_jobs_timeout(tmp_path, dispatched, limit):
    settings = {"A": ResourceLimits(**{limit: 100})}
    governor = _governor(tmp_path, settings)
    parent = _admit(governor, "parent", "A")
    settings.clear()
    child = _admit(governor, "child", "B", parent=parent.id)
    with _claimed(governor, child) as request:
        assert dict(_current_job_governance.get().effective_limits)[limit] == 100
        with pytest.raises(LLMError, match=limit):
            _run(request)
    assert not dispatched


@pytest.mark.parametrize("initially_limited", [True, False])
def test_external_child_uses_current_ancestor_session_limit_at_dispatch(tmp_path, dispatched, initially_limited):
    limit, value = "max_total_tokens", 100
    limits = ResourceLimits(**{limit: value})
    settings = {"A": limits} if initially_limited else {}
    governor = _governor(tmp_path, settings)
    parent = _admit(governor, "parent", "A")
    settings["A"] = ResourceLimits() if initially_limited else limits
    child = _admit(governor, "child", "B", parent=parent.id)
    with _claimed(governor, child) as request:
        # The other session's old limit is still in the claim snapshot.
        key = limit
        captured = dict(_current_job_governance.get().effective_limits)
        assert (captured[key] is not None) is initially_limited
        if initially_limited:
            assert _run(request)[0] == "answer"
        else:
            with pytest.raises(LLMError, match=limit):
                _run(request)
        assert (governor.canonical_limits(child.id)[key] is None) is initially_limited
    assert len(dispatched) == int(initially_limited)


@pytest.mark.parametrize("owner", ["parent", "child"])
def test_external_child_cannot_spend_a_fixed_job_allowance(tmp_path, dispatched, owner):
    limit, value = "max_total_tokens", 100
    from openprogram.models.usage.ledger import UsageLedger
    from openprogram.runtime.jobs.resource_governance import ResourceGovernor

    governor = ResourceGovernor(
        UsageLedger(tmp_path / "usage.db"),
        limit_resolver=lambda _sid, job: resolve_resource_limits(
            ResourceLimits(), job={limit: value} if job.id == owner else None, scheduler_capacity=4,
        ),
    )
    parent = _admit(governor, "parent", "A")
    child = _admit(governor, "child", "B", parent=parent.id)
    with _claimed(governor, child) as request, pytest.raises(LLMError, match=limit):
        _run(request)
    assert not dispatched and _view(governor, child)["cost_usd"]["known"] is True
