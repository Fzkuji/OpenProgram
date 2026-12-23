"""An execution's ending is owed to its conversation until it has been applied.

The commit that ends an execution marks the ending in the execution's row,
``settle_ending`` applies it and clears the mark. The tests here cover the
mark, its order with the event thread, what happens when a part fails, and
the older run tables that read the same log. The crash windows are in
tests/integration/execution/test_ending_crash_windows.py, the failures shown
in a chat in tests/component/agent/execution/test_start_failures_chat.py.
"""
from __future__ import annotations

import ast
import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from openprogram.runtime.execution import (
    AttemptStore,
    ExecutionEventEffects,
    ExecutionStatus,
    ExecutionStore,
    RuntimeControlService,
    event_effects,
    hooks,
    start_event_effects,
    stop_event_effects,
)
from openprogram.runtime.execution.driver import DriverRegistry
from openprogram.runtime.execution.store.run_tables import SessionRunLog
from openprogram.state.store import SessionStore
from tests.support.waiting import wait_until

ROOT = Path(__file__).resolve().parents[3]
EXECUTION = ROOT / "openprogram" / "runtime" / "execution"
SESSION = "session-1"


class World:
    def __init__(self, tmp_path, monkeypatch):
        self.store = ExecutionStore(tmp_path / "runs" / "executions.sqlite3")
        self.control = RuntimeControlService(self.store, AttemptStore(self.store), DriverRegistry())
        self.sessions = SessionStore(tmp_path / "sessions")
        self.sessions.create_session(SESSION, "main", status="running")
        self.sessions.append_message(SESSION, {"id": "msg-1", "role": "user", "content": "hello"})
        self.frames: list[dict] = []
        self.settled: list[str] = []
        self.ownerless: list[str] = []
        monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: self.sessions)
        monkeypatch.setattr("openprogram.runtime.events.emit_ws_frame", self.frames.append)
        monkeypatch.setattr(hooks, "settle_terminal", lambda _store, item: self.settled.append(item.status.value))
        monkeypatch.setattr(hooks, "close_ownerless_run",
                            lambda _store, item: self.ownerless.append(item.status.value))

    def admit(self, name="msg-1", *, kind="chat"):
        payload = {"version": 1, "kind": kind, "request": {
            "user_text": "hello", "agent_id": "main", "source": "web", "user_already_persisted": True}}
        revision = self.store.create_revision(manifest={"entrypoint": kind})
        return self.store.admit_execution(
            session_id=SESSION, revision_id=revision.revision_id, input_ref=f"agent-turn:{name}", input_hash=name,
            entrypoint="chat", trusted_actor={"subject": "user-1"}, config_snapshot_ref="config:test",
            user_message_id=name, assistant_message_id=f"{name}_reply",
            agent_turn_payload=payload if kind == "chat" else None,
        )

    def start(self, execution):
        attempts = self.control.attempts
        attempt, leased = attempts.lease(
            execution.execution_id, expected_version=execution.status_version, owner_id="turn")
        return attempts.activate(attempt.attempt_id, generation=attempt.generation,
                                 expected_execution_version=leased.status_version)

    def finish(self, target, *, reason_code=None, failure_text=None, name="msg-1", started=None):
        attempt, running = started or self.start(self.admit(name))
        return self.control.finish_attempt(
            attempt_id=attempt.attempt_id, generation=attempt.generation,
            expected_execution_version=running.status_version, target=target, outcome=target.value,
            reason_code=reason_code, failure_text=failure_text).execution

    def end_unsettled(self, target, **fields):
        """What a process killed right after the commit leaves."""
        attempt, running = self.start(self.admit())
        if target is ExecutionStatus.CANCELLED:
            running = self.store.transition_execution(
                running.execution_id, expected_version=running.status_version, target=ExecutionStatus.CANCELLING)
        _ended, execution = self.control.attempts.finish(
            attempt.attempt_id, generation=attempt.generation, expected_execution_version=running.status_version,
            target=target, outcome=target.value, **fields)
        return execution

    def open_reply(self, status="running", content="partial"):
        self.sessions.append_message(SESSION, {
            "id": "msg-1_reply", "role": "assistant", "content": content, "status": status, "predecessor": "msg-1"})

    def reply(self):
        return next((row for row in self.sessions.get_messages(SESSION) if row["id"] == "msg-1_reply"), None)

    def owed(self, execution):
        return self.store.ending_owed(execution.execution_id)

    def error_frames(self):
        return [frame["data"] for frame in self.frames
                if frame.get("type") == "chat_response" and frame["data"]["type"] == "error"]

    def updates(self):
        return [frame["data"]["execution"]["status"] for frame in self.frames
                if frame.get("type") == "execution.updated"]


