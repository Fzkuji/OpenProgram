"""End-to-end integrity tests for channel bindings, aliases, broadcasts, and cleanup."""
from __future__ import annotations

import asyncio
import json
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from openprogram.interfaces.channels import accounts as _accounts
from openprogram.interfaces.channels import bindings as _bindings
from openprogram.interfaces.channels.inbound import _conversation as inbound_conv
from openprogram.interfaces.server import server as server_mod
from openprogram.interfaces.server.server import create_app
from openprogram.interfaces.server.websocket_actions import channel as ws_channel
from openprogram.interfaces.server.websocket_actions.chat import conversation_channel as CC
from openprogram.interfaces.server.websocket_actions.chat import turn as ws_turn
from openprogram.interfaces.server.websocket_actions.session import deletion as ws_deletion
from openprogram.runtime.agent_registry import session_aliases as _aliases
from openprogram.runtime.context.session_database import SessionDB


WECHAT_OWNER = "owner-wechat@im.wechat"


def _write_wechat_creds(state: Path, account: str, user_id: str) -> None:
    path = state / "channels" / "wechat" / "accounts" / account / "credentials.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"bot_token": "tok", "ilink_bot_id": "bot", "ilink_user_id": user_id}),
        encoding="utf-8",
    )


class _RecordingWS:
    client = None

    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def send_text(self, payload: str) -> None:
        self.sent.append(json.loads(payload))


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    state = tmp_path / "state"
    state.mkdir()
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: state)
    db = SessionDB(tmp_path / "sessions.sqlite")
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: db)
    _write_wechat_creds(state, "default", WECHAT_OWNER)

    broadcasts: list[tuple[dict, object]] = []

    def _fake_broadcast(raw: str, *, exclude=None) -> None:
        broadcasts.append((json.loads(raw), exclude))

    monkeypatch.setattr(server_mod, "_sessions", {})
    monkeypatch.setattr(server_mod, "_sessions_lock", threading.RLock(), raising=False)
    monkeypatch.setattr(server_mod, "_broadcast", _fake_broadcast)
    monkeypatch.setattr(server_mod, "_default_agent_id", lambda: "main")
    monkeypatch.setattr(server_mod, "_log", lambda *_a, **_k: None)
    monkeypatch.setattr(inbound_conv._agents, "get", lambda _agent_id: object())

    return SimpleNamespace(tmp=tmp_path, state=state, db=db, broadcasts=broadcasts)


def test_ws_set_conversation_channel_works_when_session_only_in_db_and_broadcasts(env) -> None:
    db = env.db
    db.create_session("db_only", "main", title="Unloaded")
    ws = _RecordingWS()

    asyncio.run(CC.handle_set_conversation_channel(ws, {
        "session_id": "db_only",
        "channel": "WeChat",
    }))

    assert len(ws.sent) == 1
    reply = ws.sent[0]
    assert reply["type"] == "session_channel_updated"
    assert reply["data"]["ok"] is True
    assert reply["data"]["session_id"] == "db_only"
    assert reply["data"]["channel"] == "wechat"
    assert reply["data"]["account_id"] == "default"
    assert reply["data"]["peer"] == WECHAT_OWNER

    # Broadcast reaches other clients excluding caller `ws`.
    assert len(env.broadcasts) == 1
    bc_frame, excluded = env.broadcasts[0]
    assert bc_frame == reply
    assert excluded is ws

    sess = db.get_session("db_only")
    assert (sess["channel"], sess["account_id"], sess["peer_id"]) == ("wechat", "default", WECHAT_OWNER)
    assert sess["peer"] == {"kind": "direct", "id": WECHAT_OWNER}
    assert _aliases.lookup("wechat", "default", {"kind": "direct", "id": WECHAT_OWNER}) == ("main", "db_only")


