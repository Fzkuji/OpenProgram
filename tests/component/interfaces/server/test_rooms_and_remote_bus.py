"""Component tests for Multi-Agent Rooms REST routes, Cross-Device Bus Proxy, Room MCP wiring, and rooms CLI (WP-2B)."""
from __future__ import annotations

import io
import json
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any
from urllib.parse import parse_qsl, urlsplit

import pytest
from fastapi import FastAPI
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.testclient import TestClient


def _build_stub_rooms_module() -> tuple[ModuleType, dict[str, Any]]:
    """Contract-faithful stub matching WP-2A (#427) exact keyword-only signatures."""
    mod = ModuleType("openprogram.runtime.conversation.peer_agents.rooms")
    state: dict[str, Any] = {
        "resolver_registered": 0,
        "rooms": {},
        "calls": [],
    }

    def ensure_resolver_registered() -> None:
        state["resolver_registered"] += 1

    def list_rooms(*, project_id: str = "", session_id: str = "", include_closed: bool = False) -> list[dict[str, Any]]:
        state["calls"].append(("list_rooms", {"project_id": project_id, "session_id": session_id, "include_closed": include_closed}))
        out = []
        for r in state["rooms"].values():
            if not include_closed and r["status"] == "closed":
                continue
            if project_id and r["project_id"] != project_id:
                continue
            if session_id and not any(m["session_id"] == session_id for m in r["members"]):
                continue
            out.append({
                k: v for k, v in r.items() if k not in {"members", "messages", "items"}
            })
        return out

    def get_room(
        room_id: str,
        *,
        include_messages: bool = True,
        include_items: bool = True,
        message_limit: int = 50,
    ) -> dict[str, Any] | None:
        r = state["rooms"].get(room_id)
        if r is None:
            return None
        copy_r = dict(r)
        copy_r["members"] = list(r["members"])
        copy_r["messages"] = list(r["messages"][-message_limit:]) if include_messages else []
        copy_r["items"] = list(r["items"]) if include_items else []
        return copy_r

    def room_manage(
        *,
        action: str,
        caller: Any = None,
        room: str = "",
        name: str = "",
        goal: str = "",
        project_id: str = "",
        role: str = "",
        session_id: str = "",
        branch_id: str = "",
        machine_id: str = "",
        harness: str = "",
        model: str = "",
        working_dir: str = "",
        isolation: str = "",
        brief: str = "",
        permission_mode: str = "",
        stop_session: bool = False,
    ) -> dict[str, Any]:
        state["calls"].append(("room_manage", {"action": action, "caller": caller, "room": room, "name": name, "role": role, "session_id": session_id, "brief": brief, "stop_session": stop_session}))
        if action == "create":
            rid = f"room_{len(state['rooms']) + 1}"
            lead_sid = session_id or getattr(caller, "session_id", "")
            members = []
            if lead_sid or role:
                members.append({
                    "role": role or "orchestrator",
                    "member_id": "m_1",
                    "session_id": lead_sid,
                    "branch_id": branch_id,
                    "machine_id": "local",
                    "harness": "openprogram",
                    "model": "",
                    "workdir": "",
                    "last_read_seq": 0,
                    "unread_count": 0,
                    "status": "active",
                    "busy": False,
                    "title": "Lead",
                })
            rec = {
                "room_id": rid,
                "name": name,
                "goal": goal,
                "project_id": project_id,
                "lead_session_id": lead_sid,
                "status": "open",
                "member_count": len(members),
                "last_seq": 0,
                "open_items": 0,
                "created_at": 1.0,
                "updated_at": 1.0,
                "members": members,
                "messages": [],
                "items": [],
            }
            state["rooms"][rid] = rec
            return {"room": {k: v for k, v in rec.items() if k not in {"members", "messages", "items"}}}
        if action == "list":
            return {"rooms": list_rooms(project_id=project_id, session_id=session_id)}
        target = state["rooms"].get(room)
        if target is None:
            raise LookupError(f"room {room!r} not found")
        if action == "status":
            return {"room": get_room(room)}
        if action in {"spawn", "attach"}:
            sid = session_id or f"local_spawned_{role}"
            member = {
                "role": role,
                "member_id": f"m_{len(target['members']) + 1}",
                "session_id": sid,
                "branch_id": branch_id,
                "machine_id": machine_id or "local",
                "harness": harness or "codex",
                "model": model,
                "workdir": working_dir,
                "last_read_seq": 0,
                "unread_count": 0,
                "status": "active",
                "busy": False,
                "title": f"Member {role}",
            }
            target["members"].append(member)
            target["member_count"] = len(target["members"])
            return {"room_id": room, "member": member, "brief": brief}
        if action == "remove":
            target["members"] = [m for m in target["members"] if m["role"] != role]
            target["member_count"] = len(target["members"])
            return {"room_id": room, "removed": role, "stopped_session": stop_session}
        if action == "close":
            target["status"] = "closed"
            return {"room_id": room, "status": "closed"}
        return {"error": f"unknown action {action!r}"}

    def board_post(
        *,
        room: str,
        text: str,
        caller: Any = None,
        sender_role: str = "",
        kind: str = "note",
        item_id: str = "",
    ) -> dict[str, Any]:
        state["calls"].append(("board_post", {"room": room, "text": text, "caller": caller, "sender_role": sender_role}))
        target = state["rooms"].get(room)
        if target is None:
            raise LookupError(f"room {room!r} not found")
        seq = int(target["last_seq"]) + 1
        target["last_seq"] = seq
        mentions = [w[1:] for w in text.split() if w.startswith("@") and len(w) > 1]
        msg = {
            "seq": seq,
            "sender_role": sender_role or "orchestrator",
            "sender_session_id": getattr(caller, "session_id", ""),
            "kind": kind,
            "text": text,
            "item_id": item_id,
            "mentions": mentions,
            "created_at": float(seq),
        }
        target["messages"].append(msg)
        return {"room_id": room, "seq": seq, "mentions": mentions, "delivered": mentions, "message": msg}

    def board_read(
        *,
        room: str,
        caller: Any = None,
        since: int | None = None,
        limit: int = 30,
        mentions_only: bool = False,
    ) -> dict[str, Any]:
        state["calls"].append(("board_read", {"room": room, "caller": caller, "since": since, "limit": limit}))
        target = state["rooms"].get(room)
        if target is None:
            raise LookupError(f"room {room!r} not found")
        floor = 0 if since is None else int(since)
        msgs = [m for m in target["messages"] if int(m["seq"]) > floor][:limit]
        return {
            "room_id": room,
            "last_seq": target["last_seq"],
            "since": floor,
            "messages": msgs,
            "members": list(target["members"]),
        }

    def work_item(
        *,
        action: str,
        room: str,
        caller: Any = None,
        item_id: str = "",
        title: str = "",
        description: str = "",
        owner_role: str = "",
        to_role: str = "",
        depends_on: list[str] | None = None,
        result: str = "",
        error: str = "",
        skills: list[str] | None = None,
        status: str = "",
    ) -> dict[str, Any]:
        state["calls"].append(("work_item", {"action": action, "room": room, "caller": caller, "item_id": item_id, "owner_role": owner_role, "to_role": to_role, "result": result}))
        target = state["rooms"].get(room)
        if target is None:
            raise LookupError(f"room {room!r} not found")
        if action == "create":
            iid = f"wi_{len(target['items']) + 1}"
            item = {
                "item_id": iid,
                "title": title,
                "description": description,
                "owner_role": owner_role,
                "status": "open",
                "depends_on": depends_on or [],
                "skills": skills or [],
            }
            target["items"].append(item)
            target["open_items"] = sum(1 for it in target["items"] if it["status"] != "completed")
            return {"room_id": room, "item": item}
        found = next((it for it in target["items"] if it["item_id"] == item_id), None)
        if found is None:
            raise LookupError(f"item {item_id!r} not found")
        if action == "claim":
            found["owner_role"] = owner_role or "coder"
            found["status"] = "in_progress"
        elif action == "handoff":
            found["owner_role"] = to_role
            found["status"] = "handed_off"
        elif action == "complete":
            found["status"] = "completed"
            found["result"] = result
        elif action == "fail":
            found["status"] = "failed"
            found["error"] = error
        elif action == "heartbeat":
            found["status"] = status or found["status"]
        target["open_items"] = sum(1 for it in target["items"] if it["status"] != "completed")
        return {"room_id": room, "item": found}

    mod.ensure_resolver_registered = ensure_resolver_registered  # type: ignore[attr-defined]
    mod.list_rooms = list_rooms  # type: ignore[attr-defined]
    mod.get_room = get_room  # type: ignore[attr-defined]
    mod.room_manage = room_manage  # type: ignore[attr-defined]
    mod.board_post = board_post  # type: ignore[attr-defined]
    mod.board_read = board_read  # type: ignore[attr-defined]
    mod.work_item = work_item  # type: ignore[attr-defined]
    return mod, state


