"""The catalog names the conversations with Jobs, notices and queued messages, so nobody opens the others."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from openprogram.runtime.conversation.peer_agents import inbox
from openprogram.runtime.jobs import notices
from openprogram.runtime.jobs.runner import JobRunner
from openprogram.runtime.jobs.store import load_job, reconcile_orphans, save_job
from openprogram.runtime.jobs.types import TERMINAL_STATUSES, Job, JobStatus
from openprogram.state import store as state_store
from openprogram.state.store.record import documents
from openprogram.state.store.session.conversation import Conversation
from tests.component.agent import async_job_support as _async_job_support

store_fixture = _async_job_support.store_fixture


@pytest.fixture
def read(store_fixture, monkeypatch):
    """Forty conversations, one with an ended Job and one with a Job that is not over; whose documents were read."""
    store = state_store.default_store()
    for number in range(40):
        store.create_session(f"plain{number}", "main")
    for session_id, status in (("ended", JobStatus.COMPLETED), ("open", JobStatus.RUNNING)):
        store.create_session(session_id, "main")
        save_job(session_id, Job(id=f"j-{session_id}", parent_session_id=session_id, prompt="x", agent_id="main",
                                 status=status))
    asked: list[str] = []
    document = Conversation.document
    monkeypatch.setattr(Conversation, "document", lambda self, name: asked.append(self.session_id) or document(self, name))
    return asked


def _idle_runner() -> JobRunner:
    return JobRunner.__new__(JobRunner)


def test_a_list_of_every_job_reads_the_conversations_with_jobs(read):
    runner = _idle_runner()
    assert {job.id for job in runner.list_jobs()} == {"j-ended", "j-open"} and set(read) == {"ended", "open"}
    read.clear()
    assert [job.id for job in runner.list_jobs(status_filter={JobStatus.RUNNING})] == ["j-open"] and set(read) == {"open"}


def test_a_pass_reads_ended_jobs_again_only_every_few_minutes(read, monkeypatch):
    from openprogram.runtime.jobs.runner import projection

    clock = [0.0]
    monkeypatch.setattr(projection, "_clock", lambda: clock[0])
    runner = _idle_runner()
    recent = set()
    tables = SimpleNamespace(changes={"executions": 0}, changed_since=lambda table, count: set(recent))
    runner._execution_store = SimpleNamespace(tables=tables, get_execution=lambda id: SimpleNamespace(
        session_id="ended", execution_id=id))
    runner._closed_terminals = {"j-ended": (1, 0.0)}
    monkeypatch.setattr(JobRunner, "_open_jobs", lambda self: [])
    passes = []
    for clock[0] in (0.0, 5.0, 10.0, projection.RECLOSE_SECONDS, projection.RECLOSE_SECONDS + 5):
        read.clear()
        runner._jobs_of_a_pass()
        passes.append(set(read))
    assert passes == [{"ended", "open"}, {"open"}, {"open"}, {"ended", "open"}, {"open"}]
    recent |= {("a-turn",), ("j-ended",)}
    assert [job.id for job in runner._jobs_of_a_pass()] == ["j-open", "j-ended"]


def test_a_start_reads_the_conversations_with_a_job_that_is_not_over(read):
    assert reconcile_orphans() == 1
    assert set(read) == {"open"} and load_job("open", "j-open").status is JobStatus.ERRORED
    assert state_store.default_store().catalog.with_document(documents.JOBS, open=True) == []
    read.clear()
    assert reconcile_orphans() == 0 and read == []


def test_the_first_sweeps_read_the_conversations_with_something_undelivered(read, monkeypatch):
    store = state_store.default_store()
    entry = {"id": "n", "kind": "job", "job_id": "j-open"}
    for session_id, content in (("plain1", {"entries": [entry]}), ("plain2", {"entries": [], "done": ["a"], "answered": ["a"]}),
                                ("plain3", {"entries": [], "done": ["a", "b"], "answered": ["a"]})):
        store.state_file(session_id, documents.NOTICES).write_text(json.dumps(content))
    store.state_file("plain4", documents.INBOX).write_text(json.dumps({"entries": [{"id": "m"}]}))
    store.state_file("plain5", documents.INBOX).write_text(json.dumps({"entries": []}))
    read.clear()
    monkeypatch.setattr(notices, "_due", set())
    monkeypatch.setattr(notices, "_seeded", False)
    notices._seed()
    # What was cut off in plain3 is answered now, and nothing there is left to deliver.
    assert notices._due == {"plain1"} and set(read) == {"plain1", "plain3"}
    assert store.catalog.with_document(documents.NOTICES, open=True) == ["plain1"]
    asked = []
    monkeypatch.setattr(inbox, "_due", set())
    monkeypatch.setattr(inbox, "_seeded", False)
    monkeypatch.setattr(inbox, "drain", asked.append)
    inbox.sweep()
    assert asked == ["plain4"]


def test_the_comparison_finds_what_the_catalog_did_not_hear(read):
    catalog = state_store.default_store().catalog
    catalog.note(lambda w: w.sql("DELETE FROM document"))
    assert catalog.with_document(documents.JOBS) == []
    catalog.compare()
    assert catalog.with_document(documents.JOBS) == ["ended", "open"]
    state_store.default_store().delete_session("open")
    assert catalog.with_document(documents.JOBS) == ["ended"]


def test_the_recovery_of_reports_reads_the_conversations_with_reports(read, monkeypatch):
    from openprogram.runtime.conversation.always_on import runtime, store as reports

    store = state_store.default_store()
    row = json.dumps({"id": "r", "at": 1.0, "title": "Found"}) + "\n"
    store.state_file("plain3", documents.REPORTS).write_text(row)
    reports._reports_path("plain7").write_text(row, encoding="utf-8")
    recovered = []
    monkeypatch.setattr(runtime, "_recover_session_reports", lambda sid, agent, _at: recovered.append(
        (sid, agent, [found["id"] for found in reports.load_reports(sid)])))
    read.clear()
    runtime.recover_reports(2.0)
    assert sorted(recovered) == [("plain3", "main", ["r"]), ("plain7", "main", ["r"])] and set(read) == {"plain3"}
    # A row that an older version made says nothing of the reports. It is made again once.
    catalog = store.catalog
    catalog.note(lambda w: (w.sql("DELETE FROM document"), w.sql("UPDATE conversation SET rule=rule-1 WHERE id<>'plain4'")))
    recovered.clear()
    runtime.recover_reports(2.0)
    assert {sid for sid, _agent, _ids in recovered} == {"plain3", "plain7"}
    with monkeypatch.context() as patched:
        patched.setattr(type(catalog), "compare", lambda *_args: pytest.fail("compared again"))
        runtime.recover_reports(2.0)
    # One whose record cannot be compared now is read all the same.
    catalog.note(lambda w: (w.sql("DELETE FROM document"), w.sql("UPDATE conversation SET rule=rule-1 WHERE id='plain3'")))
    monkeypatch.setattr(type(catalog), "compare", lambda *_args: None)
    recovered.clear()
    runtime.recover_reports(2.0)
    assert {sid for sid, _agent, _ids in recovered} == {"plain3", "plain7"}


def test_what_is_over_is_the_same_for_the_catalog_and_the_jobs():
    assert documents.ENDED_JOBS == {status.value for status in TERMINAL_STATUSES}
    # What cannot be read is shown to its owner.
    assert documents.is_open(documents.JOBS, "{") and documents.is_open(documents.INBOX, "[]")
