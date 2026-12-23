"""Public RED contracts for the durable background Agent Job control plane.

The tests enter through ``JobRunner.spawn_job`` and the transport adapters.  A
test may inspect the resulting durable stores, but it must not make a private
Control Service call to manufacture a green result.
"""

from __future__ import annotations

import asyncio
import json
import re
import time

import pytest

from tests.component.agent import async_job_support as _async_job_support
from tests.support.turn_records import add_reply

# Shared pytest fixtures, bound at module level so pytest collects them here.
store_fixture = _async_job_support.store_fixture


class _WS:
    def __init__(self, session_id: str) -> None:
        from openprogram.runtime.permissions.authority import owner_authority

        self.frames: list[dict] = []
        self.scope = {
            "state": {
                "session_id": session_id,
                "authority": owner_authority("owner/install/0123456789abcdef"),
            },
        }

    async def send_text(self, payload: str) -> None:
        self.frames.append(json.loads(payload))


@pytest.fixture
def durable_job(tmp_path, store_fixture, monkeypatch):
    """Create a real JobRunner with isolated execution and resource stores."""

    from openprogram.runtime.jobs.runner import JobRunner
    from openprogram.runtime.conversation.production_driver import AgentProductionDriver
    from openprogram.runtime.jobs.resource_governance import ResourceGovernor
    from openprogram.runtime.execution import default_store as execution_store
    from openprogram.models.usage.ledger import UsageLedger

    execution_db = tmp_path / "execution.sqlite3"
    monkeypatch.setattr(
        "openprogram.state.paths.get_run_state_path", lambda: execution_db,
    )
    ledger = UsageLedger(tmp_path / "usage.sqlite3")
    class _SafePointResult:
        _execution_safe_point_handoff = True
        failed = False
        error = None

    def one_provider_action(*, request, execution_context, **_kwargs):
        # A turn writes its reply before the first request; what it does is recorded there.
        add_reply(store_fixture, request.session_id, {
            "user_message_id": request.user_msg_id, "assistant_message_id": f"{request.user_msg_id}_reply",
        })
        hook = execution_context["safe_point_hook"]
        snapshot = {
            "contract_version": 1,
            "model": {
                "id": "test-model", "api": "test", "provider": "test",
                "base_url": "https://test.invalid", "endpoint": "responses",
            },
            "system_prompt": "",
            "tools": [],
            "structured_output": {},
            "toolset": {},
            "request_semantics": {
                "_execution_revision_id": request._execution_revision_id,
                "execution_location": {},
            },
        }
        hook("provider.before", {
            "resolved_snapshot": snapshot,
            "context": {"fixture": "durable-job"},
            "supports_idempotency_key": True,
        })
        assert hook("provider.after", {
            "resolved_snapshot": snapshot,
            "message": {
                "api": "test", "provider": "test", "model": "test",
                "content": [],
            },
            "usage": {},
        })
        return _SafePointResult()

    runner = JobRunner(
        max_workers=1,
        governor=ResourceGovernor(ledger),
        agent_driver_factory=lambda store, control: AgentProductionDriver(
            store, control_service=control, turn_runner=one_provider_action,
        ),
    )
    try:
        yield runner, ledger, execution_store, execution_db
    finally:
        runner.shutdown()


def _spawn(runner, **kwargs) -> str:
    return runner.spawn_job(
        session_id="p1",
        prompt=kwargs.pop("prompt", "durable background turn"),
        agent_id="main",
        parent_msg_id=kwargs.pop("parent_msg_id", "a1"),
        defer_dispatch=True,
        **kwargs,
    )


def _execution(runner, execution_store, **kwargs):
    job_id = _spawn(runner, **kwargs)
    record = execution_store().get_execution(job_id)
    assert record is not None
    return job_id, record


def _run_runtime_action(action: str, ws: _WS, envelope: dict) -> None:
    from openprogram.interfaces.server.websocket_actions import runtime

    asyncio.run(runtime.ACTIONS[action](ws, envelope))


def _command_frame(ws: _WS) -> dict:
    return next(
        frame for frame in reversed(ws.frames)
        if frame["type"] == "execution.command.updated"
    )