@pytest.fixture
def world(tmp_path, monkeypatch):
    world = World(tmp_path, monkeypatch)
    yield world
    world.sessions.close()


# -- the mark ---------------------------------------------------------------


@pytest.mark.parametrize("target", [
    ExecutionStatus.COMPLETED, ExecutionStatus.FAILED, ExecutionStatus.CANCELLED, ExecutionStatus.INTERRUPTED,
    ExecutionStatus.RECONCILIATION_REQUIRED,
])
def test_an_ending_is_owed_from_its_commit_and_keeps_the_conversation_marked(world, target):
    execution = world.end_unsettled(target)
    log = world.store.tables.log

    assert world.owed(execution) == execution.status_version
    assert log.active_sessions() == [SESSION]
    assert world.store.tables.forget_finished_sessions(-1, now=time.time() + 60) == 0
    assert "ending_owed" not in execution.to_dict()

    events = world.store.latest_global_event_sequence()
    assert event_effects.settle_ending(world.store, execution.execution_id)

    after = world.store.get_execution(execution.execution_id)
    assert world.owed(execution) is None and after == execution
    assert world.store.latest_global_event_sequence() == events
    # A turn waiting for reconciliation is still unfinished work.
    finished = target is not ExecutionStatus.RECONCILIATION_REQUIRED
    assert log.active_sessions() == ([] if finished else [SESSION])
    assert world.store.tables.forget_finished_sessions(-1, now=time.time() + 60) == int(finished)


def test_an_execution_that_goes_on_owes_nothing(world):
    execution = world.end_unsettled(ExecutionStatus.RECONCILIATION_REQUIRED)
    paused = world.store.transition_execution(
        execution.execution_id, expected_version=execution.status_version, target=ExecutionStatus.PAUSED)
    assert world.owed(paused) is None


def test_clearing_an_older_ending_leaves_the_newer_one_owed(world):
    first = world.end_unsettled(ExecutionStatus.RECONCILIATION_REQUIRED)
    last = world.store.transition_execution(
        first.execution_id, expected_version=first.status_version, target=ExecutionStatus.INTERRUPTED)
    assert not world.store.clear_ending_owed(first.execution_id, first.status_version)
    assert world.owed(last) == last.status_version


@pytest.mark.parametrize("followed", [True, False])
def test_a_stop_settled_late_leaves_the_status_of_the_turn_that_followed(world, followed):
    world.open_reply()
    stopped = world.end_unsettled(ExecutionStatus.CANCELLED)
    if followed:
        world.finish(ExecutionStatus.COMPLETED, name="msg-2")
        world.sessions.update_session(SESSION, status="done")

    assert event_effects.settle_ending(world.store, stopped.execution_id)

    assert world.reply()["status"] == "cancelled"
    assert world.sessions.get_session(SESSION)["status"] == ("done" if followed else "idle")


def _statements(node: ast.AST):
    """The innermost function around every ``executions`` write in a module."""
    def walk(node, function):
        for child in ast.iter_child_nodes(node):
            inside = child.name if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) else function
            if (isinstance(child, ast.Call) and getattr(child.func, "attr", "") in {"update", "insert", "change_row", "add_row"}
                    and child.args and isinstance(child.args[0], ast.Constant) and child.args[0].value == "executions"):
                yield inside, child
            yield from walk(child, inside)
    yield from walk(node, None)


