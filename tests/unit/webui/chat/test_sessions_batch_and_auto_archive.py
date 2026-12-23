"""Unit tests for M4 batch session lifecycle, safe stale/auto-archiving, and auto-unarchive."""
from __future__ import annotations

import asyncio
import json
import time
import types

import pytest

from openprogram.interfaces.server.websocket_actions import project as project_actions
from openprogram.interfaces.server.websocket_actions.chat import turn_launch
from openprogram.interfaces.server.websocket_actions.session import ACTIONS, batch
from openprogram.state.settings import SETTINGS


class _FakeDB:
    def __init__(self, rows: list[dict]):
        self._rows = {r["id"]: dict(r) for r in rows}
        self.deleted: list[str] = []

    def list_sessions(self, *, limit: int = 100, include_archived: bool = False, **_kw) -> list[dict]:
        rows = [dict(r) for r in self._rows.values()]
        if not include_archived:
            rows = [r for r in rows if not r.get("archived")]
        return rows[:limit]

    def get_session(self, session_id: str) -> dict | None:
        row = self._rows.get(session_id)
        return dict(row) if row else None

    def update_session(self, session_id: str, **fields) -> None:
        if session_id in self._rows:
            self._rows[session_id].update(fields)

    def delete_session(self, session_id: str) -> None:
        self._rows.pop(session_id, None)
        self.deleted.append(session_id)


class _FakeWS:
    def __init__(self):
        self.sent: list[dict] = []

    async def send_text(self, payload: str) -> None:
        self.sent.append(json.loads(payload))


def _patch_server(monkeypatch, db: _FakeDB):
    from openprogram.interfaces.server import server as _s

    broadcasts: list[dict] = []
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: db)
    monkeypatch.setattr(_s, "_broadcast", lambda msg: broadcasts.append(json.loads(msg)))
    monkeypatch.setattr(_s, "_stop_session_work", lambda *_a, **_kw: None)
    monkeypatch.setattr(_s, "_cleanup_session_resources", lambda *_a, **_kw: None)
    monkeypatch.setattr(_s, "_log", lambda *_a, **_kw: None)
    monkeypatch.setattr(batch, "_close_browser_tabs", lambda _sid: None)
    monkeypatch.setattr(batch, "_remove_conversation_instances", lambda *_ids: None)
    monkeypatch.setattr(batch, "_projects_changed", lambda *_a, **_kw: None)

    sync_calls: list[tuple[str, bool]] = []
    goal_calls: list[tuple[str, bool]] = []
    monkeypatch.setattr(
        "openprogram.runtime.conversation.always_on.runtime.archive_changed",
        lambda sid, archived: goal_calls.append((sid, archived)),
    )
    monkeypatch.setattr(
        "openprogram.runtime.harnesses.archive_sync.schedule_sync",
        lambda sid, archived: sync_calls.append((sid, archived)),
    )

    async def _direct_run(_sid, fn, *args, **kwargs):
        return fn(*args, **kwargs)

    monkeypatch.setattr(batch, "run_for_conversation", _direct_run)
    monkeypatch.setattr(project_actions, "run_for_conversation", _direct_run)
    return _s, broadcasts, sync_calls, goal_calls


def test_actions_registered_and_settings_present():
    assert "archive_stale_sessions" in ACTIONS
    assert "batch_update_sessions" in ACTIONS
    assert "batch_delete_sessions" in ACTIONS

    by_key = {s.key: s for s in SETTINGS}
    assert by_key["sessions.auto_archive_after_days"].default == "0"
    assert by_key["sessions.auto_archive_after_days"].group == "Sessions"
    assert by_key["sessions.auto_archive_after_days"].choice_labels["0"] == ("Off", "关闭")
    assert by_key["sessions.auto_archive_after_days"].choice_labels["30"] == ("30 days", "30 天")
    assert by_key["sessions.auto_archive_sync_external"].default is False
    assert by_key["sessions.auto_archive_sync_external"].group == "Sessions"


