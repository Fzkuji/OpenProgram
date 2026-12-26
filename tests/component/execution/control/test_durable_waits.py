"""Durable user-input waits are execution-owned control-plane records."""
from __future__ import annotations

import asyncio
import json

import pytest

import openprogram.runtime.execution as execution_module
from openprogram.runtime.execution.attempts import AttemptStore
from openprogram.runtime.execution.control import RuntimeControlService
from openprogram.runtime.execution.recovery.checkpoints import CheckpointFragment
from openprogram.runtime.execution.driver import DriverRegistry
from openprogram.runtime.execution.model import CapabilitySet, CommandKind, ExecutionStatus
from openprogram.runtime.execution.store import ExecutionConflict, ExecutionStore
from openprogram.runtime.execution.waits import DurableWaitStore, WaitStatus


def _active_execution(
    tmp_path, *, execution_id="exec_wait", attempt_id="attempt_wait", session_id=None,
):
    executions = ExecutionStore(tmp_path / "executions.db")
    revision = executions.create_revision(manifest={"entrypoint": "chat"})
    session_id = session_id or ("session_wait" if execution_id == "exec_wait" else f"session_{execution_id}")
    execution = executions.create_execution(
        execution_id=execution_id, run_id=f"run_{execution_id}", session_id=session_id,
        revision_id=revision.revision_id,
        capabilities=CapabilitySet(
            pause=True,
            safe_point_kinds=("agent.provider.decision.after",),
            state_schema_version=1,
        ),
    )
    attempts = AttemptStore(executions)
    leased, reserved = attempts.lease(
        execution.execution_id, expected_version=execution.status_version,
        owner_id=f"worker_{execution_id}", attempt_id=attempt_id,
    )
    attempt, execution = attempts.activate(
        leased.attempt_id, generation=leased.generation,
        expected_execution_version=reserved.status_version,
    )
    return executions, attempts, execution, attempt


def test_open_wait_is_execution_owned_and_reconnect_readable(tmp_path) -> None:
    executions, _attempts, execution, attempt = _active_execution(tmp_path)
    waits = DurableWaitStore(executions)

    wait = waits.open_wait(
        execution_id=execution.execution_id, attempt_id=attempt.attempt_id,
        generation=attempt.generation, kind="ask",
        request={"prompt": "Continue?", "options": ["yes", "no"]},
        policy_snapshot={"version": 1, "decline": "raise"}, expires_at=9_999_999_999,
    )

    assert wait.status is WaitStatus.OPEN
    assert wait.execution_id == execution.execution_id
    assert wait.attempt_id == attempt.attempt_id
    assert wait.generation == attempt.generation
    restored = DurableWaitStore(ExecutionStore(tmp_path / "executions.db")).get_wait(wait.wait_id)
    assert restored is not None
    assert restored.request["prompt"] == "Continue?"
    assert restored.status is WaitStatus.OPEN


def test_answer_uses_exact_generation_and_is_idempotent(tmp_path) -> None:
    executions, attempts, execution, attempt = _active_execution(tmp_path)
    waits = DurableWaitStore(executions)
    wait = waits.open_wait(
        execution_id=execution.execution_id, attempt_id=attempt.attempt_id,
        generation=attempt.generation, kind="approval",
        request={"prompt": "Allow?"}, policy_snapshot={"version": 1},
        expires_at=9_999_999_999,
    )
    service = RuntimeControlService(executions, attempts, DriverRegistry())

    first = asyncio.run(service.request_wait_answer(
        command_id="answer_1", execution_id=execution.execution_id,
        expected_version=execution.status_version, actor={"surface": "test"},
        wait_id=wait.wait_id, generation=wait.claim_generation,
        answer={"answer": "allow", "scope": "once"},
    ))
    retry = asyncio.run(service.request_wait_answer(
        command_id="answer_1", execution_id=execution.execution_id,
        expected_version=execution.status_version, actor={"surface": "test"},
        wait_id=wait.wait_id, generation=wait.claim_generation,
        answer={"answer": "allow", "scope": "once"},
    ))

    resolved = waits.get_wait(wait.wait_id)
    assert resolved is not None and resolved.status is WaitStatus.RESOLVED
    assert resolved.answer == {"answer": "allow", "scope": "once"}
    assert first.command.kind is CommandKind.WAIT_ANSWER
    assert retry.command.status.value == "applied"
    with pytest.raises(ExecutionConflict) as raised:
        asyncio.run(service.request_wait_answer(
            command_id="answer_stale", execution_id=execution.execution_id,
            expected_version=execution.status_version, actor={"surface": "test"},
            wait_id=wait.wait_id, generation=wait.claim_generation + 1,
            answer="late",
        ))
    assert raised.value.code == "wait_generation"


def test_wait_answers_are_checked_against_request_and_approval_policy(tmp_path) -> None:
    executions, attempts, execution, attempt = _active_execution(tmp_path)
    waits = DurableWaitStore(executions)
    approval = waits.open_wait(
        execution_id=execution.execution_id, attempt_id=attempt.attempt_id,
        generation=attempt.generation, kind="approval",
        request={"prompt": "Allow?", "options": ["允许", "拒绝"], "allow_custom": False},
        policy_snapshot={"version": 1, "kind": "approval", "allowed_scopes": ["once"]},
        expires_at=9_999_999_999,
    )
    service = RuntimeControlService(executions, attempts, DriverRegistry())

    for command_id, invalid in (("approval-bool", True), ("approval-scope", {"answer": "approve", "scope": "root"}), ("approval-shape", {"scope": "once"})):
        with pytest.raises(ExecutionConflict) as raised:
            asyncio.run(service.request_wait_answer(
                command_id=command_id, execution_id=execution.execution_id,
                expected_version=execution.status_version, actor={"surface": "test"},
                wait_id=approval.wait_id, generation=approval.claim_generation,
                answer=invalid,
            ))
        assert raised.value.code == "invalid_wait_answer"
    assert waits.get_wait(approval.wait_id).status is WaitStatus.OPEN

    choice = waits.open_wait(
        execution_id=execution.execution_id, attempt_id=attempt.attempt_id,
        generation=attempt.generation, kind="ask",
        request={"prompt": "Pick", "options": ["a"], "multi": False, "allow_custom": False},
        policy_snapshot={"version": 1, "kind": "ask"}, expires_at=9_999_999_999,
    )
    with pytest.raises(ExecutionConflict) as raised:
        waits.resolve_with_command(
            command_id="choice-custom", execution_id=execution.execution_id,
            expected_version=execution.status_version, actor={"surface": "test"},
            kind=CommandKind.WAIT_ANSWER, wait_id=choice.wait_id,
            generation=choice.claim_generation, answer="custom",
        )
    assert raised.value.code == "invalid_wait_answer"


def test_reclaim_expired_claim_then_cancel_is_durable(tmp_path) -> None:
    executions, _attempts, execution, attempt = _active_execution(tmp_path)
    waits = DurableWaitStore(executions)
    wait = waits.open_wait(
        execution_id=execution.execution_id, attempt_id=attempt.attempt_id,
        generation=attempt.generation, kind="ask", request={"prompt": "x"},
        policy_snapshot={"version": 1}, expires_at=9_999_999_999,
    )
    assert waits.claim(wait.wait_id, generation=0, owner_id="dead-owner", lease_ttl_seconds=0.001)
    assert waits.reclaim_expired_claims(now=9_999_999_998) == 1
    reopened = waits.get_wait(wait.wait_id)
    assert reopened is not None and reopened.status is WaitStatus.OPEN
    assert reopened.claim_generation == 1
    assert waits.cancel_execution(execution.execution_id) == 1
    cancelled = waits.get_wait(wait.wait_id)
    assert cancelled is not None and cancelled.status is WaitStatus.CANCELLED


