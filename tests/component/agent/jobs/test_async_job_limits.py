"""Async Job limits component tests."""
from __future__ import annotations

import asyncio
import threading

import pytest

from tests.component.agent.async_job_support import _FakeMonotonic, WORKER_START_TIMEOUT
from tests.component.agent import async_job_support as _async_job_support
from tests.support.waiting import wait_until

# Shared pytest fixtures, bound at module level so pytest collects them here.
fake_worker = _async_job_support.fake_worker
store_fixture = _async_job_support.store_fixture


def _await_canonical_terminal(runner, execution_id, *, timeout=5.0):
    execution = None

    def terminal():
        nonlocal execution
        execution = runner._execution_store.get_execution(execution_id)
        return execution is not None and execution.status.value in {
            "completed", "cancelled", "failed", "interrupted",
        }

    assert wait_until(terminal, timeout=timeout)
    assert execution is not None
    return execution


def test_queued_cancel_does_not_cancel_unrelated_session_runtime(
    store_fixture, fake_worker, monkeypatch, tmp_path,
):
    monkeypatch.setattr(
        'openprogram.runtime.jobs.runner.shared._broadcast', lambda *a, **k: None,
    )
    store_fixture.create_session("p2", "main", title="parent2")
    from openprogram.runtime.jobs.resource_governance import (
        ResourceGovernor, ResourceLimits, resolve_resource_limits,
    )
    from openprogram.runtime.jobs.runner import JobRunner
    from openprogram.models.usage.ledger import UsageLedger

    resolved = resolve_resource_limits(ResourceLimits(), scheduler_capacity=1)
    runner = JobRunner(
        max_workers=1,
        governor=ResourceGovernor(
            UsageLedger(tmp_path / "governance.db"),
            limit_resolver=lambda _sid, _job: resolved,
        ),
    )
    try:
        runner.spawn_job(session_id="p1", prompt="live", agent_id="main")
        queued = runner.spawn_job(
            session_id="p2", prompt="queued", agent_id="main",
        )
        assert fake_worker[3].wait(WORKER_START_TIMEOUT)

        runner.cancel_execution(queued)

        execution = runner._execution_store.get_execution(queued)
        assert execution is not None
        assert execution.status.value == "cancelled"
        assert runner._governor.ledger.run_tables().handle.first("job_admissions", job_id=queued)["state"] == "released"
    finally:
        fake_worker[1].set()
        runner.shutdown()


def test_budget_reason_survives_cancel_intent_persistence_failure(
    store_fixture, fake_worker, monkeypatch, tmp_path,
):
    monkeypatch.setattr(
        'openprogram.runtime.jobs.runner.shared._broadcast', lambda *a, **k: None,
    )
    from openprogram.runtime.jobs import resource_governance
    from openprogram.runtime.jobs.runner import JobRunner
    from openprogram.runtime.jobs.types import JobStatus
    from openprogram.models.usage.ledger import UsageLedger

    clock = _FakeMonotonic()
    resolved = resource_governance.resolve_resource_limits(
        resource_governance.ResourceLimits(max_runtime_seconds=1),
        scheduler_capacity=1,
    )
    runner = JobRunner(
        max_workers=1,
        governor=resource_governance.ResourceGovernor(
            UsageLedger(tmp_path / "governance.db"),
            limit_resolver=lambda _sid, _job: resolved,
        ),
        monotonic_clock=clock,
        # This test drives the monitor explicitly after advancing fake time.
        budget_poll_seconds=60,
    )
    try:
        job_id = runner.spawn_job(
            session_id="p1", prompt="persist-failure", agent_id="main",
        )
        assert fake_worker[3].wait(10.0)
        def monitor_ready():
            with runner._lock:
                entry = runner._jobs.get(job_id, {})
                return (
                    entry.get("started_monotonic") is not None
                    and entry.get("attempt_id") is not None
                )

        assert wait_until(monitor_ready, timeout=10.0)
        cancel = runner._cancel_cascade
        attempts = []

        def transient_failure(*args, **kwargs):
            attempts.append(kwargs["root_reason_code"])
            if len(attempts) == 1:
                raise OSError("temporary storage failure")
            return cancel(*args, **kwargs)

        monkeypatch.setattr(runner, "_cancel_cascade", transient_failure)
        clock.advance(1.1)
        runner._budget_tick()
        runner._budget_tick()
        assert attempts == ["budget.runtime_exhausted"]
        clock.advance(2)
        runner._budget_tick()
        assert attempts == ["budget.runtime_exhausted"] * 2
        final = runner.await_job(job_id, timeout=10.0)

        assert final.status == JobStatus.CANCELLED
        assert final.reason_code == "budget.runtime_exhausted"
        commands = runner._execution_store.list_commands(job_id)
        assert [c.kind.value for c in commands] == ["execution.cancel"]
        # Canonical cancellation can become terminal before the resource
        # observer finishes releasing the worker's admission lease.
        def admission_released():
            admission = runner._governor.ledger.run_tables().handle.first("job_admissions", job_id=job_id)
            return admission is not None and admission["state"] == "released"

        assert wait_until(admission_released, timeout=10.0)
        row = runner._governor.ledger.run_tables().handle.first("job_admissions", job_id=job_id)
        assert (row["state"], row["reason_code"]) == ("released", "budget.runtime_exhausted")
    finally:
        fake_worker[1].set()
        runner.shutdown()