def test_has_active_always_on_goal(monkeypatch):
    monkeypatch.setattr(
        "openprogram.runtime.conversation.always_on.runtime.agent_for_session",
        lambda sid: types.SimpleNamespace(always_on={"enabled": sid == "s-goal"}),
    )
    monkeypatch.setattr(
        "openprogram.runtime.conversation.always_on.runtime._standing_work",
        lambda: types.SimpleNamespace(summary=lambda sid: "monitor" if sid == "s-goal" else None),
    )
    assert batch.has_active_always_on_goal("s-goal") is True
    assert batch.has_active_always_on_goal("s-plain") is False


def test_stale_archive_exemptions_and_selection():
    now = 1_750_000_000.0
    cutoff = now - 30 * 86400
    rows = [
        {"id": "old-eligible", "updated_at": cutoff - 10, "created_at": cutoff - 20},
        {"id": "old-pinned", "updated_at": cutoff - 10, "pinned": True},
        {"id": "old-unread", "updated_at": cutoff - 10, "unread": True},
        {"id": "old-needs", "updated_at": cutoff - 10, "needs_input": True},
        {"id": "old-running", "updated_at": cutoff - 10},
        {"id": "old-current", "updated_at": cutoff - 10},
        {"id": "old-goal", "updated_at": cutoff - 10},
        {"id": "recent", "updated_at": cutoff + 60},
        {"id": "already-arch", "updated_at": cutoff - 10, "archived": True},
    ]
    eligible, protected = batch.select_stale_candidates(
        rows,
        cutoff_ts=cutoff,
        running_ids={"old-running"},
        current_session_id="old-current",
        goal_checker=lambda sid: sid == "old-goal",
    )
    assert eligible == ["old-eligible"]
    assert protected == 6


def test_archive_stale_sessions_dry_run_and_execute(monkeypatch):
    now = time.time()
    old_ts = now - 45 * 86400
    db = _FakeDB([
        {"id": "s-old-1", "updated_at": old_ts},
        {"id": "s-old-2", "updated_at": old_ts},
        {"id": "s-pinned", "updated_at": old_ts, "pinned": True},
        {"id": "s-new", "updated_at": now - 60},
    ])
    _s, broadcasts, sync_calls, goal_calls = _patch_server(monkeypatch, db)
    monkeypatch.setattr(batch, "has_active_always_on_goal", lambda _sid: False)

    ws = _FakeWS()
    asyncio.run(batch.handle_archive_stale_sessions(ws, {
        "action": "archive_stale_sessions",
        "request_id": "req-1",
        "older_than_days": 30,
        "dry_run": True,
    }))
    res = ws.sent[-1]["data"]
    assert res["ok"] is True
    assert res["request_id"] == "req-1"
    assert res["action"] == "archive_stale_sessions"
    assert res["dry_run"] is True
    assert set(res["session_ids"]) == {"s-old-1", "s-old-2"}
    assert res["count"] == 2
    assert res["protected_count"] == 1
    assert broadcasts == []
    assert not db.get_session("s-old-1").get("archived")

    asyncio.run(batch.handle_archive_stale_sessions(ws, {
        "action": "archive_stale_sessions",
        "request_id": "req-2",
        "older_than_days": 30,
        "dry_run": False,
    }))
    res2 = ws.sent[-1]["data"]
    assert res2["ok"] is True
    assert res2["dry_run"] is False
    assert set(res2["session_ids"]) == {"s-old-1", "s-old-2"}
    assert db.get_session("s-old-1")["archived"] is True
    assert db.get_session("s-old-2")["archived"] is True
    assert len(broadcasts) == 1
    assert broadcasts[0]["type"] == "sessions_batch_updated"
    assert set(broadcasts[0]["data"]["ids"]) == {"s-old-1", "s-old-2"}
    assert broadcasts[0]["data"]["patch"] == {"archived": True}
    assert len(broadcasts[0]["data"]["items"]) == 2
    assert len(goal_calls) == 2
    assert len(sync_calls) == 2