def test_only_two_functions_write_a_final_status():
    """A third writer would end an execution without owing its ending."""
    writers = {}
    for path in sorted((ROOT / "openprogram").rglob("*.py")):
        source = path.read_text(encoding="utf-8")
        if '"executions"' not in source:
            continue
        for function, call in _statements(ast.parse(source)):
            values = call.args[1] if len(call.args) > 1 else None
            if call.func.attr in {"insert", "add_row"}:
                continue  # A row starts from its record: always queued, see below.
            literal = isinstance(values, ast.Dict) and None not in values.keys
            if literal and not any(getattr(key, "value", None) == "status" for key in values.keys):
                continue
            writers.setdefault(function, set()).add(path.relative_to(ROOT).as_posix())
    assert writers == {
        "_transition_execution": {"openprogram/runtime/execution/store/commands.py"},
        "_take_recorded_ending": {"openprogram/runtime/execution/control/recovery.py"},
    }
    inserts = [(path.name, function) for path in sorted(EXECUTION.rglob("*.py"))
               for function, call in _statements(ast.parse(path.read_text(encoding="utf-8")))
               if call.func.attr in {"insert", "add_row"}]
    assert inserts == [("records.py", "_insert_execution")]
    created = [keyword.value for path in sorted(EXECUTION.rglob("*.py"))
               for call in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
               if isinstance(call, ast.Call) and getattr(call.func, "id", "") == "ExecutionRecord"
               and path.name != "records.py"
               for keyword in call.keywords if keyword.arg == "status"]
    # A forked branch may start paused; no execution starts ended.
    assert {name for value in created for name in re.findall(r"ExecutionStatus\.(\w+)", ast.unparse(value))} == {
        "QUEUED", "PAUSED"}


# -- applying it ------------------------------------------------------------


def test_a_live_turn_that_closed_its_reply_has_only_the_mark_cleared(world):
    started = world.start(world.admit())
    world.open_reply("completed", "an answer")
    world.sessions.update_session(SESSION, status="done")
    before = (world.sessions.get_messages(SESSION), world.sessions.get_session(SESSION))

    execution = world.finish(ExecutionStatus.COMPLETED, started=started)

    assert world.owed(execution) is None
    assert (world.sessions.get_messages(SESSION), world.sessions.get_session(SESSION)) == before
    assert world.settled == ["completed"] and world.ownerless == [] and world.error_frames() == []


@pytest.mark.parametrize("reply", ["open", "missing"])
@pytest.mark.parametrize("target, reason, row_status, session_status", [
    (ExecutionStatus.FAILED, "chat_activation_failed", "error", "failed"),
    (ExecutionStatus.CANCELLED, "cancel.user", "cancelled", "idle"),
])
def test_settling_an_ending_again_changes_nothing(world, monkeypatch, reply, target, reason, row_status, session_status):
    if reply == "open":
        world.open_reply()
    execution = world.end_unsettled(target, reason_code=reason, failure_text="disk full")
    # A process that dies before the mark is cleared settles the whole ending again.
    clear = ExecutionStore.clear_ending_owed
    monkeypatch.setattr(ExecutionStore, "clear_ending_owed", lambda *_args: False)

    seen = []
    for _ in range(3):
        assert event_effects.settle_ending(world.store, execution.execution_id)
        seen.append((world.sessions.get_messages(SESSION), world.sessions.get_session(SESSION)["head_id"],
                     world.sessions.get_session(SESSION)["status"]))
    monkeypatch.setattr(ExecutionStore, "clear_ending_owed", clear)

    assert seen[0] == seen[1] == seen[2]
    rows, head, status = seen[0]
    assert [row["id"] for row in rows] == ["msg-1", "msg-1_reply"]
    assert (rows[-1]["status"], head, status) == (row_status, "msg-1_reply", session_status)
    assert len(world.error_frames()) == int(target is ExecutionStatus.FAILED)
    assert world.owed(execution) == execution.status_version


def test_a_completed_or_interrupted_turn_without_a_reply_gets_none(world):
    for target in (ExecutionStatus.COMPLETED, ExecutionStatus.INTERRUPTED):
        execution = world.end_unsettled(target)
        event_effects.settle_ending(world.store, execution.execution_id)
        assert world.reply() is None and world.owed(execution) is None
    assert world.sessions.get_session(SESSION)["status"] == "done"