def test_resource_saga_records_canonical_admission_before_dispatch(
    store_fixture, fake_worker, monkeypatch, tmp_path,
):
    monkeypatch.setattr(
        'openprogram.runtime.jobs.runner.shared._broadcast', lambda *a, **k: None,
    )
    from openprogram.runtime.jobs.resource_governance import (
        ResourceGovernor, ResourceLimits, resolve_resource_limits,
    )
    from openprogram.runtime.jobs.runner import JobRunner
    from openprogram.models.usage.ledger import UsageLedger

    resolved = resolve_resource_limits(ResourceLimits(), scheduler_capacity=1)
    governor = ResourceGovernor(
        UsageLedger(tmp_path / "governance.db"),
        limit_resolver=lambda _sid, _job: resolved,
    )
    runner = JobRunner(max_workers=1, governor=governor)
    try:
        job_id = runner.spawn_job(
            session_id="p1", prompt="resume me", agent_id="main",
        )
        assert fake_worker[3].wait(30)
        intents = runner._execution_store.list_resource_intents(
            execution_id=job_id,
        )
        assert {
            (intent["kind"], intent["state"])
            for intent in intents
        } >= {
            ("execution.admission.intent", "applied"),
            ("resource.admission.intent", "applied"),
        }
        fake_worker[1].set()
        assert _await_canonical_terminal(runner, job_id).status.value == "completed"
    finally:
        fake_worker[1].set()
        runner.shutdown()

def test_runner_startup_wakes_dispatcher_before_fallback_poll(
    store_fixture, fake_worker, monkeypatch, tmp_path,
):
    """A persisted dispatch-ready job is claimed by the startup wake."""
    monkeypatch.setattr(
        'openprogram.runtime.jobs.runner.shared._broadcast', lambda *a, **k: None,
    )
    from openprogram.runtime.jobs.resource_governance import (
        ResourceGovernor, ResourceLimits, resolve_resource_limits,
    )
    from openprogram.runtime.jobs.runner import JobRunner
    from openprogram.runtime.jobs.store import save_job
    from openprogram.runtime.jobs.types import Job
    from openprogram.models.usage.ledger import UsageLedger

    resolved = resolve_resource_limits(ResourceLimits(), scheduler_capacity=1)
    governor = ResourceGovernor(
        UsageLedger(tmp_path / "governance.db"),
        limit_resolver=lambda _sid, _job: resolved,
    )
    job = Job(
        id="startup_wake", parent_session_id="p1",
        prompt="start immediately", agent_id="main",
    )

    dispatch_gate = threading.Event()
    dispatcher_entered = threading.Event()
    captured_wake = {}
    real_dispatch_loop = JobRunner._dispatch_loop

    def blocked_dispatch_loop(runner):
        captured_wake["event"] = runner._dispatch_wake
        dispatcher_entered.set()
        dispatch_gate.wait(timeout=5.0)
        return real_dispatch_loop(runner)

    monkeypatch.setattr(JobRunner, "_dispatch_loop", blocked_dispatch_loop)
    runner = None
    try:
        runner = JobRunner(max_workers=1, governor=governor)
        runner._admit_canonical_job(job)
        governor.admit_job(job, persist=lambda accepted: save_job("p1", accepted))
        assert dispatcher_entered.wait(30)
        wake = captured_wake.get("event")
        assert wake is not None
        assert wake.is_set()
        dispatch_gate.set()
        assert fake_worker[3].wait(30)
    finally:
        dispatch_gate.set()
        fake_worker[1].set()
        if runner is not None:
            runner.shutdown()


