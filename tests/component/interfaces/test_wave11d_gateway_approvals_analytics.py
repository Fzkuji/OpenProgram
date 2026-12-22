"""Tests for Wave 11D: Universal /v1/responses + /v1/messages gateway, ApprovalEscalationRouter, and TraceAnalyticsStore."""
from __future__ import annotations

from dataclasses import dataclass
import json
import time

from fastapi import FastAPI
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
import pytest
from starlette.testclient import TestClient

from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState
from openprogram.interfaces.server.rbac import get_api_key_store, reset_api_key_store
from openprogram.interfaces.server.routes import (
    anthropic_compatible,
    openai_compatible,
)
from openprogram.interfaces.server.routes.execution import approvals as approvals_routes
from openprogram.interfaces.server.routes.settings import analytics as analytics_routes
from openprogram.models.providers.streaming.routing import (
    get_adaptive_model_router,
    reset_adaptive_model_router,
)
from openprogram.models.usage.event import UsageEvent
from openprogram.operations.telemetry import exporters
from openprogram.operations.telemetry.config import TelemetryConfig
from openprogram.operations.telemetry.recorder import TelemetryRecorder
from openprogram.operations.telemetry.trace_store import (
    TraceAnalyticsStore,
    get_trace_analytics_store,
    reset_trace_analytics_store,
)
from openprogram.runtime.events import create_event_bus, make_event
from openprogram.runtime.execution.attempts import AttemptStore
from openprogram.runtime.execution.model import ExecutionStatus
from openprogram.runtime.execution.store import ExecutionStore
from openprogram.runtime.execution.waits import DurableWaitStore
from openprogram.runtime.permissions.approvals.escalation import (
    ApprovalEscalationRouter,
    reset_approval_escalation_router,
)
from openprogram.state.authority import ROLE_DEFAULT_SCOPES
from openprogram.state.store import _current_turn_id


BASE = "http://127.0.0.1:18100"


@dataclass
class _FakeResult:
    final_text: str = "hello world"
    failed: bool = False
    error: str | None = None
    error_reason: str | None = None
    usage: dict[str, int] | None = None


