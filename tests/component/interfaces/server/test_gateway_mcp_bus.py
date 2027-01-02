"""Unit tests for ``openprogram-sessions`` MCP Unified Bus tools, header forwarding, and HTTP routes."""
from __future__ import annotations

import inspect
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.testclient import TestClient

BASE_URL = "http://127.0.0.1:18100"


@pytest.fixture
def mcp_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "state"))
    from openprogram.interfaces.server.routes import gateway_mcp
    from openprogram.models.gateway import keys
    from openprogram.models.gateway.mcp import serve as mcp_serve

    # Ensure gateway key exists so `keys.token_for(agent)` validates cleanly.
    keys.gateway_key()
    monkeypatch.setattr(mcp_serve, "local", lambda _request: True)

    auth_state: dict[str, Any] = {"authority": None}

    class _TestAuthMiddleware(BaseHTTPMiddleware):
        async def dispatch(self, request, call_next):
            if auth_state["authority"] is not None:
                request.scope.setdefault("state", {})["authority"] = auth_state["authority"]
            return await call_next(request)

    app = FastAPI()
    app.add_middleware(_TestAuthMiddleware)
    gateway_mcp.register(app)
    return TestClient(app, base_url=BASE_URL), auth_state


def _rpc(client: TestClient, method: str, params: dict | None = None, *, headers: dict | None = None) -> dict:
    body: dict[str, Any] = {"jsonrpc": "2.0", "id": 1, "method": method}
    if params is not None:
        body["params"] = params
    resp = client.post("/gateway/mcp/openprogram/sessions", json=body, headers=headers or {})
    assert resp.status_code == 200, resp.text
    return resp.json()


def _call_tool(client: TestClient, name: str, arguments: dict, *, headers: dict | None = None) -> dict:
    return _rpc(client, "tools/call", {"name": name, "arguments": arguments}, headers=headers)["result"]


def _result_text(result: dict) -> str:
    return "\n".join(b["text"] for b in result.get("content") or () if b.get("type") == "text")


def test_tools_list_exposes_send_message_alias_and_room_tools(mcp_app) -> None:
    client, _ = mcp_app
    listed = _rpc(client, "tools/list")["result"]["tools"]
    by_name = {tool["name"]: tool for tool in listed}

    for expected in (
        "search_sessions",
        "read_session",
        "list_sessions",
        "send_message",
        "send_to_session",
        "create_session",
        "manage_session",
        "stop_session",
        "room_manage",
        "board_post",
        "board_read",
        "work_item",
    ):
        assert expected in by_name, f"missing tool {expected!r}"

    send_props = by_name["send_message"]["inputSchema"]["properties"]
    for param in (
        "to",
        "session",
        "message",
        "from_session",
        "bus_token",
        "wait_for_reply",
        "wait",
        "notify_when_idle",
        "steer",
        "timeout_seconds",
        "cwd",
        "external_thread_id",
    ):
        assert param in send_props, f"send_message missing {param!r}"
    assert send_props["wait_for_reply"]["default"] is False
    assert send_props["timeout_seconds"]["default"] == 180.0
    assert by_name["send_to_session"]["inputSchema"]["properties"]["wait"]["default"] is True
    assert by_name["board_read"]["annotations"]["readOnlyHint"] is True


