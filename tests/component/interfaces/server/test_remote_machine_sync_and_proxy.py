"""Tests for remote machine sync safety, HTTP execution proxying, and mixed batch/search."""
from __future__ import annotations

import asyncio
import json
import os
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from openprogram.host import machines
from openprogram.host.machines import peer
from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState
from openprogram.interfaces.server.remote_machines import forward, links
from openprogram.interfaces.server.remote_machines.http_proxy import (
    RemoteMachineHttpProxyMiddleware,
    resolve_remote_http_target,
)


@pytest.fixture
def clean_remote_state(tmp_path, monkeypatch):
    cfg = tmp_path / "config.json"
    cfg.write_text("{}", encoding="utf-8")
    os.chmod(cfg, 0o600)
    monkeypatch.setattr("openprogram.state.paths.get_config_path", lambda: cfg)
    monkeypatch.setattr("openprogram.state.user.config.get_config_path", lambda: cfg)
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path / "state")
    monkeypatch.setattr(machines, "_remove_instances_later", lambda _machine_id: None)
    monkeypatch.setattr(links, "_projects_changed", lambda: None)
    yield
    for machine_id in list(links._sessions) + list(links._projects):
        links._sessions.pop(machine_id, None)
        links._projects.pop(machine_id, None)
    links._owner.clear()
    links._execution_owner.clear()
    links._command_owner.clear()
    links._route.clear()


class _FakeSocket:
    def __init__(self, frames: list[dict]):
        self._frames = [json.dumps(f) for f in frames]
        self.sent: list[dict] = []

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self._frames:
            raise StopAsyncIteration
        return self._frames.pop(0)

    async def send(self, text: str):
        self.sent.append(json.loads(text))


class _FakeWs:
    def __init__(self):
        self.sent: list[dict] = []

    async def send_text(self, text: str):
        self.sent.append(json.loads(text))


def test_partial_broadcast_sessions_list_triggers_reask_without_truncating(clean_remote_state, monkeypatch):
    monkeypatch.setattr(
        links,
        "_machine",
        lambda _mid: type("M", (), {"id": "studio", "enabled": True})(),
    )
    monkeypatch.setattr(links, "_note", lambda *_a, **_k: None)

    sock = _FakeSocket([
        {"type": "worker_capabilities", "server": {"capabilities": ["remote_machine"]}},
        {"type": "sessions_list", "data": [
            {"id": "r1", "title": "Full 1", "archived": False},
            {"id": "r2", "title": "Full 2", "archived": True},
            {"id": "r-echo", "title": "Echoed", "machine_id": "other"},
        ]},
        # Partial page-1 broadcast must NOT replace full snapshot
        {"type": "sessions_list", "data": [{"id": "r1", "title": "Partial"}], "broadcast": True, "has_more": True, "include_archived": False},
    ])

    asyncio.run(links._session("studio", sock))
    rows = links.remote_session_rows(set())
    assert [r["id"] for r in rows] == ["r1", "r2"]
    assert links.owner_of("r2") == "studio"
    assert links.owner_of("r-echo") is None


def test_after_the_first_list_only_changes_are_asked_for_and_taken(clean_remote_state, monkeypatch):
    monkeypatch.setattr(links, "_machine", lambda _mid: None)
    monkeypatch.setattr(links, "REFRESH_DELAY_SECONDS", 0)
    held: list[dict] = []

    class Socket(_FakeSocket):
        async def __anext__(self):
            for _ in range(5 if '"at_once"' not in "".join(self._frames[:1]) else 0):
                await asyncio.sleep(0)      # what a frame started is sent before the next one
            held.append({row["id"]: row for row in links.remote_session_rows(set())})
            return await super().__anext__()

    kept = {"type": "sessions_list", "include_archived": True, "local_only": True}
    sock = Socket([
        {"type": "worker_capabilities", "server": {"capabilities": ["remote_machine"]}},
        {**kept, "data": [{"id": sid, "project": "Home", "project_id": "home", "updated_at": 5} for sid in ("a", "b", "c")],
         "stamp": "1:10"},
        {"type": "projects_list", "data": {"projects": [{"id": "home", "name": "Home"}], "digest": "d1"}},
        {"type": "app_activity", "data": {"session_id": "a", "activity": {"tool": "Bash"}}},
        {"type": "app_activity", "data": {"session_id": "in-no-list", "activity": {"tool": "Bash"}}},
        {"type": "running_task", "data": {"session_id": "a"}},
        {"type": "projects_changed", "data": {}},
        {**kept, "data": [{"id": "b", "project": "Home", "project_id": "home", "updated_at": 9}], "changes": True,
         "removed": ["c"], "stamp": "1:20"},
        {"type": "projects_list", "data": {"unchanged": True, "digest": "d1"}},
        {"type": "session_updated", "data": {"id": "a", "project": "Home", "project_id": "home", "status": "running",
                                             "updated_at": None, "last": None}},
        {**kept, "data": [{"id": "a"}], "broadcast": True, "include_archived": False},
        {**kept, "data": [], "changes": True, "removed": [], "stamp": "1:25", "at_once": True},
    ])
    asyncio.run(links._session("studio", sock))

    asked = [cmd for cmd in sock.sent if cmd["action"] == "list_sessions"]
    assert [cmd["since"] for cmd in asked] == ["", "1:10", "1:20", ""], (
        "nothing for an activity; all of it after many changes, also when an earlier question is answered meanwhile")
    assert [cmd["known"] for cmd in sock.sent if cmd["action"] == "list_projects"][:2] == ["", "d1"]
    assert held[4]["a"]["app_activity"] == {"tool": "Bash"}
    assert set(held[-1]) == {"a", "b"} and held[-1]["b"]["updated_at"] == 9
    assert (held[-1]["a"]["status"], held[-1]["a"]["updated_at"]) == ("running", 5), "a list made now still has its time"
    project = links.remote_projects(set())[0]
    assert sorted(project["session_ids"]) == ["a", "b"] and project["session_count"] == 2 and project["updated_at"] == 9


def test_a_page_goes_to_the_address_of_the_open_connection_without_another_proof(clean_remote_state, monkeypatch):
    from openprogram.host.machines import proof

    token, here, elsewhere = "opd1." + "a" * 16 + "." + "b" * 43, "https://studio.example", "http://192.168.1.20:18100"
    asked: list[str] = []
    now = 1000.0
    monkeypatch.setattr(proof.time, "monotonic", lambda: now)
    monkeypatch.setattr(proof, "_recent", {(here, "a" * 16): now})
    monkeypatch.setattr(proof, "_machine_of", lambda _row: type("M", (), {"proves": True})())
    monkeypatch.setattr(proof, "admits", lambda route, *_a, **_k: asked.append(route) or True)
    now += proof.RECENT_SECONDS + 1
    proof.heard(here, token)
    assert links._admitted_via(here, token, 5.0, None, {}, True)[0] and asked == []
    assert links._admitted_via(elsewhere, token, 5.0, None, {}, True)[0] and asked == [elsewhere]
    assert links._admitted_via(here, token, 5.0, None, {})[0] and asked == [elsewhere, here], "its own connection always asks"