def test_background_spawn_has_one_canonical_execution_and_no_inner_exec_identity(
    durable_job,
):
    runner, _ledger, execution_store, _db = durable_job
    job_id, execution = _execution(runner, execution_store)

    assert job_id == execution.execution_id
    input_record = execution_store().get_execution_input(job_id)
    assert input_record is not None
    assert input_record.execution_id == job_id
    payload = json.loads(input_record.input_ref.removeprefix("job-input-v1:"))
    assert payload["version"] == 1
    assert payload["kind"] == "job_agent"
    identities = {
        value
        for value in json.dumps(payload).split('"')
        if re.fullmatch(r"(?:exec|j)_[A-Za-z0-9]+", value)
    }
    assert identities <= {job_id}


def test_abandoned_job_with_no_model_answer_requeues_same_authorized_resource_admission(durable_job, monkeypatch):
    from openprogram.runtime.execution.recovery.restart import reconcile
    runner, _ledger, execution_store, _db = durable_job
    # Exercise startup's consumer synchronously, without the fixture's live
    # dispatcher racing our simulated abandoned owner.
    runner._shutdown_event.set()
    runner._dispatch_wake.set()
    for thread in (runner._dispatcher_thread, runner._reconciler_thread, runner._budget_thread):
        thread.join(timeout=30)
        assert not thread.is_alive()
    runner._shutdown_event.clear()
    monkeypatch.setattr("openprogram.runtime.execution.recovery.restart.window_seconds", lambda: -1)
    monkeypatch.setattr("openprogram.runtime.execution.process_owner.process_owner_may_be_alive", lambda *a, **kw: False)
    job_id, execution = _execution(runner, execution_store)
    store = execution_store()
    original = store.get_job_agent_input(job_id)
    control = runner._execution_control
    leased, reserved = control.attempts.lease(job_id, expected_version=execution.status_version,
                                             owner_id="abandoned-worker")
    active, _ = control.attempts.activate(leased.attempt_id, generation=leased.generation,
                                        expected_execution_version=reserved.status_version)
    recovered = control.recover_owner_loss(job_id, only_if_abandoned=True, continuable=True)
    assert recovered.execution.status.value == "paused"
    reconcile(runner)
    assert store.get_job_agent_input(job_id) == original
    assert len(store.list_for_session(execution.session_id)) == 1
    commands = store.list_commands(job_id)
    from openprogram.runtime.execution.model import CommandKind
    assert any(c.kind is CommandKind.CONTINUE and c.actor.get("surface") == "worker-restart" for c in commands)


def test_job_negotiates_the_agent_safe_points(durable_job):
    runner, _ledger, execution_store, _db = durable_job
    job_id, execution = _execution(runner, execution_store)

    assert execution.capabilities.to_dict() == {
        "pause": True,
        "step": True,
        "steer": True,
        "fork": True,
        "retry": True,
        "safe_point_kinds": [
            "agent.provider.decision.after",
            "agent.tool.action.after",
            "agent.wait.before_tool",
        ],
        "state_schema_version": 2,
    }
    assert runner.get_job(job_id).id == execution.execution_id


def test_strict_job_agent_input_keeps_turn_request_and_job_context_separate(
    durable_job,
):
    runner, _ledger, execution_store, _db = durable_job
    parent_id, _parent = _execution(runner, execution_store, caller_msg_id="parent-a1")
    job_id, _execution_record = _execution(
        runner,
        execution_store,
        caller_msg_id="caller-a1",
        caller_session_id="p1",
        parent_job_id=parent_id,
        worktree_id="wt-1",
    )
    input_record = execution_store().get_execution_input(job_id)
    assert input_record is not None
    payload = json.loads(input_record.input_ref.removeprefix("job-input-v1:"))

    assert set(payload) == {"version", "kind", "turn_request", "job_context"}
    assert payload["kind"] == "job_agent"
    assert payload["turn_request"]["user_text"] == "durable background turn"
    assert payload["turn_request"]["spawn_caller"] == "caller-a1"
    assert payload["job_context"]["worktree_id"] == "wt-1"
    assert payload["job_context"]["caller"]["msg_id"] == "caller-a1"
    assert "worktree_id" not in payload["turn_request"]


