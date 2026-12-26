"""Unit tests for upgraded handle_search_messages (title+content, archived, project scoping, group_by_session)."""
from __future__ import annotations

import asyncio
import json

import pytest

from openprogram.interfaces.server.websocket_actions.session import listing, search


class _SearchFakeDB:
    def __init__(self, sessions: list[dict], messages: list[dict]):
        self._sessions = {s["id"]: dict(s) for s in sessions}
        self._messages = messages

    def get_session(self, sid: str) -> dict | None:
        s = self._sessions.get(sid)
        return dict(s) if s else None

    listed_session = get_session

    def list_sessions(self, *, limit: int = 100, agent_id=None, include_archived: bool = False, **_kw) -> list[dict]:
        rows = [dict(s) for s in self._sessions.values()]
        if agent_id is not None:
            rows = [r for r in rows if r.get("agent_id") == agent_id]
        if not include_archived:
            rows = [r for r in rows if not r.get("archived")]
        rows.sort(key=lambda r: r.get("updated_at") or 0, reverse=True)
        return rows[:limit]

    def unindexed_count(self, **_scope) -> int:
        return 0

    def search_sessions(self, query: str, **scope) -> list[dict]:
        hits = self.search_messages(query, limit=10**9, **scope)
        return list({hit["session_id"]: hit for hit in reversed(hits)}.values())

    def search_messages(self, query: str, *, agent_id=None, session_ids=None, include_archived: bool = True,
                        limit: int = 50, offset: int = 0, cancelled=None) -> list[dict]:
        q = query.lower()
        out = []
        for m in self._messages:
            if q in (m.get("content") or "").lower():
                s = self._sessions.get(m["session_id"], {})
                if agent_id is not None and s.get("agent_id") != agent_id:
                    continue
                if session_ids is not None and m["session_id"] not in session_ids:
                    continue
                if not include_archived and s.get("archived"):
                    continue
                out.append({
                    **m,
                    "session_title": s.get("title", ""),
                    "session_source": s.get("source", ""),
                })
        return out[offset : offset + limit]


def test_search_messages_includes_titles_archived_and_project_filter(monkeypatch):
    sessions = [
        {"id": "s1", "title": "Worktree refactor", "project_id": "core", "updated_at": 200, "archived": False},
        {"id": "s2", "title": "Old release", "project_id": "core", "updated_at": 150, "archived": True},
        {"id": "s3", "title": "Worktree docs", "project_id": "docs", "updated_at": 100, "archived": True},
    ]
    messages = [
        {"id": "m1", "session_id": "s1", "role": "user", "content": "check worktree status", "timestamp": 201},
        {"id": "m2", "session_id": "s1", "role": "assistant", "content": "worktree clean", "timestamp": 202},
        {"id": "m3", "session_id": "s2", "role": "user", "content": "fix worktree conflict", "timestamp": 151},
    ]
    fake_db = _SearchFakeDB(sessions, messages)
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: fake_db)
    monkeypatch.setattr(listing, "_project_names", lambda: lambda project_id: {"core": "Core", "docs": "Docs"}.get(project_id, "Home"))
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


def test_parse_session_reference_formats():
    from openprogram.interfaces.server.websocket_actions.session.link_ref import (
        SessionLinkRef,
        parse_session_reference,
    )

    assert parse_session_reference("http://127.0.0.1:18100/s/s2") == SessionLinkRef("s2", None, True)
    assert parse_session_reference("http://127.0.0.1:18200/s/s2#m3") == SessionLinkRef("s2", "m3", True)
    assert parse_session_reference("/s/s2") == SessionLinkRef("s2", None, True)
    assert parse_session_reference("[note](/s/s2#m3)") == SessionLinkRef("s2", "m3", True)
    assert parse_session_reference(
        "http://127.0.0.1:18100/chat?open_session=s2#token=SECRET_TOKEN_XYZ"
    ) == SessionLinkRef("s2", None, True)
    assert parse_session_reference("openprogram://session/s2") == SessionLinkRef("s2", None, True)
    assert parse_session_reference("openprogram-dev://s/s2#m9") == SessionLinkRef("s2", "m9", True)
    assert parse_session_reference("conversation://ext-uuid") == SessionLinkRef("ext-uuid", None, True)
    assert parse_session_reference("openprogram/s2/m4") == SessionLinkRef("s2", "m4", True)
    assert parse_session_reference("sess_abc123") == SessionLinkRef("sess_abc123", None, False)
    assert parse_session_reference("hello world") is None
    assert parse_session_reference("ab") is None