def test_complete_lists_keep_the_senders_order_and_notify_only_changed_conversations(clean_remote_state, monkeypatch):
    notifications = []
    monkeypatch.setattr(links.changes, "signal", lambda topic, *ids: notifications.append((topic, ids)))
    first = [{"id": f"ordered-{i}", "title": str(i)} for i in range(12)]
    links._store("studio", "sessions", first)
    assert [row["id"] for row in links.remote_session_rows(set())] == [row["id"] for row in first]
    notifications.clear()
    links._store("studio", "sessions", list(reversed(first)))
    assert [row["id"] for row in links.remote_session_rows(set())] == [row["id"] for row in reversed(first)]
    assert not notifications

    latest = [{"id": "ordered-new"}, {**first[3], "title": "Renamed"}, *first[4:], first[1], first[2]]
    links._store("studio", "sessions", latest)
    shown = links.remote_session_rows(set())
    assert [row["id"] for row in shown] == [row["id"] for row in latest]
    assert shown[1]["title"] == "Renamed"
    assert links.owner_of("ordered-0") is None
    assert links.owner_of("ordered-new") == "studio"
    assert len(notifications) == 1
    topic, changed = notifications[0]
    assert topic == links.ROWS_TOPIC and set(changed) == {"ordered-new", "ordered-3", "ordered-0"}


@pytest.mark.parametrize("capabilities, told", [(["remote_machine", "my_devices"], 1), (["remote_machine"], 0)])
def test_this_computer_says_which_one_it_is_only_to_a_worker_that_asks(
        clean_remote_state, monkeypatch, capabilities, told):
    monkeypatch.setattr(links, "_machine", lambda _mid: None)
    monkeypatch.setattr("openprogram.interfaces.server.handshake.host_identity", lambda: {
        "id": "0" * 32, "machine": "1" * 32, "name": "Mac (Dev)", "system": "macos", "profile": "dev"})
    # A Worker may say its capabilities again; this computer says it once.
    sock = _FakeSocket(2 * [{"type": "worker_capabilities", "server": {"capabilities": capabilities}}])
    asyncio.run(links._session("studio", sock))
    said = [json.loads(frame) if isinstance(frame, str) else frame for frame in sock.sent]
    assert [frame["me"] for frame in said if frame["action"] == "my_devices"] == told * [{
        "id": "0" * 32, "kind": "computer", "machine": "1" * 32, "name": "Mac (Dev)", "system": "macos",
        "profile": "dev"}]


@pytest.mark.parametrize("capabilities", [["remote_machine", "my_devices"], ["remote_machine", "my_devices", "device_keys"]])
def test_this_computer_shows_its_key_only_to_a_worker_that_proves_its_own(clean_remote_state, monkeypatch, capabilities):
    """What the other computer sends after its proof goes to the exchange of my devices, until the connection ends."""
    from openprogram.interfaces.server import my_devices_exchange

    heard: list = []

    class Link:
        def close(self) -> None:
            heard.append("closed")

    class Exchange:
        def question(self, _row) -> dict:
            return {"key": "K", "nonce": "N"}

        def proved(self, machine_id, token, asked, said, say, route):
            heard.append((machine_id, asked, said["sig"]))
            return Link()

        def handle(self, link, data) -> None:
            heard.append(data)

    monkeypatch.setattr(links, "_machine", lambda _mid: None)
    monkeypatch.setattr(my_devices_exchange, "exchange", Exchange())
    sock = _FakeSocket([{"type": "worker_capabilities", "server": {"capabilities": capabilities}},
                        {"type": "my_devices", "data": {"me": {}, "key": "O", "nonce": "M", "sig": "S"}},
                        {"type": "my_devices", "data": {"card": {}}}])
    asyncio.run(links._session("studio", sock))
    [said] = [frame for frame in sock.sent if frame["action"] == "my_devices"]
    if "device_keys" in capabilities:
        assert set(said) == {"action", "me", "key", "nonce"}
        assert heard == [("studio", {"key": "K", "nonce": "N"}, "S"), {"card": {}}, "closed"]
    else:
        assert set(said) == {"action", "me"} and heard == []


def test_execution_and_command_resolution_and_forget(clean_remote_state):
    links._store("studio", "sessions", [{"id": "s-remote", "title": "Remote"}])
    links.claim_execution("exec-9", "studio")
    links.claim_command("cmd-9", "studio")

    assert resolve_remote_http_target("/api/execution/steer", [("conversation_session_id", "s-remote")])[:2] == (
        "studio", "/api/execution/steer"
    )
    assert resolve_remote_http_target("/api/execution/exec-9", [])[:2] == ("studio", "/api/execution/exec-9")
    assert resolve_remote_http_target("/api/execution/steer", [], body_json={"execution_id": "exec-9"})[:2] == (
        "studio", "/api/execution/steer"
    )
    assert resolve_remote_http_target("/api/execution/command/cmd-9/withdraw", [])[:2] == (
        "studio", "/api/execution/command/cmd-9/withdraw"
    )
    assert resolve_remote_http_target("/api/execution/steer", [], session_header="s-remote")[:2] == (
        "studio", "/api/execution/steer"
    )

    links._forget("studio")
    assert links.execution_owner("exec-9") is None
    assert links.command_owner("cmd-9") is None


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
async def test_http_proxy_forwards_execution_steer_by_body_or_query(clean_remote_state, monkeypatch):
    machines.save_machine({
        "name": "Studio",
        "connection": {
            "kind": "openprogram",
            "url": "https://studio.example.ts.net",
            "routes": [],
            "token": "opd1.0123456789abcdef.secret",
            "device_id": "0123456789abcdef",
        },
    })
    links._store("studio", "sessions", [{"id": "s-remote", "title": "Remote"}])
    links.claim_execution("exec-remote", "studio")

    auth_state = OwnerAuthState.from_raw_token(
        bytes(range(32)),
        owner_principal_id="owner/install/0123456789abcdef",
        bind_host="127.0.0.1",
        port=18100,
        allowed_origins=(),
    )
    app = FastAPI()

    @app.post("/api/execution/steer")
    async def local_steer(_request: Request):
        return JSONResponse({"local": True})

    app.add_middleware(RemoteMachineHttpProxyMiddleware)
    app.add_middleware(OwnerAuthMiddleware, auth_state=auth_state)

    proxied: list[dict] = []

    class _FakeAsyncClient:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def request(self, method, url, headers=None, content=b""):
            proxied.append({"method": method, "url": url, "body": json.loads(content.decode("utf-8") or "{}")})
            return httpx.Response(200, json={"command": {"command_id": "cmd-created", "status": "accepted"}})

    real_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", _FakeAsyncClient)
    monkeypatch.setattr(peer, "_trust_env", lambda _route: False)

    headers = {"Authorization": f"Bearer {auth_state.token}"}
    async with real_client(transport=httpx.ASGITransport(app=app), base_url="http://localhost:18100") as client:
        resp = await client.post(
            "/api/execution/steer",
            json={"execution_id": "exec-remote", "command_id": "cmd-created", "payload": {"message": "steer"}},
            headers=headers,
        )
        assert resp.status_code == 200
        assert proxied[-1]["url"] == "https://studio.example.ts.net/api/execution/steer"
        assert links.command_owner("cmd-created") == "studio"

        resp2 = await client.post("/api/execution/command/cmd-created/withdraw", headers=headers)
        assert resp2.status_code == 200
        assert proxied[-1]["url"] == "https://studio.example.ts.net/api/execution/command/cmd-created/withdraw"