@pytest.fixture
def server_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from openprogram.interfaces.server.routes import gateway_mcp, rooms as rooms_routes
    from openprogram.models.gateway import keys
    from openprogram.models.gateway.mcp import serve as mcp_serve
    from openprogram.runtime.conversation.peer_agents import remote_port
    from openprogram.runtime.jobs import notices, runner as runner_mod
    from openprogram.runtime.permissions import authority as auth_mod
    from openprogram.state.store.session.session_store import SessionStore

    runner_mod.shutdown_runner()
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(state_dir))
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: state_dir)
    auth_mod._reset_owner_cache_for_tests()

    store = SessionStore(tmp_path / "sessions-git")
    monkeypatch.setattr("openprogram.state.store.session.session_store.default_store", lambda: store)
    monkeypatch.setattr("openprogram.state.store.default_store", lambda: store)
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: store)
    monkeypatch.setattr("openprogram.runtime.jobs.runner.shared._broadcast", lambda *a, **k: None)
    monkeypatch.setattr(notices, "_seeded", True)

    keys.gateway_key()
    monkeypatch.setattr(mcp_serve, "local", lambda _req: True)

    runner = runner_mod.get_runner()
    async_calls: list[dict[str, Any]] = []

    def fake_async(**kw: Any) -> str:
        async_calls.append(kw)
        return str(kw.get("job_id") or "job_fake")

    monkeypatch.setattr(
        "openprogram.runtime.conversation.peer_agents.sub_agent_run.run_agent_turn_async",
        fake_async,
    )

    owner_auth = auth_mod.local_owner_authority()
    auth_ctx: dict[str, Any] = {
        "authority": owner_auth,
        "device_id": "",
        "limited": False,
    }

    class _AuthMiddleware(BaseHTTPMiddleware):
        async def dispatch(self, request, call_next):
            st = request.scope.setdefault("state", {})
            if auth_ctx["authority"] is not None:
                st["authority"] = auth_ctx["authority"]
            if auth_ctx["device_id"]:
                st["device_id"] = auth_ctx["device_id"]
            if auth_ctx["limited"]:
                st["bound_session_id"] = "local_limited_only"
            return await call_next(request)

    app = FastAPI()
    app.add_middleware(_AuthMiddleware)
    rooms_routes.register(app)
    gateway_mcp.register(app)
    client = TestClient(app, base_url="http://127.0.0.1:18100")

    yield SimpleNamespace(
        client=client,
        store=store,
        auth=auth_ctx,
        owner_auth=owner_auth,
        async_calls=async_calls,
    )

    remote_port.unregister()
    remote_port.unregister_room_resolver()
    runner_mod.shutdown_runner()
    for thread in (runner._dispatcher_thread, runner._reconciler_thread, runner._budget_thread):
        thread.join()


