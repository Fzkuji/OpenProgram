import asyncio
import json
from types import SimpleNamespace

from openprogram.runtime.jobs.types import Job, JobStatus
from openprogram.runtime.execution import EventCursor, JobResourceDTO


class _WS:
    def __init__(self) -> None:
        self.messages: list[dict] = []

    async def send_text(self, payload: str) -> None:
        self.messages.append(json.loads(payload))


class _ResourceView:
    def __init__(self, job_id: str) -> None:
        self.job_id = job_id

    def to_dict(self) -> dict:
        resource = {
            "admission_id": "admission-job-1",
            "resource_state": "queued",
            "queue_wait": {
                "state": "queued",
                "reason_code": "quota.queue_full",
                "since": 1.0,
                "position": 2,
            },
            "resource_lease_generation": None,
            "owner_instance_id": None,
            "limits": {"scheduler_capacity": 4, "limits": {}},
            "usage": {},
            "reservation": None,
        }
        return JobResourceDTO(
            job_id=self.job_id,
            execution_id=self.job_id,
            project_id="default",
            session_id="session-1",
            parent_execution_id=None,
            label="work",
            subject="work",
            prompt_summary="work",
            relation="owned",
            origin_turn_id=None,
            status="queued",
            status_version=0,
            capabilities={
                "pause": True,
                "step": True,
                "steer": False,
                "fork": False,
                "retry": False,
                "safe_point_kinds": [],
                "state_schema_version": 1,
            },
            checkpoint_head_id=None,
            resource=resource,
            event_cursor=EventCursor(
                execution_id=self.job_id,
                next_sequence=1,
                snapshot_status_version=0,
            ),
            execution={
                "execution_id": self.job_id,
                "job_id": self.job_id,
                "session_id": "session-1",
                "status": "queued",
                "status_version": 0,
                "resource": resource,
            },
        ).to_dict()


def _job(*, status: JobStatus = JobStatus.QUEUED) -> Job:
    return Job(
        id="job-1",
        parent_session_id="session-1",
        prompt="work",
        agent_id="main",
        status=status,
    )


def test_job_ws_list_and_get_return_the_canonical_resource_dto(
    monkeypatch,
) -> None:
    from openprogram.interfaces.server.websocket_actions import job as job_actions

    queued = _job()
    class Runner:
        def __init__(self) -> None:
            self.resource_reads: list[str] = []

        def list_jobs(self, *_args, **_kwargs):
            return [queued]

        def get_job(self, _job_id):
            return queued

        def get_job_resource_view(self, job_id):
            self.resource_reads.append(job_id)
            return _ResourceView(job_id)

    runner = Runner()
    monkeypatch.setattr("openprogram.runtime.jobs.get_runner", lambda: runner)
    ws = _WS()

    asyncio.run(job_actions.handle_list_jobs(ws, {"session_id": "session-1"}))
    asyncio.run(job_actions.handle_get_job(ws, {"job_id": "job-1"}))

    expected = _ResourceView("job-1").to_dict()
    assert ws.messages[0]["data"]["jobs"][0]["resource"] == expected["resource"]
    assert ws.messages[0]["data"]["jobs"][0]["event_cursor"] == expected["event_cursor"]
    assert ws.messages[1]["data"]["job"]["resource"] == expected["resource"]
    assert ws.messages[1]["data"]["job"]["event_cursor"] == expected["event_cursor"]
    assert runner.resource_reads == ["job-1", "job-1"]


def test_job_status_broadcast_uses_canonical_resource_and_omits_failed_read(
    monkeypatch,
) -> None:
    from openprogram.runtime.jobs import runner as runner_module

    sent: list[dict] = []
    monkeypatch.setattr(runner_module.shared, "_broadcast", sent.append)
    runner = runner_module.JobRunner.__new__(runner_module.JobRunner)
    job = _job()
    runner.get_job_resource_view = lambda job_id: _ResourceView(job_id)

    runner._broadcast_job_status(job)

    assert sent[-1]["data"]["resource"] == _ResourceView(job.id).to_dict()

    def fail(_job_id):
        raise RuntimeError("ledger unavailable")

    runner.get_job_resource_view = fail
    runner._broadcast_job_status(job)

    assert "resource" not in sent[-1]["data"]
    assert sent[-1]["data"]["status"] == "queued"