def _answer(execution_id: str) -> dict:
    """An answer as the phone and the terminal client send it: it names only the execution."""
    return {
        "type": "execution.command", "action": "execution.wait.answer", "command_id": "answer-1",
        "execution_id": execution_id, "expected_version": 3,
        "payload": {"wait_id": "wait-1", "generation": 0, "answer": "Yes"},
    }


@pytest.mark.anyio
async def test_an_answer_over_the_socket_goes_to_the_computer_that_asked(clean_remote_state, monkeypatch):
    links._store("studio", "sessions", [{"id": "s-remote", "title": "Remote"}])
    page = _FakeWs()
    await forward.Upstream(page, "studio")._relay(json.dumps({
        "type": "question.asked", "data": {"id": "wait-1", "session_id": "s-remote", "execution_id": "exec-remote"}}))
    assert [frame["type"] for frame in page.sent] == ["question.asked"]

    assert forward.target(_answer("exec-remote")) == ("studio", _answer("exec-remote"))
    assert forward.target({"action": "execution.cancel", "execution_id": "exec-remote"})[0] == "studio"
    # One of this computer's own executions is answered here.
    assert forward.target(_answer("exec-here")) is None


@pytest.mark.anyio
@pytest.mark.parametrize("state, sent", [
    ({"authority": {"speaker_kind": "owner", "authority_tier": "owner"}}, True),
    ({"authority": {"speaker_kind": "api_key", "scopes": ["executions:write"], "workspace_id": "team"}}, False),
    ({"authority": {"speaker_kind": "owner", "authority_tier": "owner"}, "session_id": "s-other"}, False),
], ids=["owner", "api-key", "one-conversation"])
async def test_only_the_owner_reaches_a_remote_execution_by_its_id_alone(clean_remote_state, monkeypatch, state, sent):
    """The other computer takes what arrives as the owner's, and no conversation is named to check access against."""
    machines.save_machine({"name": "Studio", "connection": {
        "kind": "openprogram", "url": "https://studio.example.ts.net", "routes": [],
        "token": "opd1.0123456789abcdef.secret", "device_id": "0123456789abcdef"}})
    links.claim_execution("exec-remote", "studio")
    there: list[dict] = []

    async def send(_self, text):
        there.append(json.loads(text))
        return forward.SENT

    monkeypatch.setattr(forward.Upstream, "send", send)
    page = _FakeWs()
    page.scope = {"state": state}
    assert await forward.forward(page, _answer("exec-remote")) is sent
    assert there == ([_answer("exec-remote")] if sent else [])


@pytest.mark.anyio
async def test_an_execution_of_this_computer_is_answered_here_whatever_another_computer_names(
    clean_remote_state, monkeypatch,
):
    """A frame from another computer that names this computer's execution does not move its answers there."""
    from openprogram.runtime import execution

    async def send(_self, _text):
        raise AssertionError("sent to the other computer")

    monkeypatch.setattr(forward.Upstream, "send", send)
    monkeypatch.setattr(execution, "default_store", lambda: SimpleNamespace(
        get_execution=lambda execution_id: object() if execution_id == "exec-here" else None))
    links.claim_execution("exec-here", "studio")
    assert await forward.forward(_FakeWs(), _answer("exec-here")) is False


@pytest.mark.anyio
async def test_a_question_read_after_a_reconnect_can_be_answered(clean_remote_state, monkeypatch):
    """This Worker restarted and knows no execution there; the client reads the open questions first."""
    machines.save_machine({"name": "Studio", "connection": {
        "kind": "openprogram", "url": "https://studio.example.ts.net", "routes": [],
        "token": "opd1.0123456789abcdef.secret", "device_id": "0123456789abcdef"}})
    links._store("studio", "sessions", [{"id": "s-remote", "title": "Remote"}])
    auth_state = OwnerAuthState.from_raw_token(
        bytes(range(32)), owner_principal_id="owner/install/0123456789abcdef",
        bind_host="127.0.0.1", port=18100, allowed_origins=())
    app = FastAPI()
    app.add_middleware(RemoteMachineHttpProxyMiddleware)
    app.add_middleware(OwnerAuthMiddleware, auth_state=auth_state)
    there = FastAPI()

    @there.get("/api/questions")
    async def questions():
        return {"questions": [{"id": "wait-1", "session_id": "s-remote", "execution_id": "exec-remote"}]}

    @there.post("/api/execution/wait/answer")
    async def answered(request: Request):
        body = await request.json()
        return {"command": {"command_id": body["command_id"], "status": "applied"}}

    real_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **_kwargs: real_client(
        transport=httpx.ASGITransport(app=there), base_url="https://studio.example.ts.net"))
    monkeypatch.setattr(peer, "_trust_env", lambda _route: False)
    async with real_client(transport=httpx.ASGITransport(app=app), base_url="http://localhost:18100",
                           headers={"Authorization": f"Bearer {auth_state.token}"}) as client:
        listed = await client.get("/api/questions", params={"session_id": "s-remote"})
        assert listed.json()["questions"][0]["id"] == "wait-1"
        response = await client.post("/api/execution/wait/answer", json=_answer("exec-remote"))
    assert response.status_code == 200
    assert response.json()["command"]["status"] == "applied"
    assert forward.target(_answer("exec-remote"))[0] == "studio"