def test_search_messages_resolves_links_ids_and_external_sources(monkeypatch, tmp_path):
    from openprogram.interfaces.server.websocket_actions.session import link_ref

    sessions = [
        {"id": "s1", "title": "Active chat", "project_id": "core", "updated_at": 200, "archived": False},
        {"id": "local_imported_1", "title": "Archived release notes", "project_id": "core", "updated_at": 150, "archived": True},
        {"id": "s3", "title": "Other project chat", "project_id": "docs", "updated_at": 100, "archived": False},
    ]
    messages = [
        {"id": "m1", "session_id": "s1", "role": "user", "content": "mention local_imported_1 here", "timestamp": 201},
    ]
    fake_db = _SearchFakeDB(sessions, messages)
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: fake_db)
    monkeypatch.setattr(listing, "_project_names", lambda: lambda project_id: {"core": "Core", "docs": "Docs"}.get(project_id, "Home"))
    monkeypatch.setattr(listing, "_project_member_ids", lambda pid: {"s1", "local_imported_1"} if pid == "p-core" else {"s3"})

    from openprogram.state.store import SessionStore
    from openprogram.state.store.session.external_import import followed
    from tests.support.sources import put_entry

    imported = SessionStore(tmp_path / "sessions")
    imported.create_session("local_imported_1", "main", title="Archived release notes")
    put_entry(imported, "local_imported_1", "antigravity", "ag-ext-uuid-999", {"turns": 1})
    assert imported.catalog.source("antigravity:ag-ext-uuid-999")
    monkeypatch.setattr(followed, "conversations_root", lambda: imported.conversations_path)

    sent: list[dict] = []

    class _FakeWS:
        async def send_text(self, text: str) -> None:
            sent.append(json.loads(text))

    # 1. Copied URL with message hash locates archived session and preserves message_id
    asyncio.run(search.handle_search_messages(_FakeWS(), {
        "action": "search_messages",
        "request_id": "link-1",
        "query": "http://127.0.0.1:18200/s/local_imported_1#msg_42",
        "include_titles": True,
        "include_archived": True,
        "group_by_session": True,
    }))
    res1 = sent[-1]["data"]["results"]
    assert res1[0]["session_id"] == "local_imported_1"
    assert res1[0]["match_kind"] == "link"
    assert res1[0]["message_id"] == "msg_42"
    assert res1[0]["archived"] is True

    # 2. #token= fragment is never treated as message_id
    asyncio.run(search.handle_search_messages(_FakeWS(), {
        "action": "search_messages",
        "request_id": "link-2",
        "query": "http://127.0.0.1:18100/chat?open_session=local_imported_1#token=SECRET",
        "include_titles": True,
        "include_archived": True,
        "group_by_session": True,
    }))
    res2 = sent[-1]["data"]["results"]
    assert res2[0]["session_id"] == "local_imported_1"
    assert res2[0]["match_kind"] == "link"
    assert res2[0]["message_id"] is None

    # 3. Respects include_archived=False and project_id scoping
    asyncio.run(search.handle_search_messages(_FakeWS(), {
        "action": "search_messages",
        "request_id": "link-3",
        "query": "http://127.0.0.1:18100/s/local_imported_1",
        "include_titles": True,
        "include_archived": False,
        "group_by_session": True,
    }))
    assert sent[-1]["data"]["results"] == []

    asyncio.run(search.handle_search_messages(_FakeWS(), {
        "action": "search_messages",
        "request_id": "link-4",
        "query": "http://127.0.0.1:18100/s/local_imported_1",
        "project_id": "p-docs",
        "include_titles": True,
        "include_archived": True,
        "group_by_session": True,
    }))
    assert sent[-1]["data"]["results"] == []

    # 4. Partial session ID matches via include_titles
    asyncio.run(search.handle_search_messages(_FakeWS(), {
        "action": "search_messages",
        "request_id": "link-5",
        "query": "imported_1",
        "include_titles": True,
        "include_archived": True,
        "group_by_session": True,
    }))
    ids5 = [r["session_id"] for r in sent[-1]["data"]["results"]]
    assert "local_imported_1" in ids5

    # 5. External source_id (e.g. conversation://ag-ext-uuid-999) resolves to local session
    assert link_ref.resolve_external_source_session_ids("ag-ext-uuid-999") == ["local_imported_1"]
    asyncio.run(search.handle_search_messages(_FakeWS(), {
        "action": "search_messages",
        "request_id": "link-6",
        "query": "conversation://ag-ext-uuid-999",
        "include_titles": True,
        "include_archived": True,
        "group_by_session": True,
    }))
    res6 = sent[-1]["data"]["results"]
    assert res6[0]["session_id"] == "local_imported_1"
    assert res6[0]["match_kind"] == "link"


def _search(ws_cmd: dict) -> dict:
    sent: list[dict] = []

    class _FakeWS:
        async def send_text(self, text: str) -> None:
            sent.append(json.loads(text))

    asyncio.run(search.handle_search_messages(_FakeWS(), {
        "action": "search_messages", "request_id": "r", "include_titles": True,
        "include_archived": True, "group_by_session": True, **ws_cmd,
    }))
    return sent[-1]["data"]


@pytest.fixture
def store(tmp_path, monkeypatch):
    from openprogram.runtime.context.session_database import SessionDB

    db = SessionDB(tmp_path / "sessions.sqlite")
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: db)
    monkeypatch.setattr(listing, "_project_names", lambda: lambda sid: "Home")
    yield db
    db.close()