def test_rebinding_broadcasts_eviction_and_unbind_clears_peer_display(env) -> None:
    db = env.db
    db.create_session("s_old", "main", title="Old")
    db.create_session("s_new", "main", title="New")
    with server_mod._sessions_lock:
        server_mod._sessions["s_old"] = {"id": "s_old", "agent_id": "main"}
        server_mod._sessions["s_new"] = {"id": "s_new", "agent_id": "main"}

    ws1 = _RecordingWS()
    asyncio.run(CC.handle_set_conversation_channel(ws1, {
        "session_id": "s_old",
        "channel": "wechat",
        "account_id": "default",
        "peer_display": "Owner Display",
    }))
    assert db.get_session("s_old")["peer_display"] == "Owner Display"
    assert server_mod._sessions["s_old"]["peer_display"] == "Owner Display"

    env.broadcasts.clear()
    ws2 = _RecordingWS()
    asyncio.run(CC.handle_set_conversation_channel(ws2, {
        "session_id": "s_new",
        "channel": "wechat",
        "account_id": "default",
    }))

    # Both ws2 and broadcasts receive eviction for s_old + bind for s_new.
    assert [f["data"]["session_id"] for f in ws2.sent] == ["s_old", "s_new"]
    assert ws2.sent[0]["data"]["channel"] is None
    assert ws2.sent[0]["data"]["evicted_by"] == "s_new"
    assert ws2.sent[1]["data"]["peer"] == WECHAT_OWNER
    assert [f["data"]["session_id"] for f, _ in env.broadcasts] == ["s_old", "s_new"]
    assert server_mod._sessions["s_old"]["peer_display"] is None
    assert not db.get_session("s_old").get("peer_display")

    # Unbinding clears peer_display and peer in both DB and memory.
    asyncio.run(CC.handle_set_conversation_channel(ws2, {
        "session_id": "s_new",
        "channel": "",
        "peer_display": "stale",
    }))
    assert server_mod._sessions["s_new"]["channel"] is None
    assert server_mod._sessions["s_new"]["peer"] is None
    assert server_mod._sessions["s_new"]["peer_display"] is None
    sess_new = db.get_session("s_new")
    assert not sess_new.get("channel")
    assert not sess_new.get("peer_display")


def test_bind_draft_channel_broadcasts_eviction_and_new_binding(env) -> None:
    db = env.db
    db.create_session("s_old", "main")
    db.create_session("s_draft", "main")
    CC.bind_conversation_channel(server_mod, "s_old", "wechat", "default")
    env.broadcasts.clear()

    req = SimpleNamespace(
        session_id="s_draft",
        cmd={"channel": "wechat", "account_id": "default"},
    )
    ws_turn._bind_draft_channel(server_mod, req)

    assert [f["data"]["session_id"] for f, _ in env.broadcasts] == ["s_old", "s_draft"]
    assert env.broadcasts[0][0]["data"]["evicted_by"] == "s_draft"
    assert env.broadcasts[1][0]["data"]["peer"] == WECHAT_OWNER


def test_remove_channel_account_cleans_bindings_aliases_and_sessions_ws_and_rest(env, monkeypatch) -> None:
    db = env.db
    monkeypatch.setattr("openprogram.operations.worker.current_worker_pid", lambda: 1)
    monkeypatch.setattr("openprogram.operations.worker.spawn_detached", lambda: 0)

    _accounts.create("wechat", "work")
    _write_wechat_creds(env.state, "work", "work-owner@im.wechat")
    _bindings.add("main", {"channel": "WeChat", "account_id": "work"})
    db.create_session("s_bound", "main")
    with server_mod._sessions_lock:
        server_mod._sessions["s_bound"] = {"id": "s_bound", "agent_id": "main"}
    CC.bind_conversation_channel(server_mod, "s_bound", "wechat", "work", peer_display="Work")
    env.broadcasts.clear()

    ws = _RecordingWS()
    asyncio.run(ws_channel.handle_remove_channel_account(ws, {
        "channel": "WeChat",
        "account_id": "work",
    }))

    assert ws.sent[-1]["data"] == {"ok": True, "channel": "wechat", "account_id": "work"}
    assert _bindings.list_all() == []
    assert _aliases.list_all() == []
    assert not db.get_session("s_bound").get("channel")
    assert server_mod._sessions["s_bound"]["channel"] is None
    assert server_mod._sessions["s_bound"]["peer_display"] is None
    assert any(
        f.get("type") == "session_channel_updated"
        and f["data"]["session_id"] == "s_bound"
        and f["data"]["channel"] is None
        for f, _ in env.broadcasts
    )

    # Also verify REST DELETE /api/channels/accounts & /api/channels/bindings.
    _accounts.create("telegram", "bot1")
    binding = _bindings.add("main", {"channel": "telegram", "account_id": "bot1"})
    db.create_session("s_rest", "main")
    CC.bind_conversation_channel(server_mod, "s_rest", "telegram", "bot1", peer="u1")

    app = create_app()
    with TestClient(
        app,
        base_url="http://127.0.0.1:18100",
        client=("127.0.0.1", 50000),
        headers={"Authorization": f"Bearer {app.state.owner_auth.token}"},
    ) as client:
        env.broadcasts.clear()
        resp_del_bind = client.delete(f"/api/channels/bindings/{binding['id']}")
        assert resp_del_bind.status_code == 200
        assert any(
            f.get("type") == "binding_changed" and f["data"]["action"] == "removed"
            for f, _ in env.broadcasts
        )

        # Recreate another binding to ensure REST remove_account cleans everything up (mixed-case channel).
        _bindings.add("main", {"channel": "telegram", "account_id": "bot1"})
        env.broadcasts.clear()
        resp_del_acct = client.delete("/api/channels/accounts/Telegram/bot1")
        assert resp_del_acct.status_code == 200
        assert resp_del_acct.json() == {"ok": True, "channel": "telegram", "account_id": "bot1"}
        assert _bindings.list_all() == []
        assert _aliases.list_all() == []
        assert not db.get_session("s_rest").get("channel")
        assert not db.get_session("s_rest").get("peer_id")
        assert any(
            f.get("type") == "session_channel_updated"
            and f["data"]["session_id"] == "s_rest"
            and f["data"]["channel"] is None
            for f, _ in env.broadcasts
        )


