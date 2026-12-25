from __future__ import annotations

import asyncio
from threading import Event, Thread

import pytest

from openprogram.runtime.execution.attempts import AttemptConflict, AttemptStore
from openprogram.runtime.execution.recovery.checkpoints import CheckpointFragment
from openprogram.runtime.execution.control import RuntimeControlService, submit_observed_cancel
from openprogram.runtime.execution.driver import (
    DriverAck,
    DriverBinding,
    DriverRegistry,
)
from openprogram.runtime.execution.recovery.effects import (
    EffectClassification,
    EffectStatus,
    EffectStore,
)
from openprogram.runtime.execution.model import (
    CapabilitySet,
    CommandKind,
    CommandStatus,
    ExecutionStatus,
)
from openprogram.runtime.execution.store import CommandConflict, ExecutionStore


class RecordingDriver:
    def __init__(self, executions: ExecutionStore, *, fail: bool = False):
        self.executions = executions
        self.fail = fail
        self.observed: list[tuple[str, ExecutionStatus, CommandStatus]] = []

    def capabilities(self) -> CapabilitySet:
        return CapabilitySet(pause=True)

    async def request_pause(self, handle, command_id: str) -> DriverAck:
        execution = self.executions.get_execution(handle["execution_id"])
        command = self.executions.get_command(command_id)
        assert execution is not None and command is not None
        self.observed.append(("pause", execution.status, command.status))
        if self.fail:
            raise RuntimeError("driver unavailable")
        return DriverAck(command_id=command_id, attempt_id=handle["attempt_id"])

    async def request_cancel(self, handle, command_id: str) -> DriverAck:
        execution = self.executions.get_execution(handle["execution_id"])
        command = self.executions.get_command(command_id)
        assert execution is not None and command is not None
        self.observed.append(("cancel", execution.status, command.status))
        if self.fail:
            raise RuntimeError("driver unavailable")
        return DriverAck(command_id=command_id, attempt_id=handle["attempt_id"])


def _execution(tmp_path, *, active: bool):
    executions = ExecutionStore(tmp_path / "executions.db")
    revision = executions.create_revision(manifest={"entrypoint": "chat"})
    execution = executions.create_execution(
        execution_id="exec_1",
        run_id="run_1",
        session_id="session_1",
        revision_id=revision.revision_id,
        capabilities=CapabilitySet(
            pause=True,
            safe_point_kinds=("action.after",),
            state_schema_version=1,
        ),
    )
    if not active:
        return executions, AttemptStore(executions), execution, None
    attempts = AttemptStore(executions)
    leased, reserved = attempts.lease(
        execution.execution_id,
        expected_version=execution.status_version,
        owner_id="worker_1",
        attempt_id="attempt_1",
    )
    active_attempt, running = attempts.activate(
        leased.attempt_id,
        generation=leased.generation,
        expected_execution_version=reserved.status_version,
    )
    return executions, attempts, running, active_attempt


def _bind(registry, execution, attempt, driver) -> None:
    registry.bind(
        DriverBinding(
            execution_id=execution.execution_id,
            attempt_id=attempt.attempt_id,
            generation=attempt.generation,
            driver=driver,
            handle={
                "execution_id": execution.execution_id,
                "attempt_id": attempt.attempt_id,
            },
        )
    )


def test_pause_intent_is_durable_before_driver_notification(tmp_path) -> None:
    executions, attempts, execution, attempt = _execution(tmp_path, active=True)
    registry = DriverRegistry()
    driver = RecordingDriver(executions)
    _bind(registry, execution, attempt, driver)
    service = RuntimeControlService(executions, attempts, registry)

    result = asyncio.run(
        service.request_pause(
            command_id="command_1",
            execution_id=execution.execution_id,
            expected_version=execution.status_version,
            actor={"surface": "test"},
        )
    )

    assert result.execution.status is ExecutionStatus.PAUSING
    assert result.command.status is CommandStatus.APPLYING
    assert result.delivered
    assert result.issue_code is None
    assert driver.observed == [
        ("pause", ExecutionStatus.PAUSING, CommandStatus.APPLYING)
    ]


def test_retried_pause_command_is_not_redispatched(tmp_path) -> None:
    executions, attempts, execution, attempt = _execution(tmp_path, active=True)
    registry = DriverRegistry()
    driver = RecordingDriver(executions)
    _bind(registry, execution, attempt, driver)
    service = RuntimeControlService(executions, attempts, registry)

    first = asyncio.run(
        service.request_pause(
            command_id="pause_1",
            execution_id=execution.execution_id,
            expected_version=execution.status_version,
            actor={"surface": "test"},
        )
    )
    retry = asyncio.run(
        service.request_pause(
            command_id="pause_1",
            execution_id=execution.execution_id,
            expected_version=execution.status_version,
            actor={"surface": "test"},
        )
    )

    assert retry.command == first.command
    assert retry.execution == first.execution
    assert not retry.delivered
    assert driver.observed == [
        ("pause", ExecutionStatus.PAUSING, CommandStatus.APPLYING)
    ]


def test_pause_without_local_owner_remains_durable_and_recoverable(tmp_path) -> None:
    executions, attempts, execution, _ = _execution(tmp_path, active=True)
    service = RuntimeControlService(executions, attempts, DriverRegistry())

    result = asyncio.run(
        service.request_pause(
            command_id="command_1",
            execution_id=execution.execution_id,
            expected_version=execution.status_version,
            actor={"surface": "test"},
        )
    )

    assert result.execution.status is ExecutionStatus.PAUSING
    assert result.command.status is CommandStatus.APPLYING
    assert not result.delivered
    assert result.issue_code == "owner_not_local"


