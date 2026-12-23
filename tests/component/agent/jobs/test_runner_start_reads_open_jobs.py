"""A start reads the Jobs that still hold an admission; ended ones are not closed again."""
from __future__ import annotations

import threading
import time

import pytest

from openprogram.runtime.execution import ExecutionStatus
from openprogram.runtime.execution.store.run_tables import RunTables
from openprogram.runtime.jobs import runner as runner_module
from openprogram.runtime.jobs.resource_governance import tables as governance_tables
from openprogram.runtime.jobs.runner import JobRunner, shared
from openprogram.runtime.jobs.store import load_job, save_job
from openprogram.runtime.jobs.types import Job, JobStatus
from tests.component.agent import async_job_support as _async_job_support

store_fixture = _async_job_support.store_fixture


@pytest.fixture
def ended(store_fixture, monkeypatch):
    """Three Jobs a first runner admitted, cancelled and closed."""
    monkeypatch.setattr(shared, "_broadcast", lambda *_a, **_k: None)
    first = JobRunner(max_workers=1)
    jobs = [first.spawn_job(session_id="p1", prompt="work", agent_id="main", parent_msg_id="a1",
                            defer_dispatch=True) for _ in range(3)]
    for job_id in jobs:
        first.cancel_execution(job_id)
    first._reconcile_pass()
    first.shutdown()
    assert all(shared.is_terminal(load_job("p1", job_id).status) for job_id in jobs)
    return jobs


def _count(monkeypatch, name):
    calls = []
    original = getattr(JobRunner, name)

    def counted(self, *args, **kwargs):
        calls.append(args)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(JobRunner, name, counted)
    return calls


def test_a_restart_does_not_close_ended_jobs_again(ended, monkeypatch):
    closed = _count(monkeypatch, "_project_canonical_terminal")
    second = JobRunner(max_workers=1)
    try:
        second._reconcile_pass()
        assert closed == []
    finally:
        second.shutdown()


def test_a_start_reads_the_run_rows_of_an_ended_job_once(ended, monkeypatch):
    """They were read before the dispatcher, let go, and read again by the first pass."""
    from openprogram.models.usage.ledger import UsageLedger
    from openprogram.runtime.jobs.resource_governance import ResourceGovernor
    from openprogram.state.store import default_store

    forgotten = []
    forget = RunTables.forget_finished_sessions
    monkeypatch.setattr(RunTables, "forget_finished_sessions",
                        lambda self, idle, **now: forgotten.append(idle) or forget(self, idle, **now))
    second = JobRunner(max_workers=1)
    try:
        second._reconcile_pass()
        assert forgotten == [shared._FINISHED_SESSION_MEMORY_SECS]
    finally:
        second.shutdown()
    # A process without a runner asks about none of them again.
    ResourceGovernor(UsageLedger(default_store().root_path.parent / "usage.db"))._tables()
    assert forgotten[1:] == [0.0]


def test_an_ended_job_whose_claim_was_not_released_is_closed(ended, monkeypatch):
    governor = type("Governor", (), {"admission_closed": lambda self, job_id: job_id != ended[1]})
    second = JobRunner(max_workers=1)
    try:
        execution = second._execution_store.get_execution(ended[1])
        assert second._closed_already(load_job("p1", ended[0]), second._execution_store.get_execution(ended[0]))
        monkeypatch.setattr(second, "_governor", governor())
        assert not second._closed_already(load_job("p1", ended[1]), execution)
    finally:
        second.shutdown()


def test_the_worker_starts_its_dispatcher_before_it_lists_every_conversation(ended, store_fixture, monkeypatch):
    save_job("p1", Job(id="j_left", parent_session_id="p1", prompt="work", agent_id="main",
                       status=JobStatus.RUNNING))
    listed = _count(monkeypatch, "list_jobs")
    monkeypatch.setattr(shared, "_runner", None)
    runner = runner_module.get_runner()
    try:
        assert listed == [], "ended Jobs are looked at after the dispatcher starts"
        assert runner._dispatcher_thread.is_alive()
        # What a Worker from before admissions left running has ended by then.
        assert load_job("p1", "j_left").status is JobStatus.ERRORED
    finally:
        runner.shutdown()


def test_an_ended_execution_that_still_holds_an_admission_is_closed_before_the_dispatcher(store_fixture, monkeypatch):
    """A crash came between the end of the execution and the release of its admission."""
    monkeypatch.setattr(shared, "_broadcast", lambda *_a, **_k: None)
    first = JobRunner(max_workers=1)
    job_id = first.spawn_job(session_id="p1", prompt="work", agent_id="main", parent_msg_id="a1",
                             defer_dispatch=True)
    store = first._execution_store
    first._execution_control.set_terminal_observer(lambda *_a, **_k: None)
    first.shutdown()
    execution = store.get_execution(job_id)
    store.transition_execution(job_id, expected_version=execution.status_version,
                               target=ExecutionStatus.FAILED, reason_code="error.test")
    assert not shared.is_terminal(load_job("p1", job_id).status)

    # In a Worker one set of tables holds the executions and the admissions,
    # and a conversation whose executions have all ended leaves memory here.
    def forget(self, _idle_seconds, *, now=None):
        self.forget_session("p1")
        return 1

    monkeypatch.setattr(RunTables, "forget_finished_sessions", forget)
    seen = []
    monkeypatch.setattr(JobRunner, "_dispatch_loop",
                        lambda self: seen.append(load_job("p1", job_id).status))
    second = JobRunner(max_workers=1, stored_jobs_later=True)
    try:
        second._dispatcher_thread.join(5)
        assert seen == [JobStatus.ERRORED]
        assert second._governor.admission_state(job_id)[0] == "released"
    finally:
        second.shutdown()


def test_a_request_gets_the_run_tables_while_job_conversations_are_read():
    """The lock is free between two conversations for long enough to be taken."""
    read = []

    class Tables:
        lock = threading.RLock()
        handle = type("Handle", (), {
            "rows": staticmethod(lambda *_a, **_k: [{"session_id": f"s{i}"} for i in range(60)])})

        def ensure_session(self, session_id):
            with self.lock:
                time.sleep(0.005)
                read.append(session_id)

    tables = Tables()
    reader = threading.Thread(target=governance_tables.load_job_sessions, args=(tables,))
    reader.start()
    waits = []
    while reader.is_alive():
        before = len(read)
        with tables.lock:
            waits.append(len(read) - before)
        time.sleep(0.01)
    reader.join()
    assert max(waits) <= 10
