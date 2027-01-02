"""OpenProgram's memory, sessions, settings and MCP hub as MCP servers of the
gateway, and the list of its own servers.

After yetone/magpie ``internal/gateway/memory_mcp_test.go``,
``sessions_mcp_test.go``, ``settings_mcp_test.go``, ``hub_mcp_test.go`` and
``own_mcp_test.go`` (MIT License, Copyright (c) yetone). The session store, the MCP client and
the browser are stood in for; everything is written under the test's own
state folder.
"""
from __future__ import annotations

import json
import re

import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient

BASE = "http://127.0.0.1:18100"


@pytest.fixture
def mcp(monkeypatch):
    """The MCP client's servers, stood in for: one connected server, github."""
    from openprogram.models.gateway.mcp import port as mcp_port
    monkeypatch.setattr(mcp_port, "_behaviours", {})
    seen: list = []
    tools = [{"name": "list_issues", "description": "List the issues. Open ones by default.",
              "inputSchema": {"type": "object"}, "annotations": {"readOnlyHint": True}},
             {"name": "create_issue", "description": "Create an issue.", "inputSchema": {"type": "object"},
              "annotations": {"readOnlyHint": False}}]

    def hub_servers():
        return [{"name": "github", "url": "https://api.github.example/mcp", "title": "GitHub", "about": "",
                 "timeout": 0.0, "tools": tools},
                {"name": "loop", "url": BASE + "/gateway/mcp/openprogram/hub", "title": "", "about": "",
                 "timeout": 0.0, "tools": tools}]

    async def call_tool(server, tool, arguments):
        seen.append((server, tool, arguments))
        if arguments.get("fail"):
            return {"content": [{"type": "text", "text": "no such repo"}], "isError": True}
        return {"content": [{"type": "text", "text": json.dumps({"issues": [1, 2]})}], "isError": False}

    mcp_port.register(hub_servers=hub_servers, call_tool=call_tool, servers=lambda: [])
    return seen


@pytest.fixture
def client(tmp_path, monkeypatch, mcp):
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "state"))
    from openprogram.interfaces.server.routes import gateway
    from openprogram.models.gateway.mcp import serve as mcp_serve
    monkeypatch.setattr(mcp_serve, "local", lambda request: True)
    app = FastAPI()
    gateway.register(app)
    return TestClient(app, base_url=BASE)


def _rpc(client, server, method, params=None, *, headers=None, sub=""):
    body = {"jsonrpc": "2.0", "id": 1, "method": method}
    if params is not None:
        body["params"] = params
    path = f"/gateway/mcp/openprogram/{server}" + (f"/{sub}" if sub else "")
    reply = client.post(path, json=body, headers=headers or {})
    assert reply.status_code == 200, reply.text
    return reply.json()


def _call(client, server, tool, arguments, **kw):
    return _rpc(client, server, "tools/call", {"name": tool, "arguments": arguments}, **kw)["result"]


def _text(result) -> str:
    return "\n".join(b["text"] for b in result["content"] if b["type"] == "text")


def test_each_server_initializes_and_lists_its_tools(client) -> None:
    expected = {"memory": ["memory_search", "memory_save", "memory_forget", "memory_context"],
                "sessions": ["search_sessions", "read_session", "list_sessions",
                             "send_message", "send_to_session", "create_session",
                             "manage_session", "stop_session", "room_manage",
                             "board_post", "board_read", "work_item"],
                "settings": ["get_config", "list_models", "list_settings", "set_setting", "set_agent_model"]}
    for server, names in expected.items():
        result = _rpc(client, server, "initialize", {"protocolVersion": "2025-06-18",
                                                     "clientInfo": {"name": "claude-code"}})["result"]
        assert result["serverInfo"]["name"] == "openprogram-" + server and result["instructions"]
        assert [t["name"] for t in _rpc(client, server, "tools/list")["result"]["tools"]] == names