@pytest.mark.parametrize(
    ("surface", "reason_code"),
    (("mcp", "request_cancelled"), ("acp", "prompt_cancel")),
)
def test_protocol_cancel_stale_success_replays_same_intent_id(
    tmp_path, surface, reason_code,
) -> None:
    executions, attempts, observed, attempt = _execution(tmp_path, active=True)
    registry = DriverRegistry()
    driver = RecordingDriver(executions)
    _bind(registry, observed, attempt, driver)
    service = RuntimeControlService(executions, attempts, registry)

    # The protocol observed the queued record before owner activation.
    stale_version = observed.status_version - 2
    result = asyncio.run(submit_observed_cancel(
        service,
        command_id=f"{surface}-cancel-intent",
        execution_id=observed.execution_id,
        expected_version=stale_version,
        actor={"surface": surface},
        reason_code=reason_code,
    ))
    duplicate = asyncio.run(submit_observed_cancel(
        service,
        command_id=f"{surface}-cancel-intent",
        execution_id=observed.execution_id,
        expected_version=stale_version,
        actor={"surface": surface},
        reason_code=reason_code,
    ))

    assert result.accepted and duplicate.accepted
    assert result.command is not None
    assert result.command.command_id == f"{surface}-cancel-intent"
    assert result.command.expected_version == observed.status_version
    assert duplicate.command == result.command
    assert result.execution is not None
    assert result.execution.status is ExecutionStatus.CANCELLING
    assert driver.observed == [
        ("cancel", ExecutionStatus.CANCELLING, CommandStatus.APPLYING)
    ]


def test_protocol_cancel_intent_collision_rejects_changed_reason_or_actor(
    tmp_path,
) -> None:
    executions, attempts, execution, _ = _execution(tmp_path, active=False)
    service = RuntimeControlService(executions, attempts, DriverRegistry())
    first = asyncio.run(submit_observed_cancel(
        service,
        command_id="shared-protocol-cancel",
        execution_id=execution.execution_id,
        expected_version=execution.status_version,
        actor={"surface": "mcp"},
        reason_code="request_cancelled",
    ))

    with pytest.raises(CommandConflict) as caught:
        asyncio.run(submit_observed_cancel(
            service,
            command_id="shared-protocol-cancel",
            execution_id=execution.execution_id,
            expected_version=execution.status_version,
            actor={"surface": "acp"},
            reason_code="prompt_cancel",
        ))

    assert first.accepted
    assert caught.value.code == "idempotency_collision"


def test_protocol_cancel_replay_and_late_terminal_cancel_do_not_create_local_intents(
    tmp_path,
) -> None:
    executions, attempts, execution, _ = _execution(tmp_path, active=False)
    service = RuntimeControlService(executions, attempts, DriverRegistry())

    first = asyncio.run(submit_observed_cancel(
        service,
        command_id="acp-cancel-intent",
        execution_id=execution.execution_id,
        expected_version=execution.status_version,
        actor={"surface": "acp"},
        reason_code="prompt_cancel",
    ))
    replay = asyncio.run(submit_observed_cancel(
        service,
        command_id="acp-cancel-intent",
        execution_id=execution.execution_id,
        expected_version=execution.status_version,
        actor={"surface": "acp"},
        reason_code="prompt_cancel",
    ))
    late = asyncio.run(submit_observed_cancel(
        service,
        command_id="acp-late-cancel-intent",
        execution_id=execution.execution_id,
        expected_version=first.execution.status_version,
        actor={"surface": "acp"},
        reason_code="prompt_cancel",
    ))

    assert first.accepted and replay.accepted
    assert replay.command == first.command
    assert late.accepted is False
    assert late.command is None
    assert late.execution is not None
    assert late.execution.status is ExecutionStatus.CANCELLED
    assert [item.command_id for item in executions.list_commands(execution.execution_id)] == [
        "acp-cancel-intent"
    ]


def test_queued_pause_and_cancel_finish_without_a_live_driver(tmp_path) -> None:
    executions, attempts, execution, _ = _execution(tmp_path, active=False)
    service = RuntimeControlService(executions, attempts, DriverRegistry())
    paused = asyncio.run(
        service.request_pause(
            command_id="pause_1",
            execution_id=execution.execution_id,
            expected_version=execution.status_version,
            actor={"surface": "test"},
        )
    )
    assert paused.execution.status is ExecutionStatus.PAUSED
    assert paused.command.status is CommandStatus.APPLIED
    repeated_pause = asyncio.run(
        service.request_pause(
            command_id="pause_1",
            execution_id=execution.execution_id,
            expected_version=execution.status_version,
            actor={"surface": "test"},
        )
    )
    assert repeated_pause.command == paused.command
    assert repeated_pause.execution == paused.execution
    assert not repeated_pause.delivered

    cancelled = asyncio.run(
        service.request_cancel(
            command_id="cancel_1",
            execution_id=execution.execution_id,
            expected_version=paused.execution.status_version,
            actor={"surface": "test"},
            reason_code="user_cancelled",
        )
    )
    assert cancelled.execution.status is ExecutionStatus.CANCELLED
    assert cancelled.command.status is CommandStatus.APPLIED
    repeated_cancel = asyncio.run(
        service.request_cancel(
            command_id="cancel_1",
            execution_id=execution.execution_id,
            expected_version=paused.execution.status_version,
            actor={"surface": "test"},
            reason_code="user_cancelled",
        )
    )
    assert repeated_cancel.command == cancelled.command
    assert repeated_cancel.execution == cancelled.execution
    assert not repeated_cancel.delivered


