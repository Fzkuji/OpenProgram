"""A start reads nothing of a deleted conversation.

The catalog names the conversations with unfinished runs. Deleting a
conversation cancels what runs in it, and a turn another process owns stays
``cancelling``: its owner is the one that ends it. The conversation must be
gone from the list all the same, and must not come back.
"""

from __future__ import annotations

import pytest

from openprogram.runtime.execution.attempts import AttemptStore
from openprogram.runtime.execution.model import CapabilitySet, ExecutionStatus
from openprogram.runtime.execution.store import ExecutionConflict, default_store as default_execution_store
from openprogram.runtime.execution.store.run_tables import RunRecords, RunTables

SESSION = "local_deleted"
OTHER = "local_kept"


@pytest.fixture
def profile(tmp_path, monkeypatch):
    state = tmp_path / "state"
    state.mkdir()
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: state)
    from openprogram.runtime import lower_layers
    from openprogram.state.store.session import default_store, session_store

    monkeypatch.setattr(session_store.shared, "_default_store", None)
    lower_layers.register()
    sessions = default_store()
    executions = default_execution_store()
    assert executions.tables.records.sessions is sessions
    return state, sessions, executions


def _running_turn(executions, session_id, execution_id):
    revision = executions.create_revision(manifest={"entrypoint": "turn"})
    execution = executions.create_execution(
        execution_id=execution_id, run_id=f"run_{execution_id}", session_id=session_id,
        revision_id=revision.revision_id, capabilities=CapabilitySet(pause=True),
    )
    attempts = AttemptStore(executions)
    leased, reserved = attempts.lease(
        execution.execution_id, expected_version=execution.status_version, owner_id="another-process")
    _attempt, running = attempts.activate(
        leased.attempt_id, generation=leased.generation, expected_execution_version=reserved.status_version)
    return running


def _cancelled_turn_with_a_sub_agent(sessions, executions):
    """A turn another process owns, asked to stop, whose sub-agent job has ended."""
    sessions.create_session(SESSION, "main")
    sessions.append_message(SESSION, {"id": "u1", "role": "user", "content": "hi"})
    parent = _running_turn(executions, SESSION, "exec_parent")
    revision = executions.create_revision(manifest={"entrypoint": "job"})
    job = executions.create_execution(
        execution_id="j_sub_agent", run_id=parent.run_id, session_id=SESSION,
        revision_id=revision.revision_id, parent_execution_id=parent.execution_id,
    )
    stopping = executions.transition_execution(
        job.execution_id, expected_version=job.status_version, target=ExecutionStatus.CANCELLING)
    executions.transition_execution(
        stopping.execution_id, expected_version=stopping.status_version, target=ExecutionStatus.CANCELLED)
    return executions.transition_execution(
        parent.execution_id, expected_version=parent.status_version,
        target=ExecutionStatus.CANCELLING, reason_code="cancel.session")


def test_deleting_a_conversation_with_a_cancelling_turn_leaves_nothing_to_read(profile):
    _state, sessions, executions = profile
    _cancelled_turn_with_a_sub_agent(sessions, executions)
    assert SESSION in executions.tables.records.left_open()

    sessions.delete_session(SESSION)

    assert executions.tables.records.left_open() == []
    assert executions.tables.records.session_of("exec_parent") is None
    assert executions.get_execution("exec_parent") is None


def test_a_process_still_holding_the_deleted_conversations_turn_does_not_bring_it_back(profile):
    state, sessions, executions = profile
    parent = _cancelled_turn_with_a_sub_agent(sessions, executions)
    owner_process = RunTables(RunRecords(state, of_profile=True))
    assert owner_process.handle.get("executions", "exec_parent")["status"] == "cancelling"

    sessions.delete_session(SESSION)
    executions.tables = owner_process
    with pytest.raises(ExecutionConflict, match="not found"):
        executions.transition_execution(
            parent.execution_id, expected_version=parent.status_version, target=ExecutionStatus.CANCELLED)

    assert sessions.get_session(SESSION) is None and owner_process.records.left_open() == []


def test_a_start_reads_the_running_conversation_and_not_the_deleted_one(profile):
    state, sessions, executions = profile
    _cancelled_turn_with_a_sub_agent(sessions, executions)
    sessions.create_session(OTHER, "main")
    sessions.append_message(OTHER, {"id": "u1", "role": "user", "content": "hi"})
    _running_turn(executions, OTHER, "exec_kept")
    sessions.delete_session(SESSION)

    started = RunTables(RunRecords(state, of_profile=True))

    assert list(started.opened_by()) == [OTHER]
    # The caller is told by its file's name, and is none of the store's own files.
    assert not any(mark in said for said in started.opened_by().values() for mark in ("/", "\\", "run_tables.py"))
    assert started.handle.get("executions", "exec_kept")["status"] == "running"
    assert started.handle.rows("executions", session_id=SESSION) == []
