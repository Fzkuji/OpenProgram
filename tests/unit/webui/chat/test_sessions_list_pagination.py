"""Unit tests for Telegram-style session list pagination, single-row upsert, and incremental remote sync."""
from __future__ import annotations

import asyncio
import json
import types

import pytest

from openprogram.interfaces.server.remote_machines import links
from openprogram.interfaces.server.websocket_actions.session import listing
from tests.support.conversations import save_projects


class _FakeDB:
    def __init__(self, rows: list[dict]):
        self._rows = {r["id"]: dict(r) for r in rows}

    def list_sessions(self, *, limit: int = 100, include_archived: bool = False, **_kw) -> list[dict]:
        rows = [dict(r) for r in self._rows.values()]
        if not include_archived:
            rows = [r for r in rows if not r.get("archived")]
        rows.sort(key=lambda r: r.get("updated_at") or 0, reverse=True)
        return rows[:limit]

    def listed_session(self, session_id: str) -> dict | None:
        row = self._rows.get(session_id)
        return dict(row) if row else None

    def get_session(self, _session_id: str) -> dict | None:
        """Its files hold nothing its registry does not."""
        return None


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
    monkeypatch.setattr(listing, "_project_names", lambda: lambda sid: {"s-9": "Alpha"}.get(sid, "Home"))
    monkeypatch.setattr(listing, "_project_name_of", lambda sid: {"s-9": "Alpha"}.get(sid, "Home"))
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
    monkeypatch.setattr(listing, "_project_names", lambda: lambda sid: {}.get(sid, "Home"))
    monkeypatch.setattr(listing, "_project_name_of", lambda sid: {}.get(sid, "Home"))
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

    # A client that names the fields it reads gets no other
    asyncio.run(listing.handle_list_sessions(_FakeWS(), {
        "action": "list_sessions", "include_archived": False, "limit": 4, "fields": ["title", "updated_at"]}))
    assert [set(row) for row in sent[-1]["data"]] == [{"id", "title", "updated_at"}] * 4


def test_changed_conversations_go_out_as_their_rows_and_many_as_one_list(monkeypatch):
    fake_db = _FakeDB(_make_rows())
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: fake_db)
    monkeypatch.setattr(listing, "_project_names", lambda: lambda sid: {"s-9": "Alpha"}.get(sid, "Home"))
    monkeypatch.setattr(listing, "_project_name_of", lambda sid: {"s-9": "Alpha"}.get(sid, "Home"))
    monkeypatch.setattr("openprogram.interfaces.server.server_runtime.app_activity.current", lambda _sid: None)
    broadcasts: list[dict] = []
    from openprogram.interfaces.server import server as _s
    monkeypatch.setattr(_s, "_broadcast", lambda payload: broadcasts.append(json.loads(payload)))

    listing.broadcast_sessions_changed({"s-9", "s-3", "unknown"})
    assert {(b["type"], b["data"]["id"]) for b in broadcasts} == {("session_updated", "s-9"), ("session_updated", "s-3")}
    page = {row["id"]: row for row in listing.build_sessions_page(local_only=True)["rows"]}
    assert all(b["data"] == page[b["data"]["id"]] for b in broadcasts)

    broadcasts.clear()
    listing.broadcast_sessions_changed({f"s-{n}" for n in range(listing._ROWS_AT_ONCE + 1)})
    assert [b["type"] for b in broadcasts] == ["sessions_list"]


def test_broadcast_session_upsert_and_remote_incremental_frames(monkeypatch):
    fake_db = _FakeDB(_make_rows())
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: fake_db)
    monkeypatch.setattr(listing, "_project_names", lambda: lambda sid: {"s-9": "Alpha"}.get(sid, "Home"))
    monkeypatch.setattr(listing, "_project_name_of", lambda sid: {"s-9": "Alpha"}.get(sid, "Home"))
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


def test_a_changed_conversation_costs_the_same_however_many_there_are(tmp_path, monkeypatch):
    """Its row comes from its own row of the catalog and its own project: no pass
    over the conversations, the projects or its messages."""
    import sys
    from openprogram.runtime.context import session_database
    from openprogram.state.store.session.session_store import SessionStore

    monkeypatch.setattr("openprogram.interfaces.server.server_runtime.app_activity.current", lambda _sid: None)
    from openprogram.interfaces.server import server as _s
    monkeypatch.setattr(_s, "_broadcast", lambda _payload: None)

    def calls(conversations: int) -> int:
        root = tmp_path / str(conversations)
        monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: root)
        save_projects(*({"id": f"p{i}", "path": str(root), "name": f"Project {i}"} for i in range(10)))
        store = SessionStore(root / "projects")
        try:
            store.create_session("c-11", "main", title="Conversation 11")
            store.update_session("c-11", project_id="p1")
            store.catalog.note(lambda w: [w.sql(
                "INSERT INTO conversation(id, title, created, updated, archived, pinned, unread, more, listed, changed) "
                "VALUES(?,?,?,?,0,0,0,'{}',1,?)", (f"c-{n}", f"Conversation {n}", n + 1, 100 + n, w.stamp))
                for n in range(conversations) if n != 11])
            monkeypatch.setattr(session_database, "default_db", lambda: store)
            listing.broadcast_session_upsert("c-0")
            made = 0

            def count(_frame, event, _arg):
                nonlocal made
                made += event in ("call", "c_call")

            sys.setprofile(count)
            try:
                listing.broadcast_session_upsert("c-11")
            finally:
                sys.setprofile(None)
            assert listing.build_session_row("c-11")["project"] == "Project 1"
            return made
        finally:
            store.close()

    assert calls(1000) == calls(20)


