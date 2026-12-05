"""Unit tests for Telegram-style session list pagination, single-row upsert, and incremental remote sync."""
from __future__ import annotations

import asyncio
import json
import types

import pytest

from openprogram.interfaces.server.remote_machines import links
from openprogram.interfaces.server.websocket_actions.session import listing


class _FakeDB:
    def __init__(self, rows: list[dict]):
        self._rows = {r["id"]: dict(r) for r in rows}

    def list_sessions(self, *, limit: int = 100, include_archived: bool = False, **_kw) -> list[dict]:
        rows = [dict(r) for r in self._rows.values()]
        if not include_archived:
            rows = [r for r in rows if not r.get("archived")]
        rows.sort(key=lambda r: r.get("updated_at") or 0, reverse=True)
        return rows[:limit]

    def get_session(self, session_id: str) -> dict | None:
        row = self._rows.get(session_id)
        return dict(row) if row else None


def _make_rows():
    rows = []
    # 10 active regular sessions with timestamps 100..109 (some ties at 105)
    for i in range(10):
        rows.append({
            "id": f"s-{i}",
            "title": f"Session {i}",
            "created_at": 100 + i,
            "updated_at": 105 if i in (4, 5) else 100 + i,
            "pinned": i == 0,  # oldest active row is pinned -> priority
            "archived": False,
            "unread": i == 1,  # second oldest is unread -> priority
        })
    # 3 archived sessions
    for i in range(3):
        rows.append({
            "id": f"arch-{i}",
            "title": f"Archived {i}",
            "created_at": 50 + i,
            "updated_at": 50 + i,
            "archived": True,
        })
    return rows


def test_build_sessions_page_priority_and_cursor_pagination(monkeypatch):
    fake_db = _FakeDB(_make_rows())
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: fake_db)
    monkeypatch.setattr(listing, "_project_name_map", lambda: ({"s-9": "Alpha"}, "Home"))
    monkeypatch.setattr(listing, "_running_session_ids", lambda: {"s-2"})
    monkeypatch.setattr("openprogram.interfaces.server.server_runtime.app_activity.current", lambda _sid: None)

    page1 = listing.build_sessions_page(local_only=True, include_archived=False, limit=5)
    ids1 = [r["id"] for r in page1["rows"]]
    assert page1["archived_count"] == 3
    assert page1["total_active"] == 10
    assert page1["has_more"] is True
    # Priority rows (s-0 pinned, s-1 unread, s-2 running) MUST appear on page 1
    assert {"s-0", "s-1", "s-2"}.issubset(set(ids1))
    # Remaining 2 slots filled by newest non-priority (s-9, s-8)
    assert {"s-9", "s-8"}.issubset(set(ids1))
    assert len(ids1) == 5

    # Page 2 fetches older rows using next_cursor and exclude_ids
    page2 = listing.build_sessions_page(
        local_only=True,
        include_archived=False,
        limit=3,
        before_ts=page1["next_cursor"],
        exclude_ids=ids1,
    )
    ids2 = [r["id"] for r in page2["rows"]]
    assert len(ids2) == 3
    assert set(ids1).isdisjoint(set(ids2))
    assert page2["has_more"] is True

    # Page 3 exhausts remaining active sessions (handling tied updated_at=105 cleanly)
    page3 = listing.build_sessions_page(
        local_only=True,
        include_archived=False,
        limit=10,
        before_ts=page2["next_cursor"],
        exclude_ids=ids1 + ids2,
    )
    ids3 = [r["id"] for r in page3["rows"]]
    assert page3["has_more"] is False
    assert sorted(ids1 + ids2 + ids3) == sorted(f"s-{i}" for i in range(10))


def test_handle_list_sessions_backward_compat_and_paged_envelope(monkeypatch):
    fake_db = _FakeDB(_make_rows())
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: fake_db)
    monkeypatch.setattr(listing, "_project_name_map", lambda: ({}, "Home"))
    monkeypatch.setattr(listing, "_running_session_ids", lambda: set())
    monkeypatch.setattr("openprogram.interfaces.server.server_runtime.app_activity.current", lambda _sid: None)

    sent: list[dict] = []

    class _FakeWS:
        async def send_text(self, text: str) -> None:
            sent.append(json.loads(text))

    # Legacy caller omits include_archived and limit -> returns all 13 rows
    asyncio.run(listing.handle_list_sessions(_FakeWS(), {"action": "list_sessions"}))
    assert len(sent[-1]["data"]) == 13
    assert sent[-1]["archived_count"] == 3
    assert sent[-1]["include_archived"] is True
    assert sent[-1]["append"] is False

    # Web initial load passes include_archived=False, limit=4
    asyncio.run(listing.handle_list_sessions(_FakeWS(), {
        "action": "list_sessions",
        "include_archived": False,
        "limit": 4,
    }))
    assert len(sent[-1]["data"]) == 4
    assert sent[-1]["include_archived"] is False
    assert sent[-1]["has_more"] is True
    assert sent[-1]["archived_count"] == 3


def test_broadcast_session_upsert_and_remote_incremental_frames(monkeypatch):
    fake_db = _FakeDB(_make_rows())
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: fake_db)
    monkeypatch.setattr(listing, "_project_name_map", lambda: ({"s-9": "Alpha"}, "Home"))
    monkeypatch.setattr("openprogram.interfaces.server.server_runtime.app_activity.current", lambda _sid: None)

    broadcasts: list[dict] = []
    from openprogram.interfaces.server import server as _s
    monkeypatch.setattr(_s, "_broadcast", lambda payload: broadcasts.append(json.loads(payload)))

    listing.broadcast_session_upsert("s-9")
    assert len(broadcasts) == 1
    assert broadcasts[0]["type"] == "session_updated"
    assert broadcasts[0]["data"]["id"] == "s-9"
    assert broadcasts[0]["data"]["project"] == "Alpha"
    assert broadcasts[0]["data"]["updated_at"] == 109

    # broadcast_sessions_list() emits only active page 1 (never dumping full archive history)
    broadcasts.clear()
    listing.broadcast_sessions_list()
    assert len(broadcasts) == 1
    assert broadcasts[0]["type"] == "sessions_list"
    assert broadcasts[0]["include_archived"] is False
    assert broadcasts[0]["archived_count"] == 3
    assert broadcasts[0]["total_active"] == 10
    assert all(not r.get("archived") for r in broadcasts[0]["data"])

    # Remote incremental session_updated patches _sessions in place without calling _lists_changed
    broadcasts.clear()
    reloads = []
    monkeypatch.setattr(links, "_lists_changed", lambda: reloads.append(True))
    try:
        links._store("studio", "sessions", [{"id": "r-1", "title": "Old", "updated_at": 10}])
        reloads.clear()
        assert "session_updated" not in links.CHANGE_FRAMES

        links._apply_remote_session_updated("studio", {"id": "r-1", "title": "New", "updated_at": 99})
        links._apply_remote_batch_updated("studio", {"ids": ["r-1"], "patch": {"archived": True}})
        links._apply_remote_session_deleted("studio", "r-1")

        assert reloads == []
        assert [b["type"] for b in broadcasts] == ["session_updated", "sessions_batch_updated", "session_deleted"]
        assert broadcasts[0]["data"]["machine_id"] == "studio"
        assert links.owner_of("r-1") is None
        assert links.remote_session_rows(set()) == []
    finally:
        links._sessions.pop("studio", None)
        links._projects.pop("studio", None)
        links._owner.clear()
