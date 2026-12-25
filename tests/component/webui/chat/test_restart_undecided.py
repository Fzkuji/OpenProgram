"""What clients are told while a restart has not decided about an interrupted turn.

The job runner decides some seconds after the start whether an interrupted
turn goes on. No turn runs until then, and a message sent in that time
supersedes the interrupted one, so ``session_loaded`` and ``run_state`` say
``restart_undecided`` and a ``run_state`` without it follows the decision.
See docs/reference/design/ui/turn-lifecycle/send-queue-reliability.html.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
from types import SimpleNamespace

import pytest

from openprogram.runtime.execution import AttemptStore, DriverRegistry, ExecutionStore, RuntimeControlService, branch_holder
from openprogram.runtime.execution.model import ExecutionStatus
from openprogram.runtime.execution.recovery import restart
from openprogram.state.store.session import session_store
from openprogram.state.store.session.session_store import SessionStore
from tests.component.agent.execution.test_agent_continuation_real import (  # noqa: F401
    _WebSocket,
    _wait,
    real_agent_chat,
)
from tests.component.providers.scripted_provider import ScriptedText
from tests.component.webui.chat.test_repeated_and_deleted_sends import _handle, _ProcessStopped

FIELD = "restart_undecided"


@pytest.fixture
def h(real_agent_chat, monkeypatch):  # noqa: F811
    """The harness of the send tests, recording the broadcast frames."""
    harness = real_agent_chat
    harness.frames = []

    def record(message, *_args, **_kwargs):
        harness.frames.append(json.loads(message) if isinstance(message, str) else message)

    monkeypatch.setattr(harness.server, "_broadcast", record)
    restart._undecided_until.clear()
    return harness


def _stop_after_the_admission(h, monkeypatch, send) -> str:
    """Run ``send`` in a process that stops when the turn and its message are
    stored, then open the stores as the next Worker does. Returns the
    admitted execution's id."""
    from openprogram.interfaces.server.websocket_actions.chat import turn
    from openprogram.runtime.conversation.production_driver import AgentProductionDriver
    from openprogram.runtime.execution import process_owner

    stopped = []

    def stop(*_args, **_kwargs):
        stopped.append(True)
        raise _ProcessStopped

    with monkeypatch.context() as patch:
        patch.setattr(turn, "_announce_user_message", stop)
        # What the stopped process would still have written on its way out.
        patch.setattr(AgentProductionDriver, "fail_admission", lambda *_a, **_k: False)
        with contextlib.suppress(_ProcessStopped):
            send()
    assert stopped
    with h.server._running_tasks_lock:
        for key in [key for key in h.server._run_slots if key[0] == h.session_id]:
            h.server._run_slots.pop(key)
    monkeypatch.setattr(process_owner, "_instance", None)
    h.sessions.close()
    h.sessions = SessionStore(h.sessions.root_path)
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: h.sessions)
    monkeypatch.setattr(session_store.shared, "_default_store", h.sessions)
    store = ExecutionStore(h.store.path)
    control = RuntimeControlService(store, AttemptStore(store), DriverRegistry())
    monkeypatch.setattr("openprogram.runtime.execution.default_store", lambda: store)
    monkeypatch.setattr("openprogram.runtime.execution.default_control_service", lambda: control)

    async def activate(attempt, activation):
        driver = AgentProductionDriver(store, control_service=control, question_registry=h.registry)
        return await driver.activate(attempt, activation)

    control.activator = activate
    h.store, h.control = store, control
    (execution,) = store.list_nonterminal(session_id=h.session_id)
    return execution.execution_id


def _interrupted(h, monkeypatch) -> str:
    """A turn cut off with its process, as the next Worker finds it at its start."""
    execution_id = _stop_after_the_admission(
        h, monkeypatch, lambda: asyncio.run(_handle(h, "first", "req-1")))
    h.control.recover_startup()
    assert h.store.get_execution(execution_id).status is ExecutionStatus.PAUSED
    return execution_id


def _load(h) -> dict:
    from openprogram.interfaces.server.websocket_actions.session.load import handle_load_session

    ws = _WebSocket()
    asyncio.run(handle_load_session(ws, {"action": "load_session", "session_id": h.session_id}))
    return next(frame["data"] for frame in ws.frames if frame["type"] == "session_loaded")


def _run_state(h) -> dict:
    from openprogram.interfaces.server.websocket_actions.session.run_state import handle_get_run_state

    ws = _WebSocket()
    asyncio.run(handle_get_run_state(ws, {"session_id": h.session_id}))
    return ws.frames[-1]["data"]


def _announced(h) -> list[dict]:
    return [frame["data"] for frame in h.frames if frame["type"] == "run_state"]