def test_canonical_driver_termination_returns_exact_receipt(monkeypatch, tmp_path):
    from openprogram.runtime.conversation.production_driver import AgentProductionDriver
    from openprogram.runtime.execution import AttemptStore, ExecutionStore

    class Questions:
        def __init__(self):
            self.cancelled = []

        def cancel_execution(self, session_id, execution_id):
            self.cancelled.append((session_id, execution_id))

    store = ExecutionStore(tmp_path / "executions.sqlite3")
    revision = store.create_revision(
        revision_id="revision-1", manifest={"entrypoint": "agent"},
    )
    execution = store.admit_execution(
        execution_id="job-1",
        run_id="run-1",
        session_id="session-1",
        revision_id=revision.revision_id,
        input_ref="input:job-1",
        input_hash="input-hash-1",
        entrypoint="openprogram.runtime.conversation.production_driver:AgentProductionDriver",
        trusted_actor={"subject": "test"},
        config_snapshot_ref="config:job-1",
        agent_turn_payload={
            "version": 1,
            "kind": "chat",
            "request": {
                "user_text": "terminate",
                "agent_id": "main",
                "source": "test",
            },
        },
    )
    attempts = AttemptStore(store)
    leased, reserved = attempts.lease(
        execution.execution_id,
        expected_version=execution.status_version,
        owner_id="worker",
        attempt_id="attempt-1",
    )
    active, _running = attempts.activate(
        leased.attempt_id,
        generation=leased.generation,
        expected_execution_version=reserved.status_version,
    )
    questions = Questions()
    monkeypatch.setattr(
        "openprogram.runtime.conversation.process_runner.kill_active_subprocess",
        lambda session_id, *, execution_id: (
            session_id == "session-1" and execution_id == "job-1"
        ),
    )
    monkeypatch.setattr(
        "openprogram.runtime.conversation.run_control.kill_active_runtime",
        lambda *_args, **_kwargs: None,
    )
    driver = AgentProductionDriver(store, question_registry=questions)
    binding = asyncio.run(driver.activate(active, None))
    receipt = asyncio.run(
        driver.terminate(binding.handle, "budget.runtime_exhausted"),
    )
    driver.activation_aborted(binding)
    assert receipt.attempt_id == "attempt-1"
    assert receipt.terminated is True
    # Durable waits are closed by the canonical cancel transaction. Driver
    # termination only stops the exact runtime owner and never mutates wait
    # lifecycle through the process-local wake registry.
    assert questions.cancelled == []