def test_resource_dto_contains_canonical_snapshot_and_reconnect_cursor(durable_job):
    runner, _ledger, execution_store, _db = durable_job
    job_id, execution = _execution(runner, execution_store)
    view = runner.get_job_resource_view(job_id)
    assert view is not None
    dto = view.to_dict()

    assert dto["job_id"] == execution.execution_id
    assert dto["execution_id"] == execution.execution_id
    assert dto["status"] == execution.status.value
    assert dto["capabilities"] == execution.capabilities.to_dict()
    assert dto["checkpoint_head_id"] is None
    assert dto["resource"]["admission_id"]
    assert dto["event_cursor"] == {
        "execution_id": execution.execution_id,
        "next_sequence": dto["execution"]["event_sequence"] + 1,
        "snapshot_status_version": execution.status_version,
    }


def test_ws_pause_uses_complete_execution_command_update_envelope(durable_job, monkeypatch):
    runner, _ledger, execution_store, _db = durable_job
    job_id, execution = _execution(runner, execution_store)
    ws = _WS("p1")
    monkeypatch.setattr(
        "openprogram.interfaces.server.websocket_actions.runtime._broadcast_execution",
        lambda *_args, **_kwargs: None,
    )
    command = {
        "type": "execution.command",
        "action": "execution.pause",
        "command_id": "cmd-job-pause",
        "execution_id": job_id,
        "expected_version": execution.status_version,
        "payload": {},
    }

    _run_runtime_action("execution.pause", ws, command)
    frame = _command_frame(ws)
    assert frame["command"]["execution_id"] == job_id
    assert frame["execution"]["execution_id"] == job_id
    assert frame["execution"]["resource"] is not None
    assert frame["execution"]["capabilities"]["safe_point_kinds"]
    assert frame["execution"]["capabilities"]["steer"] is True
    assert frame["event_cursor"]["next_sequence"] > 0


def test_queued_pause_releases_reservation_and_continue_uses_initial_handoff(
    durable_job,
):
    runner, ledger, execution_store, _db = durable_job
    job_id, execution = _execution(runner, execution_store)
    ws = _WS("p1")
    _run_runtime_action("execution.pause", ws, {
        "type": "execution.command", "action": "execution.pause",
        "command_id": "cmd-queued-pause", "execution_id": job_id,
        "expected_version": execution.status_version, "payload": {},
    })
    paused = execution_store().get_execution(job_id)
    assert paused is not None and paused.status.value == "paused"
    assert paused.current_attempt_id is None
    assert paused.checkpoint_head_id is None
    resource = runner.get_job_resource_view(job_id).to_dict()
    assert resource["resource"]["resource_state"] == "released"

    _run_runtime_action("execution.continue", ws, {
        "type": "execution.command", "action": "execution.continue",
        "command_id": "cmd-queued-continue", "execution_id": job_id,
        "expected_version": paused.status_version, "payload": {},
    })
    continue_frame = _command_frame(ws)
    assert continue_frame["command"]["status"] in {"accepted", "applying", "applied"}
    assert continue_frame["execution"]["execution_id"] == job_id
    assert ledger.run_tables().handle.count("job_admissions", job_id=job_id) == 1


def test_queued_initial_step_consumes_one_provider_action_and_returns_paused(
    durable_job,
):
    runner, _ledger, execution_store, _db = durable_job
    job_id, execution = _execution(runner, execution_store)
    ws = _WS("p1")
    _run_runtime_action("execution.step", ws, {
        "type": "execution.command", "action": "execution.step",
        "command_id": "cmd-initial-step", "execution_id": job_id,
        "expected_version": execution.status_version, "payload": {},
    })
    frame = _command_frame(ws)
    assert frame["command"]["status"] in {"applying", "applied"}
    assert frame["execution"]["status"] == "paused"
    assert frame["execution"]["checkpoint_head_id"]
    assert frame["command"]["managed_action_count"] == 1