def test_ordinary_first_page_formats_only_returned_rows(monkeypatch):
    rows = [
        {"id": f"s-{i}", "title": f"Chat {i}", "updated_at": 10000 - i}
        for i in range(1500)
    ]
    monkeypatch.setattr(listing, "_all_db_rows", lambda: rows)
    monkeypatch.setattr(listing, "_project_names", lambda: lambda _sid: "")
    monkeypatch.setattr(listing, "_project_name_of", lambda _sid: "")
    monkeypatch.setattr(listing, "_running_session_ids", set)
    monkeypatch.setattr("openprogram.interfaces.server.server_runtime.app_activity.current", lambda _sid: None)

    format_calls = 0
    real_format = listing._format_session_row

    def counting_format(*args, **kwargs):
        nonlocal format_calls
        format_calls += 1
        return real_format(*args, **kwargs)

    monkeypatch.setattr(listing, "_format_session_row", counting_format)
    page = listing.build_sessions_page(local_only=True, include_archived=False, limit=150)
    assert len(page["rows"]) == 150
    assert page["has_more"] is True
    assert page["total_active"] == 1500
    assert format_calls == 150
    assert page["rows"][0]["id"] == "s-0"
    assert page["rows"][-1]["id"] == "s-149"


def test_a_row_says_the_agent_a_conversation_was_imported_from_in_the_list_and_alone(tmp_path, monkeypatch):
    """The list and a changed conversation's row are the same row: both name
    the agent it came from, and a conversation another process made still gets
    its row."""
    from openprogram.runtime.context import session_database
    from openprogram.state.store.session.session_store import SessionStore

    monkeypatch.setattr("openprogram.interfaces.server.server_runtime.app_activity.current", lambda _sid: None)
    monkeypatch.setattr(listing, "_project_names", lambda: lambda _sid: "Home")
    monkeypatch.setattr(listing, "_project_name_of", lambda _sid: "Home")
    store = SessionStore(tmp_path)
    monkeypatch.setattr(session_database, "default_db", lambda: store)
    try:
        store.create_session("imported", "main", title="Brought in", source="import",
                             imported_from={"agent": "codex", "cwd": "/x"})
        store.create_session("ours", "main", title="Our own")
        listed = {row["id"]: row for row in listing.build_sessions_page(local_only=True, limit=10)["rows"]}
        assert (listed["imported"]["origin"], listed["ours"]["origin"]) == ("codex", None)
        assert listing.build_session_row("imported") == listed["imported"]

        store.update_session("imported", imported_from={"agent": "claude"})
        assert listing.build_session_row("imported")["origin"] == "claude"

        other = SessionStore(tmp_path)
        other.create_session("theirs", "main", title="Made elsewhere")
        other.close()
        assert listing.build_session_row("theirs")["title"] == "Made elsewhere"
    finally:
        store.close()


def test_pagination_reaches_oldest_session_past_ten_thousand(monkeypatch):
    rows = [{"id": str(i), "title": "Chat", "updated_at": i // 2 + 1}
            for i in range(10003)]
    rows[0]["unread"] = True
    rows[1]["archived"] = True
    db = _FakeDB(rows)
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: db)
    monkeypatch.setattr(listing, "_project_names", lambda: lambda _: "")
    monkeypatch.setattr(listing, "_project_name_of", lambda _: "")
    monkeypatch.setattr(listing, "_running_session_ids", set)
    seen = set()
    cursor = None
    for _ in range(5):
        page = listing.build_sessions_page(local_only=True, include_archived=False,
                                           limit=3001, before_ts=cursor, exclude_ids=seen)
        assert page["total_active"] == 10002 and page["archived_count"] == 1
        ids = [row["id"] for row in page["rows"]]
        if not seen:
            assert "0" in ids
        assert seen.isdisjoint(ids)
        seen.update(ids)
        if not page["has_more"]:
            break
        cursor = page["next_cursor"]
    assert seen == set(db._rows) - {"1"}