@pytest.mark.anyio
async def test_search_messages_includes_remote_titles_and_mixed_batch_partitions(clean_remote_state, tmp_path, monkeypatch):
    from openprogram.runtime.context.session_database import SessionDB
    from openprogram.interfaces.server.websocket_actions.session import batch, search

    db = SessionDB(tmp_path / "sessions.sqlite")
    db.create_session("s-local", "main", title="Local Alpha")
    db.update_session("s-local", updated_at=100.0)
    db.close()
    db = SessionDB(tmp_path / "sessions.sqlite")
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: db)
    monkeypatch.setattr("openprogram.interfaces.server.server._sessions_lock", __import__("threading").Lock())
    monkeypatch.setattr("openprogram.interfaces.server.server._sessions", {})
    monkeypatch.setattr("openprogram.interfaces.server.server._broadcast", lambda *_a, **_k: None)
    monkeypatch.setattr(batch, "_close_browser_tabs", lambda *_a, **_k: None)
    monkeypatch.setattr("openprogram.runtime.conversation.always_on.runtime.archive_changed", lambda *_a, **_k: None)
    monkeypatch.setattr("openprogram.runtime.harnesses.archive_sync.schedule_sync", lambda *_a, **_k: None)

    links._store("studio", "sessions", [{"id": "s-remote", "title": "Studio Alpha Beta", "updated_at": 200.0, "archived": False}])

    ws = _FakeWs()
    await search.handle_search_messages(ws, {"query": "Alpha", "include_titles": True, "request_id": "req-1"})
    hits = ws.sent[-1]["data"]["results"]
    assert {h["session_id"]: h.get("machine_id") for h in hits} == {"s-local": None, "s-remote": "studio"}

    forwarded_cmds: list[dict] = []

    async def _fake_forward(_ws, cmd: dict) -> bool:
        forwarded_cmds.append(cmd)
        return True

    monkeypatch.setattr(forward, "forward", _fake_forward)

    ws2 = _FakeWs()
    await batch.handle_batch_update_sessions(ws2, {
        "action": "batch_update_sessions",
        "session_ids": ["s-local", "s-remote"],
        "archived": True,
        "request_id": "req-2",
    })
    assert db.get_session("s-local")["archived"] == 1
    assert len(forwarded_cmds) == 1
    assert forwarded_cmds[0]["session_ids"] == ["s-remote"]
    assert "request_id" not in forwarded_cmds[0]
    assert set(ws2.sent[-1]["data"]["session_ids"]) == {"s-local", "s-remote"}


@pytest.mark.anyio
async def test_upstream_does_not_relay_peer_catalog_or_colliding_transcripts(clean_remote_state, monkeypatch):
    from unittest.mock import AsyncMock

    page = AsyncMock()
    upstream = forward.Upstream(page, "other-computer")
    monkeypatch.setattr(forward, "_is_local", lambda sid: sid == "localcopy")
    for kind, data in (
        ("session_updated", {"id": "localcopy", "title": "peer"}),
        ("sessions_batch_deleted", {"session_ids": ["localcopy"]}),
        ("session_loaded", {"id": "localcopy"}),
        ("session_history_page", {"id": "localcopy"}),
    ):
        await upstream._relay(json.dumps({"type": kind, "data": data}))
    page.send_text.assert_not_called()
    remote = json.dumps({"type": "session_loaded", "data": {"id": "remote-only"}})
    await upstream._relay(remote)
    page.send_text.assert_awaited_once_with(remote)


def test_merge_machine_entries_keeps_both_lists_until_the_next_snapshot(clean_remote_state, monkeypatch):
    monkeypatch.setattr(links, "_seen_owner", {})
    monkeypatch.setattr(links, "_ambiguous_ids", set())
    monkeypatch.setattr(links, "_earlier_ids", {})
    monkeypatch.setattr(machines, "merge_machines",
                        lambda *a, **kw: SimpleNamespace(id="studio", also=["alias"]))
    notified = []
    monkeypatch.setattr(links.changes, "signal", lambda topic, *ids: notified.extend(ids))
    links._store("studio", "projects", [
        {"id": "home", "is_default": True, "session_ids": ["here", "shared"]},
        {"id": "p", "session_ids": []},
    ])
    links._store("alias", "projects", [
        {"id": "home", "is_default": True, "session_ids": []},
        {"id": "p", "session_ids": ["legacy"]},
        {"id": "other-project", "session_ids": ["other", "shared"]},
    ])
    links._store("studio", "sessions", [{"id": "here"}, {"id": "shared", "title": "current"}])
    links._store("alias", "sessions", [
        {"id": "other", "project_id": "other-project"}, {"id": "legacy"}, {"id": "shared", "title": "earlier"},
    ])
    assert links.ambiguous("shared")
    notified.clear()
    links.merge("studio", "alias")
    rows = {row["id"]: row for row in links.remote_session_rows(set())}
    assert {sid: row["project_id"] for sid, row in rows.items()} == {
        "here": "@studio/home", "shared": "@studio/home", "other": "@studio/other-project", "legacy": "@studio/p",
    }
    assert {p["id"]: set(p["session_ids"]) for p in links.remote_projects(set())} == {
        "@studio/home": {"here", "shared"}, "@studio/other-project": {"other"}, "@studio/p": {"legacy"},
    }
    assert rows["shared"]["title"] == "current"
    assert links.owner_of("other") == "studio" and not links.ambiguous("shared")
    assert set(notified) == {"other", "shared", "legacy"}
    links._store("alias", "sessions", [{"id": "stale"}])
    links._store("studio", "sessions", [{"id": "here"}])
    assert [row["id"] for row in links.remote_session_rows(set())] == ["here"]


@pytest.mark.anyio
async def test_remote_machine_run_reads_credential_off_the_event_loop(clean_remote_state, monkeypatch):
    import threading

    loop_thread = threading.get_ident()
    cred_threads: list[int] = []
    entered = threading.Event()
    release = threading.Event()
    sibling_ran = False
    stop = asyncio.Event()
    wake = asyncio.Event()

    machine = SimpleNamespace(id="studio", enabled=True)
    monkeypatch.setattr(links, "_name_by_address", lambda _mid: None)
    monkeypatch.setattr(links, "_machine", lambda _mid: machine)
    monkeypatch.setattr(links, "_note", lambda *_a, **_k: None)

    def blocking_credential(_machine):
        cred_threads.append(threading.get_ident())
        entered.set()
        assert release.wait(2.0), "credential() blocked the event loop so the sibling task never ran"
        return ["https://studio.example.ts.net"], "opd1.token"

    async def fake_open_best_socket(_routes, _token, *, preferred=""):
        stop.set()
        raise RuntimeError("stop after first credential read")

    monkeypatch.setattr(peer, "credential", blocking_credential)
    monkeypatch.setattr(links, "open_best_socket", fake_open_best_socket)

    async def sibling():
        nonlocal sibling_ran
        while not entered.is_set():
            await asyncio.sleep(0.01)
        sibling_ran = True
        release.set()

    await asyncio.gather(links._run("studio", stop, wake), sibling())
    assert sibling_ran is True
    assert cred_threads and cred_threads[0] != loop_thread