def test_cancel_delivery_dedupe_is_cleared_after_terminal_and_recovery(
    tmp_path, monkeypatch,
) -> None:
    executions, attempts, execution, attempt = _execution(tmp_path, active=True)
    owner_registry = DriverRegistry()
    owner_driver = RecordingDriver(executions)
    _bind(owner_registry, execution, attempt, owner_driver)
    owner = RuntimeControlService(executions, attempts, owner_registry)
    remote = RuntimeControlService(executions, attempts, DriverRegistry())

    pending = asyncio.run(
        owner.request_cancel(
            command_id="cancel_1",
            execution_id=execution.execution_id,
            expected_version=execution.status_version,
            actor={"surface": "local"},
            reason_code="cancel.remote",
        )
    )
    assert pending.delivered
    delivered = asyncio.run(
        owner.deliver_pending_cancel(
            execution_id=execution.execution_id,
            attempt_id=attempt.attempt_id,
            generation=attempt.generation,
        )
    )
    repeated = asyncio.run(
        owner.deliver_pending_cancel(
            execution_id=execution.execution_id,
            attempt_id=attempt.attempt_id,
            generation=attempt.generation,
        )
    )
    assert pending.delivered
    assert delivered is not None and not delivered.delivered
    assert repeated is not None and not repeated.delivered
    assert len(owner_driver.observed) == 1
    assert len(owner._delivered_cancel_commands) == 1
    original_transition_command = executions._transition_command

    def fail_cancel_apply(connection, command_id, **kwargs):
        if kwargs.get("target") is CommandStatus.APPLIED:
            raise RuntimeError("injected cancel apply failure")
        return original_transition_command(connection, command_id, **kwargs)

    monkeypatch.setattr(
        executions, "_transition_command", fail_cancel_apply,
    )
    with pytest.raises(RuntimeError, match="injected cancel apply failure"):
        owner.finish_attempt(
            attempt_id=attempt.attempt_id,
            generation=attempt.generation,
            expected_execution_version=pending.execution.status_version,
            target=ExecutionStatus.CANCELLED,
            outcome="cooperative_cancel",
            command_id=pending.command.command_id,
            reason_code="cancel.remote",
        )
    monkeypatch.setattr(
        executions, "_transition_command", original_transition_command,
    )
    assert executions.get_execution(execution.execution_id).status is ExecutionStatus.CANCELLED
    assert executions.get_command("cancel_1").status is CommandStatus.APPLYING
    assert owner._delivered_cancel_commands == set()
    assert owner._cancel_delivery_by_execution == {}
    assert asyncio.run(
        owner.deliver_pending_cancel(
            execution_id=execution.execution_id,
            attempt_id=attempt.attempt_id,
            generation=attempt.generation,
        )
    ) is None
    assert owner.recover_owner_loss(
        execution.execution_id,
        continuable=True,
    ).execution.status is ExecutionStatus.CANCELLED
    assert owner._delivered_cancel_commands == set()
    assert owner._cancel_delivery_by_execution == {}
    recovered_command = executions.get_command("cancel_1")
    assert recovered_command.status is CommandStatus.APPLIED
    assert recovered_command.result_version == executions.get_execution(
        execution.execution_id,
    ).status_version
    applied_event = next(
        event for event in reversed(executions.list_events(execution.execution_id))
        if event.kind == "command.applied"
        and event.command_id == "cancel_1"
    )
    assert applied_event.payload["receipt"]["recovered"] == "terminal_execution"

    revision = executions.create_revision(manifest={"entrypoint": "chat-2"})
    second = executions.create_execution(
        execution_id="exec_2",
        run_id="run_2",
        session_id="session_1",
        revision_id=revision.revision_id,
        capabilities=CapabilitySet(
            pause=True,
            safe_point_kinds=("action.after",),
            state_schema_version=1,
        ),
    )
    leased, reserved = attempts.lease(
        second.execution_id,
        expected_version=second.status_version,
        owner_id="worker_2",
        attempt_id="attempt_2",
    )
    second_attempt, running = attempts.activate(
        leased.attempt_id,
        generation=leased.generation,
        expected_execution_version=reserved.status_version,
    )
    _bind(owner_registry, running, second_attempt, owner_driver)
    pending = asyncio.run(
        remote.request_cancel(
            command_id="cancel_2",
            execution_id=second.execution_id,
            expected_version=running.status_version,
            actor={"surface": "remote"},
            reason_code="cancel.recovered",
        )
    )
    assert pending.issue_code == "owner_not_local"
    delivered = asyncio.run(
        owner.deliver_pending_cancel(
            execution_id=second.execution_id,
            attempt_id=second_attempt.attempt_id,
            generation=second_attempt.generation,
        )
    )
    assert delivered is not None and delivered.delivered
    assert len(owner._delivered_cancel_commands) == 1
    recovered = owner.recover_owner_loss(
        second.execution_id,
        attempt_id=second_attempt.attempt_id,
        generation=second_attempt.generation,
        continuable=True,
    )
    assert recovered.execution.status is ExecutionStatus.CANCELLED
    assert owner._delivered_cancel_commands == set()
    assert owner._cancel_delivery_by_execution == {}


def test_queued_pause_apply_is_atomic_and_recovery_converges(tmp_path, monkeypatch) -> None:
    executions, attempts, queued, _ = _execution(tmp_path, active=False)
    service = RuntimeControlService(executions, attempts, DriverRegistry())
    original = executions._transition_command

    def fail_apply(connection, command_id, **kwargs):
        if kwargs.get("target") is CommandStatus.APPLIED:
            raise RuntimeError("injected queued pause apply failure")
        return original(connection, command_id, **kwargs)

    monkeypatch.setattr(executions, "_transition_command", fail_apply)
    with pytest.raises(RuntimeError, match="injected queued pause apply failure"):
        asyncio.run(
            service.request_pause(
                command_id="pause_1",
                execution_id=queued.execution_id,
                expected_version=queued.status_version,
                actor={"surface": "test"},
            )
        )
    assert executions.get_execution(queued.execution_id) == queued
    assert executions.get_command("pause_1") is None

    monkeypatch.setattr(executions, "_transition_command", original)
    command, paused, duplicate = executions.accept_command_with_transition(
        command_id="pause_2",
        execution_id=queued.execution_id,
        expected_version=queued.status_version,
        kind=CommandKind.PAUSE,
        target=ExecutionStatus.PAUSED,
        payload={},
        actor={"surface": "test"},
    )
    assert not duplicate and command.status is CommandStatus.APPLYING
    assert paused.status is ExecutionStatus.PAUSED
    recovered = service.recover_owner_loss(queued.execution_id, continuable=True)
    assert recovered.execution.status is ExecutionStatus.PAUSED
    assert recovered.command is not None
    assert recovered.command.status is CommandStatus.APPLIED


def test_cancel_supersedes_an_applying_pause(tmp_path) -> None:
    executions, attempts, execution, _ = _execution(tmp_path, active=True)
    service = RuntimeControlService(executions, attempts, DriverRegistry())
    pausing = asyncio.run(
        service.request_pause(
            command_id="pause_1",
            execution_id=execution.execution_id,
            expected_version=execution.status_version,
            actor={"surface": "test"},
        )
    )
    cancelling = asyncio.run(
        service.request_cancel(
            command_id="cancel_1",
            execution_id=execution.execution_id,
            expected_version=pausing.execution.status_version,
            actor={"surface": "test"},
            reason_code="user_cancelled",
        )
    )

    pause_command = executions.get_command("pause_1")
    assert pause_command is not None
    assert pause_command.status is CommandStatus.REJECTED
    assert pause_command.rejection_code == "superseded_by_cancel"
    assert cancelling.execution.status is ExecutionStatus.CANCELLING
    assert cancelling.command.status is CommandStatus.APPLYING
    repeated_pause = asyncio.run(
        service.request_pause(
            command_id="pause_1",
            execution_id=execution.execution_id,
            expected_version=execution.status_version,
            actor={"surface": "test"},
        )
    )
    assert repeated_pause.command == pause_command
    assert repeated_pause.execution == cancelling.execution
    assert not repeated_pause.delivered


