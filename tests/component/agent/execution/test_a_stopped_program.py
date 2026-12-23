"""What ends the process a Program runs in, and what is left behind.

A turn, or the code it runs, can have several Programs at work at once. A
call that is given up ends its own process and no other; a stop of the turn
ends them all.
"""
from __future__ import annotations

import contextvars
import pickle
import queue
import threading

import pytest

from openprogram.host.cancellation import Cancelled, check_cancelled
from openprogram.runtime.context.session_database import SessionDB
from openprogram.runtime.conversation import process_runner
from openprogram.runtime.execution import run_control
from openprogram.runtime.execution.run_control import owners
from openprogram.runtime.execution.run_control.tokens import CancellationToken
from openprogram.runtime.execution.run_control.wakeups import set_and_fire
from openprogram.state.store import SessionNodeWriter
from openprogram.state.store.session.nodes import ROLE_CODE, Call
from tests.support.waiting import wait_until

EXECUTION = "exec_1"


class _Process:
    """A child that works until it is killed, told to stop (when ``polite``) or finished by the test."""

    def __init__(self, pid: int, args: tuple, *, polite: bool) -> None:
        self.pid, self.exitcode, self.polite = pid, None, polite
        self.result_path, self.stop_queue = args[5], args[9]
        self.ended = threading.Event()
        self.started = False

    def start(self) -> None:
        self.started = True
        if self.polite:
            threading.Thread(target=self._listen, daemon=True).start()

    def _listen(self) -> None:
        self.stop_queue.get()
        self.finish({"error": "Cancelled: Execution stopped"})

    def finish(self, result: dict | None = None) -> None:
        if result is not None:
            with open(self.result_path, "wb") as stream:
                pickle.dump(result, stream)
        self.exitcode = 0 if result is not None else -9
        self.ended.set()

    def is_alive(self) -> bool:
        return self.started and not self.ended.is_set()

    def join(self, timeout: float | None = None) -> None:
        self.ended.wait(timeout)


class _Processes:
    """Stands for ``multiprocessing``; every process gets the next pid."""

    Queue = queue.Queue

    def __init__(self) -> None:
        self.all: dict[int, _Process] = {}
        self.killed: list[int] = []
        self.polite = False

    def Process(self, *, target, args, daemon):  # noqa: N802 - the name multiprocessing gives it
        process = _Process(len(self.all) + 1, args, polite=self.polite)
        self.all[process.pid] = process
        return process

    def kill_tree(self, pid: int) -> bool:
        self.killed.append(pid)
        self.all[pid].finish()
        return True


@pytest.fixture
def processes(monkeypatch, tmp_path):
    fake = _Processes()
    db = SessionDB(tmp_path / "sessions")
    db.create_session("s", "main", source="test")
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: db)
    monkeypatch.setattr(process_runner.mp, "get_context", lambda _kind: fake)
    monkeypatch.setattr("openprogram.host._platform.processes.kill_process_tree", fake.kill_tree)
    monkeypatch.setattr(process_runner, "STOP_GRACE_SECONDS", 0.05)
    fake.db = db
    return fake


class _Call:
    """One Program call, waiting in a thread as the executor's does."""

    def __init__(self, call_id: str, cancel: threading.Event | None = None) -> None:
        self.cancel, self.result = cancel, None
        self._thread = threading.Thread(target=self._run, args=(call_id,), daemon=True)
        self._thread.start()

    def _run(self, call_id: str) -> None:
        self.result = process_runner.run_agent_method_in_subprocess(
            tool_name="report", kwargs={}, session_id="s", anchor_msg_id="reply",
            parent_call_id=call_id, execution_id=EXECUTION, cancel_event=self.cancel,
        )

    def wait(self) -> dict:
        self._thread.join(20)
        assert self.result is not None
        return self.result


def _running(processes: _Processes, count: int) -> None:
    assert wait_until(lambda: len(process_runner._active.get(EXECUTION, ())) == count, timeout=10)


def test_a_call_given_up_ends_its_own_process_and_no_other(processes):
    first = _Call("t1", threading.Event())
    _running(processes, 1)
    second = _Call("t2", threading.Event())
    _running(processes, 2)

    set_and_fire(first.cancel)

    assert first.wait() == {"killed": True, "signal": 9}
    assert processes.killed == [1]
    assert processes.all[1].stop_queue.get_nowait() == "stop"
    assert processes.all[2].stop_queue.empty()
    processes.all[2].finish({"ok": True, "text": "done"})
    assert second.wait() == {"ok": True, "text": "done"}


def test_a_program_that_ends_when_it_is_told_is_not_killed(processes, monkeypatch):
    monkeypatch.setattr(process_runner, "STOP_GRACE_SECONDS", 20.0)
    processes.polite = True
    call = _Call("t1", threading.Event())
    _running(processes, 1)

    set_and_fire(call.cancel)

    assert call.wait()["error"].startswith("Cancelled")
    assert processes.killed == []