def test_runtime_budget_moves_live_job_to_stopping_until_worker_exits(
    store_fixture, monkeypatch, tmp_path,
):
    monkeypatch.setattr(
        'openprogram.runtime.jobs.runner.shared._broadcast', lambda *a, **k: None,
    )
    entered = threading.Event()
    release = threading.Event()

    def stubborn_run(**_kwargs):
        from openprogram.runtime.conversation.peer_agents.sub_agent_run import AgentTurnResult
        entered.set()
        release.wait(2.0)
        return AgentTurnResult(
            head_id="head", final_text="late", failed=False, error=None,
        )

    monkeypatch.setattr(
        "openprogram.runtime.conversation.production_driver.AgentProductionDriver._default_turn_runner",
        staticmethod(stubborn_run),
    )
    from openprogram.runtime.jobs.resource_governance import (
        ResourceGovernor, ResourceLimits, resolve_resource_limits,
    )
    from openprogram.runtime.jobs.runner import JobRunner
    from openprogram.models.usage.ledger import UsageLedger

    clock = _FakeMonotonic()
    ledger = UsageLedger(tmp_path / "governance.db")
    resolved = resolve_resource_limits(
        ResourceLimits(max_runtime_seconds=1), scheduler_capacity=1,
    )
    runner = JobRunner(
        max_workers=1,
        governor=ResourceGovernor(ledger, limit_resolver=lambda _sid, _job: resolved),
        monotonic_clock=clock,
        budget_poll_seconds=0.01,
    )
    try:
        job_id = runner.spawn_job(
            session_id="p1", prompt="stubborn", agent_id="main",
        )
        assert entered.wait(WORKER_START_TIMEOUT)
        clock.advance(1.1)
        def admission_state():
            return ledger.run_tables().handle.first("job_admissions", job_id=job_id)["state"]

        assert wait_until(lambda: admission_state() == "stopping")
        state = admission_state()
        assert state == "stopping"
        execution = runner._execution_store.get_execution(job_id)
        assert execution is not None and execution.status.value == "cancelling"
        release.set()
        final = _await_canonical_terminal(runner, job_id)
        assert final.status.value == "cancelled"
        assert final.reason_code == "budget.runtime_exhausted"
    finally:
        release.set()
        runner.shutdown()

def test_idle_budget_resets_only_after_meaningful_activity(
    store_fixture, fake_worker, monkeypatch, tmp_path,
):
    monkeypatch.setattr(
        'openprogram.runtime.jobs.runner.shared._broadcast', lambda *a, **k: None,
    )
    from openprogram.runtime.jobs.resource_governance import (
        ResourceGovernor, ResourceLimits, resolve_resource_limits,
    )
    from openprogram.runtime.jobs.runner import JobRunner
    from openprogram.models.usage.ledger import UsageLedger

    clock = _FakeMonotonic()
    budget_polled = threading.Event()

    def observed_clock():
        budget_polled.set()
        return clock()

    resolved = resolve_resource_limits(
        ResourceLimits(max_runtime_seconds=10, idle_timeout_seconds=1),
        scheduler_capacity=1,
    )
    runner = JobRunner(
        max_workers=1,
        governor=ResourceGovernor(
            UsageLedger(tmp_path / "governance.db"),
            limit_resolver=lambda _sid, _job: resolved,
        ),
        monotonic_clock=observed_clock,
        budget_poll_seconds=0.01,
    )
    try:
        job_id = runner.spawn_job(
            session_id="p1", prompt="idle", agent_id="main",
        )
        assert fake_worker[3].wait(WORKER_START_TIMEOUT)
        clock.advance(0.75)
        assert runner.record_job_activity(job_id, "transport_keepalive") is False
        assert runner.record_job_activity(job_id, "provider_data") is True
        budget_polled.clear()
        clock.advance(0.75)
        assert budget_polled.wait(30)
        execution = runner._execution_store.get_execution(job_id)
        assert execution is not None and execution.status.value == "running"
        budget_polled.clear()
        clock.advance(0.30)
        assert budget_polled.wait(30)
        final = _await_canonical_terminal(runner, job_id)
        assert final.status.value == "cancelled"
        assert final.reason_code == "budget.idle_exhausted"
    finally:
        fake_worker[1].set()
        runner.shutdown()