def test_startup_reclaims_claim_after_owner_is_fenced(tmp_path) -> None:
    from openprogram.runtime.execution.recovery.startup import recover_execution_startup

    executions, attempts, execution, attempt = _active_execution(tmp_path)
    waits = DurableWaitStore(executions)
    service = RuntimeControlService(executions, attempts, DriverRegistry())
    # The paused run goes on after the restart; one that ends there ends its waits.
    wait = service.open_wait_at_safe_point(
        execution_id=execution.execution_id, attempt_id=attempt.attempt_id,
        generation=attempt.generation, expected_version=execution.status_version,
        fragment=_decision_fragment(), kind="ask", request={"prompt": "x"},
        policy_snapshot={"version": 1}, expires_at=9_999_999_999,
    ).wait
    assert waits.claim(wait.wait_id, generation=0, owner_id="stopped-worker", lease_ttl_seconds=60)
    result = recover_execution_startup(control_service=service)
    reopened = waits.get_wait(wait.wait_id)
    assert result.waits_reclaimed == 1
    assert reopened is not None and reopened.status is WaitStatus.OPEN
    assert reopened.claim_generation == 1


def test_expired_wait_rejects_command_without_losing_timeout_record(tmp_path) -> None:
    executions, attempts, execution, attempt = _active_execution(tmp_path)
    waits = DurableWaitStore(executions)
    wait = waits.open_wait(
        execution_id=execution.execution_id, attempt_id=attempt.attempt_id,
        generation=attempt.generation, kind="ask", request={"prompt": "x"},
        policy_snapshot={"version": 1}, expires_at=9_999_999_999,
    )
    with executions._transaction() as connection:
        connection.update("execution_waits", {"expires_at": 1}, wait_id=wait.wait_id)
    dispatch = asyncio.run(RuntimeControlService(executions, attempts, DriverRegistry()).request_wait_answer(
        command_id="expired_answer", execution_id=execution.execution_id,
        expected_version=execution.status_version, actor={"surface": "test"},
        wait_id=wait.wait_id, generation=0, answer="late",
    ))
    assert dispatch.command.status.value == "rejected"
    assert dispatch.command.rejection_code == "wait_expired"
    assert waits.get_wait(wait.wait_id).status is WaitStatus.EXPIRED


def test_ws_public_command_requires_exact_wait_generation(monkeypatch, tmp_path) -> None:
    executions, attempts, execution, attempt = _active_execution(tmp_path)
    wait = DurableWaitStore(executions).open_wait(
        execution_id=execution.execution_id, attempt_id=attempt.attempt_id,
        generation=attempt.generation, kind="ask", request={"prompt": "x"},
        policy_snapshot={"version": 1}, expires_at=9_999_999_999,
    )
    service = RuntimeControlService(executions, attempts, DriverRegistry())
    monkeypatch.setattr(execution_module, "default_store", lambda: executions)
    monkeypatch.setattr(execution_module, "default_control_service", lambda: service)
    from openprogram.interfaces.server.websocket_actions.runtime import submit_execution_control
    from openprogram.runtime.permissions.authority import owner_authority

    command, updated = asyncio.run(submit_execution_control(
        {
            "type": "execution.command", "action": "execution.wait.answer",
            "command_id": "ws_answer", "execution_id": execution.execution_id,
            "expected_version": execution.status_version,
            "payload": {"wait_id": wait.wait_id, "generation": wait.claim_generation, "answer": "yes"},
        },
        "wait_answer",
        actor=owner_authority("owner/install/0123456789abcdef"),
        bound_session="session_wait",
    ))
    assert command.kind is CommandKind.WAIT_ANSWER
    assert command.status.value == "applied"
    assert updated.execution_id == execution.execution_id


class _WebSocket:
    def __init__(self) -> None:
        from openprogram.runtime.permissions.authority import owner_authority

        self.frames: list[dict] = []
        self.scope = {"state": {"authority": owner_authority("owner/install/0123456789abcdef")}}

    async def send_text(self, text: str) -> None:
        self.frames.append(json.loads(text))


@pytest.fixture
def paused_approval(monkeypatch, tmp_path):
    """An execution paused on an approval; ``activated`` lists its continuations."""
    executions, attempts, execution, attempt = _active_execution(tmp_path)
    activated: list[str] = []

    async def activate(next_attempt, _activation):
        activated.append(next_attempt.execution_id)

    service = RuntimeControlService(executions, attempts, DriverRegistry(), activator=activate)
    suspended = service.open_wait_at_safe_point(
        execution_id=execution.execution_id, attempt_id=attempt.attempt_id,
        generation=attempt.generation, expected_version=execution.status_version,
        fragment=_decision_fragment(), kind="approval", request={"prompt": "Allow?"},
        policy_snapshot={
            "version": 1, "kind": "approval", "allowed_scopes": ["once"],
            "on_answer": "continue", "on_decline": "continue", "on_timeout": "fail",
        },
        expires_at=9_999_999_999, wait_id="wait_phone",
    )
    monkeypatch.setattr(execution_module, "default_store", lambda: executions)
    monkeypatch.setattr(execution_module, "default_control_service", lambda: service)
    return executions, suspended, activated


def _submit_over_ws(action: str, execution, payload: dict, *, command_id: str = "phone-command") -> dict:
    """Send one command through the WebSocket handler; returns its result."""
    from openprogram.interfaces.server.websocket_actions import runtime

    ws = _WebSocket()
    asyncio.run(runtime.ACTIONS[action](ws, {
        "type": "execution.command", "action": action, "command_id": command_id,
        "execution_id": execution.execution_id, "expected_version": execution.status_version,
        "payload": payload,
    }))
    return next(
        frame["command"] for frame in ws.frames if frame["type"] == "execution.command.updated"
    )


# The payloads of the iOS versions already released, field for field.
_RELEASED_PHONE_PAYLOADS = [
    ("execution.wait.answer", {"answer": {"answer": "approve", "scope": "once"}}, WaitStatus.RESOLVED),
    ("execution.wait.decline", {"reason": "declined"}, WaitStatus.DECLINED),
]


@pytest.mark.parametrize("generation_field", ["wait_generation", "generation"])
@pytest.mark.parametrize("action, decision, closed_as", _RELEASED_PHONE_PAYLOADS)
def test_phone_decision_closes_the_wait_and_continues_the_execution(
    paused_approval, action, decision, closed_as, generation_field,
) -> None:
    executions, suspended, activated = paused_approval

    command = _submit_over_ws(action, suspended.execution, {
        "wait_id": suspended.wait.wait_id,
        generation_field: suspended.wait.claim_generation, **decision,
    })

    assert (command["status"], command["rejection_code"]) == ("applied", None)
    assert DurableWaitStore(executions).get_wait("wait_phone").status is closed_as
    assert executions.get_execution(suspended.execution.execution_id).status.value == "running"
    assert activated == [suspended.execution.execution_id]


