"""A background agent's result is told only once its notice turn is admitted.

The real sweep, dispatch thread and durable admission, with an admission or a
start that fails: the notice is tried again, and one that never gets a turn
ends as an error row in the conversation.
"""
from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest

from openprogram.runtime.jobs import notices
from tests.unit.agent.jobs.test_job_notices import _job, _pending
from tests.unit.agent.jobs.test_job_notices import session  # noqa: F401 - shared fixture


@pytest.fixture
def notice_turns(session, monkeypatch, tmp_path):
    """The real ``deliver`` and follow-up dispatch, with a notice turn whose
    admission and start can be made to fail."""
    from openprogram.runtime.conversation.production_driver import CanonicalAgentAdapter
    from openprogram.runtime.execution import ExecutionStore
    from openprogram.runtime.execution.control import RuntimeControlService
    from openprogram.runtime.execution import AttemptStore
    from openprogram.runtime.execution.driver import DriverRegistry
    from openprogram.runtime.jobs.runner.progress import ProgressOperations

    store = ExecutionStore(tmp_path / "executions.sqlite3")
    control = RuntimeControlService(store, AttemptStore(store), DriverRegistry())
    monkeypatch.setattr("openprogram.runtime.execution.default_store", lambda: store)
    monkeypatch.setattr("openprogram.runtime.execution.default_control_service", lambda: control)
    state = SimpleNamespace(store=store, refuse=0, admits=0, ran=[], fail_start=False, now=1000.0)

    def run_turn(*, request, cancel_event):
        state.ran.append(request.user_text)
        return SimpleNamespace(failed=False, error=None)

    class Adapter(CanonicalAgentAdapter):
        def admit(self, *args, **kwargs):
            state.admits += 1
            if state.admits <= state.refuse:
                raise RuntimeError("database is locked")
            return super().admit(*args, **kwargs)

    def adapter(**_options):
        built = Adapter(store=store, turn_runner=run_turn)
        if state.fail_start:
            def refuse(execution, *_args, **_kwargs):
                if state.fail_start == "after its message":
                    source = store.get_execution_input(execution.execution_id)
                    session.append_after_head("p1", {
                        "id": source.user_message_id, "role": "user", "content": "notice", "timestamp": state.now})
                raise OSError(24, "Too many open files")
            built.driver._resolve_activation_input = refuse
        return built

    monkeypatch.setattr("openprogram.runtime.conversation_link.agent_adapter", adapter)
    monkeypatch.setattr(notices, "time", SimpleNamespace(time=lambda: state.now))
    threads = []

    class Thread(threading.Thread):
        def start(self):
            threads.append(self)
            super().start()

    monkeypatch.setattr("openprogram.runtime.jobs.runner.shared.threading",
                        SimpleNamespace(Thread=Thread, Lock=threading.Lock))
    lock = threading.Lock()
    runner = SimpleNamespace(
        _execution_store=SimpleNamespace(get_job_agent_input=lambda _id: None),
        _followup_lock=lambda _session: lock,
        _report_unstarted_notice=ProgressOperations._report_unstarted_notice,
    )
    runner._dispatch_followup = lambda *jobs, **options: ProgressOperations._dispatch_followup(runner, *jobs, **options)
    monkeypatch.setattr("openprogram.runtime.jobs.get_runner", lambda: runner)

    def sweep(*, after: float = 0.0):
        state.now += after
        notices.sweep()
        while threads:
            threads.pop().join(30)

    state.sweep = sweep
    return state


def _error_rows(session) -> list[str]:
    return [row["content"] for row in session.get_messages("p1") if row["role"] == "system"]


def test_a_notice_whose_turn_is_not_admitted_is_told_by_a_later_one(session, notice_turns):
    job = _job()
    notices.queue(job)
    notice_turns.refuse = 1
    notice_turns.sweep()
    assert notice_turns.ran == []
    assert notices._due == {"p1"}
    assert notices.queue(job) is False  # it is still to be told

    notice_turns.sweep()  # too early: the wait after a failed try
    assert notice_turns.admits == 1 and _pending() == ["j1"]
    notice_turns.sweep(after=10)
    [text] = notice_turns.ran
    assert "X is fine" in text
    path = notices._path("p1")
    assert (_pending(), notices._in_flight(path)) == ([], [])
    assert notices._answered(path) == ["j1"]

    for _ in range(3):
        notice_turns.sweep(after=100)
    assert len(notice_turns.ran) == 1 and notices._due == set()
    assert _error_rows(session) == []


