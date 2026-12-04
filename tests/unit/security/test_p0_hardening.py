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