@pytest.mark.parametrize("action, payload", [
    ("execution.wait.answer", {"wait_generation": 0, "generation": 0, "answer": "approve"}),
    ("execution.wait.decline", {"wait_generation": 0, "generation": 0}),
    ("execution.wait.answer", {"wait_generation": 0, "answer": "approve", "claim_generation": 0}),
    ("execution.wait.answer", {"waitGeneration": 0, "answer": "approve"}),
    ("execution.wait.answer", {"wait_generation": "0", "answer": "approve"}),
    ("execution.wait.decline", {"wait_generation": 0, "answer": "approve"}),
    ("execution.pause", {"wait_generation": 0}),
    ("execution.continue", {"wait_generation": 0}),
    ("execution.steer", {"wait_generation": 0, "message": "go on"}),
    ("execution.cancel", {"wait_generation": 0}),
])
def test_other_unknown_payload_fields_stay_refused(paused_approval, action, payload) -> None:
    executions, suspended, activated = paused_approval
    if action.startswith("execution.wait."):
        payload = {"wait_id": suspended.wait.wait_id, **payload}

    command = _submit_over_ws(action, suspended.execution, payload)

    assert (command["status"], command["rejection_code"]) == ("rejected", "invalid_payload")
    assert DurableWaitStore(executions).get_wait("wait_phone").status is WaitStatus.OPEN
    assert activated == []


def test_released_phone_answer_to_a_closed_wait_is_refused(paused_approval) -> None:
    executions, suspended, activated = paused_approval
    action, decision, _closed_as = _RELEASED_PHONE_PAYLOADS[0]
    payload = {"wait_id": suspended.wait.wait_id, "wait_generation": 0, **decision}
    assert _submit_over_ws(action, suspended.execution, payload, command_id="first")["status"] == "applied"
    current = executions.get_execution(suspended.execution.execution_id)

    late = _submit_over_ws(action, current, payload, command_id="second")

    assert (late["status"], late["rejection_code"]) == ("rejected", "wait_generation")
    assert activated == [suspended.execution.execution_id]


@pytest.mark.parametrize("resent_field", ["wait_generation", "generation"])
def test_answer_sent_again_after_a_reconnect_gets_the_stored_result(paused_approval, resent_field) -> None:
    """The phone repeats an unanswered command, with its id, on the next connection."""
    executions, suspended, activated = paused_approval
    action, decision, _closed_as = _RELEASED_PHONE_PAYLOADS[0]
    payload = {"wait_id": suspended.wait.wait_id, **decision}
    generation = suspended.wait.claim_generation

    first = _submit_over_ws(action, suspended.execution, {**payload, "generation": generation})
    again = _submit_over_ws(action, suspended.execution, {**payload, resent_field: generation})

    assert (first["status"], again["status"]) == ("applied", "applied")
    assert again["result_version"] == first["result_version"]
    assert activated == [suspended.execution.execution_id]


def test_wait_safe_point_publishes_checkpoint_and_releases_owner_atomically(tmp_path) -> None:
    executions, attempts, execution, attempt = _active_execution(tmp_path)
    service = RuntimeControlService(executions, attempts, DriverRegistry())
    observed = []
    service.set_wait_suspension_observer(
        lambda suspension: observed.append(
            (suspension.execution.status.value, suspension.execution.current_attempt_id)
        )
    )

    suspended = service.open_wait_at_safe_point(
        execution_id=execution.execution_id,
        attempt_id=attempt.attempt_id,
        generation=attempt.generation,
        expected_version=execution.status_version,
        fragment=CheckpointFragment(
            safe_point_kind="agent.provider.decision.after",
            frontier=({"step_id": "provider:decision", "phase": "after_provider"},),
            state_refs={"continuation": {"version": 1}},
        ),
        kind="approval",
        request={"prompt": "Allow?"},
        policy_snapshot={"version": 1, "on_answer": "continue", "on_decline": "fail", "on_timeout": "fail"},
        expires_at=9_999_999_999,
        wait_id="wait_safe_point",
    )

    assert suspended.wait.checkpoint_id == suspended.checkpoint.checkpoint_id
    assert suspended.execution.status.value == "paused"
    assert suspended.execution.current_attempt_id is None
    assert attempts.get(attempt.attempt_id).status.value == "ended"
    restored = DurableWaitStore(ExecutionStore(tmp_path / "executions.db")).get_wait("wait_safe_point")
    assert restored is not None
    assert restored.checkpoint_id == suspended.checkpoint.checkpoint_id
    assert restored.status is WaitStatus.OPEN
    assert observed == [("paused", None)]


def test_answer_reactivates_exact_wait_checkpoint_without_replaying_wait_attempt(tmp_path) -> None:
    executions, attempts, execution, attempt = _active_execution(tmp_path)
    activated = []

    async def activate(next_attempt, activation):
        activated.append((next_attempt, activation.checkpoint))
        return None

    service = RuntimeControlService(
        executions, attempts, DriverRegistry(), activator=activate,
    )
    suspended = service.open_wait_at_safe_point(
        execution_id=execution.execution_id,
        attempt_id=attempt.attempt_id,
        generation=attempt.generation,
        expected_version=execution.status_version,
        fragment=CheckpointFragment(
            safe_point_kind="agent.provider.decision.after",
            frontier=({"step_id": "provider:decision", "phase": "after_provider"},),
            state_refs={"continuation": {"version": 1}},
        ),
        kind="ask",
        request={"prompt": "Continue?"},
        policy_snapshot={"version": 1, "on_answer": "continue", "on_decline": "fail", "on_timeout": "fail"},
        expires_at=9_999_999_999,
        wait_id="wait_resume",
    )

    dispatch = asyncio.run(service.request_wait_answer(
        command_id="answer_resume", execution_id=execution.execution_id,
        expected_version=suspended.execution.status_version, actor={"surface": "test"},
        wait_id=suspended.wait.wait_id, generation=suspended.wait.claim_generation,
        answer="yes",
    ))

    assert dispatch.command.status.value == "applied"
    assert dispatch.execution.status.value == "running"
    assert len(activated) == 1
    next_attempt, checkpoint = activated[0]
    assert next_attempt.attempt_id != attempt.attempt_id
    assert checkpoint.checkpoint_id == suspended.checkpoint.checkpoint_id
    assert DurableWaitStore(executions).get_wait("wait_resume").outcome == "answered"


@pytest.mark.parametrize("resume_blocked", [False, True])
def test_startup_recovers_committed_wait_outcome_once(tmp_path, resume_blocked) -> None:
    from openprogram.runtime.execution.recovery.startup import recover_execution_startup

    executions, attempts, execution, attempt = _active_execution(tmp_path)
    activations = []

    async def activate(next_attempt, activation):
        activations.append((next_attempt.attempt_id, activation.checkpoint.checkpoint_id))
        return None

    service = RuntimeControlService(executions, attempts, DriverRegistry(), activator=activate)
    suspended = service.open_wait_at_safe_point(
        execution_id=execution.execution_id,
        attempt_id=attempt.attempt_id,
        generation=attempt.generation,
        expected_version=execution.status_version,
        fragment=CheckpointFragment(
            safe_point_kind="agent.provider.decision.after",
            frontier=({"step_id": "provider:decision", "phase": "after_provider"},),
            state_refs={"continuation": {"version": 1}},
        ),
        kind="ask",
        request={"prompt": "Continue?"},
        policy_snapshot={"version": 1, "on_answer": "continue", "on_decline": "fail", "on_timeout": "fail"},
        expires_at=9_999_999_999,
        wait_id="wait_restart",
    )
    DurableWaitStore(executions).resolve_with_command(
        command_id="answer_before_restart", execution_id=execution.execution_id,
        expected_version=suspended.execution.status_version, actor={"surface": "test"},
        kind=CommandKind.WAIT_ANSWER, wait_id="wait_restart", generation=0,
        answer="yes",
    )

    if resume_blocked:
        # A prior resume already checked and rejected an incompatible runtime.
        # The old answer must not repeatedly trigger that operation on restart.
        with executions._transaction() as connection:
            connection.update(
                "executions", {"reason_code": "continuation_contract_mismatch"},
                execution_id=execution.execution_id,
            )
    recover_execution_startup(control_service=service)
    # The saga scan is safe to repeat while the resumed owner is active.
    asyncio.run(service.recover_wait_outcomes())

    if resume_blocked:
        assert activations == []
        assert executions.get_execution(execution.execution_id).reason_code == "continuation_contract_mismatch"
        return
    assert len(activations) == 1
    assert activations[0][1] == suspended.checkpoint.checkpoint_id
    assert executions.get_execution(execution.execution_id).status.value == "running"


