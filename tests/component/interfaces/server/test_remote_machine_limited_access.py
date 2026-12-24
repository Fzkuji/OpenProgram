"""Requests and connections with less than the owner's access, and another computer's conversations.

Another computer's Worker takes what this Worker forwards as its owner's. The
requests go through the application itself (``create_app``), so its middleware
runs in its own order; only the call that leaves this computer is replaced.
"""
from __future__ import annotations

import json
import os
import re
import time
from types import SimpleNamespace

import httpx
import pytest
from starlette.responses import JSONResponse

from openprogram.interfaces.server import rbac
from openprogram.interfaces.server.owner_auth import OwnerAuthState
from openprogram.interfaces.server.remote_machines import forward, http_proxy, links, mesh_bridge

REMOTE, UNKNOWN = "s-remote", "s-nowhere"


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def worker(tmp_path, monkeypatch):
    """The application of this computer, one conversation of another one, and what is sent there."""
    cfg = tmp_path / "config.json"
    cfg.write_text("{}", encoding="utf-8")
    os.chmod(cfg, 0o600)
    monkeypatch.setattr("openprogram.state.paths.get_config_path", lambda: cfg)
    monkeypatch.setattr("openprogram.state.user.config.get_config_path", lambda: cfg)
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path / "state")
    monkeypatch.setattr(links, "_projects_changed", lambda: None)
    rbac.reset_api_key_store()

    from openprogram.interfaces.server.server import create_app

    auth = OwnerAuthState.from_raw_token(
        bytes(range(32)), owner_principal_id="owner/install/0123456789abcdef",
        bind_host="127.0.0.1", port=18100, allowed_origins=())
    app = create_app(owner_auth=auth)
    there: list[SimpleNamespace] = []

    async def sent(**request):
        there.append(SimpleNamespace(**request))
        return JSONResponse({"proxied": True})

    monkeypatch.setattr(http_proxy, "forward_http_request", sent)
    links._store("studio", "sessions", [{"id": REMOTE, "title": "Remote"}])
    links.claim_execution("exec-remote", "studio")
    links.claim_command("cmd-remote", "studio")
    yield SimpleNamespace(app=app, auth=auth, there=there)
    links._forget("studio")
    links._forget("attic")
    links._seen_owner.clear()
    links._ambiguous_ids.clear()
    rbac.reset_api_key_store()


def key(*scopes: str, workspace: str = "team", role: str = "member") -> dict[str, str]:
    """The header of a new API key."""
    token, _ = rbac.get_api_key_store().issue_key("ci", workspace_id=workspace, role=role, scopes=scopes)
    return {"Authorization": f"Bearer {token}"}


def client(worker) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=worker.app), base_url="http://127.0.0.1:18100")


def answer(execution_id: str = "exec-remote") -> dict:
    return {
        "type": "execution.command", "action": "execution.wait.answer", "command_id": "answer-1",
        "execution_id": execution_id, "expected_version": 3,
        "payload": {"wait_id": "wait-1", "generation": 0, "answer": "Yes"},
    }


#: One request for every way the middleware finds the computer a request is for.
WAYS = {
    "path-session": ("GET", f"/api/sessions/{REMOTE}", {}),
    "path-session-part": ("GET", f"/api/session/{REMOTE}/processes", {}),
    "path-project": ("GET", "/api/projects/@studio/p1/team", {}),
    "path-project-encoded": ("GET", "/api/projects/%40studio%2Fp1/team", {}),
    "path-execution": ("GET", "/api/execution/exec-remote", {}),
    "path-command": ("POST", "/api/execution/command/cmd-remote/withdraw", {}),
    "query-session": ("GET", "/api/questions", {"params": {"session_id": REMOTE}}),
    "query-conversation": ("POST", "/api/execution/steer", {"params": {"conversation_session_id": REMOTE}}),
    "query-project": ("GET", "/api/documents/stat", {"params": {"project_id": "@studio/p1", "path": "a.txt"}}),
    "header-session": ("GET", "/api/executions", {"headers": {"X-OpenProgram-Session-Id": REMOTE}}),
    "body-session": ("POST", "/api/chat/edit", {"json": {"session_id": REMOTE, "text": "x"}}),
    "body-conversation": ("POST", "/api/execution/steer", {"json": {"conversation_session_id": REMOTE}}),
    "body-project": ("POST", "/api/chat/branch", {"json": {"project_id": "@studio/p1", "session_id": "s-new"}}),
    "body-execution": ("POST", "/api/execution/wait/answer", {"json": answer()}),
    "body-command": ("POST", "/api/execution/steer", {"json": {"command_id": "cmd-remote"}}),
    "event-stream": ("GET", "/api/execution/exec-remote/events", {}),
    "file": ("GET", "/files/raw", {"params": {"session_id": REMOTE, "path": "/tmp/a.txt"}}),
    "document-write": ("PUT", "/api/documents/content",
                       {"params": {"session_id": REMOTE, "path": "a.txt"}, "content": b"bytes"}),
    "upload": ("POST", "/api/files/upload",
               {"params": {"session_id": REMOTE}, "files": {"file": ("a.txt", b"bytes", "text/plain")}}),
}