# ---------------------------------------------------------------------------
# 1. Auth guards + pre-merge graceful behavior + full /api/rooms/* REST flow
# ---------------------------------------------------------------------------


def test_rooms_routes_enforce_owner_auth_and_degrade_before_rooms_load(
    server_env,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = server_env.client
    monkeypatch.setitem(sys.modules, "openprogram.runtime.conversation.peer_agents.rooms", None)

    # Unauthenticated caller -> 401
    server_env.auth["authority"] = None
    assert client.get("/api/rooms").status_code == 401
    assert client.get("/api/bus/sessions").status_code == 401

    # Scoped API key caller -> 403
    server_env.auth["authority"] = {
        **server_env.owner_auth,
        "speaker_kind": "api_key",
        "authority_tier": "paired",
    }
    assert client.get("/api/rooms").status_code == 403

    # Owner caller before rooms.py is present -> GET /api/rooms returns empty list, POST returns 503
    server_env.auth["authority"] = server_env.owner_auth
    resp_list = client.get("/api/rooms")
    assert resp_list.status_code == 200
    assert resp_list.json() == {"rooms": []}
    assert client.post("/api/rooms", json={"name": "Alpha"}).status_code == 503


def test_rooms_rest_lifecycle_members_messages_and_work_items(
    server_env,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stub_mod, stub_state = _build_stub_rooms_module()
    monkeypatch.setitem(sys.modules, "openprogram.runtime.conversation.peer_agents.rooms", stub_mod)
    client = server_env.client

    # Create room
    created = client.post(
        "/api/rooms",
        json={"name": "Wave 2 Squad", "goal": "Ship unified bus", "project_id": "proj_1", "role": "orchestrator"},
    )
    assert created.status_code == 200, created.text
    room = created.json()["room"]
    rid = room["room_id"]
    assert room["name"] == "Wave 2 Squad"
    assert stub_state["resolver_registered"] >= 1
    # Verify owner HTTP caller context had owner authority tier
    create_caller = stub_state["calls"][0][1]["caller"]
    assert create_caller.authority_tier == "owner"

    # List rooms
    listed = client.get("/api/rooms", params={"project_id": "proj_1"}).json()["rooms"]
    assert [r["room_id"] for r in listed] == [rid]

    # Spawn & attach members
    spawn_res = client.post(
        f"/api/rooms/{rid}/members",
        json={"action": "spawn", "role": "coder", "harness": "codex", "isolation": "worktree", "brief": "Implement parser"},
    )
    assert spawn_res.status_code == 200
    assert spawn_res.json()["result"]["member"]["role"] == "coder"

    attach_res = client.post(
        f"/api/rooms/{rid}/members",
        json={"action": "attach", "role": "reviewer", "session_id": "local_rev_1", "harness": "claude-code"},
    )
    assert attach_res.status_code == 200

    # Post message & read messages
    posted = client.post(
        f"/api/rooms/{rid}/messages",
        json={"text": "@coder @reviewer please coordinate on schema v3", "kind": "assignment"},
    )
    assert posted.status_code == 200
    assert posted.json()["result"]["seq"] == 1
    assert posted.json()["result"]["mentions"] == ["coder", "reviewer"]

    msgs = client.get(f"/api/rooms/{rid}/messages", params={"since": "0", "limit": 20}).json()
    assert msgs["last_seq"] == 1
    assert len(msgs["messages"]) == 1
    assert msgs["messages"][0]["sender_role"] == "owner"

    # Create & transition work item
    item_created = client.post(
        f"/api/rooms/{rid}/items",
        json={"title": "Add SchemaMigration v3", "owner_role": "coder", "skills": ["sqlite"]},
    )
    assert item_created.status_code == 200
    iid = item_created.json()["result"]["item"]["item_id"]

    handed_off = client.patch(
        f"/api/rooms/{rid}/items/{iid}",
        json={"action": "handoff", "to_role": "reviewer", "result": "PR ready"},
    )
    assert handed_off.status_code == 200
    assert handed_off.json()["result"]["item"]["owner_role"] == "reviewer"

    completed = client.patch(
        f"/api/rooms/{rid}/items/{iid}",
        json={"action": "complete", "result": "Verified green"},
    )
    assert completed.status_code == 200
    assert completed.json()["result"]["item"]["status"] == "completed"

    # Inspect full room
    detail = client.get(f"/api/rooms/{rid}", params={"message_limit": 50}).json()["room"]
    assert len(detail["members"]) == 3
    assert len(detail["messages"]) == 1
    assert len(detail["items"]) == 1
    assert client.get("/api/rooms/room_nonexistent").status_code == 404

    # Remove member
    removed = client.delete(f"/api/rooms/{rid}/members/reviewer", params={"stop_session": "true"})
    assert removed.status_code == 200
    assert removed.json()["result"]["stopped_session"] is True


# ---------------------------------------------------------------------------
# 2. Static MCP (gateway_mcp) Room tool wiring with keyword-only caller + aliases
# ---------------------------------------------------------------------------


def test_gateway_mcp_wires_room_tools_to_peer_agents_rooms_with_caller(
    server_env,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from openprogram.models.gateway import keys

    stub_mod, stub_state = _build_stub_rooms_module()
    monkeypatch.setitem(sys.modules, "openprogram.runtime.conversation.peer_agents.rooms", stub_mod)

    server_env.store.create_session("local_agy_1", "main", title="Antigravity Lead", source="antigravity", harness="antigravity")
    headers = {
        "Authorization": f"Bearer {keys.token_for('antigravity')}",
        "X-OpenProgram-Session-Id": "local_agy_1",
    }

    def mcp_call(tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        resp = server_env.client.post(
            "/gateway/mcp/openprogram/sessions",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool_name, "arguments": arguments}},
            headers=headers,
        )
        assert resp.status_code == 200
        return resp.json()["result"]

    res_create = mcp_call("room_manage", {"action": "create", "title": "MCP Room", "role": "orchestrator"})
    assert res_create["isError"] is False
    created_payload = json.loads(res_create["content"][0]["text"])
    rid = created_payload["room"]["room_id"]
    # Confirm keyword-only `caller` was bound to `local_agy_1`!
    assert stub_state["calls"][-1][1]["caller"].session_id == "local_agy_1"

    res_post = mcp_call("board_post", {"room": rid, "message": "Hello @all from MCP"})
    assert res_post["isError"] is False
    assert json.loads(res_post["content"][0]["text"])["seq"] == 1

    res_read = mcp_call("board_read", {"room": rid, "since": 0})
    assert res_read["isError"] is False
    assert len(json.loads(res_read["content"][0]["text"])["messages"]) == 1

    res_item = mcp_call("work_item", {"action": "create", "room": rid, "title": "Audit MCP", "assignee": "coder"})
    assert res_item["isError"] is False
    assert json.loads(res_item["content"][0]["text"])["item"]["owner_role"] == "coder"

    # KeyError (LookupError subclass) and PermissionError from peer_agents.rooms must surface as MCP isError=True
    def _raise_key_error(**_kw: Any) -> Any:
        raise KeyError("room 'missing' not found.")

    def _raise_perm_error(**_kw: Any) -> Any:
        raise PermissionError("[room_manage error] only owner-authorized callers may modify rooms.")

    monkeypatch.setattr(stub_mod, "board_read", _raise_key_error)
    res_missing = mcp_call("board_read", {"room": "missing"})
    assert res_missing["isError"] is True
    missing_text = res_missing["content"][0]["text"]
    assert "room 'missing' not found." in missing_text
    assert "Rooms service not yet registered" not in missing_text

    monkeypatch.setattr(stub_mod, "room_manage", _raise_perm_error)
    res_denied = mcp_call("room_manage", {"action": "close", "room": rid})
    assert res_denied["isError"] is True
    denied_text = res_denied["content"][0]["text"]
    assert "[room_manage error] only owner-authorized callers may modify rooms." in denied_text
    assert "Rooms service not yet registered" not in denied_text


# ---------------------------------------------------------------------------
# 3. Cross-Device Bus Proxy (PairedMachineBusProxy <-> /api/bus/*)
# ---------------------------------------------------------------------------


def test_cross_device_bus_proxy_end_to_end_and_private_isolation(
    server_env,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from openprogram.host.machines import Connection, Machine
    from openprogram.operations.own_computers import computer as own_computer
    from openprogram.runtime.conversation.peer_agents import bus

    db = server_env.store
    db.create_session("local_pub_1", "main", title="Remote Public Codex", source="codex", harness="codex")
    db.append_message("local_pub_1", {"id": "u1", "role": "user", "content": "remote_beacon_alpha", "timestamp": 1.0, "predecessor": None})
    db.append_message("local_pub_1", {"id": "a1", "role": "assistant", "content": "ready on mac-mini", "timestamp": 2.0, "predecessor": "u1"})

    db.create_session("local_priv_1", "main", title="Secret Private Chat", source="web", private=True)
    db.append_message("local_priv_1", {"id": "up1", "role": "user", "content": "do not leak", "timestamp": 1.0, "predecessor": None})

    db.create_session("local_caller_1", "main", title="Laptop Orchestrator", source="web")
    db.append_message("local_caller_1", {"id": "uc1", "role": "user", "content": "dispatch", "timestamp": 1.0, "predecessor": None})

    paired_machine = Machine(
        "mac-mini",
        "Mac mini",
        Connection("openprogram", {"url": "https://mac-mini.ts.net"}),
        enabled=True,
        mine=True,
    )
    monkeypatch.setattr(
        "openprogram.host.machines.get_machine",
        lambda mid, cfg=None: paired_machine if mid == "mac-mini" else None,
    )
    monkeypatch.setattr(
        "openprogram.host.machines.canonical_id",
        lambda mid: "mac-mini" if mid == "mac-mini" else mid,
    )

    # Route PairedComputer.ask directly into our TestClient simulating a paired device request (`device_id="mac-mini"`).
    class _LoopbackPairedComputer:
        def __init__(self, machine_id: str) -> None:
            self.id = machine_id

        def ask(self, method: str, path: str, body: Any = None, **_kw: Any) -> Any:
            prev_dev = server_env.auth["device_id"]
            server_env.auth["device_id"] = self.id
            try:
                parts = urlsplit(path)
                params = dict(parse_qsl(parts.query, keep_blank_values=True))
                if method == "GET":
                    resp = server_env.client.get(parts.path, params=params)
                else:
                    resp = server_env.client.post(parts.path, params=params, json=body)
                if resp.status_code != 200:
                    err = (resp.json() if "json" in resp.headers.get("content-type", "") else {}).get("error") or f"HTTP {resp.status_code}"
                    raise own_computer.Away("refused", err, name=self.id)
                return resp.json()
            finally:
                server_env.auth["device_id"] = prev_dev

    monkeypatch.setattr(own_computer, "PairedComputer", _LoopbackPairedComputer)

    # 1) bus_list(machine_id="mac-mini") returns public remote sessions and hides private ones!
    listed = bus.bus_list(machine_id="mac-mini", from_session="local_caller_1")
    assert "mac-mini:local_pub_1" in listed
    assert "Remote Public Codex" in listed
    assert "local_priv_1" not in listed

    # 2) bus_read("mac-mini:local_pub_1", find=...) jumps to matching remote turn; private session is refused!
    transcript = bus.bus_read("mac-mini:local_pub_1", find="remote_beacon_alpha", from_session="local_caller_1")
    assert "remote_beacon_alpha" in transcript
    priv_read = bus.bus_read("mac-mini:local_priv_1", from_session="local_caller_1")
    assert "[read_conversation error]" in priv_read
    assert "private" in priv_read.lower()

    # 3) bus_send(to="mac-mini:local_pub_1") delivers onto the paired machine with remote ancestor tracking!
    delivered = bus.bus_send("run remote test suite", to="mac-mini:local_pub_1", from_session="local_caller_1")
    assert delivered.startswith("[delivered]")
    assert server_env.async_calls[-1]["session_id"] == "local_pub_1"
    assert "mac-mini:local_caller_1" in (server_env.async_calls[-1].get("chain_ancestors") or [])

    # 4) Multi-hop bounce from a remote device to a third machine is rejected with 400
    server_env.auth["device_id"] = "mac-mini"
    try:
        hop_resp = server_env.client.post(
            "/api/bus/deliver",
            json={"to": "other-box:local_9999999999", "message": "bounce"},
        )
        assert hop_resp.status_code == 400
    finally:
        server_env.auth["device_id"] = ""


# ---------------------------------------------------------------------------
# 4. `openprogram rooms [list|create|status|post|read]` CLI
# ---------------------------------------------------------------------------


def test_cli_rooms_subcommands_create_list_status_post_and_read(
    server_env,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from openprogram.interfaces.cli.commands.conversations import rooms as rooms_cli
    from openprogram.interfaces.cli.parser import build_parser

    stub_mod, _ = _build_stub_rooms_module()
    monkeypatch.setitem(sys.modules, "openprogram.runtime.conversation.peer_agents.rooms", stub_mod)
    monkeypatch.setattr(rooms_cli, "_try_worker_endpoint", lambda: None)

    parser = build_parser()

    def run_cli(argv: list[str]) -> tuple[int, str]:
        args = parser.parse_args(["rooms", *argv])
        buf = io.StringIO()
        monkeypatch.setattr(sys, "stdout", buf)
        fn = {
            "list": rooms_cli.cmd_rooms_list,
            "create": rooms_cli.cmd_rooms_create,
            "status": rooms_cli.cmd_rooms_status,
            "post": rooms_cli.cmd_rooms_post,
            "read": rooms_cli.cmd_rooms_read,
        }[args.rooms_verb]
        code = fn(args)
        return code, buf.getvalue()

    code, out = run_cli(["create", "CLI Squad", "--goal", "Test CLI", "--role", "orchestrator", "--json"])
    assert code == 0
    rid = json.loads(out)["room"]["room_id"]

    code, out = run_cli(["list", "--json"])
    assert code == 0
    assert json.loads(out)["rooms"][0]["room_id"] == rid

    code, out = run_cli(["post", rid, "Hello @coder from CLI", "--role", "orchestrator", "--json"])
    assert code == 0
    assert json.loads(out)["result"]["seq"] == 1

    code, out = run_cli(["read", rid, "--since", "0"])
    assert code == 0
    assert "[#1] @orchestrator: Hello @coder from CLI" in out

    code, out = run_cli(["status", rid, "--json"])
    assert code == 0
    assert json.loads(out)["room"]["room_id"] == rid
