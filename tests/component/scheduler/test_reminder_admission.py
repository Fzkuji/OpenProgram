"""A due reminder can notify after Stop. It cannot restart the stopped turn."""
from __future__ import annotations

from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from tests.component.execution.control.test_stop_by_request import (
    SESSION, _admit, _stop, _submit, _world,
)
from tests.component.webui.chat.test_send_after_result import slots  # noqa: F401
from tests.component.scheduler.test_reminders import (
    _event, _patch_delivery, _reminder, scheduler_env,  # noqa: F401
)


@contextmanager
def _origin(execution_id):
    from openprogram.runtime.execution.run_control import (
        reset_current_execution_id, set_current_execution_id,
    )

    token = set_current_execution_id(execution_id)
    try:
        yield
    finally:
        reset_current_execution_id(token)


@pytest.fixture
def reminder_world(scheduler_env, monkeypatch):
    from openprogram.runtime import events
    from openprogram.runtime.scheduler import reminders, store

    execution_store, _service = _world(scheduler_env, monkeypatch)
    monkeypatch.setattr(store, "_origin_session", lambda: (SESSION, "main"))
    monkeypatch.setattr(reminders, "_installed", True)
    emitted = []
    monkeypatch.setattr(events, "get_event_bus", lambda: SimpleNamespace(emit=emitted.append))
    return execution_store, emitted


def _fire(task):
    from openprogram.runtime.scheduler import reminders, store

    spec, error = store._verify_execution_spec(task["execution"])
    assert not error
    return reminders.fire(task, spec)


def test_a_stopped_turns_signed_reminder_still_notifies_after_an_edit(reminder_world, monkeypatch):
    from openprogram.runtime.scheduler import reminders, service, store

    execution_store, emitted = reminder_world
    turn = _admit(execution_store, "req-1")
    with _origin(turn.execution_id):
        task = _reminder(wake=True)
    monkeypatch.setattr(store, "_origin_session", lambda: ("", "main"))
    edited = service.update_task(task["id"], {"reminder": "Still notify"})
    spec = edited["execution"]
    assert spec["origin_execution_id"] == turn.execution_id
    assert store._verify_execution_spec({**spec, "origin_execution_id": "other"})[0] is None
    _, terminal = _submit(_stop())
    assert terminal.status.value == "cancelled"
    frames, sent, turns, done = _patch_delivery(
        monkeypatch, {"agent_id": "main", "channel": "wechat", "account_id": "account", "peer_id": "peer"})
    _fire(edited)
    reminders.deliver(emitted[-1])
    assert done.wait(5)
    assert frames[-1]["data"]["wake"] is False
    assert "origin_execution_id" not in frames[-1]["data"]
    assert sent == [("wechat", "account", "peer", "⏰ Still notify")]
    assert turns == []


def test_independent_and_recurring_reminders_keep_their_own_lifetime(reminder_world, monkeypatch):
    from openprogram.runtime.permissions.authority import local_owner_authority
    from openprogram.runtime.scheduler import reminders, service

    execution_store, emitted = reminder_world
    turn = _admit(execution_store, "req-1")
    with _origin(turn.execution_id):
        scheduled = service.create_task(
            title="Stretch", task_type="recurring", cron="0 9 * * *", reminder="Time", wake=True,
            authority=local_owner_authority(),
        )
    manual = _reminder(wake=True)
    _submit(_stop())
    for task in (manual, scheduled):
        assert "origin_execution_id" not in task["execution"]
        frames, _, turns, done = _patch_delivery(monkeypatch, {"agent_id": "main"})
        _fire(task)
        reminders.deliver(emitted[-1])
        assert done.wait(5)
        assert frames[-1]["data"]["wake"] is True
        assert len(turns) == 1


