"""Wave 12A tests: hot-path activation for approval escalation, merge train, verified PR gates, org policies, fact memory, and local trace analytics."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
import json
import subprocess
import time

from fastapi import FastAPI
import pytest
from starlette.testclient import TestClient

from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState
from openprogram.interfaces.server.rbac import get_api_key_store, reset_api_key_store
from openprogram.interfaces.server.routes import (
    anthropic_compatible,
    openai_compatible,
)
from openprogram.interfaces.server.websocket_actions.folder_git import (
    handle_git_create_pr,
)
from openprogram.models.providers.streaming.budget import (
    BudgetExhaustedError,
    QuotaExceeded,
    SpendCircuitBreaker,
)
from openprogram.models.usage.event import UsageEvent
from openprogram.operations.telemetry import (
    TelemetryConfig,
    install_telemetry,
    install_trace_analytics,
    reset_trace_analytics_store,
    shutdown_telemetry,
    shutdown_trace_analytics,
    trace_analytics_running,
)
from openprogram.operations.telemetry.trace_store import (
    TraceAnalyticsStore,
    get_trace_analytics_store,
)
from openprogram.operations.worker.idle_reaper import IdleResourceReaper
from openprogram.runtime.context.prompt_assembly import components as prompt_components
from openprogram.runtime.conversation.peer_agents.team_coordinator import TeamCoordinator
from openprogram.runtime.events import create_event_bus, make_event
from openprogram.runtime.execution import default_store
from openprogram.runtime.execution.attempts import AttemptStore
from openprogram.runtime.execution.model import CommandKind, ExecutionStatus
from openprogram.runtime.execution.store.shared import _construct_store
from openprogram.runtime.execution.waits import DurableWaitStore, WaitStatus
from openprogram.runtime.permissions.approvals.escalation import (
    get_approval_escalation_router,
    reset_approval_escalation_router,
)
from openprogram.state.authority import ROLE_DEFAULT_SCOPES
from openprogram.state.memory.facts import FactCitation, MemoryFactStore
from openprogram.state.org_hierarchy import (
    PolicySpec,
    get_org_hierarchy_store,
    reset_org_hierarchy_store,
)
from openprogram.state.store import _current_turn_id
from openprogram.state.store.project.work_board import ProjectWorkBoard


BASE = "http://127.0.0.1:18100"


@dataclass
class _FakeResult:
    final_text: str = "ok"
    failed: bool = False
    error: str | None = None
    error_reason: str | None = None
    usage: dict[str, int] | None = None


class _FakeWS:
    def __init__(self) -> None:
        self.frames: list[dict] = []

    async def send_text(self, payload: str) -> None:
        self.frames.append(json.loads(payload))


def _git(cwd, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


@pytest.fixture(autouse=True)
def _isolated_state(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OPENPROGRAM_STATE_DIR", str(tmp_path))
    _construct_store.cache_clear()
    reset_approval_escalation_router()
    reset_org_hierarchy_store()
    reset_api_key_store()
    shutdown_trace_analytics()
    shutdown_telemetry()
    reset_trace_analytics_store()
    yield
    shutdown_trace_analytics()
    shutdown_telemetry()
    reset_trace_analytics_store()
    reset_api_key_store()
    reset_org_hierarchy_store()
    reset_approval_escalation_router()
    _construct_store.cache_clear()


def test_approval_wait_registers_escalates_in_reaper_and_syncs_resolution(tmp_path) -> None:
    del tmp_path
    store = default_store()
    store.create_revision(manifest={"agent_id": "main"}, revision_id="rev_1")
    ex = store.create_execution(session_id="sess_esc", revision_id="rev_1")
    attempts = AttemptStore(store)
    attempt, ex = attempts.lease(
        ex.execution_id,
        expected_version=ex.status_version,
        owner_id="worker_1",
    )
    attempt, ex = attempts.activate(
        attempt.attempt_id,
        generation=attempt.generation,
        expected_execution_version=ex.status_version,
    )

    waits = DurableWaitStore(store)
    wait_open = waits.open_wait(
        execution_id=ex.execution_id,
        attempt_id=attempt.attempt_id,
        generation=attempt.generation,
        kind="approval",
        request={"tool": "bash", "risk_level": "high", "prompt": "Allow rm?", "options": ["允许", "拒绝"]},
        policy_snapshot={
            "version": 1,
            "kind": "approval",
            "mode": "live",
            "producer_id": "test:1",
            "allowed_scopes": ["once", "session"],
            "on_answer": "continue",
            "on_decline": "continue",
            "on_timeout": "fail",
        },
        expires_at=time.time() + 120.0,
        wait_id="wait_esc_1",
    )
    router = get_approval_escalation_router()
    rec = router.get_escalation(wait_open.wait_id)
    assert rec is not None
    assert rec["status"] == "pending"
    assert rec["session_id"] == "sess_esc"
    assert rec["tool"] == "bash"

    # Resolving via command marks escalation resolved immediately.
    ex_now = store.get_execution(ex.execution_id)
    assert ex_now is not None
    _cmd, resolved_wait, _dup = waits.resolve_with_command(
        command_id="cmd_approve_1",
        execution_id=ex.execution_id,
        expected_version=ex_now.status_version,
        actor={"kind": "owner", "id": "owner_1", "principal_id": "owner_1"},
        kind=CommandKind.WAIT_ANSWER,
        wait_id=wait_open.wait_id,
        generation=wait_open.claim_generation,
        answer={"answer": "allow", "scope": "once"},
    )
    assert resolved_wait.status is WaitStatus.RESOLVED
    rec_after = router.get_escalation(wait_open.wait_id)
    assert rec_after is not None
    assert rec_after["status"] == "resolved"
    assert rec_after["resolution"] == "approve"

    # Second approval wait that expires triggers auto-deny via IdleResourceReaper.
    wait_timeout = waits.open_wait(
        execution_id=ex.execution_id,
        attempt_id=attempt.attempt_id,
        generation=attempt.generation,
        kind="approval",
        request={"tool": "write", "risk_level": "critical", "options": ["允许", "拒绝"]},
        policy_snapshot={
            "version": 1,
            "kind": "approval",
            "mode": "live",
            "producer_id": "test:1",
            "allowed_scopes": ["once"],
        },
        expires_at=time.time() + 120.0,
        wait_id="wait_esc_2",
    )
    with router._lock:
        router._conn.execute(
            "UPDATE approval_escalations SET created_at = ?, expires_at = ? WHERE wait_id = ?",
            (time.time() - 500.0, time.time() - 5.0, wait_timeout.wait_id),
        )
        router._conn.commit()

    reaper = IdleResourceReaper(
        lsp_reaper=lambda _idle: [],
        mcp_reaper=lambda _idle: [],
        docker_reaper=lambda **_kw: [],
        worktree_reaper=lambda **_kw: [],
    )
    report = reaper.run_once()
    assert report.errors == ()
    assert report.approvals_escalated >= 1
    rec_timeout = router.get_escalation(wait_timeout.wait_id)
    assert rec_timeout is not None
    assert rec_timeout["status"] == "timed_out"
    assert rec_timeout["resolution"] == "deny"
    durable_after = waits.get_wait(wait_timeout.wait_id)
    assert durable_after is not None
    assert durable_after.status is WaitStatus.DECLINED


def test_team_coordinator_merge_completed_worktrees(tmp_path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "dev@example.com")
    _git(repo, "config", "user.name", "Dev")
    (repo / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-m", "init")

    # Branch A: clean modification to separate file
    _git(repo, "checkout", "-b", "feat/clean")
    (repo / "helper.py").write_text("def ok():\n    return True\n", encoding="utf-8")
    _git(repo, "add", "helper.py")
    _git(repo, "commit", "-m", "add helper")

    # Branch B: clean modification to app.py
    _git(repo, "checkout", "-b", "feat/app-b", "HEAD~1")
    (repo / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-m", "update app to 2")

    # Branch C: conflicts with app.py changed in Branch B
    _git(repo, "checkout", "-b", "feat/conflict", "HEAD~1")
    (repo / "app.py").write_text("VALUE = 999\n", encoding="utf-8")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-m", "conflicting update")
    _git(repo, "checkout", "feat/clean")
    _git(repo, "checkout", "HEAD~1")

    board = ProjectWorkBoard(tmp_path / "work_board.db")
    try:
        coord = TeamCoordinator("team_merge", board)
        res = coord.merge_completed_worktrees(
            repo,
            ["feat/clean", "feat/app-b", "feat/conflict"],
            base_ref="HEAD",
            integration_branch="merge-train/test",
            run_gates=True,
        )
        assert res["merged_branches"] == ["feat/clean", "feat/app-b"]
        assert res["failed_branches"] == ["feat/conflict"]
        assert len(res["created_work_items"]) == 1
        items = board.list_items()
        assert any("conflict" in it.title.lower() for it in items)
        msgs = coord.read_messages()
        assert any(m.kind == "merge_train" and "2 merged, 1 failed" in m.body for m in msgs)
    finally:
        board.close()


def test_folder_git_verified_pr_gate_blocks_broken_syntax_and_allows_clean(
    tmp_path, monkeypatch
) -> None:
    repo = tmp_path / "pr_repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "dev@example.com")
    _git(repo, "config", "user.name", "Dev")
    bad_file = repo / "mod.py"
    bad_file.write_text("def broken(:\n    pass\n", encoding="utf-8")
    _git(repo, "add", "mod.py")
    _git(repo, "commit", "-m", "broken")

    from openprogram.state.worktree import folder_git

    called = {"pr": 0}

    def _fake_create_pr(path, base=None):
        called["pr"] += 1
        return {"url": "https://example.test/pr/1", "number": 1, "existing": False}

    monkeypatch.setattr(folder_git, "create_pull_request", _fake_create_pr)

    ws = _FakeWS()
    asyncio.run(handle_git_create_pr(ws, {"path": str(repo), "verified": True}))
    assert called["pr"] == 0
    assert len(ws.frames) == 1
    frame = ws.frames[0]
    assert frame["type"] == "git_pr_created"
    assert frame["data"]["ok"] is False
    assert frame["data"]["code"] == "verification_failed"
    assert frame["data"]["verification"]["passed"] is False

    # Fix syntax and verify via env flag OPENPROGRAM_VERIFIED_PR_GATE=1
    bad_file.write_text("def fixed():\n    return 1\n", encoding="utf-8")
    _git(repo, "add", "mod.py")
    _git(repo, "commit", "-m", "fix syntax")
    monkeypatch.setenv("OPENPROGRAM_VERIFIED_PR_GATE", "1")
    ws2 = _FakeWS()
    asyncio.run(handle_git_create_pr(ws2, {"path": str(repo)}))
    assert called["pr"] == 1
    assert ws2.frames[0]["data"]["ok"] is True
    assert ws2.frames[0]["data"]["verification"]["passed"] is True
    assert ws2.frames[0]["data"]["url"] == "https://example.test/pr/1"


def test_org_policy_runtime_spend_cap_and_gateway_model_allowlist(monkeypatch) -> None:
    orgs = get_org_hierarchy_store()
    orgs.create_org(
        "org_acme",
        "Acme",
        policy=PolicySpec(model_allowlist=("claude-sonnet-4", "main"), spend_cap_usd=0.05),
    )
    orgs.create_workspace(
        "ws_eng",
        "org_acme",
        "Eng",
        policy=PolicySpec(model_allowlist=("main",), spend_cap_usd=0.02),
    )

    breaker = SpendCircuitBreaker(window_seconds=3600.0)
    breaker.record_spend(0.03, tenant_id="ws_eng", dedupe_key="evt_1")
    with pytest.raises(BudgetExhaustedError) as exc_info:
        breaker.check_before_request(tenant_id="ws_eng", model_id="main")
    assert exc_info.value.reason_code == "budget.tenant_spend_cap_exceeded"

    with pytest.raises(QuotaExceeded) as mod_exc:
        breaker.check_before_request(tenant_id="ws_eng", model_id="claude-sonnet-4")
    assert mod_exc.value.reason_code == "policy.model_not_allowed"

    # Gateway /v1/chat/completions, /v1/responses, and /v1/messages return 403 policy_error
    from openprogram.runtime.agent_registry import manager

    specs = {"main": manager.AgentSpec(id="main", name="Main", default=True, created_at=1.0)}
    monkeypatch.setattr(manager, "list_ids", lambda: ["main"])
    monkeypatch.setattr(manager, "get", lambda aid: specs.get(aid))
    monkeypatch.setattr(manager, "get_default", lambda: specs["main"])

    state = OwnerAuthState.from_raw_token(
        bytes(range(32)),
        owner_principal_id="owner/install/0123456789abcdef",
        bind_host="127.0.0.1",
        port=18100,
        allowed_origins=(),
    )
    app = FastAPI()
    anthropic_compatible.register(app)
    openai_compatible.register(app)

    token, _rec = get_api_key_store().issue_key(
        name="eng-key",
        role="admin",
        scopes=list(ROLE_DEFAULT_SCOPES["admin"]),
        workspace_id="ws_eng",
        org_id="org_acme",
    )
    headers = {"Authorization": f"Bearer {token}"}
    with TestClient(OwnerAuthMiddleware(app, auth_state=state), base_url=BASE) as client:
        for path, payload in (
            ("/v1/chat/completions", {"model": "blocked-model", "messages": [{"role": "user", "content": "hi"}]}),
            ("/v1/responses", {"model": "blocked-model", "input": "hi"}),
            ("/v1/messages", {"model": "blocked-model", "messages": [{"role": "user", "content": "hi"}], "max_tokens": 32}),
        ):
            r = client.post(path, json=payload, headers=headers)
            assert r.status_code == 403, f"{path} -> {r.status_code} {r.text}"
            err = r.json()["error"]
            assert err["type"] == "policy_error"
            assert err["code"] == "policy.model_not_allowed"


def test_l1_memory_injects_active_verified_facts_and_respects_off_mode(
    tmp_path, monkeypatch
) -> None:
    facts_dir = tmp_path / "memory"
    facts_db = facts_dir / "facts.db"
    store = MemoryFactStore(facts_db)
    try:
        store.upsert_fact(
            "deploy",
            "Staging region is eu-west-1",
            subject_key="region",
            citations=[FactCitation(session_id="sess_1", msg_id="m_1", ts=100.0)],
            confidence=0.9,
        )
        # Supersede with newer region so superseded claim does not appear
        store.upsert_fact(
            "deploy",
            "Staging region is us-east-1",
            subject_key="region",
            citations=[FactCitation(session_id="sess_2", msg_id="m_2", ts=200.0)],
            confidence=0.95,
        )
    finally:
        store.close()

    from openprogram.state.memory import policy as mem_policy

    monkeypatch.setattr(mem_policy, "prompt_for_agent", lambda _agent: "## Notes\nBase note")
    rendered = prompt_components._build_memory({"id": "main", "memory": {"mode": "read_write", "read_spaces": ["global"], "write_space": "global"}})
    assert "<verified-facts>" in rendered
    assert "Staging region is us-east-1 [cite:sess_2:m_2]" in rendered
    assert "eu-west-1" not in rendered

    off_rendered = prompt_components._build_memory({"id": "main", "memory": {"mode": "off", "read_spaces": ["global"], "write_space": "global"}})
    assert "<verified-facts>" not in off_rendered


def test_always_on_local_trace_analytics_without_otel_and_no_duplicates(tmp_path) -> None:
    bus = create_event_bus()
    store = TraceAnalyticsStore(db_path=tmp_path / "telemetry" / "trace_analytics.db")
    try:
        assert install_trace_analytics(bus=bus, trace_store=store) is True
        assert trace_analytics_running() is True

        # Also enable OTel with the same TraceAnalyticsStore: must not double-record.
        from opentelemetry.sdk.metrics.export import InMemoryMetricReader
        from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

        assert install_telemetry(
            TelemetryConfig(enabled=True, endpoint="http://127.0.0.1:4318"),
            bus=bus,
            span_exporter=InMemorySpanExporter(),
            metric_reader=InMemoryMetricReader(),
            trace_store=store,
        ) is True

        token = _current_turn_id.set("turn_12a")
        try:
            bus.emit(replace(
                make_event(
                    "turn.start",
                    "agent",
                    {"session_id": "sess_trace", "assistant_msg_id": "turn_12a", "trace_id": "trace_12a"},
                    metadata={"session": "sess_trace"},
                ),
                ts=100.0,
            ))
            bus.emit(replace(
                make_event(
                    "tool.before",
                    "tools",
                    {"tool_call_id": "tc_1", "tool": "read"},
                    metadata={"session": "sess_trace", "turn": "turn_12a"},
                ),
                ts=100.1,
            ))
            bus.emit(replace(
                make_event(
                    "tool.after",
                    "tools",
                    {"tool_call_id": "tc_1", "tool": "read", "result_text": "hello"},
                    metadata={"session": "sess_trace", "turn": "turn_12a"},
                ),
                ts=100.2,
            ))
            from openprogram.operations.telemetry import _forward_usage

            _forward_usage(UsageEvent(
                session_id="sess_trace",
                model_id="claude-sonnet-4",
                provider="anthropic",
                call_kind="chat",
                input_tokens=100,
                output_tokens=25,
                cache_read_tokens=50,
                cost_total=0.0025,
                first_token_ms=42.0,
                ts=100.3,
            ))
            bus.emit(replace(
                make_event(
                    "turn.end",
                    "agent",
                    {"session_id": "sess_trace", "assistant_msg_id": "turn_12a"},
                    metadata={"session": "sess_trace"},
                ),
                ts=100.5,
            ))
        finally:
            _current_turn_id.reset(token)

        traces = store.query_traces(limit=10)["traces"]
        assert len(traces) == 1
        t = traces[0]
        assert t["trace_id"] == "trace_12a"
        assert t["model"] == "claude-sonnet-4"
        assert t["input_tokens"] == 100
        assert t["output_tokens"] == 25
        assert t["cache_read_tokens"] == 50
        assert t["tool_calls"] == 1
        full = store.get_trace("trace_12a")
        assert full is not None
        assert len(full["spans"]) == 1
        assert full["spans"][0]["name"] == "execute_tool read"
    finally:
        shutdown_trace_analytics()
        shutdown_telemetry()
        store.close()


def test_local_trace_analytics_standalone_without_opentelemetry(tmp_path) -> None:
    del tmp_path
    # Even without install_telemetry() and without default singleton OTel, standalone trace analytics works.
    bus = create_event_bus()
    store = get_trace_analytics_store()
    assert install_trace_analytics(bus=bus, trace_store=store) is True
    token = _current_turn_id.set("turn_standalone")
    try:
        bus.emit(replace(
            make_event(
                "turn.start",
                "agent",
                {"session_id": "sess_solo", "assistant_msg_id": "turn_standalone", "trace_id": "trace_solo"},
                metadata={"session": "sess_solo"},
            ),
            ts=200.0,
        ))
        bus.emit(replace(
            make_event(
                "turn.end",
                "agent",
                {"session_id": "sess_solo", "assistant_msg_id": "turn_standalone"},
                metadata={"session": "sess_solo"},
            ),
            ts=200.2,
        ))
    finally:
        _current_turn_id.reset(token)

    traces = store.query_traces(limit=10)["traces"]
    assert len(traces) == 1
    assert traces[0]["trace_id"] == "trace_solo"
