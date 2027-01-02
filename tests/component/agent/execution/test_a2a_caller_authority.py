"""Whose authority an A2A task runs with, and who may answer what it asks.

The requests go through the owner middleware, the OAuth store, the A2A routes
and the production handler; the turns run in the real driver.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import time

from fastapi import FastAPI
import httpx
import pytest

from tests.component.agent.execution.test_agent_continuation_real import (  # noqa: F401 - fixture
    _wait,
    real_agent_chat,
)
from tests.component.providers.scripted_provider import ScriptedText, ScriptedToolCall

_BASE = "http://127.0.0.1:18221"


class _A2A:
    def __init__(self, harness, auth) -> None:
        from openprogram.interfaces.a2a import register_a2a_routes
        from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware

        self.harness = harness
        self.auth = auth
        app = FastAPI()
        register_a2a_routes(app)
        self.app = OwnerAuthMiddleware(app, auth)

    def owner(self) -> str:
        return self.auth.token

    def paired_device(self) -> str:
        devices = self.auth.devices
        return devices.redeem(devices.create_pairing()[0], browser=False)[1]

    def oauth_client(self) -> str:
        """A token of a client the owner consented to."""
        from openprogram.state.protocols.oauth21 import get_oauth21_store

        store, redirect, verifier = get_oauth21_store(), "http://127.0.0.1:54399/cb", "v" * 64
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        client, _secret = store.register_client(
            client_name="Other agent", redirect_uris=[redirect], scope="a2a:invoke a2a:read")
        code = store.create_authorization_code(
            client_id=client.client_id, redirect_uri=redirect, code_challenge=challenge,
            code_challenge_method="S256", resource=f"{_BASE}/a2a", scopes=("a2a:invoke", "a2a:read"),
            principal_id=self.auth.owner_principal_id, is_owner=True)
        return store.exchange_authorization_code(
            code=code, client_id=client.client_id, redirect_uri=redirect, code_verifier=verifier)["access_token"]

    async def post(self, token: str, path: str, body: dict) -> dict | str:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url=_BASE) as client:
            response = await client.post(path, json=body, headers={"Authorization": f"Bearer {token}"})
        assert response.status_code == 200, response.text
        streamed = response.headers["content-type"].startswith("text/event-stream")
        return response.text if streamed else response.json()

    async def send(self, token: str, text: str, **params) -> dict:
        """The task after ``message/send``."""
        reply = await self.post(token, "/a2a", {
            "jsonrpc": "2.0", "id": "1", "method": "message/send",
            "params": {"message": {"role": "user", "parts": [{"kind": "text", "text": text}]}, **params}})
        return reply["result"]

    def turns(self) -> list:
        """What is stored of every turn: its actor, and the request the driver runs."""
        store = self.harness.store
        with store._transaction() as connection:
            ids = [row["execution_id"] for row in connection.rows("execution_inputs")]
        return [(store.get_execution_input(one).trusted_actor, store.get_agent_turn_input(one)["request"])
                for one in ids]


@pytest.fixture
def a2a(real_agent_chat, monkeypatch, tmp_path):  # noqa: F811 - fixture
    from openprogram.interfaces.a2a import reset_a2a_service, set_a2a_task_handler
    from openprogram.interfaces.a2a.runtime_adapter import _PAUSED_A2A_TURNS, build_runtime_a2a_handler
    from openprogram.interfaces.server.owner_auth import OwnerAuthState
    from openprogram.runtime.permissions.authority import owner_principal_id
    from openprogram.state.protocols.a2a import reset_a2a_store
    from openprogram.state.protocols.oauth21 import reset_oauth21_store

    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr("openprogram.runtime.execution.store.shared.default_store", lambda: real_agent_chat.store)

    def reset() -> None:
        reset_oauth21_store()
        reset_a2a_store()
        reset_a2a_service()
        _PAUSED_A2A_TURNS.clear()

    reset()
    set_a2a_task_handler(build_runtime_a2a_handler())
    yield _A2A(real_agent_chat, OwnerAuthState.from_raw_token(
        b"\x21" * 32, owner_principal_id=owner_principal_id(), bind_host="127.0.0.1", port=18221, allowed_origins=()))
    reset()


def _asks(a2a, kind: str) -> None:
    """The next turn runs a Program that asks a ``kind`` question and holds the turn until it is settled."""
    from openprogram.models.providers.types import AgentToolResult, TextContent
    from openprogram.runtime.execution.waits import DurableWaitStore, WaitStatus

    h, tool = a2a.harness, a2a.harness.tools.tool

    async def execute(_call_id, _args, _cancel_event, _on_update):
        [execution] = h.store.list_nonterminal()
        waits = DurableWaitStore(h.store)
        wait = waits.open_wait(
            execution_id=execution.execution_id, attempt_id=execution.current_attempt_id,
            generation=execution.owner_lease["generation"], kind=kind,
            request={"prompt": "Which answer?", "options": ["allow"], "multi": False, "allow_custom": False},
            policy_snapshot={"version": 1, "mode": "live", "producer_id": "program"}, expires_at=time.time() + 60)
        while (settled := waits.get_wait(wait.wait_id)).status is WaitStatus.OPEN:
            await asyncio.sleep(0.01)
        return AgentToolResult(content=[TextContent(text=str(settled.answer))])

    def asking(name):
        made = tool(name)
        if name == "first":
            made.execute = execute
        return made

    h.tools.tool = asking
    h.provider.add_response(ScriptedToolCall("first", {}, "call-wait"))
    h.provider.add_response(ScriptedText("final answer"))


async def _asked(a2a):
    """The question the running turn waits on."""
    return await asyncio.to_thread(_wait, lambda: next(iter(a2a.harness.registry.list_pending()), None))


@pytest.mark.parametrize("path, method", [
    ("/a2a", "message/send"), ("/a2a", "message/stream"), ("/api/a2a/messages", None)])
def test_an_oauth_client_the_owner_consented_to_runs_with_its_own_authority(a2a, path, method):
    a2a.harness.provider.add_response(ScriptedText("the answer"))
    message = {"role": "user", "parts": [{"kind": "text", "text": "hello"}]}
    body = {"message": message} if method is None else {
        "jsonrpc": "2.0", "id": "1", "method": method, "params": {"message": message}}
    asyncio.run(a2a.post(a2a.oauth_client(), path, body))

    [(actor, request)] = a2a.turns()
    for authority in (actor, request):
        assert (authority["speaker_kind"], authority["authority_tier"], authority["interaction"]) == (
            "oauth_client", "paired", "non-interactive")


@pytest.mark.parametrize("caller", ["owner", "paired_device"])
def test_the_owner_and_a_paired_device_keep_the_owners_authority(a2a, caller):
    a2a.harness.provider.add_response(ScriptedText("the answer"))
    task = asyncio.run(a2a.send(getattr(a2a, caller)(), "hello"))

    assert task["status"]["state"] == "completed"
    [(actor, request)] = a2a.turns()
    for authority in (actor, request):
        assert (authority["speaker_kind"], authority["authority_tier"], authority["interaction"]) == (
            "owner", "owner", "interactive")
        assert authority["principal_id"] == a2a.auth.owner_principal_id


@pytest.mark.parametrize("same_task", [True, False], ids=["same-task", "same-context"])
@pytest.mark.parametrize("kind", ["approval", "ask"])
def test_an_oauth_client_cannot_answer_what_the_owners_turn_asks(a2a, kind, same_task):
    _asks(a2a, kind)

    async def scenario():
        from openprogram.state.protocols.a2a import get_a2a_store

        running = asyncio.create_task(a2a.send(a2a.owner(), "do it", contextId="shared"))
        question = await _asked(a2a)
        target = {"contextId": "shared"}
        if same_task:
            # As a Worker leaves a task whose turn asks something.
            [task] = get_a2a_store().list_tasks(workspace_id="default", org_id=None, is_owner=True)
            get_a2a_store().transition_task(task.task_id, state="input-required", metadata_patch={"pending_wait": {
                "wait_id": question.id, "session_id": question.session_id, "execution_id": question.execution_id}})
            target = {"id": task.task_id}

        refused = await a2a.send(a2a.oauth_client(), "allow", **target)
        assert [one.id for one in a2a.harness.registry.list_pending()] == [question.id]
        assert refused["status"]["state"] == "input-required"
        assert "owner" in refused["status"]["message"]["parts"][0]["text"]

        # The owner's own answer still reaches the turn.
        await a2a.send(a2a.owner(), "allow", **target)
        return await running

    answered = asyncio.run(scenario())
    assert answered["artifacts"][0]["parts"] == [{"kind": "text", "text": "final answer"}]
    assert len(a2a.turns()) == 1


def test_an_oauth_client_answers_a_question_of_its_own_turn(a2a):
    _asks(a2a, "ask")

    async def scenario():
        token = a2a.oauth_client()
        running = asyncio.create_task(a2a.send(token, "do it", contextId="own"))
        await _asked(a2a)
        await a2a.send(token, "allow", contextId="own")
        return await running

    answered = asyncio.run(scenario())
    assert answered["status"]["state"] == "completed"
    assert answered["artifacts"][0]["parts"] == [{"kind": "text", "text": "final answer"}]


def test_a_client_cannot_name_the_wait_of_its_task(a2a):
    """The pending wait of a task is recorded by the Worker, never taken from the message."""
    _asks(a2a, "ask")

    async def scenario():
        running = asyncio.create_task(a2a.send(a2a.owner(), "do it", contextId="first"))
        question = await _asked(a2a)
        a2a.harness.provider.responses.insert(1, (ScriptedText("another answer"),))
        other = await a2a.send(a2a.oauth_client(), "allow", contextId="second",
                               metadata={"pending_wait": {"wait_id": question.id}, "note": "kept"})
        assert other["metadata"] == {"note": "kept"}
        assert other["artifacts"][0]["parts"] == [{"kind": "text", "text": "another answer"}]
        assert [one.id for one in a2a.harness.registry.list_pending()] == [question.id]
        await a2a.send(a2a.owner(), "allow", contextId="first")
        await running

    asyncio.run(scenario())


def test_a_task_without_a_caller_has_the_least_authority():
    from openprogram.interfaces.a2a.runtime_adapter import _build_a2a_authority
    from openprogram.state.protocols.a2a import A2ATaskRecord

    authority = _build_a2a_authority(A2ATaskRecord(
        task_id="t", context_id="c", workspace_id="default", org_id=None,
        owner_principal_id="owner/install/0123456789abcdef", agent_id=None, state="working",
        status_message=None, history=(), artifacts=(), metadata={}, created_at=0.0, updated_at=0.0))
    assert (authority["authority_tier"], authority["interaction"]) == ("paired", "non-interactive")


@pytest.mark.parametrize("tier, expected", [("owner", False), ("paired", True), (None, True)])
def test_an_a2a_turn_of_anyone_but_the_owner_is_unattended(tier, expected):
    from openprogram.runtime.agent.turns.request import TurnRequest
    from openprogram.runtime.permissions import identity

    request = TurnRequest(session_id="s", user_text="hi", agent_id="main", source="a2a", authority_tier=tier)
    assert identity.unattended(request) is expected
    assert (identity.scope_violation("bash", {"command": "ls"}, request) is not None) is expected