def with_headers(options: dict, headers: dict[str, str]) -> dict:
    return {**options, "headers": {**options.get("headers", {}), **headers}}


def unknown(value):
    """The same request for a conversation, a project or an execution no computer has."""
    if isinstance(value, dict):
        return {key: unknown(item) for key, item in value.items()}
    if not isinstance(value, str):
        return value
    for there, nowhere in ((REMOTE, UNKNOWN), ("exec-remote", "exec-nowhere"), ("cmd-remote", "cmd-nowhere"),
                           ("studio", "nobody")):
        value = value.replace(there, nowhere)
    return value


async def ask(http: httpx.AsyncClient, method: str, path: str, options: dict) -> tuple[int, str]:
    response = await http.request(method, path, **options)
    return response.status_code, re.sub(r'"now":[0-9.]+', '"now":0', unknown(response.text))


# ---- requests -------------------------------------------------------------------


@pytest.mark.anyio
async def test_a_key_of_one_workspace_answers_no_question_of_another_computer(worker):
    async with client(worker) as http:
        response = await http.post("/api/execution/wait/answer", json=answer(), headers=key("executions:write"))
    assert worker.there == []
    # An execution command is refused in its own words, on this computer's executions too.
    assert response.status_code == 409
    assert response.json()["command"]["rejection_code"] == "unauthorized"


@pytest.mark.anyio
@pytest.mark.parametrize("path", ["/api/sessions/{}/work", "/api/sessions/{}/export"])
async def test_a_key_of_one_workspace_is_refused_as_at_a_conversation_of_this_computer(worker, path):
    from openprogram.runtime.context.session_database import default_db

    default_db().create_session("s-here", "main", title="Here")
    # ``executions:write`` alone fails at the scope, ``chat:read`` at the workspace.
    for scopes in (("executions:write",), ("chat:read", "executions:read")):
        headers = key(*scopes)
        async with client(worker) as http:
            here = await http.get(path.format("s-here"), headers=headers)
            remote = await http.get(path.format(REMOTE), headers=headers)
        assert worker.there == []
        assert (remote.status_code, remote.content) == (here.status_code, here.content)
        assert (remote.status_code, remote.json()) == (403, {"error": "forbidden"})


KEYS = {
    "one-scope": {"scopes": ("executions:write",)},
    "member-of-the-default-workspace": {"scopes": (), "workspace": "default"},
    "every-scope-one-workspace": {"scopes": ("*",), "role": "owner"},
    "every-scope-default-workspace": {"scopes": ("*",), "workspace": "default", "role": "owner"},
}


@pytest.mark.anyio
@pytest.mark.parametrize("name", KEYS)
async def test_no_key_reaches_or_detects_another_computer(worker, name):
    """However the other computer is named, the answer is the one for something that exists nowhere."""
    from openprogram.runtime.context.session_database import default_db

    options = dict(KEYS[name])
    headers = key(*options.pop("scopes"), **options)
    async with client(worker) as http:
        for way, (method, path, request) in WAYS.items():
            request = with_headers(request, headers)
            named = await ask(http, method, path, request)
            assert worker.there == [], way
            assert named == await ask(http, method, unknown(path), unknown(request)), way
    assert default_db().get_session_meta(REMOTE) is None
    # Nor does such a request change where the owner's own requests go.
    assert links.owner_of("s-new") is None
    assert links.execution_owner("exec-named") is None