def test_resource_shortage_accepts_continue_and_exposes_queue_wait(durable_job):
    runner, _ledger, execution_store, _db = durable_job
    job_id, execution = _execution(runner, execution_store)
    ws = _WS("p1")
    _run_runtime_action("execution.pause", ws, {
        "type": "execution.command", "action": "execution.pause",
        "command_id": "cmd-shortage-pause", "execution_id": job_id,
        "expected_version": execution.status_version, "payload": {},
    })
    paused = execution_store().get_execution(job_id)
    assert paused is not None
    _run_runtime_action("execution.continue", ws, {
        "type": "execution.command", "action": "execution.continue",
        "command_id": "cmd-shortage-continue", "execution_id": job_id,
        "expected_version": paused.status_version, "payload": {},
    })
    frame = _command_frame(ws)
    if frame["command"]["status"] == "accepted":
        resource = frame["execution"]["resource"]
        assert "job_id" not in resource
        assert "capabilities" not in resource
        queue_wait = resource["queue_wait"]
        if queue_wait is not None:
            assert queue_wait["state"] in {
                "queued_resume", "paused_waiting_claim",
            }
        else:
            assert resource["resource_state"] == "live"
    else:
        assert frame["command"]["status"] in {"applying", "applied"}


def test_second_continue_for_same_paused_version_is_rejected_without_claim_intent(
    durable_job, monkeypatch, request,
):
    """Only one continuation command may reserve a paused execution version."""
    runner, _ledger, execution_store, _db = durable_job
    job_id, execution = _execution(runner, execution_store)
    ws = _WS("p1")
    _run_runtime_action("execution.pause", ws, {
        "type": "execution.command", "action": "execution.pause",
        "command_id": "cmd-duplicate-pause", "execution_id": job_id,
        "expected_version": execution.status_version, "payload": {},
    })
    paused = execution_store().get_execution(job_id)
    assert paused is not None and paused.status.value == "paused"

    # Keep the accepted continuation in its durable pre-activation state so
    # the second public request observes the exact same paused version: the
    # dispatcher sleeps until its wake is set, so nothing claims it between
    # the two requests. The wake works again before the runner shuts down.
    monkeypatch.setattr(runner._resource_saga, "reconcile", lambda: 0)
    monkeypatch.setattr(runner._dispatch_wake, "set", lambda: None)
    request.addfinalizer(lambda: vars(runner._dispatch_wake).pop("set", None))
    _run_runtime_action("execution.continue", ws, {
        "type": "execution.command", "action": "execution.continue",
        "command_id": "cmd-first-continue", "execution_id": job_id,
        "expected_version": paused.status_version, "payload": {},
    })
    _run_runtime_action("execution.step", ws, {
        "type": "execution.command", "action": "execution.step",
        "command_id": "cmd-second-step", "execution_id": job_id,
        "expected_version": paused.status_version, "payload": {},
    })

    second = _command_frame(ws)
    assert second["command"]["command_id"] == "cmd-second-step"
    assert second["command"]["status"] == "rejected"
    assert second["command"]["rejection_code"] == "continuation_pending"
    assert execution_store().get_command("cmd-second-step") is None
    claim_intents = [
        intent for intent in execution_store().list_resource_intents(execution_id=job_id)
        if intent["kind"] == "resource.claim.intent"
    ]
    assert len(claim_intents) == 1
    assert claim_intents[0]["payload"]["command_id"] == "cmd-first-continue"


def test_resource_claim_and_release_pairs_are_atomic_and_idempotent(durable_job):
    """Each resource claim/release hand-off has both authority records once."""
    runner, _ledger, execution_store, _db = durable_job
    job_id, _execution_record = _execution(runner, execution_store)
    job = runner._canonical_job(job_id)
    assert job is not None and job.admission_id

    runner._resource_saga.request_claim(
        job_id, admission_id=job.admission_id, command_id="cmd-paired-claim",
    )
    runner._resource_saga.request_claim(
        job_id, admission_id=job.admission_id, command_id="cmd-paired-claim",
    )
    runner._resource_saga.request_release(
        job_id, admission_id=job.admission_id, reason_code="pause.queued",
    )
    runner._resource_saga.request_release(
        job_id, admission_id=job.admission_id, reason_code="pause.queued",
    )
    intents = execution_store().list_resource_intents(execution_id=job_id)
    assert {intent["kind"] for intent in intents} >= {
        "execution.claim.intent", "resource.claim.intent",
        "execution.release.intent", "resource.release.intent",
    }
    assert sum(intent["kind"] == "execution.claim.intent" for intent in intents) == 1
    assert sum(intent["kind"] == "resource.claim.intent" for intent in intents) == 1
    assert sum(intent["kind"] == "execution.release.intent" for intent in intents) == 1
    assert sum(intent["kind"] == "resource.release.intent" for intent in intents) == 1