def test_links_is_local_route_includes_tailscale_cgnat():
    assert links._is_local_route("http://100.64.0.1:18100") is True
    assert links._is_local_route("http://100.127.255.254:18100") is True
    assert links._is_local_route("http://100.128.0.1:18100") is False
    assert links._is_local_route("https://openprogram-legion.taila8b168.ts.net") is False


@pytest.mark.anyio
async def test_links_open_socket_ambient_proxy_fallback_and_explicit_override(monkeypatch):
    import urllib.request

    from websockets.exceptions import ProxyError as WSProxyError

    from openprogram.host.machines import proof

    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setattr(
        urllib.request,
        "getproxies_macosx_sysconf",
        lambda: {"https": "http://127.0.0.1:7890"},
        raising=False,
    )

    admits_calls: list[dict] = []
    connect_calls: list[dict] = []

    def fake_admits(route, token, *, timeout=None, **through):
        admits_calls.append(dict(through))
        if through.get("proxy"):
            raise httpx.ProxyError("proxy down")
        return True

    async def fake_connect(url, **kwargs):
        connect_calls.append(dict(kwargs))
        return SimpleNamespace(url=url, proxy=kwargs.get("proxy"))

    monkeypatch.setattr(proof, "admits", fake_admits)
    monkeypatch.setattr("websockets.asyncio.client.connect", fake_connect)

    # 1. Ambient ProxyError in _admitted falls back direct and opens WebSocket direct too.
    sock = await links.open_socket("https://openprogram-legion.taila8b168.ts.net", "opd1." + "a" * 16 + "." + "B" * 43)
    assert len(admits_calls) == 2
    assert admits_calls[0].get("proxy") is not None
    assert "proxy" in admits_calls[1] and admits_calls[1]["proxy"] is None
    assert len(connect_calls) == 1 and connect_calls[0]["proxy"] is None
    assert sock.proxy is None

    # 2. Ambient WSProxyError in connect() falls back once direct.
    admits_calls.clear()
    connect_calls.clear()
    monkeypatch.setattr(proof, "admits", lambda *_a, **_k: True)

    async def ws_proxy_fails_then_direct(url, **kwargs):
        connect_calls.append(dict(kwargs))
        if kwargs.get("proxy"):
            raise WSProxyError("CONNECT failed")
        return SimpleNamespace(url=url, proxy=kwargs.get("proxy"))

    monkeypatch.setattr("websockets.asyncio.client.connect", ws_proxy_fails_then_direct)
    sock2 = await links.open_socket("https://openprogram-legion.taila8b168.ts.net", "opd1." + "a" * 16 + "." + "B" * 43)
    assert len(connect_calls) == 2
    assert connect_calls[0]["proxy"] == "http://127.0.0.1:7890"
    assert connect_calls[1]["proxy"] is None and sock2.proxy is None

    # 3. Dead HTTP/HTTPS ambient proxy raising ConnectionRefusedError falls back direct and strips proxy_ssl.
    connect_calls.clear()
    monkeypatch.setattr(
        urllib.request,
        "getproxies_macosx_sysconf",
        lambda: {"https": "https://127.0.0.1:7890"},
        raising=False,
    )

    async def ws_refused_then_direct(url, **kwargs):
        connect_calls.append(dict(kwargs))
        if kwargs.get("proxy"):
            raise ConnectionRefusedError(61, "Connection refused")
        return SimpleNamespace(url=url, proxy=kwargs.get("proxy"))

    monkeypatch.setattr("websockets.asyncio.client.connect", ws_refused_then_direct)
    sock3 = await links.open_socket("https://openprogram-legion.taila8b168.ts.net", "opd1." + "a" * 16 + "." + "B" * 43)
    assert len(connect_calls) == 2
    assert connect_calls[0]["proxy"] == "https://127.0.0.1:7890" and "proxy_ssl" in connect_calls[0]
    assert connect_calls[1]["proxy"] is None and "proxy_ssl" not in connect_calls[1] and "ssl" in connect_calls[1]
    assert sock3.proxy is None

    # 4. Ambient SOCKS5 proxy raising ImportError (missing python-socks) falls back direct.
    connect_calls.clear()
    monkeypatch.setattr(
        urllib.request,
        "getproxies_macosx_sysconf",
        lambda: {"socks": "http://127.0.0.1:7890"},
        raising=False,
    )

    async def ws_socks_missing_then_direct(url, **kwargs):
        connect_calls.append(dict(kwargs))
        if kwargs.get("proxy"):
            raise ImportError("connecting through a SOCKS proxy requires python-socks")
        return SimpleNamespace(url=url, proxy=kwargs.get("proxy"))

    monkeypatch.setattr("websockets.asyncio.client.connect", ws_socks_missing_then_direct)
    sock4 = await links.open_socket("https://openprogram-legion.taila8b168.ts.net", "opd1." + "a" * 16 + "." + "B" * 43)
    assert len(connect_calls) == 2
    assert connect_calls[0]["proxy"] == "socks5://127.0.0.1:7890"
    assert connect_calls[1]["proxy"] is None and sock4.proxy is None

    # 5. Explicit OPENPROGRAM_PROXY_URL NEVER falls back in _admitted or connect() (WSProxyError, ConnectionRefusedError, SOCKS ImportError).
    monkeypatch.setenv("OPENPROGRAM_PROXY_URL", "http://127.0.0.1:7899")
    admits_calls.clear()
    connect_calls.clear()
    monkeypatch.setattr(proof, "admits", fake_admits)
    with pytest.raises(httpx.ProxyError):
        await links.open_socket("https://openprogram-legion.taila8b168.ts.net", "opd1." + "a" * 16 + "." + "B" * 43)
    assert len(admits_calls) == 1 and len(connect_calls) == 0

    monkeypatch.setattr(proof, "admits", lambda *_a, **_k: True)
    monkeypatch.setattr("websockets.asyncio.client.connect", ws_proxy_fails_then_direct)
    with pytest.raises(WSProxyError):
        await links.open_socket("https://openprogram-legion.taila8b168.ts.net", "opd1." + "a" * 16 + "." + "B" * 43)
    assert len(connect_calls) == 1 and connect_calls[0]["proxy"] == "http://127.0.0.1:7899"

    connect_calls.clear()
    monkeypatch.setattr("websockets.asyncio.client.connect", ws_refused_then_direct)
    with pytest.raises(ConnectionRefusedError):
        await links.open_socket("https://openprogram-legion.taila8b168.ts.net", "opd1." + "a" * 16 + "." + "B" * 43)
    assert len(connect_calls) == 1 and connect_calls[0]["proxy"] == "http://127.0.0.1:7899"

    connect_calls.clear()
    monkeypatch.setenv("OPENPROGRAM_PROXY_URL", "socks5://127.0.0.1:7899")
    monkeypatch.setattr("websockets.asyncio.client.connect", ws_socks_missing_then_direct)
    with pytest.raises(ImportError):
        await links.open_socket("https://openprogram-legion.taila8b168.ts.net", "opd1." + "a" * 16 + "." + "B" * 43)
    assert len(connect_calls) == 1 and connect_calls[0]["proxy"] == "socks5://127.0.0.1:7899"


