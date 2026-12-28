"""Derived session Overview artifacts (Outputs, Subagents, Sources)."""
from __future__ import annotations

import asyncio
import json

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
    branches = [
        {
            "branch_id": "b-main",
            "head_msg_id": "h-main",
            "name": "main",
            "active": True,
            "sub_agent": False,
        },
        {
            "branch_id": "b-sub",
            "head_msg_id": "h-sub-2",
            "name": "Explorer",
            "active": False,
            "sub_agent": True,
            "updated_at": 260.0,
        },
    ]

    result = artifacts_mod.extract_session_artifacts(
        rows,
        branches=branches,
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
    assert {s["id"] for s in result["subagents"]} == {"exec-1", "b-sub"}
    assert result["project_id"] == "proj-1"
    assert result["project_path"] == "/repo"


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

        def list_branches(self, session_id):
            return []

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