def test_timeout_policy_is_persisted_and_settled_on_startup(tmp_path) -> None:
    from openprogram.runtime.execution.recovery.startup import recover_execution_startup

    executions, attempts, execution, attempt = _active_execution(tmp_path)
    service = RuntimeControlService(executions, attempts, DriverRegistry())
    suspended = service.open_wait_at_safe_point(
        execution_id=execution.execution_id,
        attempt_id=attempt.attempt_id,
        generation=attempt.generation,
        expected_version=execution.status_version,
        fragment=CheckpointFragment(
            safe_point_kind="agent.provider.decision.after",
            frontier=({"step_id": "provider:decision", "phase": "after_provider"},),
            state_refs={"continuation": {"version": 1}},
        ),
        kind="approval",
        request={"prompt": "Allow?"},
        policy_snapshot={"version": 1, "on_answer": "continue", "on_decline": "fail", "on_timeout": "fail"},
        expires_at=9_999_999_999,
        wait_id="wait_timeout",
    )
    with executions._transaction() as connection:
        connection.update("execution_waits", {"expires_at": 1}, wait_id=suspended.wait.wait_id)

    recover_execution_startup(control_service=service)

    timed_out = DurableWaitStore(executions).get_wait("wait_timeout")
    assert timed_out is not None and timed_out.status is WaitStatus.EXPIRED
    assert executions.get_execution(execution.execution_id).status.value == "failed"


def test_no_deadline_wait_survives_long_delay_and_store_reopen(tmp_path):
    executions, attempts, execution, attempt = _active_execution(tmp_path)
    waits = DurableWaitStore(executions)
    wait = waits.open_wait(
        execution_id=execution.execution_id, attempt_id=attempt.attempt_id,
        generation=attempt.generation, kind='approval',
        request={'prompt': 'Allow?'}, policy_snapshot={'version': 1}, expires_at=0,
    )
    restored = DurableWaitStore(ExecutionStore(tmp_path / 'executions.db'))
    assert restored.expire_due(now=wait.created_at + 86400 * 365) == 0
    assert restored.get_wait(wait.wait_id).status is WaitStatus.OPEN
    service = RuntimeControlService(executions, attempts, DriverRegistry())
    result = asyncio.run(service.request_wait_answer(
        command_id='long_wait_answer', execution_id=execution.execution_id,
        expected_version=execution.status_version, actor={'surface': 'test'},
        wait_id=wait.wait_id, generation=0, answer={'answer': 'allow', 'scope': 'once'},
    ))
    assert result.command.status.value == 'applied'


def test_a_system_access_wait_starts_the_settings_guide_once(tmp_path, monkeypatch):
    from openprogram.host.system_access import guide
    started = []
    monkeypatch.setattr(guide, "start_for_wait", lambda wait_id, required: started.append((wait_id, required)))
    executions, attempts, execution, attempt = _active_execution(tmp_path)
    service = RuntimeControlService(executions, attempts, DriverRegistry())
    service.open_wait_at_safe_point(
        execution_id=execution.execution_id, attempt_id=attempt.attempt_id,
        generation=attempt.generation, expected_version=execution.status_version,
        fragment=_decision_fragment(), kind="system_access",
        request={"tool": "computer_use", "required_capabilities": ["screen_recording", "accessibility"]},
        policy_snapshot={"version": 1, "kind": "system_access", "on_grant": "continue"},
        expires_at=0, wait_id="wait_guided",
    )
    assert started == [("wait_guided", ["screen_recording", "accessibility"])]

    other_executions, other_attempts, other, other_attempt = _active_execution(
        tmp_path / "ask", execution_id="exec_ask")
    _suspend_ask(RuntimeControlService(other_executions, other_attempts, DriverRegistry()),
                 other, other_attempt, "wait_question")
    assert len(started) == 1


def test_system_access_wait_is_worker_resolved_and_cannot_accept_question_answer(tmp_path):
    executions, attempts, execution, attempt = _active_execution(tmp_path)
    service = RuntimeControlService(executions, attempts, DriverRegistry())
    suspended = service.open_wait_at_safe_point(
        execution_id=execution.execution_id, attempt_id=attempt.attempt_id,
        generation=attempt.generation, expected_version=execution.status_version,
        fragment=_decision_fragment(), kind="system_access",
        request={"tool": "gui_agent", "required_capabilities": ["screen_recording"]},
        policy_snapshot={"version": 1, "kind": "system_access", "on_grant": "continue"},
        expires_at=0, wait_id="wait_system_access",
    )
    waits = DurableWaitStore(executions)

    with pytest.raises(ExecutionConflict) as raised:
        waits.resolve_with_command(
            command_id="system-answer", execution_id=execution.execution_id,
            expected_version=suspended.execution.status_version, actor={"surface": "test"},
            kind=CommandKind.WAIT_ANSWER, wait_id=suspended.wait.wait_id,
            generation=suspended.wait.claim_generation, answer={"answer": "allow", "scope": "once"},
        )
    assert raised.value.code == "invalid_wait_command"
    assert waits.get_wait(suspended.wait.wait_id).status is WaitStatus.OPEN
    with pytest.raises(ExecutionConflict) as declined:
        waits.resolve_with_command(
            command_id="system-decline", execution_id=execution.execution_id,
            expected_version=suspended.execution.status_version, actor={"surface": "test"},
            kind=CommandKind.WAIT_DECLINE, wait_id=suspended.wait.wait_id,
            generation=suspended.wait.claim_generation, answer="no",
        )
    assert declined.value.code == "invalid_wait_command"

    resolved = waits.resolve_system_access(
        suspended.wait.wait_id,
        report={"capabilities": [{"id": "screen_recording", "status": "granted"}]},
        owner_id="worker-test",
    )
    assert resolved is not None
    assert resolved.status is WaitStatus.RESOLVED
    assert resolved.outcome == "granted"
    restored = DurableWaitStore(ExecutionStore(tmp_path / "executions.db")).get_wait(
        suspended.wait.wait_id
    )
    assert restored is not None and restored.outcome == "granted"