def test_a_stop_accepted_while_a_pause_arrives_ends_the_execution_as_stopped(tmp_path, monkeypatch) -> None:
    executions, attempts, execution, attempt = _execution(tmp_path, active=True)
    service = RuntimeControlService(executions, attempts, DriverRegistry())
    pausing = asyncio.run(service.request_pause(
        command_id="pause_1", execution_id=execution.execution_id,
        expected_version=execution.status_version, actor={"surface": "test"},
    ))
    look, stopped = service._arrive_superseded_safe_point, []

    def look_then_stop(**arrival):
        found = look(**arrival)
        if not stopped:
            stopped.append(asyncio.run(service.request_cancel(
                command_id="cancel_1", execution_id=execution.execution_id,
                actor={"surface": "test"}, reason_code="user_cancelled",
            )))
        return found

    monkeypatch.setattr(service, "_arrive_superseded_safe_point", look_then_stop)
    completed = service.arrive_safe_point(
        attempt_id=attempt.attempt_id, generation=attempt.generation, command_id="pause_1",
        expected_execution_version=pausing.execution.status_version,
        fragment=CheckpointFragment(safe_point_kind="action.after",
                                    frontier=({"kind": "action.after", "step_id": "tool_1"},), state_refs={}),
    )
    assert completed.execution.status is ExecutionStatus.CANCELLED
    assert completed.command.rejection_code == "superseded_by_cancel"
    assert executions.get_command("cancel_1").status is CommandStatus.APPLIED


def test_driver_failure_never_reverses_a_committed_cancel_intent(tmp_path) -> None:
    executions, attempts, execution, attempt = _execution(tmp_path, active=True)
    registry = DriverRegistry()
    driver = RecordingDriver(executions, fail=True)
    _bind(registry, execution, attempt, driver)
    service = RuntimeControlService(executions, attempts, registry)

    result = asyncio.run(
        service.request_cancel(
            command_id="cancel_1",
            execution_id=execution.execution_id,
            expected_version=execution.status_version,
            actor={"surface": "test"},
            reason_code="user_cancelled",
        )
    )

    assert result.execution.status is ExecutionStatus.CANCELLING
    assert result.command.status is CommandStatus.APPLYING
    assert not result.delivered
    assert result.issue_code == "driver_error"
    assert executions.get_execution(execution.execution_id) == result.execution


def test_retried_cancel_command_is_not_delivered_twice(tmp_path) -> None:
    """Recording a stop twice is idempotent, and so is delivering it: an
    owner that took the stop is not handed it again (one whose first signal
    was lost is; see test_cancel_submission)."""
    executions, attempts, execution, attempt = _execution(tmp_path, active=True)
    registry = DriverRegistry()
    driver = RecordingDriver(executions)
    _bind(registry, execution, attempt, driver)
    service = RuntimeControlService(executions, attempts, registry)

    first = asyncio.run(
        service.request_cancel(
            command_id="cancel_1",
            execution_id=execution.execution_id,
            expected_version=execution.status_version,
            actor={"surface": "test"},
            reason_code="user_cancelled",
        )
    )
    retry = asyncio.run(
        service.request_cancel(
            command_id="cancel_1",
            execution_id=execution.execution_id,
            expected_version=execution.status_version,
            actor={"surface": "test"},
            reason_code="user_cancelled",
        )
    )

    assert retry.command == first.command
    assert retry.execution == first.execution
    assert not retry.delivered and retry.issue_code == "already_delivered"
    assert driver.observed == [
        ("cancel", ExecutionStatus.CANCELLING, CommandStatus.APPLYING),
    ]
    assert len(executions.list_commands(execution.execution_id)) == 1


def test_pause_completes_only_after_checkpoint_and_attempt_finalization(
    tmp_path,
) -> None:
    executions, attempts, execution, attempt = _execution(tmp_path, active=True)
    registry = DriverRegistry()
    driver = RecordingDriver(executions)
    _bind(registry, execution, attempt, driver)
    service = RuntimeControlService(executions, attempts, registry)
    pausing = asyncio.run(
        service.request_pause(
            command_id="pause_1",
            execution_id=execution.execution_id,
            expected_version=execution.status_version,
            actor={"surface": "test"},
        )
    )

    completed = service.arrive_safe_point(
        attempt_id=attempt.attempt_id,
        generation=attempt.generation,
        command_id="pause_1",
        expected_execution_version=pausing.execution.status_version,
        fragment=CheckpointFragment(
            safe_point_kind="action.after",
            frontier=({"kind": "action.after", "step_id": "tool_1"},),
            state_refs={"conversation": "blob:conversation-1"},
        ),
    )

    assert completed.execution.status is ExecutionStatus.PAUSED
    assert completed.execution.current_attempt_id is None
    assert completed.execution.checkpoint_head_id == completed.checkpoint.checkpoint_id
    assert completed.command.status is CommandStatus.APPLIED
    assert completed.attempt.outcome == "paused_at_safe_point"
    assert not registry.unbind(
        execution.execution_id,
        attempt_id=attempt.attempt_id,
        generation=attempt.generation,
    )


def test_cancel_applies_only_after_the_attempt_finishes(tmp_path) -> None:
    executions, attempts, execution, attempt = _execution(tmp_path, active=True)
    registry = DriverRegistry()
    driver = RecordingDriver(executions)
    _bind(registry, execution, attempt, driver)
    service = RuntimeControlService(executions, attempts, registry)
    cancelling = asyncio.run(
        service.request_cancel(
            command_id="cancel_1",
            execution_id=execution.execution_id,
            expected_version=execution.status_version,
            actor={"surface": "test"},
            reason_code="user_cancelled",
        )
    )

    completed = service.finish_attempt(
        attempt_id=attempt.attempt_id,
        generation=attempt.generation,
        expected_execution_version=cancelling.execution.status_version,
        target=ExecutionStatus.CANCELLED,
        outcome="cooperative_cancel",
        command_id="cancel_1",
        reason_code="user_cancelled",
    )

    assert completed.execution.status is ExecutionStatus.CANCELLED
    assert completed.command is not None
    assert completed.command.status is CommandStatus.APPLIED
    assert completed.attempt.outcome == "cooperative_cancel"
    assert registry.snapshot() == ()


