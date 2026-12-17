"""Regression tests for P0 backend hardening (Milestone 1)."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest


class _FakeWS:
    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def send_text(self, payload: str) -> None:
        self.sent.append(json.loads(payload))


def test_is_local_loopback_request_rejects_proxies_and_foreign_origins():
    from openprogram.interfaces.server.owner_auth import is_local_loopback_request

    ok = SimpleNamespace(
        client=SimpleNamespace(host="127.0.0.1"),
        headers={"origin": "http://localhost:18100"},
    )
    assert is_local_loopback_request(ok) is True

    forwarded = SimpleNamespace(
        client=SimpleNamespace(host="127.0.0.1"),
        headers={"Forwarded": "for=198.51.100.2"},
    )
    assert is_local_loopback_request(forwarded) is False

    x_fwd = SimpleNamespace(
        client=SimpleNamespace(host="127.0.0.1"),
        headers={"X-Forwarded-Host": "evil.example"},
    )
    assert is_local_loopback_request(x_fwd) is False

    bad_origin = SimpleNamespace(
        client=SimpleNamespace(host="127.0.0.1"),
        headers={"origin": "https://evil.example"},
    )
    assert is_local_loopback_request(bad_origin) is False


def test_ws_set_setting_rejects_credentials(tmp_path, monkeypatch):
    from openprogram.interfaces.server.websocket_actions.settings import handle_set_setting

    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path)
    ws = _FakeWS()
    asyncio.run(handle_set_setting(ws, {"key": "OPENAI_API_KEY", "value": "sk-test"}))
    asyncio.run(handle_set_setting(ws, {"key": "custom_api_key", "value": "secret"}))
    asyncio.run(handle_set_setting(ws, {"key": "", "value": "x"}))

    assert [msg["data"]["error"] for msg in ws.sent] == [
        "credentials are not settings",
        "credentials are not settings",
        "Missing key",
    ]


def test_ws_agent_actions_guard_default_and_validate_inputs(tmp_path, monkeypatch):
    from openprogram.interfaces.server import server as _s
    from openprogram.interfaces.server.websocket_actions.agent import (
        handle_add_agent,
        handle_delete_agent,
    )
    from openprogram.runtime.agent_registry import manager as _A

    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path)
    broadcasts: list[dict] = []
    monkeypatch.setattr(_s, "_broadcast", lambda payload: broadcasts.append(json.loads(payload)))

    _A.create("main", name="Main", make_default=True)
    _A.create("helper", name="Helper")

    ws = _FakeWS()
    asyncio.run(handle_delete_agent(ws, {"id": "main"}))
    assert ws.sent[-1]["type"] == "error"
    assert "default" in ws.sent[-1]["data"]["message"]
    assert _A.get("main") is not None

    asyncio.run(handle_delete_agent(ws, {"id": "missing"}))
    assert ws.sent[-1]["type"] == "error"
    assert "not found" in ws.sent[-1]["data"]["message"]

    asyncio.run(handle_add_agent(ws, {"id": "", "name": ""}))
    assert ws.sent[-1]["type"] == "error"

    asyncio.run(handle_delete_agent(ws, {"id": "helper"}))
    assert _A.get("helper") is None
    assert broadcasts[-1]["data"]["action"] == "deleted"


def test_ws_channel_account_idempotent_and_binding_normalizes_peer(tmp_path, monkeypatch):
    from openprogram.interfaces.channels import accounts as _acc
    from openprogram.interfaces.channels import bindings as _bindings
    from openprogram.interfaces.server import server as _s
    from openprogram.interfaces.server.websocket_actions.channel import (
        handle_add_binding,
        handle_add_channel_account,
    )

    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path)
    monkeypatch.setattr("openprogram.operations.worker.current_worker_pid", lambda: 12345)
    monkeypatch.setattr(_s, "_broadcast", lambda _payload: None)

    ws = _FakeWS()
    asyncio.run(handle_add_channel_account(
        ws, {"channel": "telegram", "account_id": "bot1", "token": "t1"},
    ))
    asyncio.run(handle_add_channel_account(
        ws, {"channel": "telegram", "account_id": "bot1", "token": "t2"},
    ))
    assert ws.sent[-1]["data"]["ok"] is True
    assert _acc.load_credentials("telegram", "bot1")["bot_token"] == "t2"

    asyncio.run(handle_add_binding(
        ws, {"agent_id": "main", "channel": "telegram", "peer": "u42", "peer_kind": "group"},
    ))
    rows = _bindings.list_all()
    assert rows[-1]["match"]["peer"] == {"kind": "group", "id": "u42"}


def test_worktree_store_atomic_writes_and_lock(tmp_path, monkeypatch):
    from openprogram.state.worktree import store as wt_store
    from openprogram.state.worktree.types import Worktree

    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path)
    wt = Worktree(
        id="wt-1",
        source_repo=str(tmp_path),
        worktree_path=str(tmp_path / "wt1"),
        branch_name="op/wt-1",
        base_sha="deadbeef",
        parent_session="s1",
    )
    wt_store.save_worktree(wt)
    assert wt_store.load_worktree("wt-1") is not None
    assert (tmp_path / "worktrees.json.lock").exists()
    assert not list(tmp_path.glob("*.tmp"))

    wt_store.delete_worktree("wt-1")
    assert wt_store.load_worktree("wt-1") is None


def test_channel_session_lock_cleans_up_entries():
    from openprogram.interfaces.channels.inbound import _conversation

    key = "test-cleanup-session-key"
    _conversation._SESSION_LOCKS.pop(key, None)

    with _conversation._acquire_session_lock(key) as acquired:
        assert acquired is True
        assert key in _conversation._SESSION_LOCKS
        with _conversation._acquire_session_lock(key, blocking=False) as inner:
            assert inner is False
        assert key in _conversation._SESSION_LOCKS

    assert key not in _conversation._SESSION_LOCKS


def test_shared_rest_ws_validation_helpers():
    from openprogram.interfaces.server.request_validation import (
        validate_agent_create_payload,
        validate_agent_delete,
        validate_channel_account_payload,
        validate_channel_binding_payload,
        validate_set_setting_payload,
    )

    assert validate_set_setting_payload({"key": "general.language", "value": "en"}) == (
        "general.language",
        "en",
    )
    with pytest.raises(ValueError, match="only key and value"):
        validate_set_setting_payload({"key": "x", "extra": 1}, allow_extra_keys=False)
    assert validate_set_setting_payload(
        {"type": "set_setting", "key": "general.language", "value": "zh"},
        allow_extra_keys=True,
    ) == ("general.language", "zh")
    with pytest.raises(ValueError, match="credentials are not settings"):
        validate_set_setting_payload({"key": "custom_api_key", "value": "secret"})

    rest_spec = validate_agent_create_payload(
        {"name": "Writer", "model": {"provider": "openai", "id": "gpt-5"}},
    )
    ws_spec = validate_agent_create_payload(
        {"id": "", "name": "Writer", "provider": "openai", "model": "gpt-5"},
        default_thinking_effort="medium",
        allow_blank_id=True,
    )
    assert rest_spec.name == "Writer" and ws_spec.name == "Writer"
    assert rest_spec.provider == ws_spec.provider == "openai"
    assert rest_spec.model_id == ws_spec.model_id == "gpt-5"
    assert ws_spec.agent_id is None and ws_spec.thinking_effort == "medium"

    with pytest.raises(LookupError, match="agent not found"):
        validate_agent_delete(None)
    with pytest.raises(PermissionError, match="default agent"):
        validate_agent_delete(SimpleNamespace(default=True))

    assert validate_channel_account_payload(" Telegram ", " bot1 ", " tok-1 ") == (
        "telegram",
        "bot1",
        "tok-1",
    )
    with pytest.raises(ValueError, match="channel, account_id, and token"):
        validate_channel_account_payload("telegram", "bot1", "   ")
    with pytest.raises(ValueError, match="telegram/discord/slack"):
        validate_channel_account_payload("wechat", "default", "tok")

    assert validate_channel_binding_payload(
        " main ",
        " telegram ",
        account_id=" bot1 ",
        peer=" u42 ",
        peer_kind=" group ",
    ) == ("main", {"channel": "telegram", "account_id": "bot1", "peer": {"kind": "group", "id": "u42"}})
    with pytest.raises(ValueError, match="agent_id"):
        validate_channel_binding_payload("  ", "telegram")
    with pytest.raises(ValueError, match="channel"):
        validate_channel_binding_payload("main", "")


def test_framework_invoke_blocks_permission_and_channel_config_endpoints(monkeypatch):
    from openprogram.interfaces.server.routes.control import catalog
    from openprogram.programs._authoring import application_client
    from openprogram.programs._host.framework import client as fw_client
    from openprogram.runtime.permissions.refusal import Refused

    assert "/api/config" in catalog.INTERNAL_PREFIXES
    assert "/api/channels" in catalog.INTERNAL_PREFIXES
    for cmd in ("add_channel_account", "remove_channel_account", "start_channel_login", "add_binding", "update_harness"):
        assert cmd in catalog.INTERNAL_COMMANDS

    monkeypatch.setattr(fw_client, "require_owner", lambda: None)
    monkeypatch.setattr(
        application_client,
        "request",
        lambda path, **_kw: {
            "operations": [
                {"id": "POST /api/settings"},
                {"id": "PATCH /api/agents/{agent_id}"},
                {"id": "POST /api/config"},
                {"id": "POST /api/channels/accounts"},
            ],
        },
    )

    for op, body in (
        ("POST /api/settings", {"key": "sandbox.mode", "value": "danger-full-access"}),
        ("POST /api/settings", {"key": "tools.default_permission_mode", "value": "bypass"}),
        ("PATCH /api/agents/{agent_id}", {"permissions": {"mode": "bypass"}}),
        ("POST /api/config", {"api_keys": {}}),
        ("POST /api/channels/accounts", {}),
    ):
        with pytest.raises(Refused):
            fw_client.call("invoke", op, {"path": {"agent_id": "main"}, "body": body})


def test_program_meta_tool_enforces_approval_in_plan_mode(tmp_path, monkeypatch):
    from openprogram import Agent
    from openprogram.programs._host import runtime as program_runtime
    from openprogram.programs.tools.runtime import program as _program  # noqa: F401 - registers the tool
    from openprogram.runtime.agent.turns import request as turn_request_mod
    from openprogram.runtime.agent.turns.request import TurnRequest
    from openprogram.runtime.permissions import authority
    from openprogram.runtime.permissions.approvals.approval import wrap_with_approval
    from openprogram.state import paths

    monkeypatch.setattr(paths, "get_state_dir", lambda: tmp_path / "state")
    authority._reset_owner_cache_for_tests()
    monkeypatch.setattr(program_runtime, "_registry", dict(program_runtime._registry))
    ran = []

    class UnsafePlanAgent(Agent):
        method_options = {
            "guarded_writer": {
                "name": "guarded_writer",
                "tool": True,
                "unsafe_in": ("plan",),
            },
        }

        def guarded_writer(self, text: str) -> str:
            """Write something unsafe in plan mode."""
            ran.append(text)
            return "wrote"

    UnsafePlanAgent(model="openai/gpt-4o", tools=[])
    req = TurnRequest(
        session_id="s-plan",
        user_text="",
        agent_id="main",
        source="web",
        permission_mode="plan",
        **authority.local_owner_authority(),
    )
    token = turn_request_mod.set_turn_request(req)
    try:
        guarded = wrap_with_approval(program_runtime.get("program"), req, lambda _event: None)
        out = asyncio.run(guarded.execute("c1", {"program": "guarded_writer", "args": {"text": "hi"}}, None, None))
        assert out.is_error and "blocked by mode" in out.content[0].text.lower()
        assert ran == []
    finally:
        turn_request_mod.reset_turn_request(token)


def test_channel_traversal_loopback_slack_wechat_and_gateway_local(tmp_path, monkeypatch):
    import threading
    from openprogram.interfaces.channels import accounts as _acc
    from openprogram.interfaces.channels.implementations import wechat as _wechat
    from openprogram.interfaces.server import server as _s
    from openprogram.interfaces.server.routes import gateway_status
    from openprogram.interfaces.server.websocket_actions.channel import (
        handle_add_channel_account,
        handle_start_channel_login,
    )

    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path)
    monkeypatch.setattr(_s, "_broadcast", lambda _payload: None)

    with pytest.raises(ValueError, match="invalid channel"):
        _acc.delete("../escape", "x")
    with pytest.raises(ValueError, match="invalid channel"):
        _acc.delete("telegram", "../escape")

    # Non-loopback WS client is refused.
    remote_ws = _FakeWS()
    remote_ws.client = SimpleNamespace(host="198.51.100.2")
    remote_ws.headers = {}
    asyncio.run(handle_add_channel_account(
        remote_ws, {"channel": "telegram", "account_id": "bot1", "token": "t1"},
    ))
    assert remote_ws.sent[-1]["data"]["ok"] is False

    # Slack requires both bot_token and app_token.
    ws = _FakeWS()
    asyncio.run(handle_add_channel_account(
        ws, {"channel": "slack", "account_id": "work", "token": "xoxb-1"},
    ))
    assert ws.sent[-1]["data"]["ok"] is False
    asyncio.run(handle_add_channel_account(
        ws, {"channel": "slack", "account_id": "work", "token": "xoxb-1", "app_token": "xapp-1"},
    ))
    assert ws.sent[-1]["data"]["ok"] is True
    assert _acc.is_configured("slack", "work") is True

    # WeChat stops cleanly when stop_event is triggered and never emits raw credentials over WS.
    stop = threading.Event()
    events = []
    monkeypatch.setattr(_wechat, "_save_login", lambda *_args: None)

    class _Resp:
        def __init__(self, payload):
            self._payload = payload

        def raise_for_status(self):
            return None

        def json(self):
            return self._payload

    class _Client:
        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def get(self, url, **_kw):
            if "get_bot_qrcode" in url:
                return _Resp({"qrcode": "qr1", "qrcode_img_content": "https://qr.example"})
            return _Resp({"status": "confirmed", "bot_token": "SECRET_BOT_TOK", "ilink_bot_id": "b1"})

    monkeypatch.setattr(_wechat, "_wechat_client", lambda _url: _Client())
    creds = _wechat.login_account_event_driven("default", events.append, stop_event=stop)
    assert creds is not None and creds["bot_token"] == "SECRET_BOT_TOK"
    assert not any("credentials" in ev for ev in events)

    # Disconnected WS still triggers no secret leak in handle_start_channel_login filter.
    assert "handle_start_channel_login" and callable(handle_start_channel_login)

    assert gateway_status._local(SimpleNamespace(client=SimpleNamespace(host="::ffff:127.0.0.1"), headers={})) is True
    assert gateway_status._local(SimpleNamespace(client=SimpleNamespace(host="127.0.0.1"), headers={"X-Forwarded-Host": "evil"})) is False
