"""No attempt starts on a branch that another turn holds: the turn waits, a Job
keeps its place in the queue and a Continue is refused.

See docs/reference/design/ui/turn-lifecycle/turn-occupancy.html.
"""
from __future__ import annotations

import asyncio
import logging
import subprocess
import sys
import threading
import time
import uuid
from types import SimpleNamespace

import pytest

from openprogram.runtime.execution.attempts import BranchBusy
from openprogram.runtime.execution.model import ExecutionStatus
from openprogram.runtime.permissions.authority import local_owner_authority
from tests.component.agent import async_job_support
from tests.component.agent.execution import test_agent_continuation_real as _real
from tests.component.execution import test_branch_holder as _holder
from tests.component.execution.test_branch_holder import _admit, _pause, _run

# Shared pytest fixtures, bound at module level so pytest collects them here.
chat = _holder.chat
real_agent_chat = _real.real_agent_chat
store_fixture = async_job_support.store_fixture
fake_worker = async_job_support.fake_worker

_wait = _real._wait


def _start(chat, name: str, log: list, *, until: threading.Event | None = None, inside=None, **request):
    """Admit a turn and activate it on a thread of its own, with a stub in place of the model."""
    from openprogram.runtime.agent.turns.request import TurnRequest
    from openprogram.runtime.conversation.production_driver import CanonicalAgentAdapter

    def runner(*, request, cancel_event=None):
        log.append(f"+{name}")
        if inside is not None:
            inside()
        if until is not None:
            assert until.wait(30)
        log.append(f"-{name}")
        return SimpleNamespace(failed=False, stopped=False, final_text=name, assistant_msg_id=None, error=None)

    turn = TurnRequest(**{"session_id": chat.sid, "user_text": "x", "agent_id": "main", "source": "web",
                          "user_msg_id": uuid.uuid4().hex[:10], **request})
    adapter = CanonicalAgentAdapter(store=chat.store, turn_runner=runner)
    admission = adapter.admit(turn, trusted_actor=local_owner_authority(), user_message_id=turn.user_msg_id,
                              config_snapshot_ref="t")
    started = SimpleNamespace(adapter=adapter, admission=admission, answer="nothing yet", error=None)

    def activate():
        try:
            started.answer = asyncio.run(adapter.activate(admission))
        except Exception as exc:
            started.error = exc

    started.thread = threading.Thread(target=activate, daemon=True)
    started.thread.start()
    started.status = lambda: chat.store.get_execution(admission.execution_id).status
    return started


def _end(control, running) -> None:
    control.finish_attempt(
        attempt_id=running.current_attempt_id, generation=running.owner_lease["generation"],
        expected_execution_version=running.status_version, target=ExecutionStatus.COMPLETED, outcome="completed")


def test_a_second_turn_starts_when_the_first_one_ends_and_a_check_in_runs_beside(chat, caplog):
    caplog.set_level(logging.INFO, logger="openprogram.runtime.conversation.production_driver.shared")
    log, gate = [], threading.Event()
    first = _start(chat, "first", log, until=gate)
    _wait(lambda: "+first" in log)
    second = _start(chat, "second", log, source="process_exit")
    check_in = _start(chat, "check-in", log, background=True, advance_head=False)
    other_branch = _start(chat, "other", log, branch_id=chat.other, side_branch=True, advance_head=False)
    for beside in (check_in, other_branch):
        beside.thread.join(20)
        assert beside.status() is ExecutionStatus.COMPLETED
    _wait(lambda: "it waits" in caplog.text)
    assert "+second" not in log and second.status() is ExecutionStatus.QUEUED
    assert f"execution {first.admission.execution_id} holds its branch" in caplog.text
    gate.set()
    second.thread.join(20)
    assert log.index("-first") < log.index("+second") and second.status() is ExecutionStatus.COMPLETED