def test_an_owner_lost_for_reconciliation_leaves_a_paused_reply(world):
    world.open_reply()
    execution = world.end_unsettled(ExecutionStatus.RECONCILIATION_REQUIRED, reason_code="effect_reconciliation")
    event_effects.settle_ending(world.store, execution.execution_id)
    assert (world.reply()["status"], world.reply()["pause_reason"]) == ("paused", "effect_reconciliation")
    assert world.settled == [] and world.sessions.get_session(SESSION)["status"] == "done"


def test_a_failed_function_run_settles_its_row_without_a_frame(world):
    world.open_reply()
    attempt, running = world.start(world.admit(kind="tool"))
    _ended, execution = world.control.attempts.finish(
        attempt.attempt_id, generation=attempt.generation, expected_execution_version=running.status_version,
        target=ExecutionStatus.FAILED, outcome="failed", reason_code="function_handoff_failed")
    event_effects.settle_ending(world.store, execution.execution_id)
    assert world.reply()["status"] == "error" and world.reply()["content"] == "partial"
    assert world.error_frames() == []


def test_the_card_of_a_failed_function_run_says_why(world):
    from openprogram.state.store.session.nodes import Call, ROLE_CODE
    from openprogram.state.store import SessionNodeWriter

    SessionNodeWriter(world.sessions, SESSION).append(Call(
        id="msg-1_reply", role=ROLE_CODE, name="word_count", input={}, output=None, metadata={"status": "running"}))
    started = world.start(world.admit(kind="tool"))
    world.finish(ExecutionStatus.FAILED, reason_code="execution_record_failed", failure_text="disk full", started=started)
    node = world.sessions.get_node(SESSION, "msg-1_reply")
    assert node.output == {"error": "disk full"}
    assert (node.metadata["status"], node.metadata["reason_code"]) == ("error", "execution_record_failed")


def test_a_failure_keeps_the_partial_text_and_adds_its_cause(world):
    world.open_reply()
    world.finish(ExecutionStatus.FAILED, reason_code="chat_activation_failed", failure_text="disk full")
    reply = world.reply()
    assert (reply["content"], reply["error_detail"]) == ("partial", "[error] disk full")
    [frame] = world.error_frames()
    assert frame == {"type": "error", "session_id": SESSION, "msg_id": "msg-1", "row_id": "msg-1_reply",
                     "content": "[error] disk full", "error_detail": "[error] disk full"}
    session = world.sessions.get_session(SESSION)
    assert (session["status"], session["unread"]) == ("failed", True)


def test_a_failure_behind_a_running_turn_does_not_take_its_status(world):
    """The failed turn reported itself; ``running`` is the other turn's."""
    other = world.start(world.admit("msg-2"))
    started = world.start(world.admit())
    world.open_reply("error")
    world.finish(ExecutionStatus.FAILED, reason_code="agent_runner_error", started=started)
    assert world.sessions.get_session(SESSION)["status"] == "running"
    world.finish(ExecutionStatus.COMPLETED, started=other)
    assert world.sessions.get_session(SESSION)["status"] == "done"


def test_nothing_is_written_for_a_deleted_conversation(world, monkeypatch):
    execution = world.end_unsettled(ExecutionStatus.FAILED, reason_code="agent_runner_error")
    monkeypatch.setattr(world.store.tables.log, "session_gone", lambda _session: True)
    monkeypatch.setattr(event_effects.EndingProjection, "apply", lambda *_a, **_k: pytest.fail("written"))

    def settle(_store, _execution):
        raise RuntimeError("no such conversation")

    monkeypatch.setattr(hooks, "settle_terminal", settle)
    assert event_effects.settle_ending(world.store, execution.execution_id)
    assert world.owed(execution) is None and world.frames == []