def test_room_tools_return_graceful_unregistered_message_until_rooms_load(
    mcp_app,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _ = mcp_app
    monkeypatch.setitem(sys.modules, "openprogram.runtime.conversation.peer_agents.rooms", None)
    monkeypatch.setitem(sys.modules, "openprogram.runtime.conversation.peer_agents.bus", None)

    for name, args in (
        ("room_manage", {"action": "list"}),
        ("board_post", {"text": "hello @coder"}),
        ("board_read", {"since": 0}),
        ("work_item", {"action": "list"}),
    ):
        res = _call_tool(client, name, args)
        assert res["isError"] is False
        assert _result_text(res) == "Rooms service not yet registered"


def test_headers_and_stdio_env_forward_into_mocked_unified_bus(
    mcp_app,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from openprogram.models.gateway import keys
    from openprogram.models.gateway.mcp import serve as mcp_serve

    client, _ = mcp_app
    recorded: list[tuple[str, Any, dict[str, Any]]] = []

    fake_bus = ModuleType("openprogram.runtime.conversation.peer_agents.bus")

    def resolve_caller(
        *,
        bus_token: str = "",
        from_session: str = "",
        external_agent: str = "",
        external_thread_id: str = "",
        cwd: str = "",
        local: bool = True,
    ):
        caller = SimpleNamespace(
            bus_token=bus_token,
            from_session=from_session,
            external_agent=external_agent,
            external_thread_id=external_thread_id,
            cwd=cwd,
            local=local,
        )
        recorded.append(("resolve_caller", caller, {}))
        return caller

    def bus_send(caller, **kwargs):
        recorded.append(("bus_send", caller, kwargs))
        return f"[delivered] execution_id=job_bus_1 to={kwargs['to']}"

    def bus_list(caller, **kwargs):
        recorded.append(("bus_list", caller, kwargs))
        return "2 session(s) on unified bus"

    def bus_read(caller, **kwargs):
        recorded.append(("bus_read", caller, kwargs))
        return f"transcript for {kwargs['target']}"

    def bus_spawn(caller, **kwargs):
        recorded.append(("bus_spawn", caller, kwargs))
        return f"[manage_session] created session_id=local_new harness={kwargs.get('harness')}"

    def bus_control(caller, **kwargs):
        recorded.append(("bus_control", caller, kwargs))
        return f"[bus_control] {kwargs.get('action')}"

    fake_bus.resolve_caller = resolve_caller  # type: ignore[attr-defined]
    fake_bus.bus_send = bus_send  # type: ignore[attr-defined]
    fake_bus.bus_list = bus_list  # type: ignore[attr-defined]
    fake_bus.bus_read = bus_read  # type: ignore[attr-defined]
    fake_bus.bus_spawn = bus_spawn  # type: ignore[attr-defined]
    fake_bus.bus_control = bus_control  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "openprogram.runtime.conversation.peer_agents.bus", fake_bus)

    antigravity_key = keys.token_for("antigravity")
    headers = {
        "Authorization": f"Bearer {antigravity_key}",
        "X-OpenProgram-Bus-Token": "tok_ephemeral_123",
        "X-OpenProgram-Session-Id": "local_caller_agy",
    }

    # 1. `send_message` defaults wait_for_reply=False and extracts bus headers + agent attribution.
    res_send = _call_tool(
        client,
        "send_message",
        {
            "to": "@reviewer",
            "message": "Please audit PR",
            "notify_when_idle": True,
            "steer": True,
            "cwd": "/repo/wt",
            "external_thread_id": "agy_thread_9",
        },
        headers=headers,
    )
    assert res_send["isError"] is False
    assert "execution_id=job_bus_1" in _result_text(res_send)
    _, caller_obj, send_kw = recorded[-1]
    assert caller_obj.bus_token == "tok_ephemeral_123"
    assert caller_obj.from_session == "local_caller_agy"
    assert caller_obj.external_agent == "antigravity"
    assert caller_obj.cwd == "/repo/wt"
    assert caller_obj.external_thread_id == "agy_thread_9"
    assert send_kw["to"] == "@reviewer"
    assert send_kw["wait_for_reply"] is False
    assert send_kw["notify_when_idle"] is True
    assert send_kw["steer"] is True

    # 2. `send_to_session` alias defaults wait_for_reply=True and strips `<agent>:` search prefix.
    _call_tool(
        client,
        "send_to_session",
        {"session": "codex:local_codex_1", "message": "ping"},
        headers=headers,
    )
    _, _, alias_kw = recorded[-1]
    assert alias_kw["to"] == "local_codex_1"
    assert alias_kw["wait_for_reply"] is True

    # 3. `list_sessions`, `read_session`, `create_session`, `manage_session`, `stop_session` route via bus.
    assert "unified bus" in _result_text(_call_tool(client, "list_sessions", {"agent": "codex"}, headers=headers))
    assert "transcript for local_codex_1" in _result_text(
        _call_tool(client, "read_session", {"session": "codex:local_codex_1"}, headers=headers)
    )
    assert "local_new" in _result_text(
        _call_tool(client, "create_session", {"harness": "codex", "title": "Worker"}, headers=headers)
    )
    assert "[bus_control] update" in _result_text(
        _call_tool(client, "manage_session", {"action": "update", "session": "local_new", "title": "Renamed"}, headers=headers)
    )
    assert "[bus_control] stop" in _result_text(
        _call_tool(client, "stop_session", {"session": "local_new", "archive": True}, headers=headers)
    )

    # 4. Verify `serve._stdio_forward_headers` forwards OPENPROGRAM_BUS_TOKEN / OPENPROGRAM_SESSION_ID env vars.
    monkeypatch.setenv("OPENPROGRAM_BUS_TOKEN", "stdio_bus_tok_77")
    monkeypatch.setenv("OPENPROGRAM_SESSION_ID", "local_stdio_sess_88")
    fwd = mcp_serve._stdio_forward_headers("opgw-test", "mcp_sess_1")
    assert fwd["X-OpenProgram-Bus-Token"] == "stdio_bus_tok_77"
    assert fwd["X-OpenProgram-Session-Id"] == "local_stdio_sess_88"
    assert fwd["Mcp-Session-Id"] == "mcp_sess_1"


def test_stdio_main_forwards_jsonrpc_and_refuses_non_loopback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import io
    from openprogram.models.gateway.agents import local_api
    from openprogram.models.gateway.mcp import serve as mcp_serve

    # Non-loopback URL is refused immediately with code 2.
    monkeypatch.setenv("OPENPROGRAM_URL", "https://remote.example")
    monkeypatch.setenv("OPENPROGRAM_MCP_KEY", "opgw-test")
    err_buf = io.StringIO()
    monkeypatch.setattr(sys, "stderr", err_buf)
    assert mcp_serve.stdio_main(["sessions"]) == 2
    assert "Refused non-loopback" in err_buf.getvalue()

    # Loopback URL forwards stdin JSON-RPC line with bus headers via local_api.request.
    monkeypatch.setenv("OPENPROGRAM_URL", BASE_URL)
    monkeypatch.setenv("OPENPROGRAM_BUS_TOKEN", "tok_stdio_live")
    monkeypatch.setenv("OPENPROGRAM_SESSION_ID", "local_stdio_caller")
    sent_calls: list[tuple[str, str, Any, dict[str, str]]] = []

    def fake_request(method: str, url: str, body: Any = None, *, headers: dict[str, str] | None = None, **_kw):
        sent_calls.append((method, url, body, dict(headers or {})))
        return {"jsonrpc": "2.0", "id": body["id"], "result": {"ok": True}}

    monkeypatch.setattr(local_api, "request", fake_request)
    in_buf = io.BytesIO(b'{"jsonrpc":"2.0","id":42,"method":"ping"}\n')
    out_buf = io.BytesIO()
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=in_buf))
    monkeypatch.setattr(sys, "stdout", SimpleNamespace(buffer=out_buf))

    assert mcp_serve.stdio_main(["sessions"]) == 0
    assert len(sent_calls) == 1
    method, url, _body, hdrs = sent_calls[0]
    assert method == "POST"
    assert url == "http://127.0.0.1:18100/gateway/mcp/openprogram/sessions"
    assert hdrs["X-OpenProgram-Bus-Token"] == "tok_stdio_live"
    assert hdrs["X-OpenProgram-Session-Id"] == "local_stdio_caller"
    assert b'"id": 42' in out_buf.getvalue() or b'"id":42' in out_buf.getvalue()