def test_system_access_wait_unknown_or_cancelled_never_resumes(tmp_path):
    executions, attempts, execution, attempt = _active_execution(tmp_path)
    service = RuntimeControlService(executions, attempts, DriverRegistry())
    suspended = service.open_wait_at_safe_point(
        execution_id=execution.execution_id, attempt_id=attempt.attempt_id,
        generation=attempt.generation, expected_version=execution.status_version,
        fragment=_decision_fragment(), kind="system_access",
        request={"tool": "gui_agent", "required_capabilities": ["accessibility"]},
        policy_snapshot={"version": 1, "kind": "system_access", "on_grant": "continue"},
        expires_at=0, wait_id="wait_system_cancelled",
    )
    waits = DurableWaitStore(executions)
    assert waits.resolve_system_access(
        suspended.wait.wait_id,
        report={"capabilities": [{"id": "accessibility", "status": "unknown"}]},
        owner_id="worker-test",
    ) is None
    assert waits.get_wait(suspended.wait.wait_id).status is WaitStatus.OPEN
    assert waits.cancel_execution(execution.execution_id) == 1
    assert waits.resolve_system_access(
        suspended.wait.wait_id,
        report={"capabilities": [{"id": "accessibility", "status": "granted"}]},
        owner_id="worker-test",
    ) is None
    assert waits.get_wait(suspended.wait.wait_id).status is WaitStatus.CANCELLED


def test_system_access_grant_recovery_resumes_same_checkpoint_once(tmp_path):
    executions, attempts, execution, attempt = _active_execution(tmp_path)
    activations = []

    async def activate(next_attempt, activation):
        activations.append((next_attempt.attempt_id, activation.checkpoint.checkpoint_id))

    service = RuntimeControlService(
        executions, attempts, DriverRegistry(), activator=activate,
    )
    suspended = service.open_wait_at_safe_point(
        execution_id=execution.execution_id, attempt_id=attempt.attempt_id,
        generation=attempt.generation, expected_version=execution.status_version,
        fragment=_decision_fragment(), kind="system_access",
        request={"tool": "gui_agent", "required_capabilities": ["screen_recording"]},
        policy_snapshot={"version": 1, "kind": "system_access", "on_grant": "continue"},
        expires_at=0, wait_id="wait_system_resume",
    )
    waits = DurableWaitStore(executions)
    waits.resolve_system_access(
        suspended.wait.wait_id,
        report={"capabilities": [{"id": "screen_recording", "status": "granted"}]},
        owner_id="worker-test",
    )

    asyncio.run(service.recover_wait_outcomes())
    asyncio.run(service.recover_wait_outcomes())
    assert len(activations) == 1
    assert activations[0][1] == suspended.checkpoint.checkpoint_id


def test_system_access_reconciliation_uses_one_fresh_report_per_pass(tmp_path, monkeypatch):
    executions, attempts, execution, attempt = _active_execution(tmp_path)
    _, _, execution_two, attempt_two = _active_execution(
        tmp_path, execution_id="exec_wait_two", attempt_id="attempt_wait_two",
    )
    activations = []

    async def activate(next_attempt, activation):
        activations.append((next_attempt.attempt_id, activation.checkpoint.checkpoint_id))

    service = RuntimeControlService(
        executions, attempts, DriverRegistry(), activator=activate,
    )
    suspended = service.open_wait_at_safe_point(
        execution_id=execution.execution_id, attempt_id=attempt.attempt_id,
        generation=attempt.generation, expected_version=execution.status_version,
        fragment=_decision_fragment(), kind="system_access",
        request={"tool": "gui_agent", "required_capabilities": ["screen_recording"]},
        policy_snapshot={"version": 1, "kind": "system_access", "on_grant": "continue"},
        expires_at=0, wait_id="wait_system_fresh_report",
    )
    suspended_two = service.open_wait_at_safe_point(
        execution_id=execution_two.execution_id, attempt_id=attempt_two.attempt_id,
        generation=attempt_two.generation, expected_version=execution_two.status_version,
        fragment=_decision_fragment(), kind="system_access",
        request={"tool": "gui_agent", "required_capabilities": ["screen_recording"]},
        policy_snapshot={"version": 1, "kind": "system_access", "on_grant": "continue"},
        expires_at=0, wait_id="wait_system_fresh_report_two",
    )
    reports = []
    monkeypatch.setattr(
        "openprogram.host.system_access.report",
        lambda: reports.append("fresh") or {
            "capabilities": [{"id": "screen_recording", "status": "granted"}],
        },
    )

    asyncio.run(service.recover_wait_outcomes())
    asyncio.run(service.recover_wait_outcomes())

    assert reports == ["fresh"]
    assert len(activations) == 2
    assert {checkpoint_id for _, checkpoint_id in activations} == {
        suspended.checkpoint.checkpoint_id, suspended_two.checkpoint.checkpoint_id,
    }


def test_system_access_wait_with_restart_required_keeps_wait_open_and_schedules_restart(tmp_path, monkeypatch):
    executions, attempts, execution, attempt = _active_execution(tmp_path)
    activations = []
    restarts = []

    async def activate(next_attempt, activation):
        activations.append(next_attempt.attempt_id)

    service = RuntimeControlService(
        executions, attempts, DriverRegistry(), activator=activate,
    )
    suspended = service.open_wait_at_safe_point(
        execution_id=execution.execution_id, attempt_id=attempt.attempt_id,
        generation=attempt.generation, expected_version=execution.status_version,
        fragment=_decision_fragment(), kind="system_access",
        request={"tool": "gui_agent", "required_capabilities": ["screen_recording"]},
        policy_snapshot={"version": 1, "kind": "system_access", "on_grant": "continue"},
        expires_at=0, wait_id="wait_system_restart_required",
    )
    monkeypatch.setattr(
        "openprogram.host.system_access.report",
        lambda: {
            "capabilities": [
                {"id": "screen_recording", "status": "granted", "restart_required": True},
            ],
        },
    )
    monkeypatch.setattr(
        "openprogram.host.system_access.schedule_worker_restart_for_permission",
        lambda: restarts.append("restart") or True,
    )

    asyncio.run(service.recover_wait_outcomes())
    assert activations == []
    assert restarts == ["restart"]
    assert DurableWaitStore(executions).get_wait(suspended.wait.wait_id).status is WaitStatus.OPEN



@pytest.mark.parametrize('change', ['unchanged', 'modified', 'deleted'])
def test_file_approval_rechecks_durable_state_on_resume(tmp_path, monkeypatch, change):
    from types import SimpleNamespace
    from openprogram.runtime.permissions.approvals.approval import await_user_approval
    from openprogram.runtime.permissions.approvals.file_state import capture
    from openprogram.runtime.conversation.run_control import set_preapproved_wait_id, reset_preapproved_wait_id
    path = tmp_path / 'approved.txt'
    path.write_text('original')
    args = {'file_path': str(path), 'content': 'replacement'}
    executions, attempts, execution, attempt = _active_execution(tmp_path)
    wait = DurableWaitStore(executions).open_wait(
        execution_id=execution.execution_id, attempt_id=attempt.attempt_id,
        generation=attempt.generation, kind='approval', expires_at=0,
        request={'prompt': 'Allow?', 'tool': 'write', 'args': args,
                 'file_preconditions': capture('write', args)},
        policy_snapshot={'version': 1},
    )
    service = RuntimeControlService(executions, attempts, DriverRegistry())
    asyncio.run(service.request_wait_answer(
        command_id='file_answer', execution_id=execution.execution_id,
        expected_version=execution.status_version, actor={'surface': 'test'},
        wait_id=wait.wait_id, generation=0, answer={'answer': 'approve', 'scope': 'once'},
    ))
    if change == 'modified': path.write_text('user contents')
    if change == 'deleted': path.unlink()
    monkeypatch.setattr(execution_module, 'default_store', lambda: ExecutionStore(tmp_path / 'executions.db'))
    token = set_preapproved_wait_id(wait.wait_id)
    try:
        approved, reason, _ = asyncio.run(await_user_approval(
            req=SimpleNamespace(session_id=execution.session_id), tool_name='write', args=args, on_event=lambda _: None,
        ))
    finally:
        reset_preapproved_wait_id(token)
    assert approved is (change == 'unchanged')
    if change == 'deleted':
        assert 'no longer exists' in reason
        assert not path.exists()
    if change == 'modified': assert path.read_text() == 'user contents'