def test_a_registered_live_close_runs_first_and_writes_the_status_itself(world):
    started = world.start(world.admit())
    world.open_reply()
    order = []

    def close(execution):
        order.append((execution.status.value, world.reply()["status"], list(world.settled)))
        world.sessions.update_node(SESSION, "msg-1_reply", metadata={"status": "error", "error": "own words"})
        world.sessions.update_session(SESSION, status="failed", unread=False)

    execution_id = started[1].execution_id
    event_effects.register_live_close(execution_id, close)
    execution = world.finish(ExecutionStatus.FAILED, reason_code="agent_runner_error", started=started)

    assert order == [("failed", "running", [])]
    assert world.error_frames() == [] and world.sessions.get_session(SESSION)["unread"] is False
    assert world.owed(execution) is None and execution_id not in event_effects._live_closes


def test_a_live_close_that_fails_leaves_the_ending_to_the_rows(world):
    started = world.start(world.admit())
    world.open_reply()

    def close(_execution):
        raise OSError(28, "No space left")

    event_effects.register_live_close(started[1].execution_id, close)
    execution = world.finish(ExecutionStatus.FAILED, reason_code="agent_runner_error", started=started)
    assert world.reply()["status"] == "error" and len(world.error_frames()) == 1
    assert world.owed(execution) is None


# -- parts that fail ----------------------------------------------------------


def test_an_engine_that_cannot_settle_yet_keeps_the_ending_owed(world, monkeypatch):
    world.open_reply()
    calls = []

    def settle(_store, execution):
        calls.append(execution.status.value)
        if len(calls) == 1:
            raise RuntimeError("busy")

    monkeypatch.setattr(hooks, "settle_terminal", settle)
    execution = world.end_unsettled(ExecutionStatus.CANCELLED, reason_code="cancel.user")
    with pytest.raises(RuntimeError, match="busy"):
        event_effects.settle_ending(world.store, execution.execution_id)
    assert world.reply()["status"] == "cancelled" and world.ownerless == ["cancelled"]
    assert world.owed(execution) == execution.status_version
    assert event_effects.settle_ending(world.store, execution.execution_id)
    assert world.owed(execution) is None


def test_what_a_stopping_worker_settles_is_settled_again_by_the_next(world, monkeypatch):
    monkeypatch.setattr(hooks, "settle_terminal", lambda *_args: False)
    execution = world.finish(ExecutionStatus.COMPLETED)
    assert world.owed(execution) == execution.status_version


def test_a_reply_that_cannot_be_written_does_not_fail_the_finish(world, monkeypatch):
    def unwritable(*_args, **_kwargs):
        raise OSError(28, "No space left")

    monkeypatch.setattr(event_effects.EndingProjection, "apply", unwritable)
    execution = world.finish(ExecutionStatus.FAILED, reason_code="agent_runner_error")
    assert execution.status is ExecutionStatus.FAILED and world.settled == ["failed"]
    assert world.owed(execution) == execution.status_version


def test_a_failing_effect_waits_longer_each_time_and_is_never_given_up(world, monkeypatch):
    execution = world.end_unsettled(ExecutionStatus.FAILED, reason_code="agent_runner_error")
    effects = ExecutionEventEffects(world.store, after=0)
    now = [1000.0]
    monkeypatch.setattr(event_effects.time, "monotonic", lambda: now[0])
    apply = event_effects.EndingProjection.apply

    def unwritable(*_args, **_kwargs):
        raise OSError(28, "No space left")

    monkeypatch.setattr(event_effects.EndingProjection, "apply", unwritable)
    delays = []
    for _ in range(12):
        effects.drain()
        delays.append(effects.seconds_to_next_retry())
        now[0] += delays[-1]
    assert delays == [1, 2, 4, 8, 16, 32, 64, 128, 256, 300, 300, 300]
    assert "failed" not in world.updates()

    monkeypatch.setattr(event_effects.EndingProjection, "apply", apply)
    effects.drain()
    assert effects.seconds_to_next_retry() is None
    assert world.reply()["status"] == "error" and world.owed(execution) is None
    assert world.updates()[-1] == "failed"


