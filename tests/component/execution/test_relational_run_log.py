"""The run log kept in the relational store, in place of one file per session."""
from __future__ import annotations

from openprogram.runtime.execution import ExecutionStatus, ExecutionStore
from openprogram.runtime.execution.store.run_tables import RelationalRunLog, RunTables


def test_unfinished_work_is_read_back_at_the_next_start(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENPROGRAM_EXECUTION_RELATIONAL", "1")
    store = ExecutionStore(tmp_path / "executions.sqlite3")
    log = store.tables.log
    assert isinstance(log, RelationalRunLog)
    revision = store.create_revision(manifest={"entrypoint": "workflow.run"})
    execution = store.create_execution(session_id="session-1", revision_id=revision.revision_id)
    assert log.active_sessions() == ["session-1"]

    store.tables = RunTables(RelationalRunLog(log.root))  # What the next process opens.
    assert [item.execution_id for item in store.list_nonterminal()] == [execution.execution_id]
    store.transition_execution(execution.execution_id, expected_version=1, target=ExecutionStatus.FAILED)
    store.tables = RunTables(RelationalRunLog(log.root))
    assert store.get_execution(execution.execution_id).status is ExecutionStatus.FAILED

    log.mark_session_gone("session-1")
    assert log.active_sessions() == [] and log.session_gone("session-1") and not log.session_gone("session-2")