def _runner(h):
    return SimpleNamespace(_execution_store=h.store, _execution_control=h.control)


def _continued(h, monkeypatch):
    h.provider.block_calls.add(0)
    h.provider.add_response(ScriptedText("continued"))


def _superseded(h, monkeypatch):
    h.provider.add_response(ScriptedText("second reply"))
    assert asyncio.run(_handle(h, "by hand", "req-2"))["type"] == "chat_ack"
    _wait(lambda: not h.server._is_run_active(h.session_id))


def _expired(h, monkeypatch):
    monkeypatch.setattr(restart, "window_seconds", lambda: 0)


def _given_up(h, monkeypatch):
    (execution,) = h.store.list_nonterminal(session_id=h.session_id)
    with h.store._transaction() as connection:
        connection.update("executions", {"status_version": execution.status_version + 1},
                          execution_id=execution.execution_id)


@pytest.mark.parametrize("outcome,settled", [
    (_continued, None), (_superseded, "superseded"), (_expired, "expired"), (_given_up, "execution_changed"),
])
def test_the_field_ends_with_a_run_state_whichever_way_the_decision_falls(h, monkeypatch, outcome, settled):
    execution_id = _interrupted(h, monkeypatch)
    loaded = _load(h)
    assert (loaded["run_active"], loaded[FIELD]) == (False, True)
    assert (_run_state(h)["run_active"], _run_state(h)[FIELD]) == (False, True)

    outcome(h, monkeypatch)
    assert _announced(h) == []
    runner = _runner(h)
    restart.reconcile(runner)
    (state,) = _announced(h)
    assert FIELD not in state and state["session_id"] == h.session_id
    # The turn that goes on is named, so a client can follow it.
    assert (state["run_task"] or {}).get("execution_id") == (execution_id if settled is None else None)
    assert FIELD not in _run_state(h) and FIELD not in _load(h)
    if settled is None:
        h.provider.release.set()
        _wait(lambda: h.store.get_execution(execution_id).status is ExecutionStatus.COMPLETED)
    else:
        outcomes = [event.payload["outcome"] for event in h.store.list_events(execution_id)
                    if event.kind == restart._SETTLED]
        assert outcomes == [settled]
    # Said once: a later pass has nothing new to say.
    restart.reconcile(runner)
    assert len(_announced(h)) == 1


def test_a_conversation_nothing_interrupted_does_not_have_the_field(h):
    h.provider.block_calls.add(0)
    h.provider.add_response(ScriptedText("reply"))
    asyncio.run(_handle(h, "first", "req-1"))
    assert h.provider.entered.wait(30)
    assert _run_state(h)["run_active"] and FIELD not in _run_state(h) and FIELD not in _load(h)
    h.provider.release.set()
    _wait(lambda: not h.server._is_run_active(h.session_id))
    assert FIELD not in _run_state(h)


def test_loading_reads_the_state_of_its_own_conversation_only(h, monkeypatch):
    _interrupted(h, monkeypatch)
    h.sessions.create_session("other", "main")
    read = []
    ensure = h.store.tables.ensure_session
    monkeypatch.setattr(h.store.tables, "ensure_session", lambda sid: (read.append(sid), ensure(sid))[1])
    from openprogram.interfaces.server.websocket_actions.session.run_state import restart_undecided_field

    assert restart_undecided_field("other") == {}
    assert restart_undecided_field(h.session_id) == {FIELD: True}
    assert set(read) <= {h.session_id, "other"}


def test_the_field_ends_when_nothing_decides(h, monkeypatch):
    """No client waits for good: not for a runner that never looks, and not
    for an effect only the user can reconcile."""
    execution_id = _interrupted(h, monkeypatch)
    now = [1000.0]
    monkeypatch.setattr(restart, "monotonic", lambda: now[0])
    assert _run_state(h)[FIELD]
    now[0] += restart._DECISION_SECS
    assert FIELD not in _run_state(h)

    restart._undecided_until.clear()
    assert _run_state(h)[FIELD]
    monkeypatch.setattr(type(h.control.effects), "list_unresolved", lambda *_a: ["effect"])
    restart.reconcile(_runner(h))
    assert h.store.get_execution(execution_id).status is ExecutionStatus.PAUSED
    (state,) = _announced(h)
    assert FIELD not in state and FIELD not in _run_state(h)