def test_the_engines_wait_for_a_restart_to_decide_about_the_turn(world):
    """A chat Goal goes on with the new turn a restart starts; settled before, it would pause."""
    from openprogram.runtime.execution.recovery import restart

    world.open_reply()
    execution = world.end_unsettled(ExecutionStatus.INTERRUPTED, reason_code="owner_lost")
    with world.store._transaction() as connection:
        restart.record_intent(world.store, connection, execution, interrupted_at=time.time(), seconds=-1, mode="new_turn")
    effects = ExecutionEventEffects(world.store, after=0)
    effects.drain()
    assert world.reply()["status"] == "interrupted" and world.settled == []
    assert ExecutionEventEffects(world.store).catch_up() == 1
    assert world.settled == [] and world.owed(execution) == execution.status_version

    [intent] = [event for event in world.store.list_events(execution.execution_id)
                if event.kind == "execution.restart.requested"]
    restart._settle(world.store, execution, intent, "new_turn_admitted")
    effects.drain()
    assert world.settled == ["interrupted"] and world.owed(execution) is None


# -- one thread at a time -----------------------------------------------------


def test_the_event_thread_leaves_an_ending_to_the_thread_that_settles_it(world, monkeypatch):
    world.open_reply()
    execution = world.end_unsettled(ExecutionStatus.FAILED, reason_code="agent_runner_error")
    effects = ExecutionEventEffects(world.store, after=0)
    held, release = threading.Event(), threading.Event()

    def settle():
        with event_effects.settling(world.store, execution.execution_id) as mine:
            assert mine
            held.set()
            release.wait(10)
            event_effects.settle_ending(world.store, execution.execution_id)

    thread = threading.Thread(target=settle)
    thread.start()
    assert held.wait(10)
    try:
        for _ in range(8):
            effects.drain()
        assert effects._retries == {} and len(effects._postponed) == 1
        assert effects.seconds_to_next_retry() is None
        assert "failed" not in world.updates() and world.reply()["status"] == "running"
    finally:
        release.set()
        thread.join(10)
    order = [frame["type"] for frame in world.frames if frame["type"] in {"chat_response", "execution.updated"}]
    effects.drain()
    assert effects._postponed == {} and world.updates()[-1] == "failed"
    assert order[-1] == "chat_response" and len(world.error_frames()) == 1


def test_the_end_of_a_turn_is_announced_once_its_reply_is_closed(world, monkeypatch):
    """``finish_attempt`` wakes the event thread with its commit and still settles first."""
    seen = []
    monkeypatch.setattr("openprogram.runtime.events.emit_ws_frame", lambda frame: seen.append(
        (frame["data"]["execution"]["status"], (world.reply() or {}).get("status")))
        if frame.get("type") == "execution.updated" else None)
    started = world.start(world.admit())
    world.open_reply()
    apply = event_effects.EndingProjection.apply

    settled_by, unbind = [], world.control.registry.unbind

    def slowly(self, *args, **kwargs):
        settled_by.append(threading.get_ident())
        time.sleep(0.2)
        return apply(self, *args, **kwargs)

    def slowly_unbound(*args, **kwargs):
        time.sleep(0.2)  # The commit has woken the event thread, nothing is settled yet.
        return unbind(*args, **kwargs)

    monkeypatch.setattr(event_effects.EndingProjection, "apply", slowly)
    monkeypatch.setattr(world.control.registry, "unbind", slowly_unbound)
    worker = start_event_effects(world.store)
    try:
        world.finish(ExecutionStatus.FAILED, reason_code="agent_runner_error", started=started)
        assert wait_until(lambda: seen and seen[-1][0] == "failed", timeout=10)
        assert worker.effects._retries == {}
    finally:
        assert stop_event_effects(world.store)
    assert seen[-1] == ("failed", "error") and settled_by == [threading.get_ident()]


# -- the next start -----------------------------------------------------------


def test_startup_drops_an_ending_owed_for_more_than_a_week(world, caplog):
    world.open_reply()
    execution = world.end_unsettled(ExecutionStatus.FAILED, reason_code="agent_runner_error")
    with world.store._transaction() as connection:
        connection.update("executions", {"terminal_at": time.time() - 8 * 86400}, execution_id=execution.execution_id)
    ExecutionEventEffects(world.store).catch_up()
    assert world.owed(execution) is None and world.reply()["status"] == "running"
    assert execution.execution_id in caplog.text


