"""A helper's usage counts the helpers it started, read from the Jobs as they are stored."""
from __future__ import annotations

import atexit

import pytest

from openprogram.runtime.jobs import agent_result
from openprogram.runtime.jobs.store import save_job
from openprogram.runtime.jobs.types import Job, JobStatus


class _Ledger:
    def __init__(self, costs: dict[str, list[str]]):
        self.costs = costs

    def job_resource_usage(self, job_id):
        return {"cost_values": self.costs.get(job_id, []), "total_tokens": 1200, "unknown_cost_events": 0}


@pytest.fixture
def sessions(tmp_path, monkeypatch):
    from openprogram.state.store.session.session_store import SessionStore

    database = SessionStore(tmp_path / "sessions")
    monkeypatch.setattr("openprogram.state.store.default_store", lambda: database)
    database.create_session("p1", "main")
    try:
        yield database
    finally:
        timer = database._index_timer
        database._flush_index()
        if timer is not None:
            timer.join(timeout=1)
        atexit.unregister(database._flush_index)
        database.close()


def _job(job_id: str, **fields) -> Job:
    return Job(id=job_id, parent_session_id="p1", prompt="task", agent_id="main", **fields)


def test_usage_counts_the_helpers_a_helper_started(sessions, monkeypatch):
    root = _job("j1", status=JobStatus.COMPLETED, started_at=10.0, completed_at=11.5)
    for job in (root, _job("j2", parent_job_id="j1"), _job("j3", parent_job_id="j2"),
                _job("j9", parent_job_id="other")):
        save_job(job.parent_session_id, job)
    monkeypatch.setattr(agent_result, "_tool_calls", lambda job: 0)

    assert sorted(job.id for job in agent_result.subtree_jobs(root)) == ["j1", "j2", "j3"]
    usage = agent_result.usage_of(root, ledger=_Ledger({"j1": ["0.01"], "j2": ["0.02"], "j3": ["0.005"], "j9": ["9"]}))
    assert usage == {"duration_s": 1.5, "tool_calls": 0, "tokens": 3600, "cost_usd": "0.035000"}