def test_the_servers_of_this_computer_refuse_another(client, monkeypatch) -> None:
    from openprogram.models.gateway.mcp import serve as mcp_serve
    monkeypatch.setattr(mcp_serve, "local", lambda request: False)
    for server, tool in (("memory", "memory_search"), ("sessions", "search_sessions"),
                         ("settings", "get_config")):
        result = _call(client, server, tool, {"query": "x"})
        assert result["isError"] and "this computer" in _text(result)


# Memory (memory_mcp_test.go)

def test_memory_is_saved_found_and_forgotten(client, chats, monkeypatch) -> None:
    from openprogram.state.store import current
    monkeypatch.setattr(current, "current_store", lambda: chats)
    headers = {"X-OpenProgram-Mcp-Client": "claude-code"}
    saved = _call(client, "memory", "memory_save", {"text": "The user prefers tabs over spaces #style",
                                                    "kind": "preference"}, headers=headers)
    assert not saved["isError"], _text(saved)
    # the save is said in the agent's own session, which the memory cites
    assert any(s.startswith("gateway-memory-claude-code") for s in chats.sessions)
    found = _text(_call(client, "memory", "memory_search", {"query": "tabs"}, headers=headers))
    assert "prefers tabs over spaces" in found and "preference" in found
    ident = re.search(r"\[([^\]]+#\^[^\]]+)\]", found).group(1)
    assert "tabs" in _text(_call(client, "memory", "memory_search", {"tags": ["style"]}, headers=headers))
    context = _call(client, "memory", "memory_context", {}, headers=headers)
    assert "claude-code" in _text(context) and context["structuredContent"]
    forgot = _call(client, "memory", "memory_forget", {"id": ident}, headers=headers)
    assert not forgot["isError"], _text(forgot)
    assert "prefers tabs" not in _text(_call(client, "memory", "memory_search", {"query": "tabs"}, headers=headers))


def test_memory_refuses_what_it_cant_keep(client) -> None:
    empty = _call(client, "memory", "memory_save", {"text": "  "})
    assert empty["isError"] and "text" in _text(empty)
    kind = _call(client, "memory", "memory_save", {"text": "x", "kind": "mood"})
    assert kind["isError"] and "mood" in _text(kind)


# Sessions (sessions_mcp_test.go)

class _Sessions:
    """The session store, as the sessions server reads it."""

    rows = {
        "s1": {"id": "s1", "title": "Fix the login bug", "work_dir": "/p/app", "updated_at": 1_786_000_000,
               "imported_from": {"agent": "claude_code"}},
        "s2": {"id": "s2", "title": "Plan", "updated_at": 1_786_000_100},
    }
    messages = {
        "s1": [{"id": "a", "role": "user", "content": "the login fails with a 401"},
               {"id": "b", "role": "assistant", "content": "The token had expired; refresh it first."},
               {"id": "t", "role": "tool", "caller": "b", "function": "bash", "input": "curl -i", "output": "401"}],
        "s2": [{"id": "c", "role": "user", "content": "plan the login page"}],
    }

    def search_messages(self, query, limit=50):
        pattern = re.compile(query, re.IGNORECASE)
        return [{**m, "session_id": sid} for sid in ("s2", "s1") for m in self.messages[sid]
                if m["role"] != "tool" and pattern.search(m["content"])][:limit]

    unindexed = 0

    def unindexed_count(self):
        return self.unindexed

    def get_session(self, sid):
        return self.rows.get(sid)

    def get_branch(self, sid):
        return [m for m in self.messages.get(sid, []) if m["role"] != "tool"]

    def get_messages(self, sid):
        return list(self.messages.get(sid, []))


def test_sessions_are_searched_and_read(client, monkeypatch) -> None:
    from openprogram.models.gateway.mcp import sessions as mcp_sessions
    monkeypatch.setattr(mcp_sessions, "_store", lambda: _Sessions())
    found = _text(_call(client, "sessions", "search_sessions", {"query": "login"}))
    assert "2 sessions say" in found and "claude-code:s1" in found and "openprogram:s2" in found
    only = _text(_call(client, "sessions", "search_sessions", {"query": "login", "agent": "claude_code"}))
    assert "1 session says" in only and "s2" not in only
    read = _text(_call(client, "sessions", "read_session", {"session": "claude-code:s1"}))
    assert "fails with a 401" in read and "called bash" in read and "tool answered: 401" in read
    wrong = _call(client, "sessions", "read_session", {"session": "codex:s1"})
    assert wrong["isError"]
    assert _call(client, "sessions", "search_sessions", {"query": "  "})["isError"]
    assert "Not searched yet" not in found
    monkeypatch.setattr(_Sessions, "unindexed", 3)
    for query in ("login", "nobody wrote this"):  # An incomplete index is not taken for a complete one.
        assert "Not searched yet" in _text(_call(client, "sessions", "search_sessions", {"query": query}))