def test_startup_does_not_wait_for_a_reply_nobody_can_still_write(world):
    execution = world.end_unsettled(ExecutionStatus.CANCELLED, reason_code="cancel.user")
    with world.store._transaction() as connection:
        connection.delete("execution_agent_turn_inputs", execution_id=execution.execution_id)
    with pytest.raises(event_effects.EndingNotSettled):
        event_effects.settle_ending(world.store, execution.execution_id)
    assert ExecutionEventEffects(world.store).catch_up() == 1
    assert world.owed(execution) is None and world.reply() is None


def test_the_event_thread_settles_an_ending_no_event_announced(world, monkeypatch):
    world.open_reply()
    execution = world.end_unsettled(ExecutionStatus.CANCELLED, reason_code="cancel.user")
    worker = event_effects.EventEffectsWorker(world.store)
    worker._settle_unannounced_endings()
    assert world.owed(execution) is not None  # Not due yet.
    worker._next_owed_look = 0.0
    worker._settle_unannounced_endings()
    assert world.owed(execution) is not None  # Its own process may still be settling it.
    monkeypatch.setattr(event_effects, "_OWED_ENDING_GRACE_SECONDS", 0.0)
    worker._next_owed_look = 0.0
    worker._settle_unannounced_endings()
    assert world.owed(execution) is None and world.reply()["status"] == "cancelled"


@pytest.mark.parametrize("target, status", [("completed", "completed"), ("failed", "error"), ("cancelled", "cancelled")])
def test_loading_a_conversation_closes_an_open_row_the_same_way(world, monkeypatch, target, status):
    from openprogram.runtime.execution.projections import dag

    world.open_reply()
    execution = world.end_unsettled(ExecutionStatus(target), reason_code="owner_lost_before_activation")
    monkeypatch.setattr("openprogram.runtime.execution.default_store", lambda: world.store)
    # A failure still owed is left to be written with its cause.
    dag.reconcile_session_projection(SESSION)
    assert world.reply()["status"] == ("running" if target == "failed" else status)

    world.store.clear_ending_owed(execution.execution_id, execution.status_version)
    dag.reconcile_session_projection(SESSION)
    assert world.reply()["status"] == status
    assert world.reply().get("error") == ("owner_lost_before_activation" if target == "failed" else None)


# -- the logs -------------------------------------------------------------------


_READ_LOG = """
import json, sys
from pathlib import Path
from openprogram.runtime.execution._schema import TABLES
from openprogram.runtime.execution.store.run_tables import RunLogFiles, RunTables
tables = RunTables(RunLogFiles(Path(sys.argv[1])))
tables.ensure_session(sys.argv[2])
rows = tables.handle.rows("executions", order="execution_id")
print(json.dumps({"known": "ending_owed" in TABLES["executions"].columns, "rows": [
    [row["execution_id"], row["status"], row["status_version"], row["reason_code"], row["terminal_at"]] for row in rows]}))
# What startup recovery does with an ending another process recorded.
with tables.transaction() as connection:
    connection.update("executions", tables.recorded_ending(sys.argv[2], sys.argv[3]), execution_id=sys.argv[3])
"""


def test_the_previous_release_reads_the_same_states(world, tmp_path):
    tag = "v1.15.15"
    if subprocess.run(["git", "-C", str(ROOT), "rev-parse", "-q", "--verify", f"{tag}^{{commit}}"],
                      capture_output=True).returncode:
        pytest.skip(f"this checkout does not have the tag {tag}")
    settled = world.finish(ExecutionStatus.COMPLETED)
    world.end_unsettled(ExecutionStatus.FAILED, reason_code="agent_runner_error")
    world.end_unsettled(ExecutionStatus.RECONCILIATION_REQUIRED, reason_code="effect_reconciliation")
    world.start(world.admit())
    current = [[item.execution_id, item.status.value, item.status_version, item.reason_code, item.terminal_at]
               for item in sorted(world.store.list_for_session(SESSION), key=lambda item: item.execution_id)]
    assert [bool(world.store.ending_owed(row[0])) for row in current].count(True) == 2

    release = tmp_path / "release"
    release.mkdir()
    archive = subprocess.run(["git", "-C", str(ROOT), "archive", tag, "openprogram"], capture_output=True, check=True)
    subprocess.run(["tar", "-x", "-C", str(release)], input=archive.stdout, check=True)
    read = subprocess.run(
        [sys.executable, "-c", _READ_LOG, str(world.store.tables.log.root), SESSION, settled.execution_id], cwd=release,
        capture_output=True, text=True, timeout=60, env={**os.environ, "PYTHONPATH": str(release)})
    assert read.returncode == 0, read.stderr[-2000:]
    assert json.loads(read.stdout) == {"known": False, "rows": current}