@pytest.mark.parametrize("way", ["chat", "signed link"])
def test_a_yes_runs_the_call_however_it_was_given(tmp_path, monkeypatch, way):
    from types import SimpleNamespace
    from openprogram.interfaces.channels.inbound._question_commands import _read_answer
    from openprogram.runtime.permissions.approvals.approval import await_user_approval
    from openprogram.runtime.permissions.approvals.escalation import ApprovalEscalationRouter
    from openprogram.runtime.conversation.run_control import set_preapproved_wait_id, reset_preapproved_wait_id
    executions, attempts, execution, attempt = _active_execution(tmp_path)
    wait = DurableWaitStore(executions).open_wait(
        execution_id=execution.execution_id, attempt_id=attempt.attempt_id,
        generation=attempt.generation, kind='approval', expires_at=0,
        request={'prompt': 'Allow?', 'options': ['允许', '拒绝'], 'tool': 'bash', 'args': {'command': 'ls'}},
        policy_snapshot={'version': 1},
    )
    if way == "chat":
        declined, value = _read_answer(SimpleNamespace(kind='approval', options=wait.request['options']), '1')
        assert not declined
        asyncio.run(RuntimeControlService(executions, attempts, DriverRegistry()).request_wait_answer(
            command_id='chat', execution_id=execution.execution_id,
            expected_version=execution.status_version, actor={'surface': 'test'},
            wait_id=wait.wait_id, generation=0, answer=value,
        ))
    else:
        router = ApprovalEscalationRouter(db_path=tmp_path / 'esc.db', signing_secret=b'x' * 32)
        try:
            claims = router.verify_and_consume_token(router.issue_signed_token(wait.wait_id, 'approve'))
            router.resolve_durable_wait(claims['wait_id'], decision=claims['decision'], scope=claims['scope'], store=executions)
        finally:
            router.close()
    monkeypatch.setattr(execution_module, 'default_store', lambda: ExecutionStore(tmp_path / 'executions.db'))
    token = set_preapproved_wait_id(wait.wait_id)
    try:
        assert asyncio.run(await_user_approval(
            req=SimpleNamespace(session_id=execution.session_id), tool_name='bash',
            args={'command': 'ls'}, on_event=lambda _: None,
        )) == (True, None, 'once')
    finally:
        reset_preapproved_wait_id(token)


@pytest.mark.parametrize("reason", [None, "Keep build/; just run npm run build"])
def test_a_declined_approval_hands_the_users_reason_to_the_tool(tmp_path, monkeypatch, reason):
    from types import SimpleNamespace
    from openprogram.runtime.permissions.approvals.approval import UserDeclineReason, await_user_approval
    from openprogram.runtime.conversation.run_control import set_preapproved_wait_id, reset_preapproved_wait_id
    executions, attempts, execution, attempt = _active_execution(tmp_path)
    wait = DurableWaitStore(executions).open_wait(
        execution_id=execution.execution_id, attempt_id=attempt.attempt_id,
        generation=attempt.generation, kind='approval', expires_at=0,
        request={'prompt': 'Allow?', 'tool': 'bash', 'args': {'command': 'rm -rf build'}},
        policy_snapshot={'version': 1},
    )
    service = RuntimeControlService(executions, attempts, DriverRegistry())
    asyncio.run(service.request_wait_decline(
        command_id='deny', execution_id=execution.execution_id,
        expected_version=execution.status_version, actor={'surface': 'test'},
        wait_id=wait.wait_id, generation=0, reason=reason,
    ))
    monkeypatch.setattr(execution_module, 'default_store', lambda: ExecutionStore(tmp_path / 'executions.db'))
    token = set_preapproved_wait_id(wait.wait_id)
    try:
        approved, got, _ = asyncio.run(await_user_approval(
            req=SimpleNamespace(session_id=execution.session_id), tool_name='bash',
            args={'command': 'rm -rf build'}, on_event=lambda _: None,
        ))
    finally:
        reset_preapproved_wait_id(token)
    assert approved is False
    if reason is None:
        assert got is None
    else:
        assert isinstance(got, UserDeclineReason) and got == reason


def _decision_fragment(step_id: str = "provider:decision") -> CheckpointFragment:
    return CheckpointFragment(
        safe_point_kind="agent.provider.decision.after",
        frontier=({"step_id": step_id, "phase": "after_provider"},),
        state_refs={"continuation": {"version": 1}},
    )


def _suspend_ask(service, execution, attempt, wait_id, *, step_id="provider:decision", policy=None):
    return service.open_wait_at_safe_point(
        execution_id=execution.execution_id,
        attempt_id=attempt.attempt_id,
        generation=attempt.generation,
        expected_version=execution.status_version,
        fragment=_decision_fragment(step_id),
        kind="ask",
        request={"prompt": "Continue?"},
        policy_snapshot=policy or {
            "version": 1,
            "on_answer": "continue",
            "on_decline": "fail",
            "on_timeout": "fail",
        },
        expires_at=9_999_999_999,
        wait_id=wait_id,
    )


def _running_attempt(attempts, executions, execution_id):
    current = executions.get_execution(execution_id)
    assert current is not None and current.current_attempt_id is not None
    attempt = attempts.get(current.current_attempt_id)
    assert attempt is not None
    return current, attempt


def test_startup_ignores_historical_wait_resume_and_recovers_current_wait(
    tmp_path,
) -> None:
    from openprogram.runtime.execution.recovery.startup import recover_execution_startup

    executions, attempts, execution, attempt = _active_execution(tmp_path)
    activations = []

    async def activate(next_attempt, activation):
        activations.append((next_attempt.attempt_id, activation.checkpoint.checkpoint_id))
        return None

    service = RuntimeControlService(
        executions, attempts, DriverRegistry(), activator=activate,
    )
    first = _suspend_ask(service, execution, attempt, "wait_a")
    asyncio.run(service.request_wait_answer(
        command_id="answer_a", execution_id=execution.execution_id,
        expected_version=first.execution.status_version, actor={"surface": "test"},
        wait_id="wait_a", generation=first.wait.claim_generation, answer="yes",
    ))
    running, next_attempt = _running_attempt(attempts, executions, execution.execution_id)
    second = _suspend_ask(
        service, running, next_attempt, "wait_b", step_id="provider:decision:b",
    )
    first_resume = executions.get_command("wait-resume:wait_a:answered")
    assert first_resume is not None and first_resume.status.value == "applied"
    assert second.checkpoint.checkpoint_id != first.checkpoint.checkpoint_id
    assert len(activations) == 1

    recover_execution_startup(control_service=service)
    asyncio.run(service.recover_wait_outcomes())

    latest = executions.get_execution(execution.execution_id)
    assert latest is not None
    assert latest.status.value == "paused"
    assert latest.reason_code == "wait_open"
    assert latest.checkpoint_head_id == second.checkpoint.checkpoint_id
    assert latest.current_attempt_id is None
    assert DurableWaitStore(executions).get_wait("wait_b").status is WaitStatus.OPEN
    assert len(activations) == 1
    replayed = executions.get_command("wait-resume:wait_a:answered")
    assert replayed is not None
    assert replayed.expected_version == first_resume.expected_version
    assert replayed.status.value == "applied"

    DurableWaitStore(executions).resolve_with_command(
        command_id="answer_b_before_restart", execution_id=execution.execution_id,
        expected_version=latest.status_version, actor={"surface": "test"},
        kind=CommandKind.WAIT_ANSWER, wait_id="wait_b", generation=0,
        answer="yes",
    )
    recover_execution_startup(control_service=service)
    asyncio.run(service.recover_wait_outcomes())

    resumed = executions.get_execution(execution.execution_id)
    assert resumed is not None and resumed.status.value == "running"
    assert len(activations) == 2
    assert activations[1][1] == second.checkpoint.checkpoint_id