def test_delete_session_and_tombstone_route_self_heal_stale_aliases(env, monkeypatch) -> None:
    db = env.db
    db.create_session("s_del", "main")
    db.append_message("s_del", {"id": "u1", "role": "user", "content": "hi"})
    db.set_head("s_del", "u1")
    _aliases.attach(
        channel="wechat", account_id="default", peer_kind="direct", peer_id="alice",
        agent_id="main", session_id="s_del",
    )
    monkeypatch.setattr(ws_deletion, "_close_browser_tabs", lambda _sid: None)
    monkeypatch.setattr(ws_deletion, "_remove_instances", lambda _sid: None)

    asyncio.run(ws_deletion.delete_sessions(["s_del"]))
    ws_deletion.after_deletion(["s_del"])
    assert _aliases.list_for_session("s_del") == []

    # Even if another process wrote an alias targeting a tombstoned session,
    # inbound `_route` detaches it and falls back cleanly.
    _aliases.attach(
        channel="wechat", account_id="default", peer_kind="direct", peer_id="alice",
        agent_id="main", session_id="s_del",
    )
    monkeypatch.setattr(inbound_conv._bindings, "route", lambda *_a: "main")
    monkeypatch.setattr(inbound_conv, "_session_key_for_agent", lambda *_a: "fresh_fallback")
    monkeypatch.setattr(inbound_conv, "_apply_reset_policy", lambda _ag, key: key)

    agent_id, session_key, base_key = inbound_conv._route(
        "wechat", "default", {"kind": "direct", "id": "alice"},
    )
    assert (agent_id, session_key, base_key) == ("main", "fresh_fallback", "fresh_fallback")
    assert _aliases.lookup("wechat", "default", {"kind": "direct", "id": "alice"}) is None