def test_a_stop_of_the_execution_reaches_every_process_it_has(processes):
    calls = []
    for call_id in ("t1", "t2", "t3"):
        calls.append(_Call(call_id))
        _running(processes, len(calls))

    assert process_runner.request_graceful_stop("s", execution_id=EXECUTION)
    assert [process.stop_queue.get_nowait() for process in processes.all.values()] == ["stop"] * 3
    assert process_runner.kill_active_subprocess("s", execution_id=EXECUTION)

    assert [call.wait()["killed"] for call in calls] == [True] * 3
    assert "error" not in calls[0].result, "ended from outside, not by itself"
    assert processes.killed == [1, 2, 3]
    assert not process_runner.is_subprocess_alive("s", execution_id=EXECUTION)


def test_a_call_cancelled_before_it_started_starts_no_process(processes):
    cancelled = threading.Event()
    cancelled.set()

    assert _Call("t1", cancelled).wait() == {"killed": True}
    assert processes.all == {}


def test_the_end_of_a_program_leaves_the_turn_its_own_stop(processes):
    """The turn goes on after the Program: a stop then must still reach it."""
    token = CancellationToken("s", EXECUTION)
    run_control.register_execution_owner(EXECUTION, "s", token=token)
    try:
        call = _Call("t1")
        _running(processes, 1)
        processes.all[1].finish({"ok": True, "text": "done"})
        call.wait()

        assert run_control.owner_is_alive(EXECUTION)
        assert owners._owners[EXECUTION].process is None
        assert token.cancel(), "the token was retired with the process"
    finally:
        run_control.retire_execution_owner(EXECUTION)


def test_a_run_that_was_only_its_process_has_no_owner_after_it(processes):
    call = _Call("t1")
    _running(processes, 1)
    assert wait_until(lambda: run_control.owner_is_alive(EXECUTION), timeout=10)     # registered just after its process

    processes.all[1].finish({"ok": True, "text": "done"})
    call.wait()

    assert not run_control.owner_is_alive(EXECUTION)
    assert EXECUTION not in owners._owners


# ---- the records a killed process leaves -----------------------------------


def _record(db: SessionDB, node_id: str, caller: str, status: str, output=None) -> None:
    SessionNodeWriter(db, "s").append(Call(
        id=node_id, role=ROLE_CODE, name=node_id, caller=caller, output=output, metadata={"status": status},
    ))


def _statuses(db: SessionDB) -> dict[str, str]:
    db.invalidate_cache("s")
    return {node.id: node.metadata["status"] for node in db.get_nodes("s") if node.is_code()}


def test_the_parent_closes_what_a_killed_program_left_open(processes):
    from openprogram.runtime.agent.scopes.state import tool_node_id

    top = tool_node_id("reply", "t1")
    call = _Call("t1", threading.Event())
    _running(processes, 1)
    _record(processes.db, top, "reply", "running")
    _record(processes.db, "step_done", top, "completed", "a")
    _record(processes.db, "step_open", top, "running")
    _record(processes.db, "inner_open", "step_open", "running")
    _record(processes.db, "another_call", "reply", "running")

    set_and_fire(call.cancel)
    call.wait()

    assert _statuses(processes.db) == {
        top: "cancelled", "step_done": "completed", "step_open": "cancelled", "inner_open": "cancelled",
        "another_call": "running",
    }


def test_a_program_that_dies_by_itself_is_recorded_as_failed(processes):
    from openprogram.runtime.agent.scopes.state import tool_node_id

    top = tool_node_id("reply", "t1")
    call = _Call("t1")
    _running(processes, 1)
    _record(processes.db, top, "reply", "running")

    processes.all[1].finish()

    assert call.wait()["error"] == "subprocess died without writing result"
    processes.db.invalidate_cache("s")
    [node] = [node for node in processes.db.get_nodes("s") if node.id == top]
    assert (node.metadata["status"], node.output) == (
        "error", {"error": "subprocess died without writing result"})


def test_an_end_on_record_and_a_stop_under_way_are_left_alone(processes):
    _record(processes.db, "ended", "reply", "error", {"error": "boom"})
    _record(processes.db, "stopping", "reply", "cancelling")

    assert run_control.close_open_records("s", ["ended", "stopping", "unknown"], "cancelled") == []
    assert _statuses(processes.db) == {"ended": "error", "stopping": "cancelling"}


# ---- inside the child -------------------------------------------------------


def test_what_the_child_runs_hears_the_stop_its_parent_sends():
    told: queue.Queue = queue.Queue()

    def work() -> str:
        process_runner._stop_when_told(told, "s", EXECUTION)
        check_cancelled()  # nothing yet
        told.put("stop")
        for _ in range(2000):
            threading.Event().wait(0.01)
            check_cancelled()
        return "never stopped"

    with pytest.raises(Cancelled):
        contextvars.Context().run(work)
