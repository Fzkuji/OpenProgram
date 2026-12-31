"""The /v1 endpoints: whole streams, with what must not leave taken out, and the model ``auto``."""
from __future__ import annotations

from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState
from openprogram.interfaces.server.routes import anthropic_compatible, openai_compatible
from openprogram.state.safeguards.dlp import DLPPolicy, get_dlp_engine, reset_dlp_engine
from tests.support.limited_callers import CallerTokens

MESSAGES = {"messages": [{"role": "user", "content": "hi"}]}
ENDPOINTS = [
    ("/v1/chat/completions", {**MESSAGES, "stream_options": {"include_usage": True}}, "[DONE]"),
    ("/v1/responses", {"input": "hi"}, "response.completed"),
    ("/v1/messages", {**MESSAGES, "max_tokens": 100}, "message_stop"),
]


@pytest.fixture
def client(tmp_path, monkeypatch):
    """A limited caller of a server whose agent answers every turn with the same two pieces."""
    import openprogram.runtime.conversation.turn_admission.owner_turn as owner_turn
    import openprogram.state.store.session.conversation_work as conversation_work
    from openprogram.runtime.agent_registry import manager

    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "state"))
    agent = manager.AgentSpec(id="main", name="Main", default=True, created_at=1.0)
    monkeypatch.setattr(manager, "list_ids", lambda: ["another", "main"])
    monkeypatch.setattr(manager, "get", lambda agent_id: agent if agent_id == "main" else None)
    monkeypatch.setattr(manager, "get_default", lambda: agent)

    async def at_once(_session_id, run, *args, **kwargs):
        return run(*args, **kwargs)

    answered: list[str] = []

    def answer(_session_id, agent_id, _text, *, on_event, on_done, **_kwargs):
        answered.append(agent_id)
        on_event(SimpleNamespace(type="message_delta", payload={"delta": "The code is "}))
        on_done(SimpleNamespace(final_text="The code is ZX-4711, keep it.", error_message=None, stop_reason="stop",
                                usage={"input_tokens": 25, "output_tokens": 12}))
        return "execution"

    monkeypatch.setattr(conversation_work, "run_for_conversation", at_once)
    monkeypatch.setattr(owner_turn, "start_owner_turn", answer)
    for routes in (openai_compatible, anthropic_compatible):
        monkeypatch.setattr(routes, "_new_conversation", lambda agent_id, authority=None: "session")
    app = FastAPI()
    anthropic_compatible.register(app)
    openai_compatible.register(app)
    state = OwnerAuthState.from_raw_token(
        bytes(range(32)), owner_principal_id="owner/install/0123456789abcdef",
        bind_host="127.0.0.1", port=18100, allowed_origins=frozenset({"http://127.0.0.1:18100"}))
    token = CallerTokens(monkeypatch).issue(scopes=("chat:read", "chat:write"), workspace_id="ws-stream")
    reset_dlp_engine()
    with TestClient(OwnerAuthMiddleware(app, auth_state=state), base_url="http://127.0.0.1:18100",
                    headers={"Authorization": f"Bearer {token}"}) as made:
        made.answered = answered
        yield made
    reset_dlp_engine()


@pytest.mark.parametrize("path, body, end", ENDPOINTS)
def test_a_stream_ends_with_its_answer_and_without_what_the_policy_redacts(client, path, body, end):
    def stream():
        answer = client.post(path, json={"model": "main", "stream": True, **body})
        assert answer.status_code == 200 and end in answer.text
        return answer.text

    assert "ZX-4711" in stream()
    get_dlp_engine().set_policy(DLPPolicy(enabled=True, mode="redact", custom_patterns=(("code", r"ZX-\d+"),)),
                                workspace_id="ws-stream")
    redacted = stream()
    assert "ZX-4711" not in redacted and "keep it." in redacted


@pytest.mark.parametrize("path, body, _end", ENDPOINTS)
def test_the_model_auto_runs_the_task_once(client, path, body, _end):
    answer = client.post(path, json={**body, "model": "auto"})
    assert answer.status_code == 200, answer.text
    assert "keep it." in answer.text
    assert client.answered == ["main"]