def test_resource_saga_repairs_a_legacy_one_sided_release_intent(durable_job):
    """Startup reconciliation completes a pair left by an interrupted writer."""
    runner, _ledger, execution_store, _db = durable_job
    job_id, _execution_record = _execution(runner, execution_store)
    job = runner._canonical_job(job_id)
    assert job is not None and job.admission_id
    # The interrupted writer's process is gone: no dispatcher or reconciler
    # loop may repair the pair (every intent commit wakes them) before the
    # test has looked at it.
    runner.shutdown()
    payload = {"reason_code": "pause.repair", "terminal_version": None}
    execution_store().enqueue_resource_intent(
        job_id,
        kind="execution.release.intent",
        idempotency_key="execution:release:legacy-half-pair",
        fingerprint=runner._resource_saga._fingerprint(payload),
        admission_id=job.admission_id,
        payload=payload,
    )
    assert not any(
        intent["idempotency_key"] == "resource:release:legacy-half-pair"
        for intent in execution_store().list_resource_intents(execution_id=job_id)
    )
    runner._resource_saga.reconcile()
    repaired = next(
        intent for intent in execution_store().list_resource_intents(execution_id=job_id)
        if intent["idempotency_key"] == "resource:release:legacy-half-pair"
    )
    assert repaired["kind"] == "resource.release.intent"


def test_restart_requeues_claimed_resume_before_attempt_without_error_projection(
    durable_job, monkeypatch,
):
    """An expired resource claim cannot turn a paused canonical Job into errored."""
    runner, ledger, execution_store, _db = durable_job
    # The claim below is the test's own; the dispatcher, woken by every
    # run-table commit, would race it for the job. Its only worker is held.
    assert runner._executor_slots.acquire(timeout=30)
    job_id, execution = _execution(runner, execution_store)
    actor = {"authority_tier": "owner", "surface": "test"}
    asyncio.run(runner._execution_control.request_pause(
        command_id="cmd-recovery-pause", execution_id=job_id,
        expected_version=execution.status_version, actor=actor,
    ))
    paused = execution_store().get_execution(job_id)
    assert paused is not None and paused.status.value == "paused"
    job = runner._canonical_job(job_id)
    assert job is not None and job.admission_id
    from openprogram.runtime.execution import CommandKind

    # The process dies after this point: the claim below is the test's own,
    # and the dispatcher and reconciler loops (woken by every run-table
    # commit) would race it for the resource intent and the admission.
    runner.shutdown()
    command = execution_store().accept_command(
        command_id="cmd-recovery-continue", execution_id=job_id,
        expected_version=paused.status_version,
        kind=CommandKind.CONTINUE,
        payload={}, actor=actor,
    )
    runner._resource_saga.request_claim(
        job_id, admission_id=job.admission_id, command_id=command.command_id,
    )
    runner._resource_saga.reconcile()
    claim = runner._governor.claim_execution(
        job_id, owner_instance_id=runner._instance_id,
        admission_id=job.admission_id, command_id=command.command_id,
    )
    assert claim is not None
    with ledger.run_tables().transaction() as connection:
        connection.update("job_admissions", {"owner_instance_id": "worker_999999_dead"}, job_id=job_id)
    from openprogram.runtime.jobs.runner import JobRunner
    from openprogram.runtime.jobs.resource_governance import ResourceGovernor

    monkeypatch.setattr(ResourceGovernor, "claim_next", lambda self, **_kwargs: None)
    restarted = JobRunner(max_workers=1, governor=ResourceGovernor(ledger))
    try:
        monkeypatch.setattr(restarted, "_owner_holds_worker_lock", lambda _owner: False)
        restarted._reconcile_resources()
        recovered = execution_store().get_execution(job_id)
        assert recovered is not None and recovered.status.value == "paused"
        assert execution_store().get_command(command.command_id).status.value == "accepted"
        row = ledger.run_tables().handle.first("job_admissions", job_id=job_id)
        assert (row["state"], row["resume_command_id"]) == ("queued", command.command_id)
        projection = restarted.get_job(job_id)
        assert projection is not None and projection.status.value != "errored"
    finally:
        restarted.shutdown()