@pytest.fixture(autouse=True)
def _isolated_state(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OPENPROGRAM_STATE_DIR", str(tmp_path))
    reset_api_key_store()
    reset_approval_escalation_router()
    reset_trace_analytics_store()
    reset_adaptive_model_router()
    yield
    reset_api_key_store()
    reset_approval_escalation_router()
    reset_trace_analytics_store()
    reset_adaptive_model_router()


def _auth_state() -> OwnerAuthState:
    return OwnerAuthState.from_raw_token(
        bytes(range(32)),
        owner_principal_id="owner/install/0123456789abcdef",
        bind_host="127.0.0.1",
        port=18100,
        allowed_origins=(),
    )


def _patch_turn_execution(monkeypatch, calls_log: list[dict] | None = None):
    from openprogram.runtime.agent_registry import manager
    from openprogram.runtime.context.session_database import default_db

    specs = {
        "main": manager.AgentSpec(id="main", name="Main", default=True, created_at=1.0),
    }
    monkeypatch.setattr(manager, "list_ids", lambda: ["main"])
    monkeypatch.setattr(manager, "get", lambda agent_id: specs.get(agent_id))
    monkeypatch.setattr(manager, "get_default", lambda: specs["main"])

    sessions: dict[str, dict] = {}
    db = default_db()

    def _get_session(sid: str):
        return sessions.get(sid)

    def _create_session(sid: str, agent_id: str, title: str = "", source: str = "api"):
        sessions[sid] = {"session_id": sid, "agent_id": agent_id, "title": title, "source": source}
        return sessions[sid]

    monkeypatch.setattr(db, "get_session", _get_session)
    monkeypatch.setattr(db, "create_session", _create_session)

    import openprogram.runtime.conversation.turn_admission.owner_turn as owner_turn_mod
    import openprogram.state.store.session.conversation_work as conv_work_mod

    monkeypatch.setattr(
        conv_work_mod,
        "run_for_conversation",
        lambda _conv_id, fn, *args, **kwargs: _async_call(fn, *args, **kwargs),
    )

    counter = {"n": 0}

    def _fake_start(
        session_id: str,
        agent_id: str,
        text: str,
        *,
        name: str = "",
        reason_code: str = "",
        on_done=None,
        msg_id: str = "",
        source: str = "api",
        authority=None,
        unattended: bool = True,
        on_event=None,
        notify_on_pause: bool = False,
    ) -> str:
        assert notify_on_pause  # an HTTP caller is answered when the turn pauses
        counter["n"] += 1
        exec_id = f"exec_{counter['n']}"
        if calls_log is not None:
            calls_log.append({
                "session_id": session_id,
                "agent_id": agent_id,
                "text": text,
                "authority": authority,
            })
        if on_event is not None:
            on_event({
                "type": "chat_response",
                "data": {
                    "type": "stream_event",
                    "session_id": session_id,
                    "msg_id": f"{msg_id}_reply",
                    "event": {"type": "text", "text": "Part1 "},
                },
            })
            on_event({
                "type": "chat_response",
                "data": {
                    "type": "stream_event",
                    "session_id": session_id,
                    "msg_id": f"{msg_id}_reply",
                    "event": {"type": "text", "text": "Part2"},
                },
            })
        if on_done is not None:
            on_done(
                _FakeResult(
                    final_text="Part1 Part2",
                    usage={"input_tokens": 12, "output_tokens": 5},
                )
            )
        return exec_id

    monkeypatch.setattr(owner_turn_mod, "start_owner_turn", _fake_start)


async def _async_call(fn, *args, **kwargs):
    return fn(*args, **kwargs)


def _gateway_client() -> tuple[TestClient, OwnerAuthState]:
    state = _auth_state()
    app = FastAPI()
    anthropic_compatible.register(app)
    openai_compatible.register(app)
    approvals_routes.register(app)
    analytics_routes.register(app)
    client = TestClient(OwnerAuthMiddleware(app, auth_state=state), base_url=BASE)
    return client, state


# ---------------------------------------------------------------------------
# 1. OpenAI /v1/responses + Anthropic /v1/messages + RBAC
# ---------------------------------------------------------------------------


def test_responses_api_sync_stream_continuation_and_rbac(monkeypatch):
    calls: list[dict] = []
    _patch_turn_execution(monkeypatch, calls)
    client, state = _gateway_client()
    with client:
        owner_hdrs = {"Authorization": f"Bearer {state.token}"}
        # Sync /v1/responses with structured text.format
        resp = client.post(
            "/v1/responses",
            headers=owner_hdrs,
            json={
                "model": "main",
                "instructions": "Be concise.",
                "input": [{"role": "user", "content": [{"type": "input_text", "text": "Analyze X"}]}],
                "text": {"format": {"type": "json_object"}},
            },
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["object"] == "response"
        assert data["status"] == "completed"
        assert data["output_text"] == "Part1 Part2"
        assert data["usage"] == {"input_tokens": 12, "output_tokens": 5, "total_tokens": 17}
        conv_id = data["conversation_id"]
        assert resp.headers["X-OpenProgram-Conversation-Id"] == conv_id
        assert "Valid JSON object only" in calls[0]["text"] or "valid JSON object" in calls[0]["text"]

        # Continuation via previous_response_id
        resp2 = client.post(
            "/v1/responses",
            headers=owner_hdrs,
            json={
                "previous_response_id": data["id"],
                "input": "Follow up",
            },
        )
        assert resp2.status_code == 200
        assert resp2.json()["conversation_id"] == conv_id
        assert calls[1]["session_id"] == conv_id

        # Unknown previous_response_id -> 404
        resp_missing = client.post(
            "/v1/responses",
            headers=owner_hdrs,
            json={"previous_response_id": "resp_does_not_exist", "input": "hi"},
        )
        assert resp_missing.status_code == 404
        assert resp_missing.json()["error"]["code"] == "previous_response_not_found"

        # Streaming SSE /v1/responses
        with client.stream(
            "POST",
            "/v1/responses",
            headers=owner_hdrs,
            json={"model": "main", "input": "Stream test", "stream": True},
        ) as sresp:
            assert sresp.status_code == 200
            raw_sse = "".join(sresp.iter_text())
        assert "event: response.created" in raw_sse
        assert "event: response.output_text.delta" in raw_sse
        assert "Part1 " in raw_sse
        assert "event: response.completed" in raw_sse

        # Scoped API key lacking chat:write is denied (403) while GET /v1/models works with chat:read
        viewer_key, _ = get_api_key_store().issue_key(
            name="viewer",
            principal_id="u_viewer",
            role="viewer",
        )
        assert "chat:read" in ROLE_DEFAULT_SCOPES["viewer"]
        viewer_hdrs = {"Authorization": f"Bearer {viewer_key}"}
        assert client.get("/v1/models", headers=viewer_hdrs).status_code == 200
        denied = client.post(
            "/v1/responses",
            headers=viewer_hdrs,
            json={"model": "main", "input": "blocked"},
        )
        assert denied.status_code == 403
        assert denied.json()["error"]["code"] == "insufficient_scope"


def test_anthropic_messages_api_sync_stream_and_x_api_key(monkeypatch):
    calls: list[dict] = []
    _patch_turn_execution(monkeypatch, calls)
    client, _state = _gateway_client()
    with client:
        member_key, _ = get_api_key_store().issue_key(
            name="member",
            principal_id="u_member",
            role="member",
        )
        viewer_key, _ = get_api_key_store().issue_key(
            name="viewer",
            principal_id="u_viewer2",
            role="viewer",
        )
        # x-api-key header works on /v1/messages (NOT shadowed by /v1/{rest:path})
        resp = client.post(
            "/v1/messages",
            headers={"x-api-key": member_key},
            json={
                "model": "main",
                "system": "System prompt",
                "messages": [{"role": "user", "content": [{"type": "text", "text": "Hello Claude shape"}]}],
                "max_tokens": 128,
            },
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["type"] == "message"
        assert body["role"] == "assistant"
        assert body["content"] == [{"type": "text", "text": "Part1 Part2"}]
        assert body["stop_reason"] == "end_turn"
        assert body["usage"] == {"input_tokens": 12, "output_tokens": 5}
        conv_id = body["conversation_id"]
        assert "System prompt" in calls[0]["text"]

        # metadata.conversation_id continuation + streaming SSE
        with client.stream(
            "POST",
            "/v1/messages",
            headers={"x-api-key": member_key},
            json={
                "model": "main",
                "messages": [{"role": "user", "content": "Continue"}],
                "metadata": {"conversation_id": conv_id},
                "stream": True,
            },
        ) as sresp:
            assert sresp.status_code == 200
            raw_sse = "".join(sresp.iter_text())
        assert "event: message_start" in raw_sse
        assert "event: content_block_start" in raw_sse
        assert "event: content_block_delta" in raw_sse
        assert "event: content_block_stop" in raw_sse
        assert "event: message_delta" in raw_sse
        assert "event: message_stop" in raw_sse
        assert calls[1]["session_id"] == conv_id

        # Viewer key lacks chat:write -> Anthropic permission_error
        denied = client.post(
            "/v1/messages",
            headers={"x-api-key": viewer_key},
            json={"model": "main", "messages": [{"role": "user", "content": "nope"}]},
        )
        assert denied.status_code == 403
        assert denied.json()["error"]["type"] == "permission_error"


# ---------------------------------------------------------------------------
# 2. Approval Escalation & Single-Use Signed Callback Tokens
# ---------------------------------------------------------------------------


def _active_attempt(store: ExecutionStore, session_id: str):
    store.create_revision(manifest={"workflow": "test"}, revision_id="rev_1")
    exec_rec = store.create_execution(session_id=session_id, revision_id="rev_1")
    attempts = AttemptStore(store)
    attempt, exec_rec = attempts.lease(
        exec_rec.execution_id,
        expected_version=exec_rec.status_version,
        owner_id="owner_1",
    )
    attempt, exec_rec = attempts.activate(
        attempt.attempt_id,
        generation=attempt.generation,
        expected_execution_version=exec_rec.status_version,
    )
    return exec_rec, attempt


def test_approval_escalation_tiers_and_signed_callbacks(tmp_path):
    store = ExecutionStore(tmp_path / "exec.db")
    exec_rec, attempt = _active_attempt(store, "sess_1")
    waits = DurableWaitStore(store)
    wait = waits.open_wait(
        execution_id=exec_rec.execution_id,
        attempt_id=attempt.attempt_id,
        generation=attempt.generation,
        kind="approval",
        request={"prompt": "Allow bash?", "options": ["允许", "拒绝"]},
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
    )

    router = ApprovalEscalationRouter(
        db_path=tmp_path / "esc.db",
        signing_secret=b"unit-test-hmac-secret-32-bytes!!",
    )
    try:
        router.register_wait(
            wait.wait_id,
            execution_id=exec_rec.execution_id,
            session_id="sess_1",
            tool="bash",
            risk_level="high",
            now=1000.0,
        )
        delivered: list[tuple[str, dict]] = []
        # +35s triggers tier 1 (web_push, slack)
        actions1 = router.evaluate_due_escalations(
            now=1035.0, dispatcher=lambda ch, p: delivered.append((ch, p))
        )
        assert [c for c, _ in delivered] == ["web_push", "slack"]
        assert len(actions1) == 2

        # +130s triggers tier 2 (webhook)
        delivered.clear()
        actions2 = router.evaluate_due_escalations(
            now=1130.0, dispatcher=lambda ch, p: delivered.append((ch, p))
        )
        assert [c for c, _ in delivered] == ["webhook"]
        assert len(actions2) == 1

        # Token issuance, verification, tamper rejection, expiry, and replay protection
        tok = router.issue_signed_token(wait.wait_id, "approve", scope="session", now=1000.0)
        expired_tok = router.issue_signed_token(wait.wait_id, "deny", ttl_seconds=5.0, now=1000.0)

        with pytest.raises(ValueError, match="invalid_signature"):
            router.verify_and_consume_token(tok[:-1] + ("A" if tok[-1] != "A" else "B"), now=1010.0)
        with pytest.raises(ValueError, match="token_expired"):
            router.verify_and_consume_token(expired_tok, now=1010.0)

        claims = router.verify_and_consume_token(tok, now=1010.0)
        assert claims["wait_id"] == wait.wait_id
        assert claims["decision"] == "approve"
        assert claims["scope"] == "session"

        with pytest.raises(ValueError, match="token_already_used"):
            router.verify_and_consume_token(tok, now=1011.0)

        # Resolve durable wait cleanly + idempotent second call
        res1 = router.resolve_durable_wait(
            wait.wait_id, decision="approve", scope="session", store=store
        )
        assert res1["status"] == "resolved"
        assert res1["already_resolved"] is False
        res2 = router.resolve_durable_wait(
            wait.wait_id, decision="approve", scope="session", store=store
        )
        assert res2["already_resolved"] is True

        # Timeout auto-deny flow on a separate wait
        wait_timeout = waits.open_wait(
            execution_id=exec_rec.execution_id,
            attempt_id=attempt.attempt_id,
            generation=attempt.generation,
            kind="approval",
            request={"prompt": "Second check", "options": ["允许", "拒绝"]},
            policy_snapshot={
                "version": 1,
                "kind": "approval",
                "mode": "live",
                "producer_id": "test:1",
                "allowed_scopes": ["once"],
            },
            expires_at=time.time() + 120.0,
        )
        router.register_wait(
            wait_timeout.wait_id,
            execution_id=exec_rec.execution_id,
            session_id="sess_1",
            now=2000.0,
        )
        timeout_actions = router.evaluate_due_escalations(now=2500.0, store=store)
        assert any(a["action"] == "timed_out" and a["wait_id"] == wait_timeout.wait_id for a in timeout_actions)
        declined = waits.get_wait(wait_timeout.wait_id)
        assert declined is not None and declined.status.value == "declined"
    finally:
        router.close()


def test_approval_rest_endpoints_with_hmac_callback(monkeypatch, tmp_path):
    store = ExecutionStore(tmp_path / "exec_rest.db")
    exec_rec, attempt = _active_attempt(store, "sess_r")
    wait = DurableWaitStore(store).open_wait(
        execution_id=exec_rec.execution_id,
        attempt_id=attempt.attempt_id,
        generation=attempt.generation,
        kind="approval",
        request={"prompt": "Allow write?"},
        policy_snapshot={
            "version": 1,
            "kind": "approval",
            "mode": "live",
            "producer_id": "p1",
            "allowed_scopes": ["once", "session"],
        },
        expires_at=time.time() + 120.0,
    )
    import openprogram.runtime.execution as exec_pkg

    monkeypatch.setattr(exec_pkg, "default_store", lambda: store)

    client, state = _gateway_client()
    with client:
        owner_hdrs = {"Authorization": f"Bearer {state.token}"}
        pending = client.get("/api/approvals/pending", headers=owner_hdrs)
        assert pending.status_code == 200
        assert any(item["wait_id"] == wait.wait_id for item in pending.json()["approvals"])

        tok_resp = client.post(
            f"/api/approvals/{wait.wait_id}/tokens",
            headers=owner_hdrs,
            json={"scope": "session"},
        )
        assert tok_resp.status_code == 200
        approve_url = tok_resp.json()["approve_url"]

        # Bare GET returns confirmation prompt without burning token; POST or GET ?confirm=1 consumes it.
        cb_preview = client.get(approve_url)
        assert cb_preview.status_code == 200
        assert cb_preview.json()["confirm_required"] is True

        cb1 = client.post(approve_url)
        assert cb1.status_code == 200
        assert cb1.json()["ok"] is True
        assert cb1.json()["status"] == "resolved"

        cb2 = client.post(approve_url)
        assert cb2.status_code == 409
        assert cb2.json()["error"] == "token_already_used"


# ---------------------------------------------------------------------------
# 3. TraceAnalyticsStore + PromptVersionRegistry + Recorder + /api/analytics/*
# ---------------------------------------------------------------------------


def test_trace_analytics_recorder_prompt_ab_and_endpoints(tmp_path):
    store = TraceAnalyticsStore(db_path=tmp_path / "analytics.db")
    try:
        spans_exp, reader = InMemorySpanExporter(), InMemoryMetricReader()
        providers = exporters.build(
            TelemetryConfig(enabled=True),
            span_exporter_override=spans_exp,
            metric_reader_override=reader,
        )
        recorder = TelemetryRecorder(providers.tracer(), providers.meter(), trace_store=store)
        bus = create_event_bus()
        recorder.attach(bus)

        def _emit(ev_type: str, payload: dict, ts: float, **meta):
            ev = make_event(ev_type, "system", payload, {"session": "s_trace", **meta})
            import dataclasses
            bus.emit(dataclasses.replace(ev, ts=ts))

        _emit("chat.before_send", {"msg_id": "u1", "text": "Prompt v1", "prompt_version": "v1"}, 10.0)
        _emit("turn.start", {"session_id": "s_trace", "user_msg_id": "u1", "assistant_msg_id": "a1", "trace_id": "tr_1"}, 10.0)
        _emit("model.response_started", {"request_id": "r1"}, 10.1, turn="a1")
        tok = _current_turn_id.set("a1")
        try:
            recorder.on_usage(
                UsageEvent(
                    ts=10.4,
                    session_id="s_trace",
                    provider="openai",
                    model_id="gpt-4o",
                    call_kind="chat",
                    input_tokens=100,
                    output_tokens=40,
                    cache_read_tokens=100,
                    cost_total=0.02,
                    first_token_ms=145.0,
                )
            )
        finally:
            _current_turn_id.reset(tok)
        _emit("tool.before", {"tool": "read_file", "tool_call_id": "tc1"}, 10.5, turn="a1")
        _emit("tool.after", {"tool": "read_file", "tool_call_id": "tc1", "is_error": False}, 10.7, turn="a1")
        _emit("turn.end", {"session_id": "s_trace", "user_msg_id": "u1", "assistant_msg_id": "a1"}, 11.2)

        tr = store.get_trace("tr_1")
        assert tr is not None
        assert tr["model"] == "gpt-4o"
        assert tr["prompt_version"] == "v1"
        assert tr["ttft_ms"] == 145.0
        assert tr["cache_hit_rate"] == pytest.approx(0.5)
        assert tr["tool_calls"] == 1
        assert len(tr["spans"]) == 1
        assert tr["spans"][0]["name"] == "execute_tool read_file"

        # Add candidate v2 traces and compare A/B
        store.record_trace(
            trace_id="tr_2",
            model="gpt-4o",
            prompt_version="v2",
            status="completed",
            ttft_ms=95.0,
            latency_ms=600.0,
            input_tokens=80,
            cache_read_tokens=120,
            cost_usd=0.01,
            eval_score=0.95,
        )
        store.attach_eval_score("tr_1", 0.80)
        comp = store.compare_prompts("v1", "v2")
        assert comp["baseline"]["count"] == 1
        assert comp["candidate"]["count"] == 1
        assert comp["deltas"]["ttft_ms_delta"] == pytest.approx(-50.0)
        assert comp["deltas"]["eval_score_delta"] == pytest.approx(0.15)
    finally:
        store.close()


def test_analytics_rest_endpoints_and_model_health():
    # Populate singleton TraceAnalyticsStore and AdaptiveModelRouter
    analytics_store = get_trace_analytics_store()
    analytics_store.record_trace(
        trace_id="tr_api_1",
        workspace_id="ws_1",
        model="claude-sonnet",
        prompt_version="v1",
        ttft_ms=120.0,
        latency_ms=500.0,
        input_tokens=50,
        cache_read_tokens=50,
        cost_usd=0.01,
    )
    router = get_adaptive_model_router()
    router.record_outcome("openai", "gpt-4o", latency_ms=80.0, ok=True)

    client, state = _gateway_client()
    with client:
        owner_hdrs = {"Authorization": f"Bearer {state.token}"}
        viewer_key, _ = get_api_key_store().issue_key(
            name="v", principal_id="u_v", workspace_id="ws_1", role="viewer"
        )
        viewer_hdrs = {"Authorization": f"Bearer {viewer_key}"}

        # Register prompt via POST /api/analytics/prompts (viewer denied, owner allowed)
        assert (
            client.post(
                "/api/analytics/prompts",
                headers=viewer_hdrs,
                json={"name": "sys", "version": "v2", "template": "New prompt"},
            ).status_code
            == 403
        )
        p_resp = client.post(
            "/api/analytics/prompts",
            headers=owner_hdrs,
            json={"name": "sys", "version": "v2", "template": "New prompt", "workspace_id": "ws_1"},
        )
        assert p_resp.status_code == 201
        assert p_resp.json()["prompt"]["version"] == "v2"

        prompts = client.get("/api/analytics/prompts", headers=viewer_hdrs)
        assert prompts.status_code == 200
        assert len(prompts.json()["prompts"]) == 1

        traces = client.get("/api/analytics/traces?workspace_id=ws_1", headers=viewer_hdrs)
        assert traces.status_code == 200
        assert traces.json()["summary"]["count"] == 1

        detail = client.get("/api/analytics/traces/tr_api_1", headers=viewer_hdrs)
        assert detail.status_code == 200
        assert detail.json()["trace"]["trace_id"] == "tr_api_1"

        cmp_resp = client.get(
            "/api/analytics/prompts/compare?baseline=v1&candidate=v2&workspace_id=ws_1",
            headers=owner_hdrs,
        )
        assert cmp_resp.status_code == 200
        assert cmp_resp.json()["baseline"]["count"] == 1

        health = client.get("/api/analytics/models/health", headers=viewer_hdrs)
        assert health.status_code == 200
        models = health.json()["models"]
        assert len(models) == 1
        assert models[0]["provider"] == "openai"
        assert models[0]["model_id"] == "gpt-4o"
        assert json.loads(json.dumps(models)) == models