@pytest.mark.anyio
async def test_a_key_does_not_say_where_an_execution_is(worker):
    async with client(worker) as http:
        await http.post("/api/execution/steer", headers=key("*", role="owner"),
                        json={"session_id": REMOTE, "execution_id": "exec-named", "command_id": "cmd-named"})
    assert links.execution_owner("exec-named") is None
    assert links.command_owner("cmd-named") is None


@pytest.mark.anyio
async def test_a_key_learns_nothing_of_an_id_on_two_computers_or_on_a_mesh_peer(worker, monkeypatch):
    links._store("attic", "sessions", [{"id": REMOTE, "title": "Remote"}])
    assert links.ambiguous(REMOTE)
    monkeypatch.setattr(mesh_bridge, "mesh_owner_of", lambda sid: "peer" if sid == "s-mesh" else None)
    headers = key(workspace="default")
    async with client(worker) as http:
        nowhere = await ask(http, "GET", f"/api/sessions/{UNKNOWN}/work", {"headers": headers})
        for sid in (REMOTE, "s-mesh"):
            found = await ask(http, "GET", f"/api/sessions/{sid}/work", {"headers": headers})
            assert (found[0], found[1].replace("s-mesh", UNKNOWN)) == nowhere
        assert worker.there == []
        owner = {"Authorization": f"Bearer {worker.auth.token}"}
        await http.get("/api/sessions/s-mesh/work", headers=owner)
        assert worker.there[-1].machine_id == "peer"


@pytest.mark.anyio
@pytest.mark.parametrize("method, path, params", [
    ("POST", "/api/approvals/callback/token", {}),
    ("POST", "/api/forge/webhooks/github", {}),
    ("GET", "/api/sandboxes/sb1/preview/80", {"preview_token": "x"}),
])
async def test_a_request_without_a_sign_in_reaches_no_other_computer(worker, method, path, params):
    """These paths take a request without a sign-in; the conversation it names does not send it on as the owner's."""
    async with client(worker) as http:
        for options in ({"params": params, "headers": {"X-OpenProgram-Session-Id": REMOTE}},
                        {"params": {**params, "session_id": REMOTE}}):
            await http.request(method, path, **options)
    assert worker.there == []


#: What the mesh routes read of, and send to, a conversation of any computer.
MESH_ROUTES = [
    ("GET", "/api/mesh/sessions", {}),
    ("GET", "/api/mesh/sessions/{}/messages", {}),
    ("GET", "/api/mesh/sessions/{}/stream", {}),
    ("GET", "/api/mesh/sessions/{}/stream/catchup", {}),
    ("GET", "/api/mesh/events", {"params": {"once": "true"}}),
    ("POST", "/api/mesh/search", {"json": {"query": "words"}}),
    ("POST", "/api/mesh/search/federated", {"json": {"query": "words"}}),
    ("POST", "/api/mesh/messages", {"json": {"session_id": "s-mesh", "content": "hello"}}),
    ("POST", "/api/mesh/messages/stream", {"params": {"mode": "json"},
                                           "json": {"session_id": "s-mesh", "content": "hello"}}),
]