@pytest.mark.parametrize("stale_kind", ["fail", "cancel", "scheduler", "null_checkpoint"])
def test_stale_wait_outcome_does_not_own_later_wait_frontier(tmp_path, stale_kind) -> None:
    from openprogram.runtime.execution.recovery.startup import recover_execution_startup

    executions, attempts, execution, attempt = _active_execution(tmp_path)
    activations = []
    scheduled = []

    async def activate(next_attempt, activation):
        activations.append(next_attempt.attempt_id)
        return None

    service = RuntimeControlService(
        executions, attempts, DriverRegistry(), activator=activate,
    )
    if stale_kind in {"fail", "cancel"}:
        first = _suspend_ask(
            service, execution, attempt, "wait_a",
            policy={
                "version": 1,
                "on_answer": "continue",
                "on_decline": stale_kind,
                "on_timeout": "fail",
            },
        )
        DurableWaitStore(executions).resolve_with_command(
            command_id="decline_a", execution_id=execution.execution_id,
            expected_version=first.execution.status_version, actor={"surface": "test"},
            kind=CommandKind.WAIT_DECLINE, wait_id="wait_a", generation=0,
        )
        asyncio.run(service.request_continue(
            command_id="continue_after_stale_a",
            execution_id=execution.execution_id,
            expected_version=first.execution.status_version,
            actor={"surface": "test"},
        ))
    else:
        first = _suspend_ask(service, execution, attempt, "wait_a")
        asyncio.run(service.request_wait_answer(
            command_id="answer_a", execution_id=execution.execution_id,
            expected_version=first.execution.status_version, actor={"surface": "test"},
            wait_id="wait_a", generation=first.wait.claim_generation, answer="yes",
        ))
    running, next_attempt = _running_attempt(attempts, executions, execution.execution_id)
    second = _suspend_ask(
        service, running, next_attempt, "wait_b", step_id="provider:decision:b",
    )
    if stale_kind == "null_checkpoint":
        with executions._transaction() as connection:
            connection.update("execution_waits", {"checkpoint_id": None}, wait_id="wait_a")
    if stale_kind == "scheduler":
        service.set_wait_resume_scheduler(lambda wait, _execution: scheduled.append(wait.wait_id))

    recover_execution_startup(control_service=service)
    asyncio.run(service.recover_wait_outcomes())

    latest = executions.get_execution(execution.execution_id)
    assert latest is not None
    assert latest.status.value == "paused"
    assert latest.reason_code == "wait_open"
    assert latest.checkpoint_head_id == second.checkpoint.checkpoint_id
    assert DurableWaitStore(executions).get_wait("wait_b").status is WaitStatus.OPEN
    assert scheduled == []
    assert executions.get_command("wait-cancel:wait_a:declined") is None


@pytest.mark.parametrize("answer_latest", [False, True])
def test_recovery_only_applies_outcome_for_current_wait_checkpoint(tmp_path, answer_latest):
    executions, attempts, execution, attempt = _active_execution(tmp_path)
    activated = []

    async def activate(next_attempt, activation):
        activated.append(next_attempt)

    service = RuntimeControlService(executions, attempts, DriverRegistry(), activator=activate)

    def suspend(current, owner, wait_id):
        return service.open_wait_at_safe_point(
            execution_id=current.execution_id, attempt_id=owner.attempt_id,
            generation=owner.generation, expected_version=current.status_version,
            fragment=CheckpointFragment(
                safe_point_kind="agent.provider.decision.after",
                frontier=({"step_id": wait_id, "phase": "after_provider"},),
                state_refs={"continuation": {"version": 1}},
            ),
            kind="ask", request={"prompt": wait_id},
            policy_snapshot={"version": 1, "on_answer": "continue", "on_decline": "fail"},
            expires_at=0, wait_id=wait_id,
        )

    first = suspend(execution, attempt, "first")
    answered = asyncio.run(service.request_wait_answer(
        command_id="answer-first", execution_id=execution.execution_id,
        expected_version=first.execution.status_version, actor={"surface": "test"},
        wait_id="first", generation=0, answer="yes",
    ))
    second = suspend(answered.execution, activated[-1], "second")
    if answer_latest:
        DurableWaitStore(executions).resolve_with_command(
            command_id="answer-second", execution_id=execution.execution_id,
            expected_version=second.execution.status_version, actor={"surface": "test"},
            kind=CommandKind.WAIT_ANSWER, wait_id="second", generation=0, answer="yes",
        )
    asyncio.run(service.recover_wait_outcomes())
    asyncio.run(service.recover_wait_outcomes())
    current = executions.get_execution(execution.execution_id)
    assert len(activated) == (2 if answer_latest else 1)
    assert current.checkpoint_head_id == second.checkpoint.checkpoint_id
    assert current.status.value == ("running" if answer_latest else "paused")
    assert DurableWaitStore(executions).get_wait("second").status.value == (
        "resolved" if answer_latest else "open"
    )


def test_an_open_system_access_wait_keeps_the_reconciler_probing(tmp_path):
    """Nothing announces a permission grant, so an open system-access wait is
    due again within a few seconds while a question with no deadline is not."""
    import time as _time
    from openprogram.runtime.execution.waits import SYSTEM_ACCESS_PROBE_SECONDS

    executions, attempts, execution, attempt = _active_execution(tmp_path)
    waits = DurableWaitStore(executions)
    assert waits.next_due() is None
    service = RuntimeControlService(executions, attempts, DriverRegistry())
    service.open_wait_at_safe_point(
        execution_id=execution.execution_id, attempt_id=attempt.attempt_id,
        generation=attempt.generation, expected_version=execution.status_version,
        fragment=_decision_fragment(), kind="system_access",
        request={"tool": "gui_agent", "required_capabilities": ["screen_recording"]},
        policy_snapshot={"version": 1, "kind": "system_access", "on_grant": "continue"},
        expires_at=0, wait_id="wait_probe",
    )
    due = waits.next_due()
    assert due is not None and due <= _time.time() + SYSTEM_ACCESS_PROBE_SECONDS