def test_claimed_continue_creates_a_new_canonical_attempt(durable_job):
    """A resource claim resumes the paused execution instead of invalidating it."""
    runner, _ledger, execution_store, _db = durable_job
    job_id, execution = _execution(runner, execution_store)
    ws = _WS("p1")
    _run_runtime_action("execution.pause", ws, {
        "type": "execution.command", "action": "execution.pause",
        "command_id": "cmd-resume-pause", "execution_id": job_id,
        "expected_version": execution.status_version, "payload": {},
    })
    paused = execution_store().get_execution(job_id)
    assert paused is not None and paused.status.value == "paused"

    _run_runtime_action("execution.continue", ws, {
        "type": "execution.command", "action": "execution.continue",
        "command_id": "cmd-resume-continue", "execution_id": job_id,
        "expected_version": paused.status_version, "payload": {},
    })
    deadline = time.monotonic() + 3.0
    command = execution_store().get_command("cmd-resume-continue")
    while command is not None and command.status.value in {"accepted", "applying"} and time.monotonic() < deadline:
        time.sleep(0.02)
        command = execution_store().get_command("cmd-resume-continue")

    assert command is not None and command.status.value == "applied"
    resumed = execution_store().get_execution(job_id)
    assert resumed is not None
    assert resumed.reason_code != "error.canonical_admission"
    assert sum(
        event.kind == "attempt.leased"
        for event in execution_store().list_events(job_id)
    ) == 1


def test_restart_replays_cross_db_intents_without_minting_another_execution(
    durable_job,
):
    runner, ledger, execution_store, db = durable_job
    job_id, execution = _execution(runner, execution_store)
    ws = _WS("p1")
    _run_runtime_action("execution.pause", ws, {
        "type": "execution.command", "action": "execution.pause",
        "command_id": "cmd-restart-pause", "execution_id": job_id,
        "expected_version": execution.status_version, "payload": {},
    })
    runner.shutdown()

    from openprogram.runtime.jobs.runner import JobRunner
    from openprogram.runtime.jobs.resource_governance import ResourceGovernor

    restarted = JobRunner(max_workers=1, governor=ResourceGovernor(ledger))
    try:
        recovered = execution_store().get_execution(job_id)
        assert recovered is not None
        assert recovered.execution_id == job_id
        assert recovered.status.value == "paused"
        assert restarted.get_job(job_id).id == job_id
        assert restarted.get_job_resource_view(job_id).to_dict()["execution_id"] == job_id
    finally:
        restarted.shutdown()


def test_admission_and_release_are_replayable_cross_database_intents(durable_job):
    runner, _ledger, execution_store, _db = durable_job
    job_id, _execution_record = _execution(runner, execution_store)
    execution = execution_store().get_execution(job_id)
    assert execution is not None
    _run_runtime_action("execution.pause", _WS("p1"), {
        "type": "execution.command", "action": "execution.pause",
        "command_id": "cmd-intent-pause", "execution_id": job_id,
        "expected_version": execution.status_version, "payload": {},
    })
    events = execution_store().list_events(job_id)
    kinds = {event.kind for event in events}

    assert "execution.admission.intent" in kinds
    assert "resource.admission.intent" in kinds
    assert "execution.release.intent" in kinds
    assert "resource.release.intent" in kinds


def test_deferred_resume_reuses_input_hash_and_execution_without_replaying_turn(
    durable_job,
):
    runner, _ledger, execution_store, _db = durable_job
    job_id = _spawn(
        runner,
        prompt="deferred turn",
        caller_msg_id="caller-msg",
        caller_session_id="p1",
        creates_agent=False,
    )
    before = execution_store().get_execution_input(job_id)
    assert before is not None
    before_payload = before.input_ref
    resumed_id = runner.spawn_job(
        session_id="p1", prompt="deferred turn", agent_id="main",
        parent_msg_id="target-head-2", caller_msg_id="caller-msg",
        caller_session_id="p1", creates_agent=False, job_id=job_id,
        resume_deferred=True, defer_dispatch=True,
    )
    after = execution_store().get_execution_input(resumed_id)
    assert resumed_id == job_id
    assert after is not None
    assert after.execution_id == before.execution_id
    assert after.input_hash == before.input_hash
    assert after.input_ref == before_payload