def test_blind_local_owner_authority_escalation_is_removed() -> None:
    from openprogram.interfaces.server.routes import gateway_mcp

    src = inspect.getsource(gateway_mcp)
    assert "local_owner_authority" not in src


def test_fallback_caller_identity_uses_paired_non_interactive_authority_when_unbound(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "state"))
    from openprogram.interfaces.server.routes import gateway_mcp

    caller_sid, _turn, authority, _mode = gateway_mcp._fallback_caller_identity(
        from_session="",
        external_agent="antigravity",
    )
    assert caller_sid == ""
    assert authority["authority_tier"] == "paired"
    assert authority["interaction"] == "non-interactive"
    assert authority["speaker_kind"] == "client"


def test_harness_bus_mcp_http_endpoints_enforce_owner_auth_and_toggle_configs(
    mcp_app,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from openprogram.models.gateway.agents import bus_wiring
    from openprogram.runtime.permissions.authority import (
        local_owner_authority,
        mcp_client_authority,
    )

    client, auth_state = mcp_app
    fake_home = tmp_path / "http_home"
    (fake_home / ".cursor").mkdir(parents=True)

    # Redirect bus_wiring default home to `fake_home` so real `~/` is never touched!
    orig_resolve_home = bus_wiring._resolve_home
    monkeypatch.setattr(
        bus_wiring,
        "_resolve_home",
        lambda home: (fake_home, True) if home is None else orig_resolve_home(home),
    )

    # 1. Unauthenticated caller -> 401
    assert client.get("/api/harnesses/bus-mcp").status_code == 401
    assert client.put("/api/harnesses/cursor/bus-mcp", json={"enabled": True}).status_code == 401

    # 2. Paired/non-owner caller -> 403
    auth_state["authority"] = mcp_client_authority("0123456789abcdef")
    assert client.get("/api/harnesses/bus-mcp").status_code == 403
    assert client.put("/api/harnesses/cursor/bus-mcp", json={"enabled": True}).status_code == 403

    # 3. Local owner -> 200 GET / PUT enable / PUT disable / 404 unknown / 400 bad body
    auth_state["authority"] = local_owner_authority()
    listing = client.get("/api/harnesses/bus-mcp")
    assert listing.status_code == 200
    data = listing.json()
    assert data["server"] == "openprogram-sessions"
    assert len(data["targets"]) == 6

    assert client.put("/api/harnesses/unknown_agent/bus-mcp", json={"enabled": True}).status_code == 404
    assert client.put("/api/harnesses/cursor/bus-mcp", json={"enabled": "yes"}).status_code == 400

    enabled = client.put("/api/harnesses/cursor/bus-mcp", json={"enabled": True, "base_url": BASE_URL})
    assert enabled.status_code == 200
    assert enabled.json()["agent_id"] == "cursor"
    assert enabled.json()["enabled"] is True
    assert (fake_home / ".cursor" / "mcp.json").is_file()

    disabled = client.put("/api/harnesses/cursor/bus-mcp", json={"enabled": False, "base_url": BASE_URL})
    assert disabled.status_code == 200
    assert disabled.json()["enabled"] is False
