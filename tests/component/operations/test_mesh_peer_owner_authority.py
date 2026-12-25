"""A paired mesh node acts with the owner's authority here only with ``remote_exec``."""
from __future__ import annotations

import asyncio
import types

import pytest

from openprogram.operations.mesh import coordinator as coordinator_module
from openprogram.operations.mesh.coordinator import MeshCoordinator
from openprogram.operations.mesh.relay_rpc import (
    MeshRelayRpcChannel,
    allowed_permission_for_ws_action,
    build_local_mesh_relay_dispatch,
    dispatch_mesh_ws_action,
    register_mesh_ws_action_dispatcher,
    required_permission_for_mesh_path,
)
from openprogram.runtime.permissions import authority
from openprogram.state.mesh_state import (
    DEFAULT_PEER_PERMISSIONS,
    OWNER_AUTHORITY_PERMISSION,
    MeshStateStore,
)

PEER = "node-remote"


@pytest.fixture
def node(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    authority._reset_owner_cache_for_tests()
    store = MeshStateStore(db_path=tmp_path / "mesh.db")
    store.update_identity(display_name="local", mesh_id="m-auth")
    coordinator = MeshCoordinator(store=store)
    monkeypatch.setattr(coordinator_module, "_DEFAULT_COORD", coordinator)
    channel = MeshRelayRpcChannel(node_id=store.get_identity().node_id, store=store,
                                  local_dispatch=build_local_mesh_relay_dispatch(coordinator))
    yield coordinator, store, channel
    store.close()
    authority._reset_owner_cache_for_tests()


def paired(store: MeshStateStore, *extra: str, inbound_token: str | None = None):
    return store.upsert_peer(
        node_id=PEER, mesh_id="m-auth", display_name="remote laptop", routes=["http://127.0.0.1:18101"],
        inbound_token=inbound_token,
        permissions=[*DEFAULT_PEER_PERMISSIONS, *extra], status="online")


def relay(channel, method, path, body):
    return asyncio.run(channel._authorize_and_dispatch(PEER, method, path, body))


@pytest.fixture
def started_turns(monkeypatch):
    """The turn requests the mesh message handler builds, without running them."""
    from openprogram.interfaces.server import server
    from openprogram.runtime.conversation.turn_admission import owner_turn, turn_input

    requests: list = []

    def recorded_start(session_id, agent_id, text, **options):
        requests.append(turn_input.build_turn_request(
            session_id, text, agent_id=agent_id, source=options["source"], msg_id=f"m{len(requests)}",
            authority=options["authority"], unattended=options["unattended"]))
        options["on_done"](types.SimpleNamespace(text="answered"))
        return "execution"

    monkeypatch.setattr(owner_turn, "start_owner_turn", recorded_start)
    server._wire_mesh_runtime_handlers(None)
    return requests


def decisions(request) -> dict[str, str]:
    from openprogram.programs._host.runtime import get
    from openprogram.runtime.permissions.policy import permission_decision

    calls = {"bash": {"command": "whoami"}, "read": {"file_path": "notes.txt"},
             "write": {"file_path": "notes.txt", "content": "x"}}
    return {name: permission_decision(get(name), request, args).outcome for name, args in calls.items()}


@pytest.mark.parametrize("path", ["/api/mesh/messages", "/api/mesh/messages/stream"])
def test_a_default_peers_message_starts_a_turn_without_the_owners_authority(node, started_turns, path):
    _, store, channel = node
    peer = paired(store)
    assert "send_messages" in peer.permissions and OWNER_AUTHORITY_PERMISSION not in peer.permissions
    status, body = relay(channel, "POST", path, {"session_id": "s-peer", "content": "run a command"})
    assert status == 200, body
    request, = started_turns
    assert (request.authority_tier, request.interaction, request.speaker_id) == (
        "paired", "non-interactive", f"mesh/{PEER}")
    assert request.speaker_display == "remote laptop"
    assert decisions(request) == {"bash": "deny", "read": "deny", "write": "deny"}


def test_a_peer_holding_remote_exec_starts_the_owners_turn(node, started_turns):
    _, store, channel = node
    paired(store, OWNER_AUTHORITY_PERMISSION)
    status, body = relay(channel, "POST", "/api/mesh/messages", {"session_id": "s-owner", "content": "hello"})
    assert status == 200, body
    request, = started_turns
    assert (request.speaker_kind, request.authority_tier, request.interaction) == ("owner", "owner", "interactive")
    assert decisions(request)["bash"] != "deny"


def test_the_owners_own_message_keeps_the_owners_authority(node, started_turns):
    coordinator, store, _ = node
    paired(store)
    asyncio.run(coordinator.dispatch_message(session_id="s-local", content="hello"))
    request, = started_turns
    assert (request.speaker_kind, request.authority_tier) == ("owner", "owner")


def test_the_restriction_ends_with_the_request_it_was_set_for(node, started_turns):
    coordinator, store, channel = node
    paired(store)

    async def a_peer_request_then_the_owners():
        await channel._authorize_and_dispatch(
            PEER, "POST", "/api/mesh/messages", {"session_id": "s-1", "content": "from the peer"})
        assert authority.restricted_mesh_peer_authority() is None
        await coordinator.dispatch_message(session_id="s-2", content="from the owner")

    asyncio.run(a_peer_request_then_the_owners())
    assert [request.authority_tier for request in started_turns] == ["paired", "owner"]


def open_approval(session_id: str = "s-owner-only"):
    from openprogram.runtime.execution import default_store
    from openprogram.runtime.execution.attempts import AttemptStore
    from openprogram.runtime.execution.model import CapabilitySet
    from openprogram.runtime.execution.waits import DurableWaitStore

    executions = default_store()
    revision = executions.create_revision(manifest={"entrypoint": "chat"})
    waits, attempts = DurableWaitStore(executions), AttemptStore(executions)
    execution = executions.create_execution(
        execution_id=f"exec_{session_id}", run_id=f"run_{session_id}", session_id=session_id,
        revision_id=revision.revision_id,
        capabilities=CapabilitySet(pause=True, safe_point_kinds=("agent.provider.decision.after",),
                                   state_schema_version=1))
    leased, reserved = attempts.lease(execution.execution_id, expected_version=execution.status_version,
                                      owner_id="worker")
    attempt, active = attempts.activate(leased.attempt_id, generation=leased.generation,
                                        expected_execution_version=reserved.status_version)
    wait = waits.open_wait(
        execution_id=active.execution_id, attempt_id=attempt.attempt_id, generation=attempt.generation,
        kind="approval", request={"summary": "bash: rm -rf build", "tool": "bash", "workspace_id": "default"},
        policy_snapshot={"version": 1, "allowed_scopes": ["once", "session"]}, expires_at=9_999_999_999)
    return waits, wait


def test_a_default_peer_does_not_resolve_an_approval(node):
    _, store, channel = node
    paired(store)
    waits, wait = open_approval("s-default-peer")
    status, body = relay(channel, "POST", f"/api/mesh/waits/{wait.wait_id}/resolve", {"decision": "approve"})
    assert (status, body["error"]) == (403, f"peer_missing_{OWNER_AUTHORITY_PERMISSION}_permission")
    assert waits.get_wait(wait.wait_id).status.value == "open"


def test_a_peer_holding_remote_exec_resolves_an_approval(node):
    _, store, channel = node
    paired(store, OWNER_AUTHORITY_PERMISSION)
    waits, wait = open_approval("s-trusted-peer")
    status, body = relay(channel, "POST", f"/api/mesh/waits/{wait.wait_id}/resolve", {"decision": "approve"})
    assert status == 200, body
    assert waits.get_wait(wait.wait_id).status.value == "resolved"


def test_words_put_into_the_owners_turn_need_remote_exec(node):
    _, store, _ = node
    assert allowed_permission_for_ws_action("chat") == "send_messages"
    assert allowed_permission_for_ws_action("stop_generation") == "send_messages"
    assert required_permission_for_mesh_path("POST", "/api/mesh/waits/w1/resolve") == OWNER_AUTHORITY_PERMISSION
    peer = paired(store)
    for action in ("steer_message", "follow_up_answer"):
        assert allowed_permission_for_ws_action(action) == OWNER_AUTHORITY_PERMISSION
        status, body = asyncio.run(dispatch_mesh_ws_action(peer, {"action": action, "cmd": {"session_id": "s"}}))
        assert status == 403 and OWNER_AUTHORITY_PERMISSION in body["error"]


def test_a_chat_a_default_peer_forwards_is_admitted_without_the_owners_authority(node, monkeypatch):
    from openprogram.interfaces.server.websocket_actions.chat import turn as chat_turn
    from openprogram.runtime.conversation import surface_context

    monkeypatch.setattr(surface_context, "capture", lambda *args, **kwargs: None)
    server = types.SimpleNamespace(_parse_chat_input=lambda text: {"text": text},
                                   _release_run_reservation=lambda *args: None)
    request = types.SimpleNamespace(session_id="s-chat", text="hello", cmd={}, surface_ref=None)

    socket = types.SimpleNamespace(scope={"state": {"authority": authority.local_owner_authority()}})

    def admitted_as() -> dict:
        return chat_turn._capture_turn_inputs(server, socket, request, "m1")[1]

    assert admitted_as()["authority_tier"] == "owner"
    serving = authority.serve_mesh_peer(PEER, "remote laptop", as_owner=False)
    try:
        assert (admitted_as()["authority_tier"], admitted_as()["speaker_id"]) == ("paired", f"mesh/{PEER}")
    finally:
        authority.release_mesh_peer(serving)
    serving = authority.serve_mesh_peer(PEER, "remote laptop", as_owner=True)
    try:
        assert admitted_as()["authority_tier"] == "owner"
    finally:
        authority.release_mesh_peer(serving)


@pytest.mark.parametrize("extra, tier", [((), "paired"), ((OWNER_AUTHORITY_PERMISSION,), None)])
def test_the_http_entry_names_the_peer_it_serves(node, extra, tier):
    from starlette.requests import Request

    from openprogram.interfaces.server.routes.identity import mesh as mesh_routes

    coordinator, store, _ = node
    paired(store, *extra)
    scope = {"type": "http", "method": "POST", "path": "/api/mesh/messages", "headers": [], "query_string": b"",
             "state": {"authority": {
                 "speaker_kind": "mesh_peer", "speaker_id": f"mesh:{PEER}", "speaker_display": PEER,
                 "principal_id": f"mesh:{PEER}", "authority_tier": "paired", "interaction": "non-interactive",
                 "role": "paired", "scopes": ["mesh:peer"], "peer_node_id": PEER}}}

    async def authorize():
        _actor, peer, error = await mesh_routes._require_peer_or_operator(
            Request(scope), coordinator, peer_permission="send_messages", operator_scope="mesh:write")
        assert error is None and peer is not None and peer.node_id == PEER
        return authority.restricted_mesh_peer_authority()

    served = asyncio.run(authorize())
    assert (served or {}).get("authority_tier") == tier
    assert authority.restricted_mesh_peer_authority() is None


def test_putting_a_turns_files_back_needs_write_files(node):
    _, store, _ = node
    peer = paired(store)
    for action in ("revert_turn", "reapply_turn", "rewind"):
        assert allowed_permission_for_ws_action(action, {"session_id": "s"}) == "write_files"
        status, body = asyncio.run(dispatch_mesh_ws_action(peer, {"action": action, "cmd": {"session_id": "s"}}))
        assert status == 403 and "write_files" in body["error"]
    assert allowed_permission_for_ws_action("rewind", {"mode": "conversation"}) == "send_messages"
    assert allowed_permission_for_ws_action("rewind", {"mode": "code_and_conversation"}) == "write_files"


def test_relay_handoff_accept_apply_patch_requires_write_files(node):
    _, store, channel = node
    paired(store)
    status, body = relay(
        channel,
        "POST",
        "/api/mesh/sessions/s-handoff/handoff/accept",
        {"apply_patch": True, "patch_text": "diff --git a/x b/x\n"},
    )
    assert status == 403
    assert "write_files" in body["error"]


def test_dispatch_mesh_ws_action_scopes_restricted_peer_authority(node):
    _, store, _ = node
    peer = paired(store)
    observed: list[dict | None] = []

    async def fake_dispatcher(_peer_id, _action, _cmd, _perms):
        observed.append(authority.restricted_mesh_peer_authority())
        return [{"type": "ok"}]

    register_mesh_ws_action_dispatcher(fake_dispatcher)
    try:
        status, body = asyncio.run(dispatch_mesh_ws_action(peer, {"action": "chat", "cmd": {"session_id": "s"}}))
        assert status == 200 and body["ok"] is True
        assert authority.restricted_mesh_peer_authority() is None
    finally:
        register_mesh_ws_action_dispatcher(None)

    assert len(observed) == 1
    assert observed[0] is not None
    assert observed[0]["authority_tier"] == "paired"
    assert observed[0]["speaker_id"] == f"mesh/{PEER}"


def test_http_sse_stream_and_mcp_tool_call_enforce_remote_exec(node, started_turns, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState
    from openprogram.interfaces.server.routes.identity import mesh as mesh_routes
    from openprogram.operations.mesh import capability_proxy

    coordinator, store, _ = node
    token = f"opm1.{PEER}.secret_token_0123456789abcdef012345"
    paired(store, inbound_token=token)

    app = FastAPI()
    mesh_routes.register(app, coordinator=coordinator)
    auth_state = OwnerAuthState.from_raw_token(
        bytes(range(32)),
        owner_principal_id="owner/install/0123456789abcdef",
        bind_host="127.0.0.1",
        port=18100,
        allowed_origins=(),
    )
    wrapped = OwnerAuthMiddleware(app, auth_state, mesh_store=store)
    headers = {
        "Host": "127.0.0.1:18100",
        "Origin": "http://127.0.0.1:18100",
        "Authorization": f"Bearer {token}",
    }

    monkeypatch.setattr(
        capability_proxy,
        "get_local_mcp_tool_executor",
        lambda: (lambda sid, tname, args: {"ok": True, "sid": sid, "tool": tname}),
    )

    try:
        with TestClient(wrapped, base_url="http://127.0.0.1:18100") as client:
            # Default peer: SSE stream starts a paired-tier turn, not owner.
            resp = client.post(
                "/api/mesh/messages/stream",
                json={"session_id": "s-http-sse", "content": "hello sse"},
                headers=headers,
            )
            assert resp.status_code == 200, resp.text
            assert len(started_turns) == 1
            assert started_turns[0].authority_tier == "paired"
            assert authority.restricted_mesh_peer_authority() is None

            # Default peer: MCP tool execution over mesh requires remote_exec.
            denied = client.post(
                "/api/mesh/mcp/tools/call",
                json={"server_id": "local", "tool_name": "exec", "arguments": {}},
                headers=headers,
            )
            assert denied.status_code == 403
            assert OWNER_AUTHORITY_PERMISSION in denied.json()["error"]

            # Granting remote_exec allows MCP tool call over mesh.
            paired(store, OWNER_AUTHORITY_PERMISSION, inbound_token=token)
            allowed = client.post(
                "/api/mesh/mcp/tools/call",
                json={"server_id": "local", "tool_name": "exec", "arguments": {}},
                headers=headers,
            )
            assert allowed.status_code == 200, allowed.text
            assert allowed.json()["ok"] is True
    finally:
        auth_state.close()