def test_admitted_via_and_passage_trusted_direct_fallback_never_reattaches_ambient_proxy(monkeypatch):
    """Run real proof.admits/proof.ask (stubbing only httpx.get) to ensure explicit proxy=None stays direct."""
    import urllib.request

    from openprogram.host.machines import proof
    from openprogram.interfaces.server.remote_machines import passage

    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setattr(
        urllib.request,
        "getproxies_macosx_sysconf",
        lambda: {"https": "http://127.0.0.1:7890"},
        raising=False,
    )
    proof._recent.clear()
    token = "opd1." + "a" * 16 + "." + "B" * 43
    monkeypatch.setattr(proof, "_machine_of", lambda _row: SimpleNamespace(proves=False, key=""))

    seen_gets: list[dict] = []

    def fake_get(url, **kwargs):
        seen_gets.append(dict(kwargs))
        if kwargs.get("proxy") is not None:
            raise httpx.ProxyError("dead ambient proxy")
        return httpx.Response(404)

    monkeypatch.setattr(httpx, "get", fake_get)

    # 1. links._admitted_via retries direct and httpx.get receives NO proxy kwarg on fallback.
    admitted, effective = links._admitted_via(
        "https://openprogram-legion.taila8b168.ts.net",
        token,
        5.0,
        "http://127.0.0.1:7890",
        {},
    )
    assert admitted is True and effective is None
    assert len(seen_gets) == 2
    assert isinstance(seen_gets[0].get("proxy"), httpx.Proxy)
    assert "proxy" not in seen_gets[1] and seen_gets[1]["trust_env"] is False

    # 2. passage._trusted(..., proxy=None) stays direct even with an ambient system proxy active.
    seen_gets.clear()
    monkeypatch.setattr(proof, "_machine_of", lambda _row: SimpleNamespace(proves=True, key=""))
    assert passage._trusted("https://openprogram-legion.taila8b168.ts.net", token, timeout=3.0, proxy=None) is False
    assert len(seen_gets) == 1
    assert "proxy" not in seen_gets[0] and seen_gets[0]["trust_env"] is False


def test_passage_trusted_passes_resolved_proxy_to_proof_admits(monkeypatch):
    import urllib.request

    from openprogram.host.machines import proof
    from openprogram.interfaces.server.remote_machines import passage

    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setattr(
        urllib.request,
        "getproxies_macosx_sysconf",
        lambda: {"https": "http://127.0.0.1:7890"},
        raising=False,
    )
    proof._recent.clear()
    token = "opd1." + "a" * 16 + "." + "B" * 43
    monkeypatch.setattr(proof, "_machine_of", lambda _row: SimpleNamespace(proves=True))

    seen: list[dict] = []

    def fake_admits(route, tok, *, timeout=None, **through):
        seen.append({"route": route, "timeout": timeout, **through})
        return True

    monkeypatch.setattr(proof, "admits", fake_admits)
    assert passage._trusted("https://openprogram-legion.taila8b168.ts.net", token, timeout=3.0) is True
    assert seen == [{
        "route": "https://openprogram-legion.taila8b168.ts.net",
        "timeout": 3.0,
        "trust_env": False,
        "proxy": "http://127.0.0.1:7890",
    }]


@pytest.mark.anyio
async def test_http_proxy_pool_keys_by_proxy_and_switches_immediately_on_toggle(clean_remote_state, monkeypatch):
    from openprogram.host.machines import proof
    from openprogram.host.security import http_proxy as sec_proxy
    from openprogram.interfaces.server.remote_machines import http_proxy as remote_http_proxy

    machines.save_machine({
        "name": "Legion",
        "connection": {
            "kind": "openprogram",
            "url": "https://openprogram-legion.taila8b168.ts.net",
            "routes": [],
            "token": "opd1.0123456789abcdef.secret",
            "device_id": "0123456789abcdef",
        },
    })
    trusted_proxies: list[str | None] = []
    monkeypatch.setattr(proof, "trusted", lambda _r, _t, *, proxy=None: trusted_proxies.append(proxy) or True)

    active_proxy = {"url": None}
    monkeypatch.setattr(sec_proxy, "proxy_for_url", lambda _url: active_proxy["url"])

    created: list[dict] = []
    closed: list[str | None] = []

    class _TrackedAsyncClient:
        def __init__(self, **kwargs):
            self.kwargs = kwargs
            self.is_closed = False
            created.append(kwargs)

        async def request(self, method, url, **_kwargs):
            return httpx.Response(200, json={"proxy": self.kwargs.get("proxy")})

        async def aclose(self):
            self.is_closed = True
            closed.append(self.kwargs.get("proxy"))

    monkeypatch.setattr(httpx, "AsyncClient", _TrackedAsyncClient)

    async def call_once():
        resp = await remote_http_proxy.forward_http_request(
            machine_id="legion",
            method="GET",
            path="/api/sessions",
            query_items=[],
            headers=[],
            body=b"",
        )
        assert resp.status_code == 200
        return json.loads(resp.body.decode("utf-8"))["proxy"]

    try:
        # 1. Proxy off -> direct client with trust_env=False, proxy=None.
        assert await call_once() is None
        assert len(created) == 1 and created[-1]["trust_env"] is False and created[-1]["proxy"] is None

        # 2. Clash/FlClash starts on 7890 -> immediately gets a proxied client.
        active_proxy["url"] = "http://127.0.0.1:7890"
        assert await call_once() == "http://127.0.0.1:7890"
        assert len(created) == 2 and created[-1]["trust_env"] is False and created[-1]["proxy"] == "http://127.0.0.1:7890"

        # 3. Same proxy reuses the pooled client.
        assert await call_once() == "http://127.0.0.1:7890"
        assert len(created) == 2

        # 4. Proxy switches port to 7891 -> immediately switches and retires/closes 7890 client.
        active_proxy["url"] = "http://127.0.0.1:7891"
        assert await call_once() == "http://127.0.0.1:7891"
        await asyncio.sleep(0)
        assert len(created) == 3 and created[-1]["proxy"] == "http://127.0.0.1:7891"
        assert "http://127.0.0.1:7890" in closed

        # 5. Proxy turns off again -> immediately goes back to direct (proxy=None).
        active_proxy["url"] = None
        assert await call_once() is None
        assert trusted_proxies == [
            None,
            "http://127.0.0.1:7890",
            "http://127.0.0.1:7890",
            "http://127.0.0.1:7891",
            None,
        ]
    finally:
        await remote_http_proxy.close_http_clients()