def test_bounded_operation_timeout_clamps_and_rejects_unbounded_strict_work(
    store_fixture, fake_worker, monkeypatch, tmp_path,
):
    monkeypatch.setattr(
        'openprogram.runtime.jobs.runner.shared._broadcast', lambda *a, **k: None,
    )
    from openprogram.runtime.jobs.resource_governance import (
        ResourceGovernor, ResourceLimits, resolve_resource_limits,
    )
    from openprogram.runtime.jobs.runner import JobRunner
    from openprogram.models.usage.ledger import UsageLedger

    clock = _FakeMonotonic()
    resolved = resolve_resource_limits(
        ResourceLimits(max_runtime_seconds=10, idle_timeout_seconds=4),
        scheduler_capacity=1,
    )
    runner = JobRunner(
        max_workers=1,
        governor=ResourceGovernor(
            UsageLedger(tmp_path / "governance.db"),
            limit_resolver=lambda _sid, _job: resolved,
        ),
        monotonic_clock=clock,
        budget_poll_seconds=0.01,
    )
    try:
        job_id = runner.spawn_job(
            session_id="p1", prompt="bounded", agent_id="main",
        )
        assert fake_worker[3].wait(WORKER_START_TIMEOUT)

        assert runner.bounded_operation_timeout(job_id, 8.0) == 4.0
        clock.advance(3.0)
        assert runner.bounded_operation_timeout(job_id, 8.0) == 1.0
        assert runner.bounded_operation_timeout(job_id, None) == 1.0
        assert runner.operation_timeout_reason(job_id, None) == (
            "budget.idle_exhausted"
        )
        from openprogram.runtime.jobs.runner import NonPreemptibleOperation
        with pytest.raises(NonPreemptibleOperation) as caught:
            runner.bounded_operation_timeout(
                job_id, 1.0, preemptibility="none",
            )
        assert caught.value.reason_code == "error.nonpreemptible_operation"
    finally:
        fake_worker[1].set()
        runner.shutdown()


def test_budget_retry_never_cancels_replacement_after_pending_delivery():
    from types import SimpleNamespace
    from openprogram.runtime.jobs.runner.progress import ProgressOperations

    cancelled = []
    entry = dict(started_monotonic=1, budget_retry=(3, "budget.idle_exhausted"),
                 attempt_id="old", attempt_generation=1, event=threading.Event())

    def replace_attempt(*args):
        entry.update(attempt_id="new", attempt_generation=2, budget_cancelled=False)
        entry.pop("budget_retry")

    runner = SimpleNamespace(
        _jobs={"job": entry}, _monotonic=lambda: 4, _lock=threading.Lock(),
        _consume_pending_canonical_cancel=replace_attempt,
        _cancel_cascade=lambda *a, **k: cancelled.append(entry["attempt_id"]),
        _delegation_tick=lambda now: None,
    )
    ProgressOperations._budget_tick(runner)
    assert cancelled == []
    assert not entry["budget_cancelled"]


def test_async_child_cannot_renew_live_ancestors_runtime(store_fixture, fake_worker, monkeypatch, tmp_path):
    from openprogram.models.usage.ledger import UsageLedger
    from openprogram.runtime.jobs.resource_governance import ResourceGovernor, ResourceLimits, resolve_resource_limits
    from openprogram.runtime.jobs.runner import JobRunner

    monkeypatch.setattr("openprogram.runtime.jobs.runner.shared._broadcast", lambda *a, **k: None)
    clock = _FakeMonotonic()
    resolved = resolve_resource_limits(ResourceLimits(max_runtime_seconds=10), scheduler_capacity=2)
    runner = JobRunner(
        max_workers=2,
        governor=ResourceGovernor(
            UsageLedger(tmp_path / "governance.db"),
            limit_resolver=lambda _sid, _job: resolved,
        ),
        monotonic_clock=clock,
    )
    calls, release, _cancel, entered = fake_worker
    try:
        parent = runner.spawn_job("p1", "root", "main")
        assert entered.wait(WORKER_START_TIMEOUT)
        entered.clear()
        clock.advance(8)
        child = runner.spawn_job("p1", "inspect", "main", parent_job_id=parent)
        assert entered.wait(WORKER_START_TIMEOUT)
        assert [item["prompt"] for item in calls] == ["root", "inspect"]
        assert runner.bounded_operation_timeout(child, 30) == 2
        clock.advance(1)
        assert runner.bounded_operation_timeout(child, 30) == 1
    finally:
        release.set()
        runner.shutdown()


