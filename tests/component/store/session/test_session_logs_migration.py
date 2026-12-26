"""Behaviour of session logs and run tables after a profile uses them."""
import pytest


def _finished_turn(store, session_id, *, settled=True):
    from openprogram.runtime.execution.model import ExecutionStatus

    revision = store.create_revision(manifest={"entrypoint": "chat"})
    record = store.create_execution(session_id=session_id, revision_id=revision.revision_id)
    store.transition_execution(record.execution_id, expected_version=record.status_version,
                               target=ExecutionStatus.INTERRUPTED, reason_code="test")
    if settled:
        assert store.clear_ending_owed(record.execution_id, store.ending_owed(record.execution_id))
    return record.execution_id


def test_a_quiet_finished_session_leaves_memory_and_comes_back_from_its_log(tmp_path):
    from openprogram.runtime.execution.store import ExecutionStore

    store = ExecutionStore(tmp_path / "tables.sqlite3")
    finished = _finished_turn(store, "quiet")
    assert store.tables.forget_finished_sessions(60) == 0
    assert store.tables.forget_finished_sessions(-1) == 1
    assert store.tables.handle.count("executions") == 0
    assert store.get_execution(finished).status.value == "interrupted"


def test_a_session_that_owes_the_consequences_of_an_ending_stays_in_memory(tmp_path):
    from openprogram.runtime.execution.store import ExecutionStore

    store = ExecutionStore(tmp_path / "tables.sqlite3")
    _finished_turn(store, "owing", settled=False)
    assert store.tables.forget_finished_sessions(-1) == 0


def test_a_session_with_unfinished_work_stays_in_memory(tmp_path):
    from openprogram.runtime.execution.store import ExecutionStore

    store = ExecutionStore(tmp_path / "tables.sqlite3")
    revision = store.create_revision(manifest={"entrypoint": "chat"})
    store.create_execution(session_id="busy", revision_id=revision.revision_id)
    assert store.tables.forget_finished_sessions(-1) == 0


def test_a_fresh_view_sees_what_the_cached_tables_cannot(tmp_path):
    from openprogram.runtime.execution.store import ExecutionStore
    from tests.support.run_rows import read_run_rows, write_run_rows

    store = ExecutionStore(tmp_path / "tables.sqlite3")
    revision = store.create_revision(manifest={"entrypoint": "chat"})
    created = store.create_execution(session_id="busy", revision_id=revision.revision_id)
    [row] = read_run_rows(store.tables.records.sessions, "busy", "executions")
    # Another process begins a run in a conversation this one has not read.
    write_run_rows(store.tables.records.sessions, "other", [
        ("executions", {**row, "session_id": "other", "execution_id": "elsewhere", "run_id": "run-elsewhere"})])
    assert [item.execution_id for item in store.list_nonterminal()] == [created.execution_id]
    view = store.fresh_view()
    assert {item.execution_id for item in view.list_nonterminal()} == {created.execution_id, "elsewhere"}


def test_a_run_closed_by_the_move_needs_no_admission_to_finish_its_job(tmp_path):
    from openprogram.models.usage.ledger import UsageLedger
    from openprogram.runtime.execution.model import UNFINISHED_BEFORE_SESSION_LOGS, ExecutionStatus
    from openprogram.runtime.execution.store import ExecutionStore
    from openprogram.runtime.jobs.resource_governance import ResourceGovernor
    from openprogram.runtime.jobs.runner.service import JobRunner

    store = ExecutionStore(tmp_path / "state.sqlite3")
    revision = store.create_revision(manifest={"entrypoint": "imported"})
    record = store.create_execution(
        execution_id="old-job", run_id="old-run", session_id="old-session",
        revision_id=revision.revision_id,
    )
    with store._transaction() as connection:
        store._transition_execution(
            connection, record.execution_id, expected_version=record.status_version,
            target=ExecutionStatus.INTERRUPTED, reason_code=UNFINISHED_BEFORE_SESSION_LOGS,
        )
    closed = store.get_execution("old-job")
    runner = object.__new__(JobRunner)
    runner._execution_store = store
    runner._governor = ResourceGovernor(UsageLedger(tmp_path / "usage.sqlite3"))
    runner._project_canonical_terminal(closed)


@pytest.mark.parametrize("held", [False, True])
def test_an_ended_job_without_its_input_is_closed_unless_it_still_holds_an_admission(tmp_path, monkeypatch, held):
    from openprogram.models.usage.ledger import UsageLedger
    from openprogram.runtime.execution.model import ExecutionStatus
    from openprogram.runtime.execution.store import ExecutionStore
    from openprogram.runtime.jobs.resource_governance import ResourceGovernor
    from openprogram.runtime.jobs.runner import shared
    from openprogram.runtime.jobs.runner.service import JobRunner
    from openprogram.runtime.jobs.types import Job, JobStatus

    monkeypatch.setattr(shared, "_store_load", lambda session_id, job_id: Job(
        id=job_id, parent_session_id=session_id, prompt="work", agent_id="helper", status=JobStatus.ERRORED))
    store = ExecutionStore(tmp_path / "state.sqlite3")
    revision = store.create_revision(manifest={"entrypoint": "imported"})
    record = store.create_execution(
        execution_id="old-job", run_id="old-run", session_id="old-session",
        revision_id=revision.revision_id,
    )
    with store._transaction() as connection:
        store._transition_execution(
            connection, record.execution_id, expected_version=record.status_version,
            target=ExecutionStatus.FAILED, reason_code="agent_runner_error",
        )
    runner = object.__new__(JobRunner)
    runner._execution_store = store
    runner._governor = ResourceGovernor(UsageLedger(tmp_path / "usage.sqlite3"))
    if not held:
        runner._project_canonical_terminal(store.get_execution("old-job"))
        return
    runner._governor.admission_fence = lambda _job_id: ("worker", 1)
    with pytest.raises(RuntimeError, match="no immutable admission"):
        runner._project_canonical_terminal(store.get_execution("old-job"))


def test_a_field_without_a_column_survives_a_node_update(tmp_path):
    from openprogram.state.store.session.session_store.service import SessionStore

    store = SessionStore(tmp_path / "agent")
    store.create_session("s1", "main")
    store.append_message("s1", {"id": "a1", "role": "assistant", "content": "hi"})
    store.update_node("s1", "a1", loaded_deferred_tools=["web_search"])

    reopened = SessionStore(tmp_path / "agent")
    assert reopened.get_branch("s1")[-1]["loaded_deferred_tools"] == ["web_search"]


def test_a_finished_session_that_is_still_asked_for_stays_in_memory(tmp_path, monkeypatch):
    """The Job runner asks about finished Jobs every pass; dropping their
    session between two passes read its log again on each one."""
    import time

    from openprogram.runtime.execution.store import ExecutionStore

    clock = [time.time()]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    store = ExecutionStore(tmp_path / "tables.sqlite3")
    finished = _finished_turn(store, "asked")
    clock[0] += 7200
    assert store.get_execution(finished) is not None
    assert store.tables.forget_finished_sessions(3600) == 0
    clock[0] += 3601
    assert store.tables.forget_finished_sessions(3600) == 1