def test_runtime_snapshot_uses_the_nested_resource_projection(monkeypatch):
    from openprogram.interfaces.server.websocket_actions import runtime

    resource = {"resource_state": "active"}
    execution = SimpleNamespace(
        execution_id="job-1",
        to_dict=lambda: {"execution_id": "job-1"},
    )
    runner = SimpleNamespace(
        get_job_resource_view=lambda _job_id: SimpleNamespace(resource=resource),
        get_job=lambda _job_id: None,
    )
    monkeypatch.setattr(
        "openprogram.runtime.execution.default_store", lambda: SimpleNamespace(),
    )
    monkeypatch.setattr(
        "openprogram.runtime.jobs.runner.runner_for_execution_store",
        lambda _store: runner,
    )

    def fake_snapshot(_execution, **kwargs):
        assert kwargs["resource"] is resource
        return SimpleNamespace(to_dict=lambda: {
            "execution_id": "job-1", "resource": kwargs["resource"],
        })

    monkeypatch.setattr(
        "openprogram.runtime.execution.projections.public.execution_snapshot", fake_snapshot,
    )
    snapshot, _cursor = runtime._public_execution_snapshot(execution)
    assert snapshot["resource"] == resource


def test_tui_settings_keep_configured_value_and_add_session_effective_source(
    monkeypatch,
) -> None:
    from openprogram.runtime.jobs.resource_governance import ResourceLimits
    from openprogram.interfaces.server.websocket_actions import settings as settings_actions

    monkeypatch.setattr(
        "openprogram.state.config.read_config",
        lambda: {"agent": {"resource_limits": {"max_total_tokens": 100}}},
    )
    monkeypatch.setattr(
        "openprogram.runtime.jobs.resource_governance.session_resource_limits",
        lambda _session_id: ResourceLimits(max_total_tokens=50),
    )
    ws = _WS()

    asyncio.run(settings_actions.handle_get_settings(
        ws, {"session_id": "session-1"},
    ))

    row = next(
        item for item in ws.messages[-1]["data"]
        if item["key"] == "agent.resource_limits.max_total_tokens"
    )
    assert row["value"] == 100
    assert row["effective"] == 50
    assert row["source"] == "session"


def test_resource_limit_rest_returns_resolved_fields_and_owner_puts_override(
    tmp_path, monkeypatch,
) -> None:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from openprogram.runtime.jobs.resource_governance import ResourceLimits
    from openprogram.runtime.context.session_database import SessionDB
    from openprogram.interfaces.server.routes.settings.config import register

    db = SessionDB(tmp_path / "sessions")
    db.create_session("session-1", "main")
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: db)
    monkeypatch.setattr(
        "openprogram.runtime.jobs.resource_governance.global_resource_limits",
        lambda: ResourceLimits(
            max_live_per_session=3,
            max_total_tokens=100,
        ),
    )
    monkeypatch.setattr(
        "openprogram.runtime.permissions.authority.owner_principal_id", lambda: "owner/id",
    )
    monkeypatch.setenv("OPENPROGRAM_JOB_WORKERS", "4")

    app = FastAPI()
    app.state.owner_auth = SimpleNamespace(authority={
        "speaker_kind": "owner",
        "speaker_id": "owner/local",
        "speaker_display": "Owner",
        "authority_tier": "owner",
        "interaction": "interactive",
        "principal_id": "owner/id",
    })
    register(app)
    client = TestClient(app)

    initial = client.get("/api/sessions/session-1/resource-limits")
    assert initial.status_code == 200
    initial_revision = initial.json()["revision"]
    assert initial.json()["limits"]["max_total_tokens"] == {
        "configured": 100,
        "effective": 100,
        "source": "global",
    }

    updated = client.put(
        "/api/sessions/session-1/resource-limits",
        json={
            "limits": {"max_total_tokens": 80},
            "base_revision": initial_revision,
        },
    )
    assert updated.status_code == 200
    assert updated.json()["revision"] != initial_revision
    assert updated.json()["limits"]["max_total_tokens"] == {
        "configured": 80,
        "effective": 80,
        "source": "session",
    }

    stale = client.put(
        "/api/sessions/session-1/resource-limits",
        json={
            "limits": {"max_total_tokens": 70},
            "base_revision": initial_revision,
        },
    )
    assert stale.status_code == 409