def test_cancelled_producer_finishes_without_claiming_external_effect_outcome(
    tmp_path,
) -> None:
    executions, attempts, execution, attempt = _execution(tmp_path, active=True)
    effects = EffectStore(executions)
    planned = effects.register(
        effect_id="effect_1",
        execution_id=execution.execution_id,
        attempt_id=attempt.attempt_id,
        action_id="send_message",
        classification=EffectClassification.NONREPEATABLE,
        idempotency_key=None,
        metadata={},
    )
    effects.mark_dispatched(planned.effect_id, expected_status=planned.status)
    service = RuntimeControlService(executions, attempts, DriverRegistry())
    cancelling = asyncio.run(
        service.request_cancel(
            command_id="cancel_1",
            execution_id=execution.execution_id,
            expected_version=execution.status_version,
            actor={"surface": "test"},
            reason_code="user_cancelled",
        )
    )

    awaiting = service.finish_attempt(
        attempt_id=attempt.attempt_id,
        generation=attempt.generation,
        expected_execution_version=cancelling.execution.status_version,
        target=ExecutionStatus.CANCELLED,
        outcome="cooperative_cancel",
        command_id="cancel_1",
        reason_code="user_cancelled",
    )
    assert awaiting.execution.status is ExecutionStatus.CANCELLED
    assert effects.get("effect_1").status is EffectStatus.DISPATCHED
    assert awaiting.command is not None
    assert awaiting.command.status is CommandStatus.APPLIED

    reconciled = service.resolve_effect(
        effect_id="effect_1",
        expected_status=EffectStatus.DISPATCHED,
        outcome=EffectStatus.COMMITTED,
        receipt={"provider_message_id": "message_1"},
    )
    assert reconciled.execution.status is ExecutionStatus.CANCELLED
    assert reconciled.command is None
    assert executions.get_command("cancel_1").status is CommandStatus.APPLIED


def test_pause_command_is_applied_after_effect_reconciliation(tmp_path) -> None:
    executions, attempts, execution, attempt = _execution(tmp_path, active=True)
    effects = EffectStore(executions)
    planned = effects.register(
        effect_id="effect_1",
        execution_id=execution.execution_id,
        attempt_id=attempt.attempt_id,
        action_id="send_message",
        classification=EffectClassification.NONREPEATABLE,
        idempotency_key=None,
        metadata={},
    )
    effects.mark_dispatched(planned.effect_id, expected_status=planned.status)
    service = RuntimeControlService(executions, attempts, DriverRegistry())
    pausing = asyncio.run(
        service.request_pause(
            command_id="pause_1",
            execution_id=execution.execution_id,
            expected_version=execution.status_version,
            actor={"surface": "test"},
        )
    )

    awaiting = service.finish_attempt(
        attempt_id=attempt.attempt_id,
        generation=attempt.generation,
        expected_execution_version=pausing.execution.status_version,
        target=ExecutionStatus.COMPLETED,
        outcome="completed",
        command_id="pause_1",
    )
    assert awaiting.execution.status is ExecutionStatus.RECONCILIATION_REQUIRED
    assert awaiting.command is not None
    assert awaiting.command.status is CommandStatus.APPLYING

    reconciled = service.resolve_effect(
        effect_id="effect_1",
        expected_status=EffectStatus.DISPATCHED,
        outcome=EffectStatus.COMMITTED,
        receipt={"provider_message_id": "message_1"},
    )
    assert reconciled.execution.status is ExecutionStatus.PAUSED
    assert reconciled.command is not None
    assert reconciled.command.command_id == "pause_1"
    assert reconciled.command.status is CommandStatus.APPLIED


def test_owner_loss_interrupts_running_attempt_and_is_idempotent(tmp_path) -> None:
    executions, attempts, execution, attempt = _execution(tmp_path, active=True)
    service = RuntimeControlService(executions, attempts, DriverRegistry())

    recovered = service.recover_owner_loss(execution.execution_id, continuable=True)

    assert recovered.execution.status is ExecutionStatus.INTERRUPTED
    assert recovered.execution.current_attempt_id is None
    assert recovered.attempt is not None
    assert recovered.attempt.status.value == "ended"
    assert recovered.attempt.outcome == "owner_lost"
    assert recovered.command is None

    repeated = service.recover_owner_loss(execution.execution_id, continuable=True)
    assert repeated.execution == recovered.execution
    assert attempts.get(attempt.attempt_id) == recovered.attempt


def test_owner_loss_has_to_say_whether_a_restart_may_continue(tmp_path) -> None:
    executions, attempts, execution, _attempt = _execution(tmp_path, active=True)
    service = RuntimeControlService(executions, attempts, DriverRegistry())

    with pytest.raises(TypeError, match="continuable"):
        service.recover_owner_loss(execution.execution_id)
    assert executions.get_execution(execution.execution_id) == execution


def test_owner_loss_fences_the_recovered_attempt_owner(tmp_path) -> None:
    executions, attempts, execution, attempt = _execution(tmp_path, active=True)
    service = RuntimeControlService(executions, attempts, DriverRegistry())

    recovered = service.recover_owner_loss(execution.execution_id, continuable=True)
    assert recovered.attempt is not None
    assert recovered.attempt.fenced

    with pytest.raises(AttemptConflict) as heartbeat:
        attempts.ensure_held(
            attempt.attempt_id,
            generation=attempt.generation,
        )
    assert heartbeat.value.code == "stale_owner"

    with pytest.raises(AttemptConflict) as finish:
        service.finish_attempt(
            attempt_id=attempt.attempt_id,
            generation=attempt.generation,
            expected_execution_version=execution.status_version,
            target=ExecutionStatus.COMPLETED,
            outcome="completed",
        )
    assert finish.value.code == "stale_owner"
    assert executions.get_execution(execution.execution_id) == recovered.execution
    assert attempts.get(attempt.attempt_id) == recovered.attempt


