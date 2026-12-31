"""Derived session Overview artifacts (Outputs, Subagents, Sources)."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

from openprogram.interfaces.server.websocket_actions.session import (
    ACTIONS,
    artifacts as artifacts_mod,
)


class _FakeWS:
    def __init__(self):
        self.sent = []

    async def send_text(self, message: str):
        self.sent.append(json.loads(message))


def test_extract_session_artifacts_dedupes_and_orders_newest_first():
    rows = [
        {
            "id": "m1",
            "role": "assistant",
            "created_at": 100.0,
            "blocks": [
                {
                    "type": "tool",
                    "tool": "read_file",
                    "tool_call_id": "t1",
                    "input": json.dumps({"file_path": "/repo/README.md"}),
                    "result": "hello",
                },
                {
                    "type": "tool",
                    "tool": "write",
                    "tool_call_id": "t2",
                    "input": json.dumps({"path": "/repo/a.ts"}),
                    "result": "ok",
                },
                {
                    "type": "tool",
                    "tool": "web_search",
                    "tool_call_id": "t3",
                    "input": json.dumps({"query": "openprogram"}),
                    "result": (
                        "OpenProgram Docs — https://example.com/docs\n"
                        "https://example.com/guide\n"
                        "OpenProgram Docs — https://example.com/docs\n"
                    ),
                },
                {
                    "type": "tool",
                    "tool": "web_fetch",
                    "tool_call_id": "t4",
                    "input": json.dumps({"url": "https://example.com/guide"}),
                    "result": "body",
                },
            ],
        },
        {
            "id": "m2",
            "role": "assistant",
            "created_at": 200.0,
            "blocks": [
                {
                    "type": "tool",
                    "tool": "edit_file",
                    "tool_call_id": "t5",
                    "input": json.dumps({"path": "/repo/b.ts"}),
                    "result": "ok",
                },
                {
                    "type": "tool",
                    "tool": "edit",
                    "tool_call_id": "t6",
                    "input": json.dumps({"file_path": "/repo/a.ts"}),
                    "result": "ok",
                },
                {
                    "type": "tool",
                    "tool": "apply_patch",
                    "tool_call_id": "t7",
                    "input": json.dumps({"patch": "*** Begin Patch\n*** Update File: /repo/c.py\n*** End Patch"}),
                    "result": "ok",
                },
                {
                    "type": "tool",
                    "tool": "read",
                    "tool_call_id": "t8",
                    "input": json.dumps({"path": "/repo/README.md"}),
                    "result": "again",
                },
                {
                    "type": "tool",
                    "tool": "fetch_url",
                    "tool_call_id": "t9",
                    "input": json.dumps({"url": "javascript:alert(1)"}),
                    "result": "ignored",
                },
            ],
        },
        {
            "id": "m3",
            "role": "assistant",
            "created_at": 250.0,
            "attach": {
                "execution_id": "exec-1",
                "label": "Research helper",
                "result_status": "completed",
                "head_id": "h-sub-1",
                "session_id": "sub-1",
            },
        },
    ]
    result = artifacts_mod.extract_session_artifacts(
        rows,
        project_id="proj-1",
        project_path="/repo",
    )

    assert [o["path"] for o in result["outputs"]] == ["/repo/c.py", "/repo/a.ts", "/repo/b.ts"]
    assert result["outputs"][1]["tool"] == "edit"
    assert [s["target"] for s in result["sources"]] == [
        "/repo/README.md",
        "https://example.com/guide",
        "https://example.com/docs",
    ]
    assert result["sources"][2]["label"] == "OpenProgram Docs"
    assert [s["id"] for s in result["subagents"]] == ["exec-1"]
    assert result["project_id"] == "proj-1"
    assert result["project_path"] == "/repo"


def test_a_running_sub_agent_is_listed_once_with_the_state_of_its_card(tmp_path):
    from openprogram.state.store.session.session_store import SessionStore

    store, sid = SessionStore(tmp_path / "projects"), "s1"
    store.create_session(sid, agent_id="main", title="t")
    store.append_message(sid, {"id": "u1", "role": "user", "content": "q"})
    store.append_message(sid, {"id": "a1", "role": "assistant", "content": "a", "predecessor": "u1"})
    card = {"role": "assistant", "display": "runtime", "function": "attach", "content": ""}
    store.append_message(sid, {**card, "id": "c1", "predecessor": "a1", "attach": {
        "session_id": sid, "label": "scout", "status": "running", "job_id": "j1", "execution_id": "j1"}}, advance_head=False)
    # The branch the sub-agent works on, and a card that hangs off that branch.
    store.append_message(sid, {"id": "j1_user", "role": "user", "content": "task", "predecessor": None, "source": "agent_spawn"}, advance_head=False)
    store.append_message(sid, {"id": "j1_reply", "role": "assistant", "content": "…", "predecessor": "j1_user"}, advance_head=False)
    store.append_message(sid, {**card, "id": "c2", "predecessor": "j1_reply", "attach": {
        "session_id": sid, "label": "nested", "status": "running", "job_id": "j2"}}, advance_head=False)
    store.append_message(sid, {"id": "u2", "role": "user", "content": "more", "predecessor": "a1"})

    found = artifacts_mod.session_artifacts(store, sid)["subagents"]
    assert [(each["id"], each["status"], each["card_id"], each["anchor_id"]) for each in found] == [("j1", "running", "c1", "a1")]


def test_handle_get_session_artifacts_ws_contract(monkeypatch):
    from openprogram.runtime.context import session_database

    class _DB:
        def get_branch_ids(self, session_id):
            assert session_id == "s1"
            return ["m1"]

        def get_messages_by_id(self, session_id, ids):
            return [{
                "id": "m1",
                "role": "assistant",
                "created_at": 123.0,
                "blocks": [{
                    "type": "tool",
                    "tool": "write_file",
                    "tool_call_id": "c1",
                    "input": {"path": "out.txt"},
                    "result": "ok",
                }],
            }]

        def graph(self, session_id):
            return SimpleNamespace(messages=lambda: [])

    monkeypatch.setattr(session_database, "default_db", lambda: _DB())

    async def _direct(fn, *args, **kwargs):
        return fn(*args, **kwargs)

    monkeypatch.setattr(artifacts_mod, "_session_io", _direct)

    ws = _FakeWS()
    asyncio.run(ACTIONS["get_session_artifacts"](ws, {"session_id": "s1", "request_id": "req-1"}))

    assert len(ws.sent) == 1
    frame = ws.sent[0]
    assert frame["type"] == "session_artifacts"
    assert frame["data"]["session_id"] == "s1"
    assert frame["data"]["request_id"] == "req-1"
    assert frame["data"]["action"] == "get_session_artifacts"
    assert frame["data"]["outputs"] == [
        {"path": "out.txt", "name": "out.txt", "tool": "write_file", "updated_at": 123.0}
    ]
