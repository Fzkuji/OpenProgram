"""Finding an execution by its id alone opens the conversation it ran in, no other.

``run_index.jsonl`` names the session of every recorded execution. Ids from
before that index are still looked up in every conversation, and that pass
leaves the conversations held in memory as it found them.
"""
from __future__ import annotations

import pytest

from openprogram.runtime.execution import ExecutionStore, hooks
from openprogram.runtime.execution.run_control import records
from openprogram.runtime.jobs import store as job_store
from openprogram.runtime.jobs.types import Job, JobStatus
from openprogram.state.store import SessionNodeWriter
from openprogram.state.store.session.files.session_log import SessionLog
from openprogram.state.store.session.nodes import Call, ROLE_CODE
from openprogram.state.store.session.session_store import SessionStore, shared

SESSIONS = [f"s{number}" for number in range(6)]


@pytest.fixture
def executions(tmp_path, monkeypatch) -> ExecutionStore:
    value = ExecutionStore(tmp_path / "executions.db")
    monkeypatch.setattr("openprogram.runtime.execution.default_store", lambda: value)
    return value


@pytest.fixture
def store(tmp_path, monkeypatch, executions):
    """Six conversations on disk, one function run in each, none in memory."""
    written = SessionStore(tmp_path / "projects")
    for session_id in SESSIONS:
        written.create_session(session_id, "worker")
        SessionNodeWriter(written, session_id).append(
            Call(id=f"run-{session_id}", role=ROLE_CODE, name="work", metadata={"status": "running"}))
    written._flush_index()
    value = SessionStore(tmp_path / "projects", cache_cap=2)
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: value)
    monkeypatch.setattr(shared, "_default_store", value)
    return value


@pytest.fixture
def opened(store, monkeypatch) -> list[str]:
    """The conversations read whole, in order."""
    found: list[str] = []
    read = SessionLog.list_history

    def list_history(self, *args, **kwargs):
        found.append(self.path.name)
        return read(self, *args, **kwargs)

    monkeypatch.setattr(SessionLog, "list_history", list_history)
    return found


@pytest.fixture
def jobs_read(monkeypatch) -> list[str]:
    """The conversations whose Jobs were read."""
    found: list[str] = []
    load = job_store.load_job

    def load_job(session_id, job_id):
        found.append(session_id)
        return load(session_id, job_id)

    monkeypatch.setattr(job_store, "load_job", load_job)
    return found


def _record(executions: ExecutionStore, session_id: str, execution_id: str) -> None:
    revision = executions.create_revision(manifest={"program": "test"})
    executions.create_execution(
        session_id=session_id, revision_id=revision.revision_id, execution_id=execution_id)
    assert executions.tables.log.read_index()[execution_id] == session_id


@pytest.mark.parametrize("session_id", SESSIONS)
def test_a_recorded_execution_is_found_in_its_own_conversation(store, executions, opened, session_id):
    _record(executions, session_id, f"run-{session_id}")

    found = records._find_execution(store, f"run-{session_id}")

    assert found is not None
    assert (found[0], found[1].id) == (session_id, f"run-{session_id}")
    assert opened == [session_id]


def test_a_recorded_execution_without_a_graph_record_reads_no_other_conversation(
    store, executions, opened, jobs_read,
):
    """A chat turn's execution is neither a graph node nor a Job."""
    _record(executions, "s3", "turn")

    assert records._find_execution(store, "turn") is None
    assert opened == ["s3"]
    assert jobs_read == ["s3"]


def test_a_recorded_job_is_read_from_its_own_conversation(store, executions, opened, jobs_read, monkeypatch):
    job_store.save_job("s2", Job(
        id="j1", parent_session_id="s2", prompt="p", agent_id="worker", status=JobStatus.RUNNING))
    _record(executions, "s2", "j1")
    opened.clear()
    jobs_read.clear()

    def live_job(job_id):
        raise AssertionError("the live runner reads the Jobs of every conversation")

    monkeypatch.setattr(hooks.job_records(), "live_job", live_job, raising=False)

    assert records._find_job("j1").id == "j1"
    assert jobs_read == ["s2"]
    assert opened == []


def test_a_recorded_execution_of_an_empty_conversation_reads_no_other(store, executions, opened):
    """The first turn of a new conversation is admitted before its message is stored."""
    store.create_session("new", "worker")
    _record(executions, "new", "first-turn")
    opened.clear()

    assert records._find_execution(store, "first-turn") is None
    assert set(opened) <= {"new"}


def test_a_recorded_session_this_store_does_not_hold_falls_back_to_the_scan(store, executions, opened):
    _record(executions, "elsewhere", "run-s2")

    found = records._find_execution(store, "run-s2")

    assert found is not None
    assert (found[0], found[1].id) == ("s2", "run-s2")


def test_an_execution_missing_from_the_index_is_still_found(store, executions, opened):
    found = records._find_execution(store, "run-s0")

    assert found is not None
    assert (found[0], found[1].id) == ("s0", "run-s0")


def test_an_id_missing_from_the_index_is_looked_up_in_memory_first(store, executions, opened):
    """A finished call looks up its caller's reply this way, once per call."""
    for session in store.list_sessions():
        if session["id"] != "s0":
            store.update_session(session["id"], title="changed later")
    with store._lock:
        store._sessions.clear()
    store.get_nodes("s0")
    opened.clear()
    assert store.list_sessions()[0]["id"] != "s0"

    assert records._find_execution(store, "run-s0")[0] == "s0"
    assert opened == []


def test_a_miss_leaves_the_conversations_in_memory_as_they_were(store, executions, opened):
    """Memory is full here (``cache_cap=2``), so one more kept drops another."""
    store.get_nodes("s4")
    store.get_nodes("s1")
    held = dict(store._sessions)
    opened.clear()

    assert records._find_execution(store, "unknown") is None

    assert sorted(opened) == ["s0", "s2", "s3", "s5"]
    assert set(store._sessions) == {"s1", "s4"}
    assert all(store._sessions[session_id] is held[session_id] for session_id in held)
    store.get_nodes("s0")
    assert len(store._sessions) == 2