def test_owner_loss_pausing_with_checkpoint_applies_pause(tmp_path) -> None:
    executions, attempts, execution, attempt = _execution(tmp_path, active=True)
    service = RuntimeControlService(executions, attempts, DriverRegistry())
    _, checkpointed = service.checkpoints.publish(
        execution.execution_id,
        expected_version=execution.status_version,
        revision_id=execution.revision_id,
        parent_checkpoint_id=None,
        frontier=({"kind": "action.after", "step_id": "tool_1"},),
        state_refs={"conversation": "blob:conversation-1"},
        completed_actions=(),
        effect_receipts=(),
        child_frontier={},
        pending_command_ids=(),
        created_by_attempt_id=attempt.attempt_id,
    )
    pausing = asyncio.run(
        service.request_pause(
            command_id="pause_1",
            execution_id=execution.execution_id,
            expected_version=checkpointed.status_version,
            actor={"surface": "test"},
        )
    )

    recovered = service.recover_owner_loss(execution.execution_id, continuable=True)

    assert pausing.execution.status is ExecutionStatus.PAUSING
    assert recovered.execution.status is ExecutionStatus.PAUSED
    assert recovered.execution.current_attempt_id is None
    assert recovered.command is not None
    assert recovered.command.status is CommandStatus.APPLIED
    assert recovered.attempt is not None
    assert recovered.attempt.outcome == "owner_lost_after_checkpoint"


def test_owner_loss_pausing_with_checkpoint_and_unresolved_effect_requires_reconciliation(
    tmp_path,
) -> None:
    executions, attempts, execution, attempt = _execution(tmp_path, active=True)
    service = RuntimeControlService(executions, attempts, DriverRegistry())
    _, checkpointed = service.checkpoints.publish(
        execution.execution_id,
        expected_version=execution.status_version,
        revision_id=execution.revision_id,
        parent_checkpoint_id=None,
        frontier=({"kind": "action.after", "step_id": "tool_1"},),
        state_refs={"conversation": "blob:conversation-1"},
        completed_actions=(),
        effect_receipts=(),
        child_frontier={},
        pending_command_ids=(),
        created_by_attempt_id=attempt.attempt_id,
    )
    effects = EffectStore(executions)
    effect = effects.register(
        effect_id="effect_1",
        execution_id=execution.execution_id,
        attempt_id=attempt.attempt_id,
        action_id="send_message",
        classification=EffectClassification.NONREPEATABLE,
        idempotency_key=None,
        metadata={},
    )
    effects.mark_dispatched(effect.effect_id, expected_status=effect.status)
    pausing = asyncio.run(
        service.request_pause(
            command_id="pause_1",
            execution_id=execution.execution_id,
            expected_version=checkpointed.status_version,
            actor={"surface": "test"},
        )
    )

    recovered = service.recover_owner_loss(execution.execution_id, continuable=True)

    assert pausing.execution.status is ExecutionStatus.PAUSING
    assert recovered.execution.status is ExecutionStatus.RECONCILIATION_REQUIRED
    assert recovered.command is not None
    assert recovered.command.status is CommandStatus.APPLYING


def test_owner_loss_pausing_without_checkpoint_rejects_pause(tmp_path) -> None:
    executions, attempts, execution, _ = _execution(tmp_path, active=True)
    service = RuntimeControlService(executions, attempts, DriverRegistry())
    asyncio.run(
        service.request_pause(
            command_id="pause_1",
            execution_id=execution.execution_id,
            expected_version=execution.status_version,
            actor={"surface": "test"},
        )
    )

    recovered = service.recover_owner_loss(execution.execution_id, continuable=True)

    assert recovered.execution.status is ExecutionStatus.INTERRUPTED
    assert recovered.command is not None
    assert recovered.command.status is CommandStatus.REJECTED
    assert recovered.command.rejection_code == "owner_lost_before_checkpoint"

    executions, attempts, execution, attempt = _execution(
        tmp_path / "uncertain", active=True
    )
    effects = EffectStore(executions)
    effect = effects.register(
        effect_id="effect_1",
        execution_id=execution.execution_id,
        attempt_id=attempt.attempt_id,
        action_id="send_message",
        classification=EffectClassification.NONREPEATABLE,
        idempotency_key=None,
        metadata={},
    )
    effects.mark_dispatched(effect.effect_id, expected_status=effect.status)
    service = RuntimeControlService(executions, attempts, DriverRegistry())
    asyncio.run(
        service.request_pause(
            command_id="pause_1",
            execution_id=execution.execution_id,
            expected_version=execution.status_version,
            actor={"surface": "test"},
        )
    )

    reconciling = service.recover_owner_loss(execution.execution_id, continuable=True)

    assert reconciling.execution.status is ExecutionStatus.RECONCILIATION_REQUIRED
    assert reconciling.command is not None
    assert reconciling.command.status is CommandStatus.APPLYING


def test_owner_loss_cancelling_finishes_and_preserves_unknown_effects(tmp_path) -> None:
    executions, attempts, execution, attempt = _execution(tmp_path, active=True)
    service = RuntimeControlService(executions, attempts, DriverRegistry())
    asyncio.run(
        service.request_cancel(
            command_id="cancel_1",
            execution_id=execution.execution_id,
            expected_version=execution.status_version,
            actor={"surface": "test"},
            reason_code="user_cancelled",
        )
    )

    cancelled = service.recover_owner_loss(execution.execution_id, continuable=True)

    assert cancelled.execution.status is ExecutionStatus.CANCELLED
    assert cancelled.command is not None
    assert cancelled.command.status is CommandStatus.APPLIED

    executions, attempts, execution, attempt = _execution(
        tmp_path / "uncertain", active=True
    )
    effects = EffectStore(executions)
    effect = effects.register(
        effect_id="effect_1",
        execution_id=execution.execution_id,
        attempt_id=attempt.attempt_id,
        action_id="send_message",
        classification=EffectClassification.NONREPEATABLE,
        idempotency_key=None,
        metadata={},
    )
    effects.mark_dispatched(effect.effect_id, expected_status=effect.status)
    service = RuntimeControlService(executions, attempts, DriverRegistry())
    asyncio.run(
        service.request_cancel(
            command_id="cancel_1",
            execution_id=execution.execution_id,
            expected_version=execution.status_version,
            actor={"surface": "test"},
            reason_code="user_cancelled",
        )
    )

    reconciling = service.recover_owner_loss(execution.execution_id, continuable=True)

    assert reconciling.execution.status is ExecutionStatus.CANCELLED
    assert reconciling.command is not None
    assert reconciling.command.status is CommandStatus.APPLIED
    assert effects.get(effect.effect_id).status is EffectStatus.DISPATCHED
    assert effects.list_unresolved(execution.execution_id)

    repeated = service.recover_owner_loss(execution.execution_id, continuable=True)
    assert repeated.execution == reconciling.execution