@pytest.mark.anyio
async def test_empty_local_stub_does_not_shadow_remote_forwarding_or_http_proxy(
    clean_remote_state, tmp_path, monkeypatch,
):
    from openprogram.runtime.context.session_database import SessionDB

    db = SessionDB(tmp_path / "projects")
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: db)
    monkeypatch.setattr(links, "_seen_owner", {})
    monkeypatch.setattr(links, "_ambiguous_ids", set())
    forward.invalidate_local_cache()

    try:
        # Simulate an uncreated empty local stub (only ``unread: false``, zero timestamps, no nodes).
        db.update_session("remote-stub-1", unread=False)
        assert db.get_session_meta("remote-stub-1") is not None
        assert db.has_nodes("remote-stub-1") is False

        # Contrast with real local conversations (created meta or persisted nodes) and minimal test mocks.
        db.create_session("real-local-1", "main", title="Real Local")
        db.update_session("node-only-local", unread=False)
        db.append_message(
            "node-only-local",
            {"id": "u1", "role": "user", "content": "hi", "timestamp": 1.0, "predecessor": None},
        )
        assert forward._has_local_conversation({"id": "mock-local"}) is True
        assert forward._has_local_conversation(
            {"id": "stub", "created_at": 0, "updated_at": 0, "head_id": None, "title": "", "agent_id": "", "source": None}
        ) is False
        assert forward._is_local("remote-stub-1") is False
        assert forward._is_local("real-local-1") is True
        assert forward._is_local("node-only-local") is True

        machines.save_machine({
            "name": "Legion",
            "connection": {
                "kind": "openprogram",
                "url": "https://legion.example.ts.net",
                "routes": [],
                "token": "opd1.0123456789abcdef.secret",
                "device_id": "0123456789abcdef",
            },
        })
        links._store("legion", "sessions", [
            {"id": "remote-stub-1", "title": "Real on Legion"},
            {"id": "real-local-1", "title": "Shadowed Remote"},
        ])

        sent_to_remote: list[dict] = []

        async def fake_send(_self, text: str) -> str:
            sent_to_remote.append(json.loads(text))
            return forward.SENT

        monkeypatch.setattr(forward.Upstream, "send", fake_send)
        page = _FakeWs()

        # WS forwarding routes remote-stub-1 to legion while keeping real-local-1 local.
        assert await forward.forward(page, {"action": "load_session", "session_id": "remote-stub-1"}) is True
        assert sent_to_remote == [{"action": "load_session", "session_id": "remote-stub-1"}]
        assert await forward.forward(page, {"action": "load_session", "session_id": "real-local-1"}) is False

        # Upstream relay delivers frames for remote-stub-1 instead of dropping them as local.
        loaded = json.dumps({"type": "session_loaded", "data": {"id": "remote-stub-1", "title": "Real on Legion"}})
        await forward.Upstream(page, "legion")._relay(loaded)
        assert page.sent == [json.loads(loaded)]

        # HTTP proxy resolves remote-stub-1 to legion and leaves real-local-1 local.
        assert resolve_remote_http_target("/api/session/remote-stub-1/export", [])[:2] == (
            "legion", "/api/session/remote-stub-1/export"
        )
        assert resolve_remote_http_target("/api/session/real-local-1/export", []) is None
    finally:
        forward.invalidate_local_cache()
        db.close()


@pytest.mark.anyio
async def test_mark_sessions_read_partitions_remote_machines_without_creating_local_stubs(
    clean_remote_state, tmp_path, monkeypatch,
):
    from openprogram.interfaces.server import server
    from openprogram.interfaces.server.websocket_actions.session import lifecycle
    from openprogram.runtime.context.session_database import SessionDB
    from openprogram.runtime.conversation.always_on import pending

    db = SessionDB(tmp_path / "projects")
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: db)
    monkeypatch.setattr(server, "_sessions", {})
    monkeypatch.setattr(server, "_broadcast", lambda *_a, **_k: None)
    monkeypatch.setattr(pending.store, "load_reports", lambda _sid, _limit: [])
    monkeypatch.setattr(links, "_seen_owner", {})
    monkeypatch.setattr(links, "_ambiguous_ids", set())
    forward.invalidate_local_cache()

    try:
        db.create_session("s-local", "main", title="Local Unread")
        db.update_session("s-local", unread=True)

        links._store("legion", "sessions", [
            {"id": "s-legion", "title": "Legion Chat"},
            {"id": "s-ambig", "title": "Ambig A"},
        ])
        links._store("studio", "sessions", [
            {"id": "s-studio", "title": "Studio Chat"},
            {"id": "s-ambig", "title": "Ambig B"},
        ])
        assert links.ambiguous("s-ambig") is True

        forwarded: list[dict] = []

        async def fake_forward(_ws, cmd: dict) -> bool:
            forwarded.append(cmd)
            return True

        monkeypatch.setattr(forward, "forward", fake_forward)

        ws = _FakeWs()
        await lifecycle.handle_mark_sessions_read(ws, {
            "action": "mark_sessions_read",
            "session_ids": ["s-local", "s-legion", "s-studio", "s-ambig", "s-offline"],
            "read_up_to": {"s-legion": 100.0, "s-studio": 200.0},
        })

        assert db.get_session("s-local")["unread"] is False
        assert forwarded == [
            {"action": "mark_sessions_read", "session_ids": ["s-legion"], "read_up_to": {"s-legion": 100.0}},
            {"action": "mark_sessions_read", "session_ids": ["s-studio"], "read_up_to": {"s-studio": 200.0}},
        ]
        # None of the remote, ambiguous, or offline IDs got a local stub on disk.
        for remote_sid in ("s-legion", "s-studio", "s-ambig", "s-offline"):
            assert db.get_session_meta(remote_sid) is None
            assert db.is_there(remote_sid) is False

        # A remote-hop connection stays local and still never creates stubs for unknown IDs.
        forwarded.clear()
        hop_ws = _FakeWs()
        hop_ws.scope = {"headers": [(b"x-openprogram-remote-hop", b"1")]}
        await lifecycle.handle_mark_sessions_read(hop_ws, {
            "action": "mark_sessions_read",
            "session_ids": ["s-legion"],
        })
        assert forwarded == []
        assert db.get_session_meta("s-legion") is None
    finally:
        forward.invalidate_local_cache()
        db.close()