def test_a_waiting_turn_can_be_ended_while_the_branch_is_held(chat):
    log, gate = [], threading.Event()
    first = _start(chat, "first", log, until=gate)
    _wait(lambda: "+first" in log)
    stopped, failed = _start(chat, "stopped", log), _start(chat, "failed", log)
    asyncio.run(chat.control.request_cancel(
        command_id="stop", execution_id=stopped.admission.execution_id, actor={"surface": "t"}, reason_code="cancel.user"))
    assert failed.adapter.fail_admission(failed.admission)
    for turn in (stopped, failed):
        turn.thread.join(20)
        assert (turn.answer, turn.error) == (None, None)
    assert (stopped.status(), failed.status()) == (ExecutionStatus.CANCELLED, ExecutionStatus.FAILED)
    gate.set()
    first.thread.join(20)
    assert log == ["+first", "-first"]


def test_a_stopping_worker_leaves_a_waiting_turn_queued(chat, monkeypatch):
    from openprogram.runtime.conversation import run_control

    _run(chat, _admit(chat))
    waiting = _start(chat, "waiting", [])
    monkeypatch.setattr(run_control, "is_worker_stopping", lambda: True)
    waiting.thread.join(20)
    assert (waiting.answer, waiting.error) == (None, None) and waiting.status() is ExecutionStatus.QUEUED


def test_continue_is_refused_beside_another_turn_and_an_answered_turn_goes_on(chat):
    async def activator(*_args):
        return None

    def go_on(execution):
        current = chat.store.get_execution(execution.execution_id)
        return asyncio.run(chat.control.request_continue(
            command_id=f"continue:{execution.execution_id}", execution_id=execution.execution_id,
            expected_version=current.status_version, actor={"surface": "t"}, activator=activator))

    paused = _pause(chat, _admit(chat), "paused_before_first_effect")
    asked = _pause(chat, _admit(chat), "wait_open")
    with pytest.raises(BranchBusy) as refused:
        go_on(paused)
    assert refused.value.code == "branch_busy" and refused.value.holder.execution_id == asked.execution_id
    # Nothing of it is kept, so the same command is accepted when the branch is free.
    assert chat.store.get_command(f"continue:{paused.execution_id}") is None
    assert chat.store.get_execution(paused.execution_id) == paused
    with chat.store._transaction() as tables:
        # The check an answer passes; the stub has no checkpoint to go on from.
        assert chat.control.attempts._next_generation(tables, asked) == 2
    asyncio.run(chat.control.request_cancel(
        command_id="stop", execution_id=asked.execution_id, actor={"surface": "t"}, reason_code="cancel.user"))
    go_on(paused)
    assert chat.store.get_command(f"continue:{paused.execution_id}") is not None


def test_a_branch_is_given_out_in_one_step(chat, monkeypatch):
    """A Continue that comes while somebody takes the branch does not find it free as well."""
    from openprogram.runtime.execution import branch_holder
    from tests.support.claims import have

    async def activator(*_args):
        return None

    paused = _pause(chat, _admit(chat), "paused_before_first_effect")
    holders, found_free, continued, given = branch_holder.holders, threading.Event(), threading.Event(), []

    def slow_look(store, session_id=None):
        places = holders(store, session_id)
        if threading.current_thread() is takes:
            found_free.set()
            continued.wait(1)
        return places

    monkeypatch.setattr(branch_holder, "holders", slow_look)
    takes = threading.Thread(target=lambda: given.append(have(chat.sid, "typed")), daemon=True)
    takes.start()
    assert found_free.wait(10)
    with pytest.raises(BranchBusy):
        asyncio.run(chat.control.request_continue(
            command_id="continue", execution_id=paused.execution_id, expected_version=paused.status_version,
            actor={"surface": "t"}, activator=activator))
        continued.set()
    takes.join(20)
    assert given == [True]