def test_owner_loss_leaves_non_owner_states_unchanged(tmp_path) -> None:
    executions, attempts, queued, _ = _execution(tmp_path, active=False)
    service = RuntimeControlService(executions, attempts, DriverRegistry())

    recovered = service.recover_owner_loss(queued.execution_id, continuable=True)

    assert recovered.execution == queued
    assert recovered.attempt is None
    assert recovered.command is None

    paused = asyncio.run(
        service.request_pause(
            command_id="pause_1",
            execution_id=queued.execution_id,
            expected_version=queued.status_version,
            actor={"surface": "test"},
        )
    )
    repeated = service.recover_owner_loss(queued.execution_id, continuable=True)

    assert repeated.execution == paused.execution
    assert repeated.attempt is None
    assert repeated.command is None


def test_replacement_binds_while_recovery_is_before_registry_unbind(
    tmp_path, monkeypatch
) -> None:
    executions, attempts, execution, _ = _execution(tmp_path, active=False)
    attempt, execution = attempts.lease(
        execution.execution_id,
        expected_version=execution.status_version,
        owner_id="worker_1",
        attempt_id="attempt_1",
    )
    registry = DriverRegistry()
    service = RuntimeControlService(executions, attempts, registry)
    _bind(registry, execution, attempt, RecordingDriver(executions))

    recovery_committed = Event()
    allow_unbind = Event()
    original_unbind = registry.unbind

    def delayed_unbind(*args, **kwargs):
        recovery_committed.set()
        assert allow_unbind.wait(timeout=30)
        return original_unbind(*args, **kwargs)

    monkeypatch.setattr(registry, "unbind", delayed_unbind)
    errors: list[BaseException] = []

    def recover() -> None:
        try:
            service.recover_owner_loss(execution.execution_id, continuable=True)
        except BaseException as exc:  # pragma: no cover - failure is asserted below
            errors.append(exc)

    recovery_thread = Thread(target=recover)
    recovery_thread.start()
    try:
        assert recovery_committed.wait(timeout=30)

        recovered = executions.get_execution(execution.execution_id)
        assert recovered is not None
        assert recovered.current_attempt_id is None
        replacement, reserved = attempts.lease(
            execution.execution_id,
            expected_version=recovered.status_version,
            owner_id="worker_2",
            attempt_id="attempt_2",
        )
        _bind(registry, reserved, replacement, RecordingDriver(executions))
        active, running = attempts.activate(
            replacement.attempt_id,
            generation=replacement.generation,
            expected_execution_version=reserved.status_version,
        )
    finally:
        allow_unbind.set()
        recovery_thread.join(timeout=30)

    assert not recovery_thread.is_alive()
    assert not errors
    assert active.attempt_id == replacement.attempt_id
    assert running.current_attempt_id == replacement.attempt_id
    assert registry.resolve(
        execution.execution_id,
        attempt_id=replacement.attempt_id,
        generation=replacement.generation,
    ).attempt_id == replacement.attempt_id
    with pytest.raises(AttemptConflict) as stale_owner:
        attempts.ensure_held(
            attempt.attempt_id,
            generation=attempt.generation,
        )
    assert stale_owner.value.code == "stale_owner"


@pytest.mark.parametrize("idle_status", [ExecutionStatus.QUEUED, ExecutionStatus.PAUSED])
def test_owner_loss_recovers_leased_idle_execution(tmp_path, idle_status) -> None:
    executions, attempts, execution, _ = _execution(tmp_path, active=False)
    if idle_status is ExecutionStatus.PAUSED:
        execution = asyncio.run(
            RuntimeControlService(executions, attempts, DriverRegistry()).request_pause(
                command_id="pause_1",
                execution_id=execution.execution_id,
                expected_version=execution.status_version,
                actor={"surface": "test"},
            )
        ).execution
    leased, reserved = attempts.lease(
        execution.execution_id,
        expected_version=execution.status_version,
        owner_id="worker_1",
        attempt_id="attempt_1",
    )
    service = RuntimeControlService(executions, attempts, DriverRegistry())

    recovered = service.recover_owner_loss(execution.execution_id, continuable=True)

    assert recovered.execution.status is idle_status
    assert recovered.execution.current_attempt_id is None
    assert recovered.execution.owner_lease == {}
    assert recovered.attempt is not None
    assert recovered.attempt.status.value == "ended"
    assert recovered.attempt.fenced
    with pytest.raises(AttemptConflict) as heartbeat:
        attempts.ensure_held(
            leased.attempt_id,
            generation=leased.generation,
        )
    assert heartbeat.value.code == "stale_owner"
    with pytest.raises(AttemptConflict) as finish:
        service.finish_attempt(
            attempt_id=leased.attempt_id,
            generation=leased.generation,
            expected_execution_version=reserved.status_version,
            target=ExecutionStatus.COMPLETED,
            outcome="completed",
        )
    assert finish.value.code == "stale_owner"

    replacement, replacement_execution = attempts.lease(
        execution.execution_id,
        expected_version=recovered.execution.status_version,
        owner_id="worker_2",
        attempt_id="attempt_2",
    )
    assert replacement.generation == leased.generation + 1
    assert replacement_execution.current_attempt_id == replacement.attempt_id


@pytest.mark.parametrize("idle_status", [ExecutionStatus.QUEUED, ExecutionStatus.PAUSED])
def test_startup_recovery_recovers_leased_idle_execution(tmp_path, idle_status) -> None:
    executions, attempts, execution, _ = _execution(tmp_path, active=False)
    if idle_status is ExecutionStatus.PAUSED:
        execution = asyncio.run(
            RuntimeControlService(executions, attempts, DriverRegistry()).request_pause(
                command_id="pause_1",
                execution_id=execution.execution_id,
                expected_version=execution.status_version,
                actor={"surface": "test"},
            )
        ).execution
    leased, _ = attempts.lease(
        execution.execution_id,
        expected_version=execution.status_version,
        owner_id="worker_1",
        attempt_id="attempt_1",
    )
    service = RuntimeControlService(executions, attempts, DriverRegistry())

    recovered = service.recover_startup()

    assert len(recovered) == 1
    assert recovered[0].execution.status is idle_status
    assert recovered[0].execution.current_attempt_id is None
    assert recovered[0].attempt is not None
    assert recovered[0].attempt.attempt_id == leased.attempt_id