def test_spawn_rejection_transport_preserves_usage_without_inventing_job(
    monkeypatch,
) -> None:
    from openprogram.runtime.jobs.resource_governance import (
        AdmissionDecision,
        AdmissionRejected,
    )
    from openprogram.interfaces.server.websocket_actions import job as job_actions

    class Runner:
        def spawn_job(self, **_kwargs):
            raise AdmissionRejected(AdmissionDecision(
                accepted=False,
                job_id=None,
                reason_code="quota.queue_full",
                retryable=True,
                effective_limits={"max_queued_per_session": 2},
                capacity={"session_queued": {"used": 2, "limit": 2}},
                usage={"tokens": 7, "unknown_cost_events": 1},
            ))

    monkeypatch.setattr("openprogram.runtime.jobs.get_runner", lambda: Runner())
    ws = _WS()

    asyncio.run(job_actions.handle_spawn_job(ws, {
        "session_id": "session-1",
        "prompt": "work",
        "context": "clean",
    }))

    data = ws.messages[0]["data"]
    assert data["status"] == "rejected"
    assert data["job_id"] is None
    assert data["usage"] == {"tokens": 7, "unknown_cost_events": 1}


def test_exhausted_delegation_keeps_owned_results_readable(monkeypatch):
    from openprogram.runtime.execution.run_control.binding import _current_session_id
    from openprogram.programs import agent_tools
    from openprogram.runtime.jobs import chain_budgets as depth

    job = _job(status=JobStatus.COMPLETED)
    job.result_text = 'existing-result'
    waited = []
    runner = SimpleNamespace(
        get_job=lambda _job_id: job,
        await_job=lambda job_id, timeout: waited.append(job_id) or job,
        get_job_resource_view=lambda _job_id: _ResourceView(job.id),
    )
    monkeypatch.setattr('openprogram.runtime.jobs.get_runner', lambda: runner)
    monkeypatch.setattr(depth, 'max_messages', lambda: 2)
    messages_token = depth._chain_messages.set(2)
    session_token = _current_session_id.set('session-1')
    try:
        tools = {tool.name: tool for tool in agent_tools(toolset='full', only_available=True)}
        # job_output is no longer offered; read_conversation reads an
        # execution id the same way.
        assert 'read_conversation' in tools and 'job_output' not in tools
        assert 'agent' not in tools
        result = asyncio.run(tools['read_conversation'].execute(
            'read-owned-job', {'session_id': job.id}, None, None,
        ))
        assert not result.is_error
        assert 'existing-result' in '\n'.join(block.text for block in result.content)
        assert waited == [job.id]
        assert depth.current_chain_messages() == 2

        foreign_token = _current_session_id.set('another-session')
        try:
            denied = asyncio.run(tools['read_conversation'].execute(
                'read-foreign-job', {'session_id': job.id}, None, None,
            ))
            assert 'was not dispatched by this session' in '\n'.join(block.text for block in denied.content)
            assert waited == [job.id]
        finally:
            _current_session_id.reset(foreign_token)
    finally:
        _current_session_id.reset(session_token)
        depth._chain_messages.reset(messages_token)