@pytest.mark.anyio
async def test_upstream_drop_emits_transcript_gap_and_close_view_clears_lease(clean_remote_state, monkeypatch):
    links._store("studio", "sessions", [
        {"id": "s-a", "title": "A"},
        {"id": "s-b", "title": "B"},
    ])
    monkeypatch.setattr(forward, "_is_local", lambda _sid: False)

    page = _FakeWs()
    upstream = forward.Upstream(page, "studio")
    sock = _FakeSocket([])
    upstream.socket = sock

    # Relay session_loaded for s-a and session_history_page for s-b, then close_view for s-b.
    await upstream._relay(json.dumps({"type": "session_loaded", "data": {"id": "s-a"}}))
    await upstream._relay(json.dumps({"type": "session_history_page", "data": {"id": "s-b"}}))
    assert upstream.held_views == {"s-a", "s-b"}
    assert upstream.desired_sessions == {"s-a", "s-b"}

    upstream.held_views.discard("s-b")
    upstream.desired_sessions.discard("s-b")
    page.sent.clear()

    # Simulate unexpected EOF in _read().
    await upstream._read()
    await asyncio.sleep(0)
    assert [frame for frame in page.sent] == [{"type": "transcript_gap", "data": {"session_id": "s-a", "reset": True}}]
    assert upstream.socket is None
    assert upstream.held_views == set()

    # Disposing via release(page) does NOT emit transcript_gap.
    page.sent.clear()
    page._remote_upstreams = {"studio": upstream}
    upstream.socket = _FakeSocket([])
    await forward.release(page)
    await asyncio.sleep(0)
    assert page.sent == []
    assert upstream not in forward._active_by_machine.get("studio", set())


@pytest.mark.anyio
async def test_on_machine_reconnected_recovers_stale_and_dead_upstreams(clean_remote_state, monkeypatch):
    import time

    links._store("studio", "sessions", [
        {"id": "s-stale", "title": "Stale"},
        {"id": "s-dead", "title": "Dead"},
    ])
    monkeypatch.setattr(forward, "_is_local", lambda _sid: False)

    class _ClosableSocket(_FakeSocket):
        def __init__(self):
            super().__init__([])
            self.closed = False

        async def close(self):
            self.closed = True

    page_stale = _FakeWs()
    u_stale = forward.Upstream(page_stale, "studio")
    sock_stale = _ClosableSocket()
    u_stale.socket = sock_stale
    u_stale.opened_at = time.monotonic() - 10.0
    u_stale.desired_sessions.add("s-stale")
    u_stale.held_views.add("s-stale")

    page_dead = _FakeWs()
    u_dead = forward.Upstream(page_dead, "studio")
    u_dead.socket = None
    u_dead.desired_sessions.add("s-dead")

    try:
        await forward.on_machine_reconnected("studio")
        await asyncio.sleep(0)
        assert sock_stale.closed is True
        assert u_stale.socket is None
        assert page_stale.sent == [{"type": "transcript_gap", "data": {"session_id": "s-stale", "reset": True}}]
        assert page_dead.sent == [{"type": "transcript_gap", "data": {"session_id": "s-dead", "reset": True}}]
    finally:
        await u_stale.close(dispose=True)
        await u_dead.close(dispose=True)


@pytest.mark.anyio
async def test_forward_stamps_history_version_3_and_scopes_shown_forwarding(clean_remote_state, monkeypatch):
    machines.save_machine({"name": "Studio", "connection": {
        "kind": "openprogram", "url": "https://studio.example.ts.net", "routes": [],
        "token": "opd1.0123456789abcdef.secret", "device_id": "0123456789abcdef"}})
    links._store("studio", "sessions", [
        {"id": "s-r1", "title": "Remote 1"},
        {"id": "s-r2", "title": "Remote 2"},
    ])
    monkeypatch.setattr(forward, "_is_local", lambda _sid: False)

    sent_over_wire: list[dict] = []
    closed_ev = asyncio.Event()

    class _WireSocket:
        def __aiter__(self):
            return self

        async def __anext__(self):
            await closed_ev.wait()
            raise StopAsyncIteration

        async def send(self, text: str):
            sent_over_wire.append(json.loads(text))

        async def close(self):
            closed_ev.set()

    wire = _WireSocket()

    async def fake_open_best_socket(_routes, _token, **_kwargs):
        return "https://studio.example.ts.net", wire

    monkeypatch.setattr(links, "open_best_socket", fake_open_best_socket)

    page = _FakeWs()
    page._history_protocol = 3
    page.text_sessions = frozenset({"s-local-only", "s-r1"})
    try:
        assert await forward.forward(page, {"action": "load_session", "session_id": "s-r1"}) is True
        # _open() sent list_sessions with history_version=3 and scoped shown=["s-r1"] (not s-local-only).
        assert sent_over_wire[0] == {
            "action": "list_sessions", "local_only": True, "limit": 1,
            "history_version": 3, "shown": ["s-r1"],
        }
        # load_session itself also carries history_version=3 and scoped shown=["s-r1"].
        assert sent_over_wire[1]["action"] == "load_session"
        assert sent_over_wire[1]["history_version"] == 3
        assert sent_over_wire[1]["shown"] == ["s-r1"]

        # Changing page.text_sessions triggers sync_shown with the remote subset only.
        page.text_sessions = frozenset({"s-local-only", "s-r1", "s-r2"})
        forward.sync_shown(page, page.text_sessions)
        await asyncio.sleep(0.01)
        assert sent_over_wire[-1] == {
            "action": "list_sessions", "local_only": True, "limit": 1, "shown": ["s-r1", "s-r2"],
        }

        # Closing view clears desired_sessions.
        assert await forward.forward(page, {"action": "close_view", "session_id": "s-r1", "view": "s-r1"}) is True
        assert "s-r1" not in page._remote_upstreams["studio"].desired_sessions
    finally:
        await forward.release(page)


@pytest.mark.anyio
async def test_queued_websocket_include_text_of_unblocks_new_session():
    from openprogram.interfaces.server.ws_delivery import QueuedWebSocket, prepare_frame

    class _DummyRaw:
        async def send_text(self, _text: str):
            pass

    ws = QueuedWebSocket(_DummyRaw(), asyncio.get_running_loop())
    ws.take_text_of(["s-existing"])
    text_frame = prepare_frame({
        "type": "chat_response",
        "data": {"type": "stream_event", "session_id": "s-new", "msg_id": "m1", "event": {"type": "text", "text": "hi"}},
    })
    assert ws._withholds(text_frame) is True
    assert "s-new" in ws._withheld

    ws.include_text_of("s-new")
    assert ws.text_sessions == frozenset({"s-existing", "s-new"})
    assert "s-new" not in ws._withheld
    assert ws._withholds(text_frame) is False