@pytest.mark.anyio
async def test_the_mesh_routes_open_no_conversation_to_a_key(worker, monkeypatch):
    """They send with this node's own credential, and a mesh scope names no workspace."""
    from openprogram.operations.mesh.coordinator import MeshCoordinator
    from openprogram.state import mesh_state

    mesh_state.reset_mesh_state_store()
    store = mesh_state.get_mesh_state_store()
    peer_token = "opm1.peerother." + "d" * 32
    store.upsert_peer(node_id="peer", mesh_id="default", display_name="Peer", routes=["https://peer.example"],
                      inbound_token=peer_token, permissions=["read_projects", "send_messages"])
    store.upsert_sessions("peer", [{"session_id": "s-mesh", "title": "Remote", "updated_at": time.time()}])
    store.record_message("m-1", session_id="s-mesh", owner_node_id="peer", origin_node_id="peer",
                         role="user", content="words", status="delivered")
    sent: list[str] = []

    async def post(_self, _peer, path, _body, **_options):
        sent.append(path)

    monkeypatch.setattr(MeshCoordinator, "_post_to_peer_or_relay", post)
    keys = [key(role="viewer"), key(role="admin"), key(role="admin", workspace="default"), key("*", role="owner")]
    async with client(worker) as http:
        for method, path, request in MESH_ROUTES:
            for headers in keys:
                for sid in ("s-mesh", UNKNOWN):
                    response = await http.request(method, path.format(sid), **with_headers(request, headers))
                    assert (response.status_code, response.json()) == (403, {"error": "forbidden"}), path
        assert sent == []
        messages = "/api/mesh/sessions/s-mesh/messages"
        for who in ({"Authorization": f"Bearer {peer_token}"}, sign_in(worker, "owner-token"),
                    sign_in(worker, "app-page"), sign_in(worker, "phone-app")):
            response = await http.get(messages, headers=who)
            assert [item["content"] for item in response.json()["messages"]] == ["words"]
        owner = sign_in(worker, "owner-token")
        for method, path, request in MESH_ROUTES:
            response = await http.request(method, path.format("s-mesh"), **with_headers(request, owner))
            assert response.status_code != 403, path
    assert "/api/mesh/messages" in sent and "/api/mesh/search/federated" in sent


@pytest.mark.anyio
async def test_a_key_revoked_while_it_is_used_is_refused_at_the_next_request(worker):
    token, record = rbac.get_api_key_store().issue_key("ci", workspace_id="default", role="member")
    async with client(worker) as http:
        for expected in (404, 401):
            response = await http.get(
                f"/api/sessions/{REMOTE}/branches/none", headers={"Authorization": f"Bearer {token}"})
            assert response.status_code == expected
            rbac.get_api_key_store().revoke_key(record.key_id)
    assert worker.there == []


# ---- the order, and who is let through ------------------------------------------


@pytest.mark.anyio
async def test_the_sign_in_comes_first_then_the_other_computer_then_the_route(worker):
    order = [entry.cls.__name__ for entry in worker.app.user_middleware]
    assert order.index("OwnerAuthMiddleware") < order.index("RemoteMachineHttpProxyMiddleware")
    async with client(worker) as http:
        assert (await http.get(f"/api/sessions/{REMOTE}/work")).status_code == 401
        assert (await http.get(f"/api/sessions/{REMOTE}/work",
                               headers={"Authorization": "Bearer opk_00000000_x"})).status_code == 401
        assert worker.there == []
        # The route itself has nothing of this conversation: the answer is the other computer's.
        response = await http.get(
            f"/api/sessions/{REMOTE}/work", headers={"Authorization": f"Bearer {worker.auth.token}"})
        assert response.json() == {"proxied": True}


def sign_in(worker, who: str) -> dict[str, str]:
    """The headers the owner's token, the desktop App's page, a paired phone and a paired computer send."""
    origin = {"Origin": "http://127.0.0.1:18100"}
    if who == "owner-token":
        return {"Authorization": f"Bearer {worker.auth.token}"}
    if who == "app-page":
        return {"Cookie": f"{worker.auth.cookie_name}={worker.auth.cookie_value}", **origin}
    code, _ = worker.auth.devices.create_pairing("Phone")
    _device, token = worker.auth.devices.redeem(code)
    if who == "phone-page":
        return {"Cookie": f"{worker.auth.device_cookie_name}={token}", **origin}
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.anyio
@pytest.mark.parametrize("who", ["owner-token", "app-page", "phone-page", "phone-app"])
async def test_the_owner_reaches_the_other_computer_in_every_way(worker, who):
    headers = sign_in(worker, who)
    async with client(worker) as http:
        for way, (method, path, request) in WAYS.items():
            worker.there.clear()
            response = await http.request(method, path, **with_headers(request, headers))
            assert response.json() == {"proxied": True}, way
            [sent] = worker.there
            assert (sent.machine_id, sent.method) == ("studio", method), way
            assert sent.path == re.sub("/(@studio|%40studio%2F)", "/", path).replace("//", "/"), way
            if "content" in request:
                assert sent.body == request["content"]
            elif way == "upload":
                assert b"bytes" in sent.body
            elif way == "body-project":
                assert json.loads(sent.body)["project_id"] == "p1"
            elif "json" in request:
                assert json.loads(sent.body) == request["json"]


