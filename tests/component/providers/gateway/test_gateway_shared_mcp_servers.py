"""OpenProgram's memory, sessions, settings, artifacts and MCP hub as MCP
servers of the gateway, the list of its own servers, and an artifact's page.

After yetone/magpie ``internal/gateway/memory_mcp_test.go``,
``sessions_mcp_test.go``, ``settings_mcp_test.go``, ``artifacts_mcp_test.go``,
``artifacts_api_test.go``, ``artifacts_pagemcp_test.go``, ``hub_mcp_test.go``,
``own_mcp_test.go`` and ``internal/artifact/store_test.go``, ``db_test.go``
(MIT License, Copyright (c) yetone). The session store, the MCP client and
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
                             "send_to_session", "create_session", "manage_session", "stop_session"],
                "settings": ["get_config", "list_models", "list_settings", "set_setting", "set_agent_model"],
                "artifacts": ["publish_artifact", "artifact_guide", "read_artifact", "list_artifacts",
                              "open_artifact", "artifact_data", "delete_artifact"]}
    for server, names in expected.items():
        result = _rpc(client, server, "initialize", {"protocolVersion": "2025-06-18",
                                                     "clientInfo": {"name": "claude-code"}})["result"]
        assert result["serverInfo"]["name"] == "openprogram-" + server and result["instructions"]
        assert [t["name"] for t in _rpc(client, server, "tools/list")["result"]["tools"]] == names


def test_the_servers_of_this_computer_refuse_another(client, monkeypatch) -> None:
    from openprogram.models.gateway.mcp import serve as mcp_serve
    monkeypatch.setattr(mcp_serve, "local", lambda request: False)
    for server, tool in (("memory", "memory_search"), ("sessions", "search_sessions"),
                         ("settings", "get_config"), ("artifacts", "list_artifacts")):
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


# Artifacts (artifacts_mcp_test.go, artifacts_api_test.go)

PAGE = "<!doctype html><html><head><title>Lunch poll</title></head><body><script src=app.js></script></body></html>"


def _publish(client, **args):
    result = _call(client, "artifacts", "publish_artifact", args)
    assert not result["isError"], _text(result)
    said = _text(result)
    return re.search(r"id: ([a-z2-7]{26}), version (\d+)", said).groups(), said


def test_an_artifact_is_published_read_updated_and_deleted(client, monkeypatch, tmp_path) -> None:
    (ident, version), said = _publish(client, html=PAGE, files={"app.js": {"text": "1"}, "d/x.txt": {"text": "x"}},
                                      description="Who wants what")
    assert version == "1" and f"{BASE}/gateway/artifacts/{ident}/" in said and '"Lunch poll"' in said
    read = _text(_call(client, "artifacts", "read_artifact", {"id": f"{BASE}/gateway/artifacts/{ident}/"}))
    assert "files: app.js, d/x.txt" in read and "<title>Lunch poll</title>" in read
    assert _text(_call(client, "artifacts", "read_artifact", {"id": ident, "path": "app.js"})).endswith("app.js:\n1")
    # a new version keeps the files left out, and null removes one
    page = tmp_path / "page.html"
    page.write_text(PAGE.replace("Lunch poll", "Dinner poll"))
    (_, v2), said = _publish(client, id=ident, file_path=str(page), files={"d/x.txt": None}, version=1)
    assert v2 == "2" and "with app.js." in said
    stale = _call(client, "artifacts", "publish_artifact", {"id": ident, "html": PAGE, "version": 1})
    assert stale["isError"] and "newer version" in _text(stale)
    listed = _text(_call(client, "artifacts", "list_artifacts", {"query": "dinner"}))
    assert "Dinner poll" in listed and "version 2" in listed
    assert "No artifact" in _text(_call(client, "artifacts", "list_artifacts", {"query": "zebra"}))
    opened = []
    from openprogram.host._platform import environment
    monkeypatch.setattr(environment, "open_browser_url", lambda url, **kw: opened.append(url) or True)
    _call(client, "artifacts", "open_artifact", {"id": ident, "version": 1})
    assert opened == [f"{BASE}/gateway/artifacts/{ident}@1/"]
    gone = _text(_call(client, "artifacts", "delete_artifact", {"id": ident}))
    assert "Deleted" in gone and _call(client, "artifacts", "read_artifact", {"id": ident})["isError"]


def test_a_publish_reads_a_relative_path_in_the_agents_folder(client, tmp_path) -> None:
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "r.html").write_text(PAGE)
    (ident, _), _ = _publish_with(client, {"file_path": "out/r.html"}, {"X-OpenProgram-Cwd": str(tmp_path)})
    from openprogram.models.gateway.artifacts import store as artifact_store
    assert artifact_store.get(ident).latest().cwd == str(tmp_path)
    nowhere = _call(client, "artifacts", "publish_artifact", {"file_path": "r.html"},
                    headers={"X-OpenProgram-Cwd": str(tmp_path / "missing")})
    assert nowhere["isError"]
    bad = _call(client, "artifacts", "publish_artifact", {"html": PAGE, "files": {"../x": {"text": "x"}}})
    assert bad["isError"] and "inside the artifact" in _text(bad)


def _publish_with(client, args, headers):
    result = _call(client, "artifacts", "publish_artifact", args, headers=headers)
    assert not result["isError"], _text(result)
    return re.search(r"id: ([a-z2-7]{26}), version (\d+)", _text(result)).groups(), _text(result)


def test_an_artifacts_data_is_seeded_and_queried(client) -> None:
    (ident, _), said = _publish(client, html=PAGE, capabilities={"db": {}, "user": {}})
    assert "Its data is empty" in said
    plain, _ = _publish(client, html=PAGE)
    assert _call(client, "artifacts", "artifact_data", {"id": plain[0], "action": "get", "path": "a/b"})["isError"]

    def data(**args):
        result = _call(client, "artifacts", "artifact_data", {"id": ident, **args})
        assert not result["isError"], _text(result)
        return _text(result)
    data(action="batch", ops=[{"op": "set", "path": "votes/v1", "data": {"choice": "a", "n": 2}},
                              {"op": "set", "path": "votes/v2", "data": {"choice": "b", "n": 5}}])
    data(action="update", path="votes/v1", data={"n": 3, "who": {"name": "x"}})
    assert json.loads(data(action="get", path="votes/v1"))["data"] == {"choice": "a", "n": 3, "who": {"name": "x"}}
    query = json.loads(data(action="query", path="votes", where=[{"field": "n", "op": ">", "value": 2}],
                            order_by="n", desc=True))
    assert [d["id"] for d in query["docs"]] == ["v2", "v1"]
    assert json.loads(data(action="list"))["collections"] == ["votes"]
    data(action="str_replace", path="votes/v2", old_str='"b"', new_str='"c"')
    assert json.loads(data(action="get", path="votes/v2"))["data"]["choice"] == "c"
    data(action="delete", path="votes/v2")
    assert "no document" in data(action="get", path="votes/v2")
    deep = _call(client, "artifacts", "artifact_data", {"id": ident, "action": "set", "path": "votes",
                                                        "data": {"x": 1}})
    assert deep["isError"] and "collection" in _text(deep)


def test_the_guide_names_what_the_page_calls(client) -> None:
    said = _text(_call(client, "artifacts", "artifact_guide", {"capabilities": ["db", "tts"]}))
    assert 'db.collection("votes")' in said and 'claude.use("tts")' in said and "not served here" not in said
    assert _call(client, "artifacts", "artifact_guide", {"capabilities": ["nope"]})["isError"]


def test_the_page_is_served_in_its_sandbox_with_its_runtime(client) -> None:
    from openprogram.models.gateway.artifacts import page as artifact_page, store as artifact_store
    (ident, _), _ = _publish(client, html=PAGE, files={"app.js": {"text": "go()"}}, capabilities={"db": {}})
    moved = client.get(f"/gateway/artifacts/{ident}", follow_redirects=False)
    assert moved.status_code == 302 and moved.headers["location"] == f"/gateway/artifacts/{ident}/"
    page = client.get(f"/gateway/artifacts/{ident}/", headers={"Sec-Fetch-Mode": "navigate"})
    assert page.status_code == 200 and page.headers["content-security-policy"] == artifact_page.PAGE_CSP
    assert page.headers["access-control-allow-origin"] == "*"
    body = page.text
    assert body.index("<script>// After yetone/magpie") > body.index("<head>")
    assert artifact_store.page_token(ident) in body
    # a script's fetch of the page never reads its token
    fetched = client.get(f"/gateway/artifacts/{ident}/", headers={"Sec-Fetch-Mode": "cors"})
    assert artifact_store.page_token(ident) not in fetched.text and fetched.text == PAGE
    js = client.get(f"/gateway/artifacts/{ident}@1/app.js")
    assert js.text == "go()" and js.headers["content-type"].startswith("text/javascript")
    assert "immutable" in js.headers["cache-control"]
    assert client.get(f"/gateway/artifacts/{ident}/nope.js").status_code == 404
    assert client.get("/gateway/artifacts/notanid/").status_code == 404
    # another name for 127.0.0.1 (a rebound DNS name) reads nothing
    assert client.get(f"/gateway/artifacts/{ident}/", headers={"Host": "evil.example:18100"}).status_code == 403


def test_the_pages_runtime_reaches_its_data_with_its_token_alone(client) -> None:
    from openprogram.models.gateway.artifacts import store as artifact_store
    (ident, _), _ = _publish(client, html=PAGE, capabilities={"db": {}, "artifact": {}})
    token = artifact_store.page_token(ident)
    api = f"/gateway/artifacts/{ident}/_api/"

    def post(what, body, **kw):
        return client.post(api + what, content=json.dumps(body), headers={"Content-Type": "text/plain",
                                                                          "Origin": "null"}, **kw)
    assert post("db", {"t": "wrong", "op": "get", "path": "a/b"}).status_code == 403
    assert post("db", {"t": token, "op": "set", "path": "notes/n1", "data": {"x": 1}}).json() == {}
    assert post("db", {"t": token, "op": "get", "path": "notes/n1"}).json()["doc"]["data"] == {"x": 1}
    missing = post("db", {"t": token, "op": "update", "path": "notes/n2", "data": {"x": 1}})
    assert missing.status_code == 400 and missing.json()["error"]["code"] == "invalid_argument"
    docs = post("db", {"t": token, "op": "query", "collection": "notes", "where": []}).json()["docs"]
    assert [d["id"] for d in docs] == ["n1"]
    # the page saves itself: a new version, and one built on an older refused
    saved = post("publish", {"t": token, "html": PAGE.replace("Lunch", "Brunch"), "base": 1})
    assert saved.json() == {"version": "2"} and artifact_store.get(ident).title == "Brunch poll"
    stale = post("publish", {"t": token, "files": {"a.json": {"text": "{}"}}, "base": 1})
    assert stale.status_code == 409 and stale.json()["error"]["code"] == "conflict"
    # mcp is the shell's, never the page's
    assert post("mcp", {"t": token, "op": "list"}).status_code == 403
    shell = artifact_store.shell_token(ident)
    assert post("mcp", {"t": shell, "op": "list"}).status_code == 403  # mcp isn't declared


def test_the_pages_mcp_calls_reach_its_manifest_alone(client, mcp) -> None:
    from openprogram.models.gateway.artifacts import store as artifact_store
    (ident, _), _ = _publish(client, html=PAGE, capabilities={
        "mcp": {"servers": [{"server": "github", "tools": ["list_issues"]}, {"server": "gone", "tools": ["x"]}]}})
    token = artifact_store.shell_token(ident)
    page = client.post(f"/gateway/artifacts/{ident}/_api/mcp", content=json.dumps(
        {"t": artifact_store.page_token(ident), "op": "list"}))
    assert page.status_code == 403  # the page's own token never reaches a tool

    def post(body):
        return client.post(f"/gateway/artifacts/{ident}/_api/mcp", content=json.dumps({"t": token, **body}),
                           headers={"Content-Type": "text/plain"})
    listed = post({"op": "list"}).json()
    assert [s["server"] for s in listed["servers"]] == ["github"]
    assert [t["name"] for t in listed["servers"][0]["tools"]] == ["list_issues"]
    described = post({"op": "describe", "server": "github", "tool": "list_issues"}).json()
    assert described["inputSchema"] == {"type": "object"}
    ran = post({"op": "call", "server": "github", "tool": "list_issues", "input": {"state": "open"}}).json()
    assert ran["annotations"] == {"readOnlyHint": True} and mcp == [("github", "list_issues", {"state": "open"})]
    outside = post({"op": "call", "server": "github", "tool": "create_issue", "input": {}})
    assert outside.status_code == 403 and outside.json()["error"]["code"] == "not_in_manifest"
    failed = post({"op": "call", "server": "github", "tool": "list_issues", "input": {"fail": True}}).json()
    assert failed["error"]["code"] == "tool_error" and failed["error"]["message"] == "no such repo"
    absent = post({"op": "call", "server": "gone", "tool": "x"})
    assert absent.status_code == 404 and absent.json()["error"]["code"] == "server_not_connected"


def test_the_store_keeps_each_version_and_its_limits(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "state"))
    from openprogram.models.gateway.artifacts import store
    a = store.publish(page=b"<title> A  page </title>", files={"x/y.css": b"a"})
    assert store.valid_id(a.id) and a.title == "A page" and a.latest().files == ["x/y.css"]
    with pytest.raises(store.Refused):
        store.publish(ident=a.id, files={"x": b"1"})  # x is a folder of the version
    with pytest.raises(store.Refused):
        store.publish(page=b"\xff\xfe")
    with pytest.raises(store.Refused):
        store.parse_capabilities({"camera": {}})
    with pytest.raises(store.NotFound):
        store.file(a.id, 5, "")
    assert store.parse_capabilities(None) is None and store.parse_capabilities({"db": None}) == {"db": {}}
    assert store.merge({"a": {"b": 1, "c": [1]}}, {"a": {"c": [2]}, "d": 1}) == {"a": {"b": 1, "c": [2]}, "d": 1}
    with pytest.raises(store.Refused):
        store.batch(a.id, [{"op": "set", "path": "a/b", "data": {"x": "y" * (store.MAX_DOC_BYTES + 1)}}])
    assert store.page_token_ok(a.id, store.page_token(a.id)) and not store.page_token_ok(a.id, "x")


# The gateway's own servers (own_mcp_test.go)

def test_the_gateways_own_servers_are_listed(client) -> None:
    listed = client.get("/gateway/openai/v1/openprogram/mcp").json()
    rows = {s["name"]: s for s in listed["servers"]}
    for name in ("memory", "sessions", "settings", "artifacts", "hub"):
        assert rows["openprogram-" + name]["path"] == "/gateway/mcp/openprogram/" + name
    assert rows["openprogram-artifacts"]["tools"][0] == "publish_artifact"
    assert listed["signedIn"] == []


# The gateway lets a browser on this computer into an artifact alone (owner_auth.py)

def _scope(path, host="127.0.0.1:18100", peer="127.0.0.1", method="GET", **headers):
    return {"type": "http", "method": method, "path": path, "client": (peer, 5000),
            "headers": [(b"host", host.encode())] + [(k.replace("_", "-").encode(), v.encode())
                                                     for k, v in headers.items()]}


def test_owner_auth_lets_a_browser_here_into_an_artifact_alone() -> None:
    from openprogram.interfaces.server import owner_auth

    def let(scope):
        headers: dict[str, list[str]] = {}
        for k, v in scope["headers"]:
            headers.setdefault(k.decode(), []).append(v.decode())
        return owner_auth._gateway_artifact(scope, headers)
    assert let(_scope("/gateway/artifacts/abc/"))
    assert let(_scope("/gateway/artifacts/abc/_api/db", method="POST"))
    assert not let(_scope("/gateway/artifacts/abc/", host="evil.example:18100"))
    assert not let(_scope("/gateway/artifacts/abc/", peer="192.168.1.9"))
    assert not let(_scope("/gateway/artifacts/abc/", x_forwarded_for="1.2.3.4"))
    assert not let(_scope("/gateway/openai/v1/models"))
    assert not let(_scope("/gateway/artifacts/abc/", method="DELETE"))


def test_an_agent_saves_to_memory_more_than_once(client) -> None:
    for text in ("The user prefers short names #style", "The user works in Berlin #place"):
        saved = _call(client, "memory", "memory_save", {"text": text})
        assert not saved.get("isError"), _text(saved)