def test_a_row_the_previous_release_wrote_owes_nothing(world):
    execution = world.end_unsettled(ExecutionStatus.FAILED, reason_code="agent_runner_error")
    tables = world.store.tables
    line = {"t": "executions", "r": {key: value for key, value in tables.handle.get(
        "executions", execution.execution_id).items() if key != "ending_owed"}}
    tables.log.append(SESSION, [line])
    tables.forget_session(SESSION)
    tables.ensure_session(SESSION)
    assert world.store.get_execution(execution.execution_id) == execution
    assert world.owed(execution) is None


def test_the_relational_log_keeps_an_owed_ending_across_a_restart(tmp_path, monkeypatch):
    from openprogram.runtime.execution.store.run_tables import RelationalRunLog, RunTables

    monkeypatch.setenv("OPENPROGRAM_EXECUTION_RELATIONAL", "1")
    world = World(tmp_path, monkeypatch)
    world.open_reply()
    execution = world.end_unsettled(ExecutionStatus.FAILED, reason_code="agent_runner_error", failure_text="disk full")
    log = world.store.tables.log
    assert isinstance(log, RelationalRunLog) and log.active_sessions() == [SESSION]

    world.store.tables = RunTables(RelationalRunLog(log.root))  # What the next process opens.
    assert world.owed(execution) == execution.status_version
    assert ExecutionEventEffects(world.store).catch_up() == 1
    assert world.reply()["status"] == "error"
    again = RunTables(RelationalRunLog(log.root))
    again.ensure_session(SESSION)
    assert again.handle.get("executions", execution.execution_id)["ending_owed"] is None
    assert log.active_sessions() == []
    world.sessions.close()


def test_settling_costs_a_completed_turn_one_line_and_no_flush_to_disk(world, tmp_path, monkeypatch):
    """The conversation's own log, as the Worker writes it."""
    from openprogram.state.store.session.session_store import shared as session_shared

    monkeypatch.setattr(session_shared, "_default_store", world.sessions)
    log = SessionRunLog(world.sessions.root_path.parent)
    monkeypatch.setattr(log, "_sessions", lambda: world.sessions)
    world.store.tables = type(world.store.tables)(log)
    lines, flushed, settling = [], [], [None]  # The store's own threads flush what they please.
    me = threading.get_ident()
    append, fsync, clear = log.append, os.fsync, ExecutionStore.clear_ending_owed

    def counted(session_id, rows):
        lines.extend(row for row in rows if row["t"] == "executions" and settling[0])
        append(session_id, rows)

    def counting_clear(store, *args):
        settling[0] = me
        try:
            return clear(store, *args)
        finally:
            settling[0] = None

    monkeypatch.setattr(log, "append", counted)
    monkeypatch.setattr(ExecutionStore, "clear_ending_owed", counting_clear)
    monkeypatch.setattr(os, "fsync", lambda descriptor: (flushed.append(True) if settling[0] == threading.get_ident() else None,
                                                         fsync(descriptor))[1])
    turns = [world.start(world.admit(f"turn-{number}")) for number in range(200)]
    for started in turns:
        execution = world.finish(ExecutionStatus.COMPLETED, started=started)
        assert world.owed(execution) is None
    assert len(lines) == 200 and flushed == []
    assert all(line["r"]["status"] == "completed" and "ending_owed" not in line["r"] for line in lines)