def test_alias_validation_detach_meta_cleanup_and_concurrency(env) -> None:
    db = env.db
    with pytest.raises(ValueError):
        _aliases.attach(
            channel="", account_id="default", peer_kind="direct", peer_id="alice",
            agent_id="main", session_id="s1",
        )
    with pytest.raises(ValueError):
        _aliases.attach(
            channel="wechat", account_id="default", peer_kind="direct", peer_id="",
            agent_id="main", session_id="s1",
        )

    db.create_session("s1", "main")
    db.create_session("s2", "main")
    _aliases.attach(
        channel="WeChat", account_id="default", peer_kind="direct", peer_id="alice",
        agent_id="main", session_id="s1",
    )
    assert db.get_session("s1")["channel"] == "wechat"

    # Re-attaching same peer to s2 clears stale channel meta on s1 when s1 holds no other peers.
    _aliases.attach(
        channel="wechat", account_id="default", peer_kind="direct", peer_id="alice",
        agent_id="main", session_id="s2",
    )
    assert not db.get_session("s1").get("channel")
    assert db.get_session("s2")["channel"] == "wechat"

    # Explicit detach clears DB meta on s2.
    _aliases.detach(channel="WeChat", account_id="default", peer_kind="direct", peer_id="alice")
    assert not db.get_session("s2").get("channel")

    # Concurrent multi-thread writes preserve every distinct peer/binding cleanly.
    errors: list[Exception] = []

    def _worker(idx: int) -> None:
        try:
            _aliases.attach(
                channel="telegram", account_id="work", peer_kind="direct",
                peer_id=f"peer-{idx}", agent_id="main", session_id="s1",
            )
            _bindings.add("main", {"channel": "Telegram", "account_id": "work",
                                   "peer": {"kind": "direct", "id": f"peer-{idx}"}})
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)

    assert errors == []
    assert len(_aliases.list_for_session("s1")) == 12
    assert len(_bindings.list_all()) == 12


def test_agent_deletion_cleans_bindings_and_aliases(env, monkeypatch) -> None:
    from openprogram.runtime.agent_registry import manager as agent_mgr

    monkeypatch.undo()
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: env.state)
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: env.db)

    agent_mgr.create("main", name="Main", make_default=True)
    agent_mgr.create("worker", name="Worker")
    env.db.create_session("s_worker", "worker")
    _bindings.add("worker", {"channel": "telegram", "account_id": "bot1"})
    _bindings.add("main", {"channel": "wechat", "account_id": "default"})
    _aliases.attach(
        channel="telegram", account_id="bot1", peer_kind="direct", peer_id="u9",
        agent_id="worker", session_id="s_worker",
    )

    agent_mgr.delete("worker")

    assert _bindings.list_for_agent("worker") == []
    assert len(_bindings.list_for_agent("main")) == 1
    assert _aliases.list_for_session("s_worker") == []
    sess = env.db.get_session("s_worker")
    assert not sess.get("channel")
    assert not sess.get("peer_id")


def test_bindings_normalization_conflicts_wildcards_and_corrupt_json(env) -> None:
    # Corrupt JSON & malformed payloads do not crash reads.
    _bindings._path().write_text("{bad json", encoding="utf-8")
    assert _bindings.list_all() == []
    _bindings._path().write_text(
        json.dumps({"v": 1, "bindings": "not-a-list"}),
        encoding="utf-8",
    )
    assert _bindings.list_all() == []
    _bindings._path().write_text(
        json.dumps({"v": 1, "bindings": [
            {"agent_id": "a1", "match": {"channel": " Telegram ", "peer": {"kind": " Group ", "id": " g1 "}}, "created_at": "bad"},
        ]}),
        encoding="utf-8",
    )
    assert _bindings.route("telegram", "default", {"kind": "group", "id": " g1 "}) == "a1"

    # Conflicting identical match replaces the old agent binding rather than creating a dead rule.
    _bindings._path().unlink()
    b1 = _bindings.add("agent_a", {"channel": "Telegram", "account_id": "work", "peer": {"kind": "Group", "id": " 42 "}})
    b2 = _bindings.add("agent_b", {"channel": "telegram", "account_id": "work", "peer": {"kind": "group", "id": "42"}})
    assert b2["id"] != b1["id"]
    assert len(_bindings.list_all()) == 1
    assert _bindings.route("telegram", "work", {"kind": "group", "id": "42"}) == "agent_b"

    # Deleting default account must NOT drop channel-wide wildcard rules (omitted account_id).
    _bindings.add("agent_a", {"channel": "wechat"})
    _bindings.add("agent_b", {"channel": "wechat", "account_id": "default"})
    assert _bindings.remove_for_account("WeChat", "default") == 1
    remaining = [r["match"] for r in _bindings.list_all() if r["match"].get("channel") == "wechat"]
    assert remaining == [{"channel": "wechat"}]