def test_a_refused_restart_continuation_is_tried_again(chat, monkeypatch):
    from openprogram.runtime.execution.recovery import restart

    async def activator(*_args):
        return None

    def continued() -> list:
        return [command.kind.value for command in chat.store.list_commands(cut_off.execution_id)]

    monkeypatch.setattr(restart, "window_seconds", lambda: -1)
    monkeypatch.setattr(chat.control, "activator", activator)
    cut_off = _run(chat, _admit(chat))
    chat.control.recover_owner_loss(cut_off.execution_id, continuable=True)
    # A turn a restart started for another one it cut off does not supersede this one.
    running = _run(chat, _admit(chat, restart_resume=True))
    runner = SimpleNamespace(_execution_store=chat.store, _execution_control=chat.control)
    for _pass in range(2):
        restart.reconcile(runner)
        assert continued() == [] and restart.conversation_settling(chat.store, chat.sid)
    _end(chat.control, running)
    restart.reconcile(runner)
    assert continued() == ["execution.continue"]


def test_a_merge_runs_inside_the_turn_that_asked_for_it(real_agent_chat):
    """The /merge turn waits for the merge turn, which writes on the same branch."""
    from tests.component.agent.execution.test_start_failures_chat import _send
    from tests.component.providers.scripted_provider import ScriptedText

    h = real_agent_chat
    h.sessions.create_session("peer", "main", title="peer")
    for message in ({"id": "pu", "role": "user", "content": "hi"}, {"id": "pa", "role": "assistant", "content": "blue",
                                                                          "predecessor": "pu"}):
        h.sessions.append_message("peer", {**message, "timestamp": time.time()})
    h.provider.add_response(ScriptedText("hello"))
    h.provider.add_response(ScriptedText("merged"))
    _send(h, "hello")
    _send(h, "/merge peer -- fold it in")
    assert [turn.status for turn in h.store.list_for_session(h.session_id)] == [ExecutionStatus.COMPLETED] * 3
    assert h.provider.call_count == 2


def test_a_job_whose_branch_is_held_keeps_its_place_and_others_start(tmp_path, store_fixture, fake_worker, monkeypatch):
    """One worker slot: a message to a busy conversation must not take it from the helper of the turn that runs."""
    from openprogram.models.usage.ledger import UsageLedger
    from openprogram.runtime.execution import AttemptStore, DriverRegistry, RuntimeControlService
    from openprogram.runtime.execution.store import default_store
    from openprogram.runtime.jobs.resource_governance import ResourceGovernor
    from openprogram.runtime.jobs.runner import JobRunner

    monkeypatch.setattr("openprogram.state.paths.get_run_state_path", lambda: tmp_path / "execution.sqlite3")
    fake_worker[1].set()
    branch_held, looks = ResourceGovernor._branch_held, []

    def taken_after_the_first_look(governor, tables, job_id):
        looks.append(job_id)
        return len(looks) > 1 and branch_held(governor, tables, job_id)

    monkeypatch.setattr(ResourceGovernor, "_branch_held", taken_after_the_first_look)
    runner = JobRunner(max_workers=1, governor=ResourceGovernor(UsageLedger(tmp_path / "usage.db")))
    store = default_store()
    control = RuntimeControlService(store, AttemptStore(store), DriverRegistry())
    conversation = SimpleNamespace(store=store, control=control, sid="p1")
    try:
        store_fixture.create_session("elsewhere", "main", title="elsewhere")
        running = _run(conversation, _admit(conversation))
        message = runner.spawn_job(session_id="p1", prompt="message", agent_id="main", caller_session_id="elsewhere",
                                   message_origin="agent_delivery", advance_head=True, wait=False)
        heard: list = []
        waiter = threading.Thread(target=lambda: heard.append(runner.await_job(message, timeout=40)), daemon=True)
        waiter.start()
        _wait(lambda: looks.count(message) > 1)  # claimed, refused at its start and back in the queue
        helper = runner.spawn_job(session_id="p1", prompt="helper", agent_id="main", caller_msg_id="a1", wait=False)
        assert runner.await_job(helper, timeout=20).status.value == "completed"
        assert store.get_execution(message).status is ExecutionStatus.QUEUED
        _end(control, running)
        waiter.join(20)
        assert heard and heard[0].status.value == "completed"
    finally:
        runner.shutdown()


