"""Unit tests for upgraded handle_search_messages (title+content, archived, project scoping, group_by_session)."""
from __future__ import annotations

import asyncio
import json

from openprogram.interfaces.server.websocket_actions.session import listing, search


class _SearchFakeDB:
    def __init__(self, sessions: list[dict], messages: list[dict]):
        self._sessions = {s["id"]: dict(s) for s in sessions}
        self._messages = messages

    def get_session(self, sid: str) -> dict | None:
        s = self._sessions.get(sid)
        return dict(s) if s else None

    def list_sessions(self, *, limit: int = 100, agent_id=None, include_archived: bool = False, **_kw) -> list[dict]:
        rows = [dict(s) for s in self._sessions.values()]
        if agent_id is not None:
            rows = [r for r in rows if r.get("agent_id") == agent_id]
        if not include_archived:
            rows = [r for r in rows if not r.get("archived")]
        rows.sort(key=lambda r: r.get("updated_at") or 0, reverse=True)
        return rows[:limit]

    def search_messages(self, query: str, *, agent_id=None, limit: int = 50, offset: int = 0) -> list[dict]:
        q = query.lower()
        out = []
        for m in self._messages:
            if q in (m.get("content") or "").lower():
                s = self._sessions.get(m["session_id"], {})
                if agent_id is not None and s.get("agent_id") != agent_id:
                    continue
                out.append({
                    **m,
                    "session_title": s.get("title", ""),
                    "session_source": s.get("source", ""),
                })
        return out[offset : offset + limit]


def test_search_messages_includes_titles_archived_and_project_filter(monkeypatch):
    sessions = [
        {"id": "s1", "title": "Worktree refactor", "updated_at": 200, "archived": False},
        {"id": "s2", "title": "Old release", "updated_at": 150, "archived": True},
        {"id": "s3", "title": "Worktree docs", "updated_at": 100, "archived": True},
    ]
    messages = [
        {"id": "m1", "session_id": "s1", "role": "user", "content": "check worktree status", "timestamp": 201},
        {"id": "m2", "session_id": "s1", "role": "assistant", "content": "worktree clean", "timestamp": 202},
        {"id": "m3", "session_id": "s2", "role": "user", "content": "fix worktree conflict", "timestamp": 151},
    ]
    fake_db = _SearchFakeDB(sessions, messages)
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: fake_db)
    monkeypatch.setattr(listing, "_project_name_map", lambda: ({"s1": "Core", "s2": "Core", "s3": "Docs"}, "Home"))
    monkeypatch.setattr(listing, "_project_member_ids", lambda pid: {"s1", "s2"} if pid == "p-core" else {"s3"})

    sent: list[dict] = []

    class _FakeWS:
        async def send_text(self, text: str) -> None:
            sent.append(json.loads(text))

    # 1. Grouped search with titles + archived across all projects
    asyncio.run(search.handle_search_messages(_FakeWS(), {
        "action": "search_messages",
        "request_id": "req-1",
        "query": "worktree",
        "include_titles": True,
        "include_archived": True,
        "group_by_session": True,
    }))
    data = sent[-1]["data"]
    assert data["request_id"] == "req-1"
    assert data["action"] == "search_messages"
    # s1 deduplicated to 1 entry (message hit), s2 message hit (archived=True), s3 title hit (archived=True)
    by_id = {r["session_id"]: r for r in data["results"]}
    assert set(by_id.keys()) == {"s1", "s2", "s3"}
    assert by_id["s1"]["match_kind"] == "message"
    assert by_id["s2"]["archived"] is True
    assert by_id["s3"]["match_kind"] == "title"

    # 2. Scoped to p-core and excluding archived
    asyncio.run(search.handle_search_messages(_FakeWS(), {
        "action": "search_messages",
        "request_id": "req-2",
        "query": "worktree",
        "project_id": "p-core",
        "include_titles": True,
        "include_archived": False,
        "group_by_session": True,
    }))
    ids2 = [r["session_id"] for r in sent[-1]["data"]["results"]]
    assert ids2 == ["s1"]

    # 3. Pagination & context snippet extraction around buried match
    long_content = ("prefix filler " * 15) + "needle_token_here" + (" suffix trailing" * 15)
    assert len(long_content) > 250
    fake_db._messages.append({
        "id": "m-long",
        "session_id": "s1",
        "role": "assistant",
        "content": long_content,
        "timestamp": 250,
    })
    asyncio.run(search.handle_search_messages(_FakeWS(), {
        "action": "search_messages",
        "request_id": "req-3",
        "query": "needle_token_here",
        "limit": 1,
        "offset": 0,
    }))
    data3 = sent[-1]["data"]
    assert data3["results"][0]["message_id"] == "m-long"
    assert "needle_token_here" in data3["results"][0]["preview"]
    assert data3["has_more"] is False

    # Pagination across two results
    asyncio.run(search.handle_search_messages(_FakeWS(), {
        "action": "search_messages",
        "request_id": "req-4",
        "query": "worktree",
        "include_titles": True,
        "include_archived": True,
        "group_by_session": True,
        "limit": 2,
        "offset": 0,
    }))
    page1 = sent[-1]["data"]
    assert len(page1["results"]) == 2
    assert page1["has_more"] is True
    assert page1["next_offset"] == 2