def test_child_deferred_and_borrowed_relations_preserve_caller_dag_identity(
    durable_job,
):
    runner, _ledger, execution_store, _db = durable_job
    parent_id, parent = _execution(runner, execution_store, caller_msg_id="root-msg")
    child_id = _spawn(
        runner,
        prompt="child turn",
        parent_job_id=parent_id,
        caller_msg_id="caller-msg",
        caller_session_id="p1",
        creates_agent=True,
    )
    child = execution_store().get_execution(child_id)
    assert child is not None
    assert child.parent_execution_id == parent_id
    assert child.execution_id != parent_id

    deferred_id = _spawn(
        runner,
        prompt="deferred turn",
        caller_msg_id="caller-msg",
        caller_session_id="p1",
        creates_agent=False,
    )
    resumed_id = runner.spawn_job(
        session_id="p1", prompt="deferred turn", agent_id="main",
        parent_msg_id="target-head-2", caller_msg_id="caller-msg",
        caller_session_id="p1", creates_agent=False, job_id=deferred_id,
        resume_deferred=True, defer_dispatch=True,
    )
    assert resumed_id == deferred_id
    resumed_input = execution_store().get_execution_input(resumed_id)
    assert resumed_input is not None
    assert json.loads(resumed_input.input_ref.removeprefix("job-input-v1:"))["job_context"]["caller"]["node_id"] == "caller-msg"
    assert parent.execution_id != resumed_id


def test_a_waited_on_child_ended_by_a_restart_updates_its_card_and_says_why(durable_job, monkeypatch):
    from openprogram.operations.self_update.control import maintenance
    from openprogram.runtime.execution import ExecutionStatus
    from openprogram.runtime.execution.recovery import restart

    runner, _ledger, execution_store, _db = durable_job
    monkeypatch.setattr(restart, "window_seconds", lambda: -1)
    monkeypatch.setattr(maintenance, "maintenance_blocks", lambda *_: False)
    store = execution_store()
    parent_id, parent = _execution(runner, execution_store, caller_msg_id="root-msg")
    child_id = _spawn(runner, prompt="child turn", parent_job_id=parent_id, caller_msg_id="caller-msg", caller_session_id="p1")
    child = store.get_execution(child_id)
    with store._transaction() as connection:
        paused = store._transition_execution(
            connection, child_id, expected_version=child.status_version,
            target=ExecutionStatus.PAUSED, reason_code="restart_pending",
        )
        restart.record_intent(store, connection, paused, interrupted_at=time.time() - 1, seconds=-1)
    store.transition_execution(
        parent_id, expected_version=parent.status_version, target=ExecutionStatus.FAILED, reason_code="test",
    )
    cards, statuses = [], []
    monkeypatch.setattr(runner, "_update_attach_card", lambda job, **_: cards.append(job.id))
    monkeypatch.setattr(runner, "_broadcast_job_status", lambda job: statuses.append(job.id))

    restart.reconcile(runner)
    runner._reconcile_resources()

    job = runner.get_job(child_id)
    assert job.status.value == "errored" and job.error
    assert child_id in cards and child_id in statuses


def test_runtime_control_rejects_forged_project_session_attempt_and_capability(
    durable_job,
):
    runner, _ledger, execution_store, _db = durable_job
    job_id, execution = _execution(runner, execution_store)
    ws = _WS("other-session")
    _run_runtime_action("execution.pause", ws, {
        "type": "execution.command", "action": "execution.pause",
        "command_id": "cmd-forged", "execution_id": job_id,
        "expected_version": execution.status_version,
        "project_id": "forged-project", "attempt_id": "forged-attempt",
        "resource_lease_generation": 999, "capabilities": {"pause": True},
        "payload": {},
    })
    frame = _command_frame(ws)
    assert frame["command"]["status"] == "rejected"
    assert frame["command"]["rejection_code"] == "invalid_command"

    _run_runtime_action("execution.pause", ws, {
        "type": "execution.command", "action": "execution.pause",
        "command_id": "cmd-cross-session", "execution_id": job_id,
        "expected_version": execution.status_version, "payload": {},
    })
    frame = _command_frame(ws)
    assert frame["command"]["status"] == "rejected"
    assert frame["command"]["rejection_code"] == "not_found"
