"""A start reads the Jobs that still hold an admission; ended ones are not closed again."""
from __future__ import annotations

import threading
import weakref

import pytest

from openprogram.runtime.execution import ExecutionStatus
from openprogram.runtime.execution.store import run_tables
from openprogram.runtime.execution.store.run_tables import RunRecords, RunTables
from openprogram.runtime.jobs import runner as runner_module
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
    from openprogram.runtime.execution.store.run_records import RunRecords

    asked, read = [], RunRecords.read
    monkeypatch.setattr(RunRecords, "read", lambda records, session_id, tables, after: (
        asked.append((session_id, after)), read(records, session_id, tables, after))[1])
    monkeypatch.setattr(run_tables, "_tables_by_root", weakref.WeakValueDictionary())
    second = JobRunner(max_workers=1)
    try:
        second._reconcile_pass()
        whole = [session_id for session_id, after in asked if after == 0]
        assert whole.count("p1") <= 1
    finally:
        second.shutdown()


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


def test_a_request_gets_the_run_tables_while_conversations_are_read(tmp_path, monkeypatch):
    """The lock is free between two conversations for long enough to be taken."""
    sessions = [f"s{i}" for i in range(60)]
    read, waits, requests = [], [], []
    tables = RunTables(RunRecords(tmp_path))
    monkeypatch.setattr(tables.records, "left_open", lambda: sessions)

    def follow(session_id):
        before = len(read)
        if before % 10 == 0:
            # Start measuring only once a real request has found the lock
            # occupied. An unscheduled observer has not requested it yet.
            waiting = threading.Event()

            def request():
                if tables.lock.acquire(blocking=False):
                    tables.lock.release()
                    return
                waiting.set()
                with tables.lock:
                    waits.append(len(read) - before)

            thread = threading.Thread(target=request)
            requests.append(thread)
            thread.start()
            assert waiting.wait(5)
        read.append(session_id)

    monkeypatch.setattr(tables, "_follow", follow)
    tables.take_up_open()
    for thread in requests:
        thread.join(5)
    assert read == sessions
    assert len(waits) == 6 and 1 <= min(waits) <= max(waits) <= 10