def test_expired_envelope_in_queue_never_starts_work_and_releases_slot(
    store_fixture, fake_worker, monkeypatch, tmp_path,
):
    from openprogram.models.usage.ledger import UsageLedger
    from openprogram.runtime.jobs.resource_governance import ResourceGovernor, ResourceLimits, resolve_resource_limits
    from openprogram.runtime.jobs.runner import JobRunner
    from openprogram.state.subagent_envelope import (
        SubagentBudgetEnvelope, SubagentEnvelopeTracker, clear_envelope_trackers, register_envelope_tracker,
    )

    monkeypatch.setattr("openprogram.runtime.jobs.runner.shared._broadcast", lambda *a, **k: None)
    clock = _FakeMonotonic()
    resolved = resolve_resource_limits(ResourceLimits(), scheduler_capacity=1)
    governor = ResourceGovernor(UsageLedger(tmp_path / "governance.db"), limit_resolver=lambda _sid, _job: resolved)
    runner = JobRunner(max_workers=1, governor=governor, monotonic_clock=clock)
    calls, release, _cancel, entered = fake_worker
    try:
        runner.spawn_job("p1", "healthy", "main")
        assert entered.wait(WORKER_START_TIMEOUT)
        tracker = SubagentEnvelopeTracker(SubagentBudgetEnvelope(max_wall_seconds=1.5), clock=clock)
        register_envelope_tracker("expired", tracker)
        queued = runner.spawn_job("p1", "expired", "main", job_id="expired")
        after = runner.spawn_job("p1", "later", "main")
        clock.advance(2)
        release.set()
        expired = _await_canonical_terminal(runner, queued)
        assert expired.status.value == "cancelled"
        assert expired.reason_code == "budget.runtime_exhausted"
        assert _await_canonical_terminal(runner, after).status.value == "completed"
        assert [item["prompt"] for item in calls] == ["healthy", "later"]
        row = governor.ledger.run_tables().handle.first("job_admissions", job_id=queued)
        assert row["state"] == "released"
    finally:
        release.set()
        runner.shutdown()
        clear_envelope_trackers()


def test_childs_first_operation_cannot_run_ahead_of_deadline_registration(
    store_fixture, fake_worker, monkeypatch, tmp_path,
):
    from openprogram.models.usage.ledger import UsageLedger
    from openprogram.runtime.conversation.production_driver import AgentProductionDriver
    from openprogram.runtime.jobs.resource_governance import ResourceGovernor, ResourceLimits, resolve_resource_limits
    from openprogram.runtime.jobs.runner import JobRunner

    monkeypatch.setattr("openprogram.runtime.jobs.runner.shared._broadcast", lambda *a, **k: None)
    clock = _FakeMonotonic()
    resolved = resolve_resource_limits(ResourceLimits(max_runtime_seconds=10), scheduler_capacity=2)
    runner = JobRunner(
        max_workers=2,
        governor=ResourceGovernor(UsageLedger(tmp_path / "governance.db"), limit_resolver=lambda _sid, _job: resolved),
        monotonic_clock=clock,
    )
    recorded = []
    inspected = threading.Event()
    activate = runner._activate_canonical_claim
    original = AgentProductionDriver._default_turn_runner

    def run(*, request, **kwargs):
        if request.user_text == "fast":
            recorded.append(runner.bounded_operation_timeout("fast", 30))
            inspected.set()
        return original(request=request, **kwargs)

    def inspect_before_dispatch_returns(claim, event):
        active = activate(claim, event)
        if claim.job_id == "fast":
            inspected.wait(WORKER_START_TIMEOUT)
        return active

    monkeypatch.setattr(AgentProductionDriver, "_default_turn_runner", staticmethod(run))
    monkeypatch.setattr(runner, "_activate_canonical_claim", inspect_before_dispatch_returns)
    try:
        parent = runner.spawn_job("p1", "root", "main")
        assert fake_worker[3].wait(WORKER_START_TIMEOUT)
        clock.advance(8)
        runner.spawn_job("p1", "fast", "main", parent_job_id=parent, job_id="fast")
        assert inspected.wait(WORKER_START_TIMEOUT)
        assert recorded == [2]
    finally:
        fake_worker[1].set()
        runner.shutdown()