def test_batch_update_and_delete_sessions(monkeypatch):
    db = _FakeDB([
        {"id": "s-1", "archived": False},
        {"id": "s-2", "archived": False},
        {"id": "s-3", "archived": False},
    ])
    _s, broadcasts, sync_calls, _goal_calls = _patch_server(monkeypatch, db)
    ws = _FakeWS()

    asyncio.run(batch.handle_batch_update_sessions(ws, {
        "action": "batch_update_sessions",
        "request_id": "req-upd",
        "session_ids": ["s-1", "s-2", "s-1"],
        "archived": True,
    }))
    upd_reply = ws.sent[-1]["data"]
    assert upd_reply["ok"] is True
    assert upd_reply["session_ids"] == ["s-1", "s-2"]
    assert db.get_session("s-1")["archived"] is True
    assert db.get_session("s-2")["archived"] is True
    assert db.get_session("s-3")["archived"] is False
    assert len(sync_calls) == 2
    assert broadcasts[-1]["type"] == "sessions_batch_updated"

    asyncio.run(batch.handle_batch_delete_sessions(ws, {
        "action": "batch_delete_sessions",
        "request_id": "req-del",
        "session_ids": ["s-1", "s-3"],
    }))
    del_reply = ws.sent[-1]["data"]
    assert del_reply["ok"] is True
    assert del_reply["session_ids"] == ["s-1", "s-3"]
    assert db.deleted == ["s-1", "s-3"]
    assert db.get_session("s-1") is None
    assert db.get_session("s-2") is not None
    assert broadcasts[-1] == {"type": "sessions_batch_deleted", "data": {"session_ids": ["s-1", "s-3"]}}


def test_archive_project_chats_respects_older_than_days(monkeypatch):
    now = time.time()
    db = _FakeDB([
        {"id": "p-old", "updated_at": now - 40 * 86400, "archived": False},
        {"id": "p-new", "updated_at": now - 60, "archived": False},
    ])
    _s, broadcasts, _sync, _goal = _patch_server(monkeypatch, db)
    monkeypatch.setattr(batch, "has_active_always_on_goal", lambda _sid: False)
    fake_proj = types.SimpleNamespace(id="proj-1", is_default=False)
    monkeypatch.setattr("openprogram.state.store.project.project_store.conversation_ids", lambda pid: ["p-old", "p-new"])
    monkeypatch.setattr("openprogram.state.store.project.project_store.get_project", lambda pid: fake_proj if pid == "proj-1" else None)
    monkeypatch.setattr(project_actions, "_projects_changed", lambda *_a, **_kw: None)

    ws = _FakeWS()
    asyncio.run(project_actions.handle_project_operation(ws, {
        "action": "archive_project_chats",
        "project_id": "proj-1",
        "older_than_days": 30,
    }))
    reply = ws.sent[-1]
    assert reply["type"] == "archive_project_chats_result"
    assert reply["data"]["ok"] is True
    assert reply["data"]["session_ids"] == ["p-old"]
    assert db.get_session("p-old")["archived"] is True
    assert db.get_session("p-new")["archived"] is False
    assert broadcasts[-1]["type"] == "sessions_batch_updated"


def test_auto_unarchive_on_turn_and_background_loop(monkeypatch):
    now = time.time()
    db = _FakeDB([
        {"id": "arch-1", "archived": True, "updated_at": now - 5 * 86400},
        {"id": "stale-1", "archived": False, "updated_at": now - 40 * 86400},
    ])
    _s, _broadcasts, sync_calls, goal_calls = _patch_server(monkeypatch, db)
    with _s._sessions_lock:
        _s._sessions["arch-1"] = {"archived": True}

    turn_launch._auto_unarchive_on_turn(_s, "arch-1")
    assert db.get_session("arch-1")["archived"] is False
    assert _s._sessions["arch-1"]["archived"] is False
    assert ("arch-1", False) in goal_calls
    assert ("arch-1", False) in sync_calls

    monkeypatch.setattr(batch, "has_active_always_on_goal", lambda _sid: False)
    monkeypatch.setattr(
        "openprogram.state.user.config.read_config",
        lambda: {"sessions": {"auto_archive_after_days": "30", "auto_archive_sync_external": False}},
    )
    archived = asyncio.run(batch.run_auto_archive_once())
    assert archived == ["stale-1"]
    assert db.get_session("stale-1")["archived"] is True
    # Background auto-archive default skips per-session external CLI archive sync
    assert ("stale-1", True) not in sync_calls

    # Shared auto_unarchive_session helper restores archived sessions across HTTP/inbound paths
    assert db.get_session("stale-1")["archived"] is True
    assert batch.auto_unarchive_session("stale-1") is True
    assert db.get_session("stale-1")["archived"] is False
    assert batch.auto_unarchive_session("stale-1") is False