@pytest.mark.anyio
async def test_a_request_of_a_paired_computer_is_answered_here(worker):
    """What another Worker forwarded, with its device credential and the hop header, goes no further."""
    from openprogram.runtime.context.session_database import default_db

    default_db().create_session("s-here", "main", title="Here")
    headers = {**sign_in(worker, "computer"), http_proxy.REMOTE_HOP_HEADER: "1"}
    async with client(worker) as http:
        response = await http.get("/api/sessions/s-here/work", headers=headers)
        assert response.status_code == 200
        await http.get(f"/api/sessions/{REMOTE}/work", headers=headers)
    assert worker.there == []


# ---- connections ----------------------------------------------------------------


class _Page:
    """A connection of the application, with the sign-in the middleware recorded for it."""

    def __init__(self, authority: dict):
        self.scope = {"type": "websocket", "state": {"authority": authority}}
        self.sent: list[dict] = []

    async def send_text(self, text: str):
        self.sent.append(json.loads(text))


@pytest.fixture
def sent_there(worker, monkeypatch) -> list[dict]:
    from openprogram.host import machines

    monkeypatch.setattr(machines, "_remove_instances_later", lambda _machine_id: None)
    machines.save_machine({"name": "Studio", "connection": {
        "kind": "openprogram", "url": "https://studio.example.ts.net", "routes": [],
        "token": "opd1.0123456789abcdef.secret", "device_id": "0123456789abcdef"}})
    frames: list[dict] = []

    async def send(_self, text):
        frames.append(json.loads(text))
        return forward.SENT

    monkeypatch.setattr(forward.Upstream, "send", send)
    return frames


def key_page(*scopes: str, workspace: str = "default", role: str = "member") -> _Page:
    token = key(*scopes, workspace=workspace, role=role)["Authorization"].removeprefix("Bearer ")
    return _Page(rbac.get_api_key_store().authenticate(token))


async def run(page: _Page, cmd: dict) -> list[dict]:
    from openprogram.interfaces.server.server_runtime.websocket_dispatch import _run_command

    page.sent.clear()
    await _run_command(page, cmd)
    return json.loads(unknown(json.dumps(page.sent)))


def test_the_socket_carries_the_sign_in_to_the_check(worker, sent_there):
    """Over ``/ws`` itself: a key's frame stays here, the owner's and a phone's go to the other computer."""
    from fastapi.testclient import TestClient

    def wait_for(socket, kind: str) -> dict:
        for _ in range(40):
            frame = json.loads(socket.receive_text())
            if frame.get("type") == kind:
                return frame
            if frame.get("type") == "pong":
                break
        raise AssertionError(f"no {kind}")

    load = {"action": "load_session", "session_id": REMOTE}
    app = TestClient(worker.app, headers={"Host": "127.0.0.1:18100"})
    with app.websocket_connect("/ws", headers=key(workspace="default")) as socket:
        # The ``pong`` comes after the answer to the send before it, so a send that
        # went to the other computer fails here instead of waiting for an answer.
        socket.send_text(json.dumps({"action": "chat", "session_id": REMOTE, "text": "hello"}))
        socket.send_text("ping")
        assert wait_for(socket, "error")["detail"] == "forbidden: cross-tenant session"
        assert wait_for(socket, "pong")
        socket.send_text(json.dumps(load))
        assert wait_for(socket, "operation_error")["data"]["code"] == "session_not_found"
    assert sent_there == []
    for who in ("owner-token", "phone-app"):
        sent_there.clear()
        with app.websocket_connect("/ws", headers=sign_in(worker, who)) as socket:
            socket.send_text(json.dumps(load))
            deadline = time.monotonic() + 10
            while not sent_there and time.monotonic() < deadline:
                time.sleep(0.02)
        assert sent_there == [load], who


@pytest.mark.anyio
@pytest.mark.parametrize("role, scopes", [("member", ()), ("owner", ("*",))])
async def test_a_connection_of_a_key_reads_no_conversation_of_another_computer(worker, sent_there, role, scopes):
    page = key_page(*scopes, role=role)
    load = {"action": "load_session", "session_id": REMOTE}
    remote = await run(page, load)
    assert sent_there == []
    assert remote == await run(page, unknown(load))
    assert remote[-1]["data"]["code"] == "session_not_found"