def test_startup_recovery_scans_nonterminal_executions(tmp_path) -> None:
    executions, attempts, running, _ = _execution(tmp_path, active=True)
    queued = executions.create_execution(
        execution_id="exec_queued",
        run_id="run_queued",
        session_id="session_1",
        revision_id=running.revision_id,
    )
    service = RuntimeControlService(executions, attempts, DriverRegistry())

    recovered = service.recover_startup()

    assert [item.execution.execution_id for item in recovered] == [
        running.execution_id
    ]
    assert recovered[0].execution.status is ExecutionStatus.INTERRUPTED
    assert executions.get_execution(queued.execution_id) == queued


@pytest.mark.parametrize("outcome", ["applied", "rejected", "wrong_version"])
def test_cancel_completion_races_terminal_reconciliation(tmp_path, outcome):
    executions, attempts, execution, _ = _execution(tmp_path, active=False)
    service = RuntimeControlService(executions, attempts, DriverRegistry())
    persisted = []

    def reconcile(terminal):
        if outcome == "applied":
            service.reconcile_terminal_cancel(terminal)
        else:
            executions.transition_command(
                "cancel_race",
                expected_status=CommandStatus.APPLYING,
                target=(CommandStatus.REJECTED if outcome == "rejected"
                        else CommandStatus.APPLIED),
                result_version=terminal.status_version + (outcome == "wrong_version"),
                receipt={"source": "concurrent_completion"},
            )
        persisted.append(executions.get_command("cancel_race"))

    service.set_terminal_observer(reconcile)
    cancel = service.request_cancel(
        command_id="cancel_race", execution_id=execution.execution_id,
        expected_version=execution.status_version,
        actor={"surface": "test"}, reason_code="user_cancelled",
    )
    if outcome == "applied":
        result = asyncio.run(cancel)
        assert result.execution.status is ExecutionStatus.CANCELLED
        assert result.command == persisted[0]
        assert not result.delivered
    else:
        with pytest.raises(CommandConflict):
            asyncio.run(cancel)
    assert executions.get_command("cancel_race") == persisted[0]


def test_cancel_escalation_notifies_terminal_observer_once(tmp_path, monkeypatch):
    from types import SimpleNamespace
    store, attempts, execution, attempt = _execution(tmp_path, active=True)
    service = RuntimeControlService(store, attempts, DriverRegistry())
    observed = []
    service.set_terminal_observer(lambda record: observed.append(record.execution_id))
    asyncio.run(service.request_cancel(command_id="cancel-escalated",
        execution_id=execution.execution_id, expected_version=execution.status_version,
        actor={"surface": "test"}, reason_code="cancel.user"))
    async def terminate(**kwargs):
        return SimpleNamespace(terminated=True)
    monkeypatch.setattr(service, "terminate_attempt", terminate)
    service._escalate_cancel("cancel-escalated", execution.execution_id,
                            attempt.attempt_id, attempt.generation, "cancel.user")
    assert observed == [execution.execution_id]
    assert store.get_execution(execution.execution_id).status is ExecutionStatus.CANCELLED


@pytest.mark.parametrize("alive", [True, False])
def test_a_stop_for_a_turn_in_another_live_process_is_written_where_it_looks(tmp_path, monkeypatch, alive) -> None:
    """A scheduled run's turn runs in its own process: the stop goes to its file,
    and that process, following it, stops the turn from there."""
    from openprogram.runtime.execution import process_owner
    from openprogram.runtime.execution.control import stop_requests

    executions, attempts, execution, attempt = _execution(tmp_path, active=True)
    monkeypatch.setattr(process_owner, "owned_by_another_process", lambda _lease: True)
    monkeypatch.setattr(process_owner, "process_owner_may_be_alive", lambda _lease: alive)
    service = RuntimeControlService(executions, attempts, DriverRegistry())

    result = asyncio.run(service.request_cancel(
        command_id="cancel_1", execution_id=execution.execution_id,
        expected_version=execution.status_version, actor={"surface": "test"}, reason_code="cancel.user",
    ))

    assert result.issue_code == "owner_not_local" and result.execution.status is ExecutionStatus.CANCELLING
    log = executions.function_steps(execution.execution_id)
    assert log.requested(attempt.generation) == ({stop_requests.CANCEL} if alive else set())


def test_the_process_running_a_turn_stops_it_when_asked_elsewhere(tmp_path, monkeypatch) -> None:
    from openprogram.runtime.execution import run_control
    from openprogram.runtime.execution import process_owner
    from openprogram.runtime.execution.control import stop_requests
    import openprogram.runtime.execution as execution_package

    executions, attempts, execution, attempt = _execution(tmp_path, active=True)
    monkeypatch.setattr(execution_package, "default_store", lambda: executions)
    monkeypatch.setattr(process_owner, "owned_by_another_process", lambda _lease: False)
    stopped = []
    monkeypatch.setattr(run_control, "cancel_execution", stopped.append)
    handled: set[int] = set()

    stop_requests._stop_if_asked(execution.execution_id, handled)
    assert stopped == []
    executions.function_steps(execution.execution_id).request(stop_requests.CANCEL, attempt.generation + 1)
    stop_requests._stop_if_asked(execution.execution_id, handled)
    assert stopped == []  # A request for another attempt is not this one's.
    executions.function_steps(execution.execution_id).request(stop_requests.CANCEL, attempt.generation)
    stop_requests._stop_if_asked(execution.execution_id, handled)
    stop_requests._stop_if_asked(execution.execution_id, handled)
    assert stopped == [execution.execution_id]


def test_a_stop_another_process_accepted_reaches_the_turn_of_this_one(tmp_path, monkeypatch) -> None:
    """The rows say ``cancelling`` before this process heard of it."""
    import openprogram.runtime.execution as execution_package
    from openprogram.runtime.execution import run_control
    from openprogram.runtime.execution.control import stop_requests

    executions, _attempts, execution, attempt = _execution(tmp_path, active=True)
    monkeypatch.setattr(execution_package, "default_store", lambda: executions)
    asked = []
    monkeypatch.setattr(run_control, "cancel_execution", asked.append)
    executions.transition_execution(execution.execution_id, expected_version=execution.status_version,
                                    target=ExecutionStatus.CANCELLING, reason_code="cancel.user")
    executions.function_steps(execution.execution_id).request(stop_requests.CANCEL, attempt.generation)
    stop_requests._stop_if_asked(execution.execution_id, set())
    assert asked == [execution.execution_id]