def test_an_outside_agents_question_and_its_withdrawal_follow_the_wire_definition(monkeypatch, tmp_path) -> None:
    from openprogram.runtime.permissions.approvals.live import LiveOwner, ask_live_questions
    from tests.support.wire_frames import check_frame

    executions, _attempts, execution, attempt = _active_execution(tmp_path)
    frames = []
    # The question goes through the turn's own sink, its end through the stream of every client.
    monkeypatch.setattr("openprogram.runtime.events.emit_ws_frame", frames.append)
    owner = LiveOwner(
        session_id=execution.session_id, execution_id=execution.execution_id, attempt_id=attempt.attempt_id,
        generation=attempt.generation, producer_id="outside", store=executions,
    )

    answer = ask_live_questions(owner, [{"prompt": "Which one?"}], publish=frames.append, ended=lambda: True)

    assert answer.outcome == "cancelled"
    assert [check_frame(frame).__name__ for frame in frames] == ["QuestionAskedFrame", "QuestionRejectedFrame"]


def _answer(executions, attempts, execution, wait):
    asyncio.run(RuntimeControlService(executions, attempts, DriverRegistry()).request_wait_answer(
        command_id="answer", execution_id=execution.execution_id,
        expected_version=executions.get_execution(execution.execution_id).status_version,
        actor={"surface": "test"}, wait_id=wait.wait_id, generation=wait.claim_generation,
        answer={"answer": "approve", "scope": "once"},
    ))


def _expire(executions, _attempts, _execution, _wait):
    # The reconciler looks more than once; the end is told once.
    DurableWaitStore(executions).expire_due(now=9_999_999_999)
    DurableWaitStore(executions).expire_due(now=9_999_999_999)


def _stop(executions, attempts, execution, _wait):
    service = RuntimeControlService(executions, attempts, DriverRegistry())
    service._accept_cancel(command_id="stop", execution_id=execution.execution_id, actor={"surface": "test"},
                           reason_code="cancel.user", expected_version=None)


def _fail(executions, _attempts, execution, _wait):
    executions.transition_execution(
        execution.execution_id, expected_version=execution.status_version,
        target=ExecutionStatus.FAILED, reason_code="provider_error",
    )


def _owner_gone(executions, _attempts, execution, wait):
    DurableWaitStore(executions).cancel_live_waits(
        execution_id=execution.execution_id, attempt_id=wait.attempt_id,
        generation=wait.generation, producer_id="p",
    )


@pytest.mark.parametrize("end, told", [
    (_answer, ("question.replied", None)),
    (_expire, ("question.rejected", "timeout")),
    (_stop, ("question.rejected", "cancelled")),
    (_fail, ("question.rejected", "cancelled")),
    (_owner_gone, ("question.rejected", "cancelled")),
])
def test_the_end_of_a_wait_is_told_once_to_every_client(monkeypatch, tmp_path, end, told) -> None:
    from openprogram.runtime.execution import waits as waits_module
    from tests.support.wire_frames import check_frame

    executions, attempts, execution, attempt = _active_execution(tmp_path)
    frames: list[dict] = []
    changed: list[tuple] = []
    escalation: list[str] = []
    monkeypatch.setattr("openprogram.runtime.events.emit_ws_frame", frames.append)
    monkeypatch.setattr(waits_module, "_WAIT_CHANGE_LISTENERS", {lambda *change: changed.append(change)})
    monkeypatch.setattr(waits_module, "_APPROVAL_WAIT_ON_RESOLVE",
                        lambda wait_id, *, decision, resolved_by: escalation.append(decision))
    wait = DurableWaitStore(executions).open_wait(
        execution_id=execution.execution_id, attempt_id=attempt.attempt_id,
        generation=attempt.generation, kind="approval",
        request={"prompt": "Allow?", "asked_in_session": "caller"},
        policy_snapshot={"version": 1, "mode": "live", "producer_id": "p", "allowed_scopes": ["once"]},
        expires_at=9_999_999_998,
    )
    changed.clear()

    end(executions, attempts, execution, wait)

    kind, reason = told
    [frame] = frames
    assert check_frame(frame)
    assert frame == {"type": kind, "data": {
        "id": wait.wait_id, "session_id": "caller", "execution_id": execution.execution_id,
        **({"reason": reason} if reason else {}),
    }}
    status = DurableWaitStore(executions).get_wait(wait.wait_id).status.value
    assert changed == [(status, wait.wait_id, execution.execution_id)]
    assert escalation == [{"resolved": "approve", "expired": "expired", "cancelled": "cancelled"}[status]]


def test_changing_mode_retracts_the_live_approval_for_connected_and_reconnecting_clients(tmp_path, monkeypatch):
    from openprogram.runtime.permissions.approvals import live
    from tests.support.wire_frames import check_frame

    executions, _, execution, attempt = _active_execution(tmp_path)
    owner = live.LiveOwner(execution.session_id, execution.execution_id, attempt.attempt_id,
                           attempt.generation, "harness", executions)
    waits = DurableWaitStore(executions)
    frames: list[dict] = []
    monkeypatch.setattr("openprogram.runtime.events.emit_ws_frame", frames.append)
    monkeypatch.setattr(live, "_MODE_CHECK_SECONDS", 0.0)
    opened: list[str] = []

    def choose_bypass():
        opened.extend(w.wait_id for w in waits.list_open(session_id=execution.session_id))
        return True

    decision = live.ask_live_approval(owner, tool="bash", arguments={"command": "make"},
                                      publish=frames.append, allowed_now=choose_bypass, timeout=10)
    assert decision.allowed and decision.scope == "once"
    asked, closed = frames
    assert asked["type"] == "question.asked"
    assert opened == [asked["data"]["id"]]
    assert check_frame(closed)
    assert closed == {"type": "question.rejected", "data": {
        "id": opened[0], "session_id": execution.session_id, "execution_id": execution.execution_id,
        "reason": "cancelled",
    }}
    assert waits.get_wait(opened[0]).status is WaitStatus.CANCELLED
    assert waits.list_open(session_id=execution.session_id) == []


@pytest.mark.parametrize("outcome", ["deny", "cancelled"])
def test_a_decision_committed_during_a_mode_check_is_not_overridden(tmp_path, monkeypatch, outcome):
    from openprogram.runtime.permissions.approvals import live

    executions, attempts, execution, attempt = _active_execution(tmp_path)
    owner = live.LiveOwner(execution.session_id, execution.execution_id, attempt.attempt_id,
                           attempt.generation, "harness", executions)
    waits = DurableWaitStore(executions)
    service = RuntimeControlService(executions, attempts, DriverRegistry())
    monkeypatch.setattr(live, "_MODE_CHECK_SECONDS", 0.0)

    def choose_bypass():
        [wait] = waits.list_open(session_id=execution.session_id)
        if outcome == "cancelled":
            _stop(executions, attempts, execution, wait)
            assert waits.get_wait(wait.wait_id).status is WaitStatus.CANCELLED
            return True
        asyncio.run(service.request_wait_decline(
            command_id="deny", execution_id=execution.execution_id,
            expected_version=executions.get_execution(execution.execution_id).status_version,
            actor={"surface": "test"}, wait_id=wait.wait_id, generation=wait.claim_generation, reason="no",
        ))
        assert waits.get_wait(wait.wait_id).status is WaitStatus.DECLINED
        return True

    decision = live.ask_live_approval(owner, tool="bash", arguments={"command": "make"},
                                      publish=lambda _: None, allowed_now=choose_bypass, timeout=10)
    assert decision.outcome == outcome