# Settings (settings_mcp_test.go)

def test_settings_are_read_and_the_writable_ones_set(client) -> None:
    from openprogram.state import settings
    listed = _text(_call(client, "settings", "list_settings", {}))
    assert "context.auto_compact_percent" in listed
    rows = {r["key"]: r for r in json.loads(listed)}
    secrets = [s.key for s in settings.SETTINGS if s.secret]
    assert secrets and all(rows[key]["value"] == "(hidden)" for key in secrets if key in rows)
    done = _call(client, "settings", "set_setting", {"key": "context.auto_compact_percent", "value": 70})
    assert not done["isError"], _text(done)
    assert settings.setting_value("context.auto_compact_percent") == 70
    refused = _call(client, "settings", "set_setting", {"key": "nowhere.at_all", "value": 1})
    assert refused["isError"] and "nothing was changed" in _text(refused)
    assert json.loads(_text(_call(client, "settings", "get_config", {})))


def test_a_default_that_follows_another_setting_is_told_and_put_back(client) -> None:
    from openprogram.state import settings
    key = "context.auto_compact_token_limit"

    def default() -> int:
        return json.loads(_text(_call(client, "settings", "list_settings", {"query": key})))[0]["default"]

    assert default() == settings.AUTO_COMPACT_TOKEN_LIMIT
    settings.set_setting(key, 250_000)
    settings.set_setting("context.auto_compact_percent", 70)
    assert default() == 0  # a share of the person's own holds alone
    done = _text(_call(client, "settings", "set_setting", {"key": key, "value": None}))
    assert json.loads(done) == {"key": key, "was": 250_000, "now": 0}
    assert not settings.setting_is_stored(key)


# The hub (hub_mcp_test.go)

def test_the_hub_gives_each_servers_tools_and_memory(client, mcp) -> None:
    names = [t["name"] for t in _rpc(client, "hub", "tools/list", sub="codex")["result"]["tools"]]
    assert "github__list_issues" in names and "github__create_issue" in names
    assert "openprogram-memory__memory_search" in names
    # a server at the hub's own address would reach itself
    assert not any(n.startswith("loop__") for n in names)
    said = _text(_call(client, "hub", "github__list_issues", {"state": "open"}, sub="codex"))
    assert json.loads(said) == {"issues": [1, 2]} and mcp == [("github", "list_issues", {"state": "open"})]
    unknown = _rpc(client, "hub", "tools/call", {"name": "nope__x", "arguments": {}}, sub="codex")
    assert "error" in unknown
    loop = _rpc(client, "hub", "tools/list", headers={"X-OpenProgram-Router": __import__(
        "openprogram.models.gateway.mcp.hub", fromlist=["self_id"]).self_id()})
    assert loop["result"]["tools"] == []


# The gateway's own servers (own_mcp_test.go)

def test_the_gateways_own_servers_are_listed(client) -> None:
    listed = client.get("/gateway/openai/v1/openprogram/mcp").json()
    rows = {s["name"]: s for s in listed["servers"]}
    for name in ("memory", "sessions", "settings", "hub"):
        assert rows["openprogram-" + name]["path"] == "/gateway/mcp/openprogram/" + name
    assert rows["openprogram-memory"]["tools"][0] == "memory_search"
    assert listed["signedIn"] == []


def test_an_agent_saves_to_memory_more_than_once(client) -> None:
    for text in ("The user prefers short names #style", "The user works in Berlin #place"):
        saved = _call(client, "memory", "memory_save", {"text": text})
        assert not saved.get("isError"), _text(saved)