def test_a_result_read_while_its_notice_failed_is_not_told_again(session, notice_turns):
    job = _job()
    notices.queue(job)
    notice_turns.refuse = 1
    notice_turns.sweep()
    notices.consume(job)
    notice_turns.sweep(after=100)
    assert notice_turns.ran == [] and _pending() == [] and notices._due == set()


def test_a_notice_that_is_never_admitted_ends_as_an_error_in_the_conversation(session, notice_turns):
    notices.queue(_job())
    notice_turns.refuse = 1000
    # One look gives the entry back, the next one after the wait tries again.
    for _ in range(2 * notices.ADMIT_ATTEMPTS + 5):
        notice_turns.sweep(after=100)
    assert notice_turns.admits == notices.ADMIT_ATTEMPTS
    [row] = _error_rows(session)
    assert 'Agent "scout" finished' in row and 'read_conversation("j1")' in row
    path = notices._path("p1")
    assert notices._due == set() and notices._undelivered(path) == []
    assert notices._answered(path) == ["j1"]


def test_an_admitted_notice_that_cannot_start_is_reported_and_not_repeated(session, notice_turns):
    notices.queue(_job())
    notice_turns.fail_start = True
    for _ in range(3):
        notice_turns.sweep(after=100)
    assert notice_turns.admits == 1
    [row] = _error_rows(session)
    assert 'read_conversation("j1")' in row
    [execution] = notice_turns.store.list_for_session("p1")
    assert execution.status.value == "failed"


def test_an_admission_that_was_not_recorded_is_settled_without_a_restart(session, notice_turns, monkeypatch):
    notices.queue(_job())
    record = notices.admitted
    calls = []

    def full_disk_once(*args):
        calls.append(args)
        if len(calls) == 1:
            raise OSError(28, "No space left on device")
        record(*args)

    monkeypatch.setattr(notices, "admitted", full_disk_once)
    for _ in range(3):
        notice_turns.sweep(after=100)
    path = notices._path("p1")
    assert len(notice_turns.ran) == notice_turns.admits == 1
    assert notices._undelivered(path) == [] and notices._answered(path) == ["j1"]
    assert notices._due == set() and _error_rows(session) == []


def test_a_notice_turn_that_failed_after_its_message_is_not_reported_twice(session, notice_turns):
    notices.queue(_job())
    notice_turns.fail_start = "after its message"
    notice_turns.sweep()
    [execution] = notice_turns.store.list_for_session("p1")
    assert execution.status.value == "failed"
    assert _error_rows(session) == []


@pytest.mark.parametrize("was_admitted", [False, True])
def test_a_worker_that_ended_while_admitting_leaves_the_notice_to_the_next(
    session, notice_turns, monkeypatch, was_admitted,
):
    from openprogram.runtime.agent.turns.request import TurnRequest
    from openprogram.runtime.conversation.production_driver import CanonicalAgentAdapter

    notices.queue(_job())
    path = notices._path("p1")
    with notices._lock:
        batch_id = notices._take(path, {"j1"}, ["j1"])
    if was_admitted:
        adapter = CanonicalAgentAdapter(store=notice_turns.store)
        admission = adapter.admit(
            TurnRequest(session_id="p1", user_text="notice", agent_id="main", source="job_followup"),
            trusted_actor={"subject": "test"}, user_message_id=None, config_snapshot_ref="job-followup:j1",
            admission_key=notices.followup_key(batch_id))
        adapter.fail_admission(admission, reason_code="test")
    # What the next Worker starts with.
    monkeypatch.setattr(notices, "_admitting", set())
    monkeypatch.setattr(notices, "_due", set())
    monkeypatch.setattr(notices, "_seeded", False)

    notice_turns.sweep()
    notice_turns.sweep(after=100)
    assert len(notice_turns.ran) == (0 if was_admitted else 1)
    assert notices._undelivered(path) == [] and notices._answered(path) == ["j1"]