@pytest.mark.anyio
@pytest.mark.parametrize("cmd", [
    {"action": "chat", "session_id": REMOTE, "text": "hello"},
    {"action": "batch_update_sessions", "session_ids": ["s-here", REMOTE], "archived": True},
    {"action": "attach_branch", "session_id": "s-here", "source_session_id": REMOTE},
], ids=["send", "several", "source"])
async def test_a_connection_of_a_key_writes_to_no_conversation_of_another_computer(worker, sent_there, cmd):
    """Refused as a write to another workspace's conversation is; none is started here under its id."""
    from openprogram.runtime.context.session_database import default_db

    default_db().create_session("s-here", "main", title="Here")
    page = key_page()
    refused = await run(page, cmd)
    assert sent_there == []
    assert refused == [{"type": "error", "error": "forbidden", "action": cmd["action"],
                        "detail": "forbidden: cross-tenant session"}]
    assert default_db().get_session_meta(REMOTE) is None
    assert not default_db().get_session("s-here").get("archived")
    # The same words as for a conversation of this computer in another workspace.
    other = key_page(workspace="team")
    assert (await run(other, {"action": "chat", "session_id": "s-here", "text": "hello"}))[0]["detail"] == (
        refused[0]["detail"])


@pytest.mark.anyio
async def test_a_connection_without_a_workspace_writes_to_no_project_of_another_computer(worker, sent_there):
    page = _Page({"speaker_kind": "oidc", "principal_id": "oidc/one", "authority_tier": "paired",
                  "role": "member", "scopes": ["chat:write"]})
    refused = await run(page, {"action": "chat", "project_id": "@studio/p1", "text": "hello"})
    assert sent_there == []
    assert refused == [{"type": "error", "error": "forbidden", "action": "chat",
                        "detail": "forbidden: cross-tenant project"}]


@pytest.mark.anyio
async def test_the_owners_connection_reaches_the_other_computer(worker, sent_there):
    page = _Page(worker.auth.authority)
    commands = [
        {"action": "load_session", "session_id": REMOTE},
        {"action": "chat", "session_id": REMOTE, "text": "hello"},
        {"action": "execution.wait.answer", "execution_id": "exec-remote"},
        {"action": "batch_update_sessions", "session_ids": [REMOTE], "archived": True},
    ]
    for cmd in commands:
        await run(page, cmd)
    assert sent_there == commands
    await run(page, {"action": "chat", "project_id": "@studio/p1", "text": "hello"})
    assert sent_there[-1]["project_id"] == "p1"


@pytest.mark.anyio
async def test_a_mesh_peer_does_not_reach_a_third_computer(worker, sent_there):
    """A peer's batch runs the handler itself, which sends the parts of other computers on."""
    from openprogram.runtime.context.session_database import default_db

    default_db().create_session("s-here", "main", title="Here")
    frames = await mesh_bridge.dispatch_local_ws_action_for_mesh(
        "node-peer", "batch_update_sessions",
        {"action": "batch_update_sessions", "session_ids": ["s-here", REMOTE], "archived": True},
        ("read_projects", "send_messages"))
    assert sent_there == []
    assert frames[-1]["data"]["session_ids"] == ["s-here"]


# ---- operating this computer ----------------------------------------------------


@pytest.mark.anyio
async def test_only_the_owner_and_paired_devices_operate_this_computer(worker, monkeypatch):
    from openprogram.programs.tools.computer_use.computer_use.providers import paired

    ran: list[str] = []
    monkeypatch.setattr(paired, "allowed", lambda: True)
    monkeypatch.setattr(paired, "serve", lambda _body, device: ran.append(device))
    monkeypatch.setattr(paired, "encoded", lambda _result: {"text": "ran here"})
    call = {"type": "screen", "action": "screenshot"}
    async with client(worker) as http:
        refused = await http.post("/api/computer-use/call", json=call, headers=key("*", role="owner"))
        assert (refused.status_code, refused.json(), ran) == (403, {"error": "forbidden"}, [])
        for who in ("owner-token", "computer"):
            assert (await http.post("/api/computer-use/call", json=call,
                                    headers=sign_in(worker, who))).status_code == 200
    assert len(ran) == 2 and ran[0] == "" and ran[1]
