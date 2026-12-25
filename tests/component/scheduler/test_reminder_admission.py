"""A due reminder can notify after Stop. It cannot restart the stopped turn."""
from __future__ import annotations

from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from tests.component.execution.control.test_stop_by_request import (
    SESSION, _admit, _stop, _submit, _world,
)
from tests.component.scheduler.test_reminders import (
    _event, _patch_delivery, _reminder, scheduler_env,  # noqa: F401
)
from tests.support.claims import give_back, owners, placed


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
def test_waiting_wake_revalidates_when_it_is_given_the_branch(reminder_world, monkeypatch, scenario):
    """The branch only becomes free after the conflicting action has happened."""
    from openprogram.programs.tools.planning.goal.chat import note_user_waiting
    from openprogram.runtime.execution import ExecutionStatus, branch_holder
    from openprogram.runtime.scheduler import reminders

    store, _ = reminder_world
    turn = _admit(store, "req-1")
    if scenario in {"queue_cleared", "archived"}:
        for target in (ExecutionStatus.RUNNING, ExecutionStatus.COMPLETED):
            turn = store.transition_execution(turn.execution_id, expected_version=turn.status_version, target=target)
    with _origin("deleted" if scenario == "missing" else turn.execution_id):
        payload = _fire(_reminder(wake=True))
    session = {"agent_id": "main"}
    given, sent, looks = [], [], []
    give = branch_holder._give

    def gives(claim, branch_id):
        other = give(claim, branch_id)
        if other is None:
            given.append(claim)
        return other

    def current(sid):
        # Asked before each look and once the branch is given: the conflicting action comes in between.
        looks.append(sid)
        if len(looks) == 2 and scenario == "stopped":
            _submit(_stop())
        if given and scenario == "queue_cleared":
            note_user_waiting(sid, True)
            note_user_waiting(sid, False)
        if given and scenario == "archived":
            session["archived"] = True
        return session

    monkeypatch.setattr(branch_holder, "_give", gives)
    monkeypatch.setattr(reminders, "_session", current)
    monkeypatch.setattr(reminders, "WAKE_WAIT_S", 1)
    monkeypatch.setattr(reminders, "_send_to_channel", lambda _, text: sent.append(text))
    from openprogram.runtime.conversation.production_driver import CanonicalAgentAdapter
    monkeypatch.setattr(CanonicalAgentAdapter, "admit",
                        lambda *a, **kw: pytest.fail("an obsolete wake reached admission"))
    if scenario == "queued":
        note_user_waiting(SESSION, True)
    try:
        reminders._wake(payload, session)
    finally:
        note_user_waiting(SESSION, False)
    assert not owners(SESSION)
    assert len(given) == (0 if scenario in {"missing", "queued", "stopped"} else 1)
    assert sent == ["⏰ Stand up and stretch"]


def test_pending_wake_is_interrupted_only_by_its_foreground_owner(reminder_world, monkeypatch):
    from openprogram.interfaces.server import server
    from openprogram.runtime.conversation.run_control import priority

    placed(SESSION, "old", "running")
    with priority.pending_wake(SESSION, "wake", lambda: True) as give_up:
        server._tell_stopped({"session_id": SESSION, "execution_id": "stale"})
        assert not give_up()
        server._tell_stopped({"session_id": SESSION, "execution_id": "running"})
        assert give_up()
    give_back(SESSION)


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
