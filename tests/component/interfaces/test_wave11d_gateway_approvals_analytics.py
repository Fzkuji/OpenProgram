"""Tests for Wave 11D: Universal /v1/responses + /v1/messages gateway and approval routes."""
from __future__ import annotations

from dataclasses import dataclass
import time

from fastapi import FastAPI
import pytest
from starlette.testclient import TestClient

from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState
from openprogram.interfaces.server.routes import (
    anthropic_compatible,
    openai_compatible,
)
from openprogram.interfaces.server.routes.execution import approvals as approvals_routes
from openprogram.runtime.execution.attempts import AttemptStore
from openprogram.runtime.execution.store import ExecutionStore
from openprogram.runtime.execution.waits import DurableWaitStore
from openprogram.state.authority import ROLE_DEFAULT_SCOPES
from tests.support.limited_callers import CallerTokens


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
        assert notify_on_pause is True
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

        # Scoped caller lacking chat:write is denied (403) while GET /v1/models works with chat:read
        viewer_key = CallerTokens(monkeypatch).issue("viewer", role="viewer")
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
        callers = CallerTokens(monkeypatch)
        member_key = callers.issue("member", role="member")
        viewer_key = callers.issue("viewer", role="viewer")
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

        # The viewer lacks chat:write -> Anthropic permission_error
        denied = client.post(
            "/v1/messages",
            headers={"x-api-key": viewer_key},
            json={"model": "main", "messages": [{"role": "user", "content": "nope"}]},
        )
        assert denied.status_code == 403
        assert denied.json()["error"]["type"] == "permission_error"


# ---------------------------------------------------------------------------
# 2. Approvals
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


@pytest.mark.parametrize("kind, decision, status, answer", [
    ("approval", "approve", "resolved", {"answer": "allow", "scope": "once"}),
    ("approval", "deny", "declined", "not this one"),
    ("confirm", "approve", "resolved", True),
])
def test_a_decision_answers_the_wait_and_is_audited(tmp_path, kind, decision, status, answer):
    from openprogram.runtime.permissions.approvals.decide import resolve_durable_wait
    from openprogram.state.audit_chain import get_audit_chain_store

    store = ExecutionStore(tmp_path / "exec.db")
    execution, attempt = _active_attempt(store, "sess_d")
    waits = DurableWaitStore(store)
    wait = waits.open_wait(
        execution_id=execution.execution_id, attempt_id=attempt.attempt_id, generation=attempt.generation, kind=kind,
        request={"prompt": "Allow write?"}, expires_at=time.time() + 120.0,
        policy_snapshot={"version": 1, "kind": kind, "mode": "live", "producer_id": "p1", "allowed_scopes": ["once"]},
    )
    result = resolve_durable_wait(wait.wait_id, decision=decision, reason="not this one", store=store)
    assert (result["status"], result["already_resolved"]) == (status, False)
    assert waits.get_wait(wait.wait_id).answer == answer
    [entry] = [e for e in get_audit_chain_store().query(category="approval") if e.resource == f"wait:{wait.wait_id}"]
    assert (entry.action, entry.outcome, entry.actor_principal) == ("approval.decided", decision, "owner")
    with pytest.raises(LookupError):
        resolve_durable_wait("wait_none", decision=decision, store=store)
    with pytest.raises(ValueError):
        resolve_durable_wait(wait.wait_id, decision="maybe", store=store)


def test_approval_rest_endpoints(monkeypatch, tmp_path):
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

        decided = client.post(
            f"/api/approvals/{wait.wait_id}/decide",
            headers=owner_hdrs,
            json={"decision": "approve", "scope": "session"},
        )
        assert decided.status_code == 200
        assert decided.json()["status"] == "resolved"
        assert decided.json()["already_resolved"] is False
        assert client.get("/api/approvals/pending", headers=owner_hdrs).json()["approvals"] == []

        again = client.post(
            f"/api/approvals/{wait.wait_id}/decide",
            headers=owner_hdrs,
            json={"decision": "approve", "scope": "session"},
        )
        assert again.status_code == 200
        assert again.json()["already_resolved"] is True