def test_the_field_stays_while_another_run_holds_the_turn_back(h, monkeypatch):
    execution_id = _interrupted(h, monkeypatch)
    now = [1000.0]
    monkeypatch.setattr(restart, "monotonic", lambda: now[0])
    monkeypatch.setattr(branch_holder, "in_the_way", lambda _store, execution: execution)
    runner = _runner(h)
    for _ in range(3):
        restart.reconcile(runner)
        assert _run_state(h)[FIELD] and _announced(h) == []
        now[0] += restart._DECISION_SECS - 1
    monkeypatch.setattr(branch_holder, "in_the_way", lambda *_a: None)
    h.provider.add_response(ScriptedText("continued"))
    restart.reconcile(runner)
    assert len(_announced(h)) == 1
    _wait(lambda: h.store.get_execution(execution_id).status is ExecutionStatus.COMPLETED)


def test_a_decision_the_first_pass_no_longer_sees_is_still_reported(h, monkeypatch):
    """A load before the first pass said undecided; the time limit then ended it."""
    _interrupted(h, monkeypatch)
    now = [1000.0]
    monkeypatch.setattr(restart, "monotonic", lambda: now[0])
    runner = _runner(h)
    restart.report_recovered(runner, {h.session_id})
    assert _load(h)[FIELD] and _announced(h) == []
    now[0] += restart._DECISION_SECS
    monkeypatch.setattr(restart, "window_seconds", lambda: 0)
    restart.reconcile(runner)
    (state,) = _announced(h)
    assert FIELD not in state and not state["run_active"]


@pytest.fixture
def second_runner(h, monkeypatch):
    """Start the job runner of the next Worker; its first pass is a second away."""
    from openprogram.runtime.jobs.runner import JobRunner, shared

    monkeypatch.setattr(shared, "_RECONCILE_SECS", 1.0)
    runners = []

    def start():
        # The runner reads the store under this name.
        monkeypatch.setattr("openprogram.runtime.execution.store.default_store", lambda: h.store)
        runners.append(JobRunner(max_workers=1))
        return runners[-1]

    yield start
    for runner in runners:
        runner.shutdown()


@pytest.mark.parametrize("undecided", [True, False])
def test_a_run_named_by_a_load_before_recovery_is_reported_when_it_does_not_go_on(
        h, monkeypatch, second_runner, undecided):
    """The port answers loads before the job runner has looked for interrupted turns."""
    _stop_after_the_admission(h, monkeypatch, lambda: asyncio.run(_handle(h, "first", "req-1")))
    loaded = _load(h)
    assert loaded["run_active"] and FIELD not in loaded
    monkeypatch.setattr(restart, "window_seconds", lambda: 0)
    if not undecided:
        # Recovery leaves nothing to decide: no pass will report the turn.
        monkeypatch.setattr(restart, "_DECISION_SECS", 0.0)
        monkeypatch.setattr(restart, "reconcile", lambda _runner: None)
    second_runner()
    _wait(lambda: _announced(h))
    assert not _announced(h)[-1]["run_active"] and FIELD not in _announced(h)[-1]


def _texts(h) -> list[tuple[str, str]]:
    return [(row["role"], row["content"]) for row in h.sessions.get_branch(h.session_id)]


def test_a_queued_message_follows_the_turn_a_second_runner_continues(h, monkeypatch, second_runner):
    execution_id = _interrupted(h, monkeypatch)
    h.provider.add_response(ScriptedText("first reply"))
    h.provider.add_response(ScriptedText("second reply"))
    second_runner()
    # What a client with a queued message does with the frames.
    assert _load(h)[FIELD]
    _wait(lambda: _announced(h))
    assert FIELD not in _announced(h)[0]
    _wait(lambda: not h.server._is_run_active(h.session_id))
    assert asyncio.run(_handle(h, "second", "req-2"))["type"] == "chat_ack"
    _wait(lambda: not h.server._is_run_active(h.session_id))
    assert _texts(h) == [("user", "first"), ("assistant", "first reply"),
                         ("user", "second"), ("assistant", "second reply")]
    assert h.store.get_execution(execution_id).status is ExecutionStatus.COMPLETED
    assert len(h.store.list_for_session(h.session_id)) == 2


def test_a_message_sent_by_hand_during_the_wait_replaces_the_interrupted_turn(h, monkeypatch, second_runner):
    execution_id = _interrupted(h, monkeypatch)
    h.provider.add_response(ScriptedText("second reply"))
    assert _load(h)[FIELD]
    assert asyncio.run(_handle(h, "second", "req-2"))["type"] == "chat_ack"
    second_runner()
    _wait(lambda: _announced(h))
    _wait(lambda: not h.server._is_run_active(h.session_id))
    assert h.store.get_execution(execution_id).status is ExecutionStatus.PAUSED
    assert h.provider.call_count == 1
    # What was admitted is stored: the message without an answer stays where it was sent.
    assert [text for role, text in _texts(h)] == ["first", "second", "second reply"]