def test_two_messages_to_an_idle_conversation_run_one_after_the_other(store_fixture, fake_worker, monkeypatch):
    """Sent at the same moment, the second goes on after the reply to the first."""
    from openprogram.runtime.conversation.peer_agents import dispatch, inbox
    from openprogram.runtime.conversation.production_driver import AgentProductionDriver
    from openprogram.runtime.jobs import get_runner, notices

    turns, receipts, first_may_end = [], [], threading.Event()

    def model_turn(*, request, **_kwargs):
        number = len(turns)
        for message in ({"id": f"q{number}", "role": "user", "predecessor": request.branch_from},
                        {"id": f"r{number}", "role": "assistant", "predecessor": f"q{number}"}):
            store_fixture.append_message("p1", {**message, "content": "x", "timestamp": time.time()})
        turns.append(request.branch_from)
        assert first_may_end.wait(30)
        return SimpleNamespace(failed=False, stopped=False, final_text="ok", head_id=f"r{number}",
                               assistant_msg_id=f"r{number}", error=None)

    monkeypatch.setattr(AgentProductionDriver, "_default_turn_runner", staticmethod(model_turn))
    monkeypatch.setattr(notices, "sweep", lambda: None)  # the replies to the sender are not looked at here
    store_fixture.create_session("elsewhere", "main", title="elsewhere")
    get_runner()

    def send(text: str) -> None:
        receipts.append(dispatch.deliver(
            message=text, sid="elsewhere", aid="ROOT", parent_agent="main", chosen_agent="main", run_session="p1",
            target_tip="a1", caller_authority=local_owner_authority(), messages=0, generations=0))

    async def worker_loop() -> None:
        stop = asyncio.Event()
        sweeps = asyncio.create_task(notices.run_job_notices(stop))
        for text in ("one", "two"):
            threading.Thread(target=send, args=(text,), daemon=True).start()
        try:
            await asyncio.to_thread(_wait, lambda: len(receipts) == 2 and turns)
            assert sorted(receipt.split("]")[0] for receipt in receipts) == ["[delivered", "[queued"], receipts
            assert turns == ["a1"] and inbox.pending_count("p1") == 1
            first_may_end.set()
            await asyncio.to_thread(_wait, lambda: len(turns) == 2)
        finally:
            first_may_end.set()
            stop.set()
            await sweeps

    asyncio.run(worker_loop())
    assert turns == ["a1", "r0"]


_OTHER_PROCESS = """
import sys
from openprogram.runtime.execution import AttemptStore, DriverRegistry, ExecutionStore, RuntimeControlService
from openprogram.runtime.execution.model import ExecutionStatus
from openprogram.runtime.execution.store.run_records import RunRecords
store = ExecutionStore(sys.argv[1], records=RunRecords(sys.argv[1]))
control = RuntimeControlService(store, AttemptStore(store), DriverRegistry())
store.tables.ensure_session(sys.argv[2])
queued = store.get_execution(sys.argv[3])
leased, reserved = control.attempts.lease(queued.execution_id, expected_version=queued.status_version, owner_id="there")
_, running = control.attempts.activate(leased.attempt_id, generation=leased.generation,
                                       expected_execution_version=reserved.status_version)
print("runs", flush=True)
sys.stdin.readline()
control.finish_attempt(attempt_id=leased.attempt_id, generation=leased.generation, outcome="completed",
                       expected_execution_version=running.status_version, target=ExecutionStatus.COMPLETED)
"""


def test_a_turn_waits_for_the_one_another_process_runs(chat):
    there = _admit(chat)
    conversations = str(chat.store.tables.records.sessions.root_path)
    process = subprocess.Popen([sys.executable, "-c", _OTHER_PROCESS, conversations, chat.sid, there.execution_id],
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert process.stdout.readline().strip() == "runs"
        log: list = []
        here = _start(chat, "here", log)
        here.thread.join(3)
        assert here.thread.is_alive() and not log and here.status() is ExecutionStatus.QUEUED
        process.communicate("\n", timeout=30)
        here.thread.join(20)
        assert log == ["+here", "-here"] and here.status() is ExecutionStatus.COMPLETED
    finally:
        process.kill()