def test_a_captured_driver_context_cannot_reserve_against_a_replacement_claim(
    store_fixture, fake_worker, monkeypatch, tmp_path,
):
    from contextvars import copy_context
    from types import SimpleNamespace

    from openprogram.models.usage.ledger import UsageLedger
    from openprogram.runtime.conversation.production_driver import AgentProductionDriver
    from openprogram.runtime.jobs.resource_governance import ResourceGovernor, ResourceLimits, resolve_resource_limits
    from openprogram.runtime.jobs.runner import JobRunner
    from openprogram.state.facts.execution import current_job_resource_context

    monkeypatch.setattr("openprogram.runtime.jobs.runner.shared._broadcast", lambda *a, **k: None)
    limits = resolve_resource_limits(ResourceLimits(max_total_tokens=10), scheduler_capacity=1)
    governor = ResourceGovernor(UsageLedger(tmp_path / "governance.db"), limit_resolver=lambda _sid, _job: limits)
    runner = JobRunner(max_workers=1, governor=governor)
    original = AgentProductionDriver._default_turn_runner
    contexts = []

    def capture(**kwargs):
        contexts.append(copy_context())
        return original(**kwargs)

    monkeypatch.setattr(AgentProductionDriver, "_default_turn_runner", staticmethod(capture))
    try:
        job_id = runner.spawn_job("p1", "old", "main")
        assert fake_worker[3].wait(WORKER_START_TIMEOUT)
        fake_worker[1].set()
        assert _await_canonical_terminal(runner, job_id).status.value == "completed"
    finally:
        fake_worker[1].set()
        runner.shutdown()
    assert contexts[0].run(current_job_resource_context).job_id == job_id
    row = governor.ledger.run_tables().handle.first("job_admissions", job_id=job_id)
    assert row["state"] == "released"
    assert governor.queue_resume(job_id, admission_id=row["admission_id"], command_id="resume")
    claim = governor.claim_next(owner_instance_id="worker")
    assert claim.lease_generation != row["lease_generation"]

    def reserve():
        return governor.reserve_provider_request(
            job_id, input_token_upper_bound=5, requested_max_output_tokens=5,
            model=SimpleNamespace(max_tokens=10, cost=None),
        )

    assert not contexts[0].run(reserve).allowed
    assert reserve().allowed


def test_manual_first_step_obeys_the_same_expired_envelope_and_frees_executor(
    store_fixture, fake_worker, monkeypatch, tmp_path,
):
    from openprogram.models.usage.ledger import UsageLedger
    from openprogram.runtime.jobs.resource_governance import ResourceGovernor, ResourceLimits, resolve_resource_limits
    from openprogram.runtime.jobs.runner import JobRunner
    from openprogram.state.subagent_envelope import (
        SubagentBudgetEnvelope, SubagentEnvelopeTracker, clear_envelope_trackers, register_envelope_tracker,
    )

    monkeypatch.setattr("openprogram.runtime.jobs.runner.shared._broadcast", lambda *a, **k: None)
    clock = _FakeMonotonic()
    limits = resolve_resource_limits(ResourceLimits(), scheduler_capacity=1)
    governor = ResourceGovernor(UsageLedger(tmp_path / "governance.db"), limit_resolver=lambda _sid, _job: limits)
    runner = JobRunner(max_workers=1, governor=governor, monotonic_clock=clock)
    calls, release, _cancel, _entered = fake_worker
    release.set()
    try:
        tracker = SubagentEnvelopeTracker(SubagentBudgetEnvelope(max_wall_seconds=1.5), clock=clock)
        register_envelope_tracker("manual", tracker)
        job_id = runner.spawn_job("p1", "expired", "main", job_id="manual", defer_dispatch=True)
        execution = runner._execution_store.get_execution(job_id)
        clock.advance(2)
        runner.queue_job_resume(
            command_id="step", execution_id=job_id, expected_version=execution.status_version, actor={}, step=True,
        )
        assert _await_canonical_terminal(runner, job_id).reason_code == "budget.runtime_exhausted"
        after = runner.spawn_job("p1", "later", "main")
        assert _await_canonical_terminal(runner, after).status.value == "completed"
        assert [item["prompt"] for item in calls] == ["later"]
    finally:
        runner.shutdown()
        clear_envelope_trackers()