def test_grouped_search_reads_no_conversation_for_its_list(store, monkeypatch):
    for i in range(50):
        store.create_session(f"s{i}", "main")
        store.append_message(f"s{i}", {"id": f"m{i}", "role": "user", "content": "zircon", "timestamp": float(i)})
    _search({"query": "zircon"})
    monkeypatch.setattr(type(store), "_open", lambda _store, sid, **_: pytest.fail(f"{sid} was opened") if sid != "zircon" else None)  # an id may be pasted
    assert len(_search({"query": "zircon"})["results"]) == 50


def test_tool_output_of_one_chat_does_not_hide_other_chats(store, monkeypatch):
    store.create_session("old", "main")
    store.append_message("old", {"id": "o1", "role": "user", "content": "the zircon plan", "timestamp": 1.0})
    store.append_message("old", {"id": "o2", "role": "user", "content": "something else", "timestamp": 2.0, "predecessor": "o1"})
    store.create_session("busy", "main")
    store.append_message("busy", {"id": "b0", "role": "user", "content": "which zircon", "timestamp": 10.0})
    store.append_messages("busy", [
        {"id": f"t{i}", "role": "tool", "function": "bash", "content": f"zircon line {i}",
         "timestamp": 100.0 + i, "caller": "b0"}
        for i in range(300)
    ])

    found = _search({"query": "zircon", "limit": 50})
    assert {r["session_id"]: r["message_id"] for r in found["results"]} == {"old": "o1", "busy": "b0"}
    assert found["has_more"] is False
    assert all("zircon" in r["preview"] and not r["content"] for r in found["results"])

    monkeypatch.setattr(listing, "_project_member_ids", lambda pid: {"old"})
    scoped = _search({"query": "zircon", "limit": 50, "project_id": "p"})
    assert [r["session_id"] for r in scoped["results"]] == ["old"]


def test_every_matching_chat_is_reachable_by_paging(store):
    for i in range(60):
        store.create_session(f"s{i}", "main")
        store.append_message(f"s{i}", {"id": f"m{i}", "role": "user", "content": "zircon again", "timestamp": float(i)})
    seen: list[str] = []
    offset: int | None = 0
    while offset is not None:
        page = _search({"query": "zircon", "limit": 25, "offset": offset, "include_titles": False})
        seen += [r["session_id"] for r in page["results"]]
        assert page["has_more"] is (len(seen) < 60)
        offset = page["next_offset"]
    assert sorted(seen) == sorted(f"s{i}" for i in range(60))


def test_a_match_the_text_does_not_confirm_does_not_drop_the_chat(store):
    store.create_session("s", "main")
    store.append_message("s", {"id": "m1", "role": "user", "content": "run foo.bar now", "timestamp": 1.0})
    store.append_message("s", {"id": "m2", "role": "assistant", "content": "foo and then bar", "timestamp": 2.0, "predecessor": "m1"})
    assert [r["message_id"] for r in _search({"query": r"foo\.bar"})["results"]] == ["m1"]


def test_only_a_newer_query_of_the_same_search_field_stops_a_search(store, monkeypatch):
    from openprogram.interfaces.server.server_runtime.websocket_dispatch import _note_search

    sent: list[dict] = []

    class _FakeWS:
        async def send_text(self, text: str) -> None:
            sent.append(json.loads(text)["data"])

    ws = _FakeWS()

    def ask(query: str, field: str) -> dict:
        cmd = {"query": query, "request_id": query, "group_by_session": True, "search_scope": field}
        _note_search(ws, cmd)
        return cmd

    def search_sessions(query, *, cancelled, **_scope):
        ask("history", "page")
        states.append(cancelled())
        ask("zi", "palette")
        states.append(cancelled())
        return []

    states: list[bool] = []
    monkeypatch.setattr(store, "search_sessions", search_sessions)
    asyncio.run(search.handle_search_messages(ws, ask("z", "palette")))
    assert states == [False, True]
    assert sent[-1]["superseded"] is True  # Not "nothing found".


@pytest.mark.parametrize("grouped", [True, False])
def test_a_search_counts_the_conversations_of_its_scope_that_are_not_indexed(monkeypatch, grouped):
    fake_db = _SearchFakeDB([{"id": "s1", "title": "One"}], [])
    asked: list[dict] = []
    pending = [3, 0]
    monkeypatch.setattr(fake_db, "unindexed_count", lambda **scope: asked.append(scope) or pending.pop(0))
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: fake_db)
    monkeypatch.setattr(listing, "_project_names", lambda: lambda sid: "")
    monkeypatch.setattr(listing, "_project_member_ids", lambda pid: {"s1"})
    sent: list[dict] = []

    class _FakeWS:
        async def send_text(self, text: str) -> None:
            sent.append(json.loads(text)["data"])

    for _ in range(2):
        asyncio.run(search.handle_search_messages(_FakeWS(), {
            "action": "search_messages", "query": "zircon", "project_id": "p", "include_archived": False,
            "group_by_session": grouped,
        }))
    assert sent[0]["index_pending"] == 3 and sent[0]["results"] == []
    assert "index_pending" not in sent[1]
    assert asked[0] == {"agent_id": None, "session_ids": {"s1"}, "include_archived": False}