def test_aliases_corrupt_json_normalization_and_multi_alias_repoint(env) -> None:
    # Corrupt JSON / malformed peer payloads are tolerated cleanly.
    _aliases._path().write_text("{corrupt", encoding="utf-8")
    assert _aliases.list_all() == []
    _aliases._path().write_text(
        json.dumps({"v": 1, "aliases": [
            {"channel": "WeChat", "account_id": "default", "peer": "bad", "agent_id": "main", "session_id": "s1"},
            {"channel": "WeChat", "account_id": " default ", "peer": {"kind": " Direct ", "id": " u1 "}, "agent_id": "main", "session_id": "s1", "created_at": "bad"},
        ]}),
        encoding="utf-8",
    )
    assert _aliases.lookup("wechat", "default", {"kind": "direct", "id": "u1"}) == ("main", "s1")

    _aliases._path().unlink()
    env.db.create_session("s1", "main")
    env.db.create_session("s2", "main")
    _aliases.attach(channel="telegram", account_id="work", peer_kind="direct", peer_id="carol", agent_id="main", session_id="s1")
    _aliases.attach(channel="telegram", account_id="work", peer_kind="direct", peer_id="alice", agent_id="main", session_id="s1")
    assert env.db.get_session("s1")["peer_id"] == "alice"

    # Detaching alice repoints s1 to its remaining alias carol instead of wiping the channel.
    _aliases.detach(channel="Telegram", account_id="work", peer_kind="Direct", peer_id=" alice ")
    sess = env.db.get_session("s1")
    assert sess["channel"] == "telegram"
    assert sess["peer_id"] == "carol"

    # Cross-account / multi-alias detach via WS keeps memory & broadcast aligned with DB.
    _aliases.attach(channel="telegram", account_id="work", peer_kind="direct", peer_id="dave", agent_id="main", session_id="s1")
    _aliases.attach(channel="wechat", account_id="default", peer_kind="direct", peer_id="wx1", agent_id="main", session_id="s1")
    # Rebind s1 back to telegram:work (carol) as current DB meta, with dave also on telegram:work.
    _aliases.attach(channel="telegram", account_id="work", peer_kind="direct", peer_id="dave", agent_id="main", session_id="s1")
    with server_mod._sessions_lock:
        server_mod._sessions["s1"] = {"id": "s1", "agent_id": "main", "channel": "telegram", "account_id": "work", "peer": "dave"}
    env.broadcasts.clear()
    ws = _RecordingWS()
    asyncio.run(ws_channel.handle_detach_session(ws, {
        "channel": "telegram", "account_id": "work", "peer_kind": "direct", "peer_id": "dave",
    }))
    assert env.db.get_session("s1")["peer_id"] == "carol"
    assert server_mod._sessions["s1"]["channel"] == "telegram"
    assert server_mod._sessions["s1"]["peer"] == "carol"
    assert env.broadcasts[-1][0]["type"] == "session_channel_updated"
    assert env.broadcasts[-1][0]["data"]["peer"] == "carol"


def test_accounts_read_does_not_create_phantom_dir_and_normalizes_case(env, monkeypatch, caplog) -> None:
    import typing
    from openprogram.state.secrets.envelope import EnvelopeDecryptionError

    assert typing.get_type_hints(ws_channel._sync_alias_session_memory)["channel"] is not None

    ghost = env.state / "channels" / "telegram" / "accounts" / "ghost"
    assert _accounts.get("telegram", "ghost") is None
    assert _accounts.is_enabled("telegram", "ghost") is False
    assert _accounts.is_configured("telegram", "ghost") is False
    assert not ghost.exists()

    assert _accounts.owner_peer_id("WeChat", "default") == WECHAT_OWNER
    _accounts.create("wechat", "alt")
    _write_wechat_creds(env.state, "alt", "alt-owner@im.wechat")
    _accounts.set_enabled("WeChat", "alt", False)
    assert _accounts.is_enabled("wechat", "alt") is False
    _accounts.delete("WeChat", "alt")
    assert _accounts.get("wechat", "alt") is None

    # Corrupt / undecryptable credentials log warning cleanly without NameError.
    _accounts.create("telegram", "enc")
    monkeypatch.setattr(
        _accounts, "_decode_creds_bytes",
        lambda *_a, **_k: (_ for _ in ()).throw(EnvelopeDecryptionError("bad key")),
    )
    with caplog.at_level("WARNING"):
        assert _accounts.load_credentials("telegram", "enc") == {}
    assert "failed decrypting channel credentials" in caplog.text