@pytest.mark.parametrize("scenario", ["missing", "stopped", "queued", "queue_cleared", "archived"])
def test_waiting_wake_revalidates_at_slot_handoff(reminder_world, monkeypatch, scenario):
    """The lock only becomes available after the conflicting action has happened."""
    from openprogram.programs.tools.planning.goal.chat import note_user_waiting
    from openprogram.runtime.conversation import run_control
    from openprogram.runtime.conversation.run_control import run_slot
    from openprogram.runtime.scheduler import reminders

    store, _ = reminder_world
    turn = _admit(store, "req-1")
    with _origin("deleted" if scenario == "missing" else turn.execution_id):
        payload = _fire(_reminder(wake=True))
    session = {"agent_id": "main"}
    monkeypatch.setattr(reminders, "_session", lambda _sid: session)
    monkeypatch.setattr(reminders, "_POLL_S", 0)
    monkeypatch.setattr(reminders, "WAKE_WAIT_S", 1)
    monkeypatch.setattr(run_control, "is_turn_running", lambda _sid: False)
    sent, acquired, released = [], [], []
    monkeypatch.setattr(reminders, "_send_to_channel", lambda _, text: sent.append(text))

    class Slot:
        def reserve(self, sid, owner):
            assert sid == SESSION
            acquired.append(owner)
            if scenario == "stopped":
                _submit(_stop())
            if scenario == "queue_cleared":
                note_user_waiting(sid, True)
                note_user_waiting(sid, False)
            if scenario == "archived":
                session["archived"] = True
            return True

        def release(self, sid, owner):
            released.append(owner)

    monkeypatch.setattr(run_slot, "_port", Slot())
    from openprogram.runtime.conversation.production_driver import CanonicalAgentAdapter
    monkeypatch.setattr(CanonicalAgentAdapter, "admit",
                        lambda *a, **kw: pytest.fail("an obsolete wake reached admission"))
    if scenario == "queued":
        note_user_waiting(SESSION, True)
    try:
        reminders._wake(payload, session)
    finally:
        note_user_waiting(SESSION, False)
    assert acquired == released
    assert len(acquired) == (0 if scenario in {"missing", "queued"} else 1)
    assert sent == ["⏰ Stand up and stretch"]


def test_pending_wake_is_interrupted_only_by_its_foreground_owner(slots, monkeypatch):
    from openprogram.interfaces.server.server_runtime import session_lifecycle
    from openprogram.runtime.conversation import run_control
    from openprogram.runtime.conversation.turn_admission import owner_turn
    from openprogram.runtime.scheduler import reminders

    sid = "s-finishing"
    assert slots._try_reserve_run(sid, "old")
    slots._set_branch_run_execution(sid, "old", execution_id="running", status_version=2)
    session = {"agent_id": "main"}
    monkeypatch.setattr(reminders, "_session", lambda _: session)
    monkeypatch.setattr(reminders, "_POLL_S", 0)
    monkeypatch.setattr(reminders, "WAKE_WAIT_S", 1)
    calls = []

    def busy(session_id):
        calls.append(session_id)
        if len(calls) > 1:
            return False
        assert not session_lifecycle._release_session_occupancy_for_execution(
            {"session_id": sid, "execution_id": "stale"})
        assert session_lifecycle._release_session_occupancy_for_execution(
            {"session_id": sid, "execution_id": "running"})
        return True

    monkeypatch.setattr(run_control, "is_turn_running", busy)
    monkeypatch.setattr(owner_turn, "start_owner_turn",
                        lambda *a, **k: pytest.fail("a wake resumed after Stop"))
    reminders._wake(_event(session_id=sid, wake=True).payload, session)
    assert calls == [sid]


@pytest.mark.parametrize("target, should_wake", [
    ("completed", True), ("failed", False), ("interrupted", False), ("cancelling", False),
])
def test_one_time_wake_respects_the_originating_execution_outcome(
    reminder_world, monkeypatch, target, should_wake,
):
    from openprogram.runtime.execution import ExecutionStatus
    from openprogram.runtime.scheduler import reminders

    store, emitted = reminder_world
    turn = _admit(store, "req-1")
    turn = store.transition_execution(turn.execution_id, expected_version=turn.status_version,
                                      target=ExecutionStatus.RUNNING)
    with _origin(turn.execution_id):
        task = _reminder(wake=True)
    store.transition_execution(turn.execution_id, expected_version=turn.status_version, target=ExecutionStatus(target))
    session = {"agent_id": "main", "channel": "wechat", "account_id": "account", "peer_id": "peer"}
    frames, sent, turns, done = _patch_delivery(monkeypatch, session)
    _fire(task)
    reminders.deliver(emitted[-1])
    assert done.wait(5)
    assert frames[-1]["data"]["wake"] is should_wake
    assert bool(turns) is should_wake
    assert len(sent) == 1
