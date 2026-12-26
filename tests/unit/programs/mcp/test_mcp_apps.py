"""MCP Apps rules without a server (extensions/mcp/apps.py, routes/mcp_app_frame.py)."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from mcp.types import CallToolResult, TextContent, Tool

from openprogram.extensions.mcp import apps


def _tool(name: str, meta: dict | None = None) -> Tool:
    return Tool.model_validate({"name": name, "inputSchema": {"type": "object"}, **({"_meta": meta} if meta else {})})


def test_the_view_uri_and_visibility_come_from_the_tool_meta():
    assert apps.resource_uri(_tool("a", {"ui": {"resourceUri": "ui://x/a.html"}})) == "ui://x/a.html"
    # The deprecated flat key is still read.
    assert apps.resource_uri(_tool("a", {"ui/resourceUri": "ui://x/a.html"})) == "ui://x/a.html"
    assert apps.resource_uri(_tool("a", {"ui": {"resourceUri": "https://x/a.html"}})) is None
    assert apps.resource_uri(_tool("a")) is None
    assert apps.visibility(_tool("a")) == ("model", "app")
    assert apps.visibility(_tool("a", {"ui": {"visibility": ["app"]}})) == ("app",)


def test_only_bare_origins_reach_the_policy():
    csp = apps.normalize_csp({
        "connectDomains": [
            "https://api.example.com", "https://API.example.com/", "wss://live.example.com:8443",
            "https://x.com; script-src *", "'unsafe-eval'", "*", "http://evil.com",
            "https://evil.com/path", "javascript:alert(1)", 7,
        ],
        "resourceDomains": ["https://*.cdn.example.com", "http://localhost:5173"],
        "frameDomains": "https://not-a-list.example",
    })
    assert csp == {
        "connect_domains": ["https://api.example.com", "wss://live.example.com:8443"],
        "resource_domains": ["https://*.cdn.example.com", "http://localhost:5173"],
    }


def _directives(policy: str) -> dict[str, list[str]]:
    return {part.split()[0]: part.split()[1:] for part in policy.split("; ")}


def test_the_default_policy_allows_inline_code_and_no_network():
    d = _directives(apps.content_security_policy(None))
    assert d["sandbox"] == ["allow-scripts"], "an opaque origin: never allow-same-origin"
    assert d["default-src"] == ["'none'"]
    assert d["connect-src"] == ["'none'"]
    assert d["frame-src"] == ["'none'"]
    assert d["base-uri"] == ["'none'"]
    assert d["form-action"] == ["'none'"]
    assert d["object-src"] == ["'none'"]
    assert d["frame-ancestors"] == ["'self'"]
    assert "'self'" not in d["script-src"] + d["img-src"] + d["connect-src"], "'self' would be the App's own API"
    assert "'unsafe-eval'" not in d["script-src"]
    assert not any(s.startswith(("http", "*")) for s in d["img-src"]), "no remote image to carry data out"


def test_declared_origins_open_only_their_directives():
    d = _directives(apps.content_security_policy({
        "connect_domains": ["https://api.example.com"],
        "resource_domains": ["https://cdn.example.com", "https://x.com; connect-src *"],
    }))
    assert d["connect-src"] == ["https://api.example.com"]
    assert "https://cdn.example.com" in d["script-src"] and "https://cdn.example.com" in d["img-src"]
    assert "https://cdn.example.com" not in d["connect-src"]
    assert all("x.com" not in " ".join(v) for v in d.values())


def test_the_frame_page_is_served_under_the_derived_policy():
    import json

    from openprogram.interfaces.server.routes import mcp_app_frame

    class _App:
        def __init__(self):
            self.routes = {}

        def get(self, path):
            def add(fn):
                self.routes[path] = fn
                return fn
            return add

    app = _App()
    mcp_app_frame.register(app)
    request = SimpleNamespace(query_params={"csp": json.dumps({"connect_domains": ["https://api.example.com"]})})
    response = asyncio.run(app.routes["/mcp-app-frame"](request))
    d = _directives(response.headers["content-security-policy"])
    assert d["sandbox"] == ["allow-scripts"]
    assert d["connect-src"] == ["https://api.example.com"]
    assert "camera=()" in response.headers["permissions-policy"]
    page = response.body.decode()
    assert 'setAttribute("sandbox", "allow-scripts")' in page
    for method in ("ui/notifications/sandbox-proxy-ready", "ui/notifications/sandbox-resource-ready"):
        assert method in page
    # A bad parameter falls back to the default block.
    bad = asyncio.run(app.routes["/mcp-app-frame"](SimpleNamespace(query_params={"csp": "{not json"})))
    assert _directives(bad.headers["content-security-policy"])["connect-src"] == ["'none'"]


class _Client:
    def __init__(self, name, tools, html="<p>view</p>"):
        self.config = SimpleNamespace(name=name, always_load=False)
        self.tools = tools
        self.is_ready = True
        self.calls = []
        self.html = html

    async def call_tool(self, name, args, *, on_progress=None):
        self.calls.append((name, args))
        return CallToolResult(content=[TextContent(type="text", text="ok")], structuredContent={"n": 1})

    async def read_resource(self, uri):
        return [{"uri": uri, "mimeType": "text/html;profile=mcp-app", "text": self.html,
                 "_meta": {"ui": {"csp": {"connectDomains": ["https://api.example.com", "*"]}}}}]


def test_the_payload_carries_the_view_and_checks_its_size():
    tool = _tool("show", {"ui": {"resourceUri": "ui://s/v.html"}})
    result = CallToolResult(content=[TextContent(type="text", text="hi")], structuredContent={"n": 2})
    payload = asyncio.run(apps.app_payload(_Client("s", [tool]), tool, result))
    assert payload["html"] == "<p>view</p>"
    assert payload["csp"] == {"connect_domains": ["https://api.example.com"]}
    assert payload["tool_result"]["structuredContent"] == {"n": 2}
    big = _Client("s", [tool], html="x" * (apps.MAX_HTML_CHARS + 1))
    assert asyncio.run(apps.app_payload(big, tool, result)) is None
    assert asyncio.run(apps.app_payload(_Client("s", [tool]), _tool("plain"), result)) is None


def test_the_tool_result_event_and_block_carry_the_view():
    from openprogram.interfaces.server.transcript.blocks import project_blocks
    from openprogram.models.providers.types import AgentToolResult
    from openprogram.models.providers.types import TextContent as OpText
    from openprogram.runtime.conversation.event_parsing import agent_event_to_envelope

    view = {"server": "s", "tool": "show", "resource_uri": "ui://s/v.html", "html": "<p>v</p>"}
    result = AgentToolResult(content=[OpText(text="ok")], details={"mcp_server": "s", "mcp_app": view})
    ev = SimpleNamespace(type="tool_execution_end", tool_name="s__show", tool_call_id="c1",
                         result=result, is_error=False, outcome="completed")
    req = SimpleNamespace(session_id="s1", user_msg_id="u1")
    event = agent_event_to_envelope(ev, req)["data"]["event"]
    assert event["type"] == "tool_result" and event["mcp_app"] == view
    blocks, _tools, _ = project_blocks("r1", [{"type": "tool", "tool": "s__show", "tool_call_id": "c1",
                                              "result": "ok", "mcp_app": view}])
    assert blocks[0]["mcp_app"] == view


@pytest.fixture
def two_servers(monkeypatch):
    from openprogram.extensions.mcp import registry

    counter = _Client("counter", [
        _tool("increment", {"ui": {"visibility": ["app"]}}),
        _tool("reset", {"ui": {"visibility": ["model"]}}),
    ])
    files = _Client("files", [_tool("read_file")])
    monkeypatch.setitem(registry._clients, "counter", counter)
    monkeypatch.setitem(registry._clients, "files", files)
    monkeypatch.setattr(apps, "_request_for", lambda session_id, authority: SimpleNamespace(session_id=session_id))
    return counter, files


def _allow(monkeypatch, outcome="allow"):
    from openprogram.runtime.permissions import refusal

    seen = []

    def decide(name, req, args):
        seen.append(name)
        if outcome == "deny":
            item = refusal.Refusal(layer="rule", code="RULE_DENY", what=name, why="a deny rule", change="Settings")
            return refusal.Decision("deny", "RULE_DENY", "rule", refusal=item)
        return refusal.Decision(outcome, "X", "mode")

    monkeypatch.setattr(apps, "_decide", decide)
    return seen


def test_a_view_reaches_only_its_own_servers_app_tools(two_servers, monkeypatch):
    counter, files = two_servers
    seen = _allow(monkeypatch)
    result = asyncio.run(apps.call_from_app("s1", "counter", "increment", {"count": 1}, authority={}))
    assert result["structuredContent"] == {"n": 1}
    assert counter.calls == [("increment", {"count": 1})]
    assert seen == ["counter__increment"], "decided under the namespaced name the rules use"
    for name in ("read_file", "files__read_file", "../files/read_file"):
        with pytest.raises(apps.AppCallRefused) as refused:
            asyncio.run(apps.call_from_app("s1", "counter", name, {}, authority={}))
        assert refused.value.code == "tool_not_found"
    assert files.calls == []
    with pytest.raises(apps.AppCallRefused) as refused:
        asyncio.run(apps.call_from_app("s1", "counter", "reset", {}, authority={}))
    assert refused.value.code == "tool_not_app_visible"
    with pytest.raises(apps.AppCallRefused) as refused:
        asyncio.run(apps.call_from_app("s1", "gone", "increment", {}, authority={}))
    assert refused.value.code == "server_unavailable"


def test_a_denied_view_call_never_reaches_the_server(two_servers, monkeypatch):
    counter, _files = two_servers
    _allow(monkeypatch, "deny")
    asked = []
    monkeypatch.setattr(apps, "_ask_approval", lambda *a: asked.append(a) or "allow")
    with pytest.raises(apps.AppCallRefused) as refused:
        asyncio.run(apps.call_from_app("s1", "counter", "increment", {}, authority={}))
    assert refused.value.code == "permission_denied"
    assert counter.calls == [] and asked == []


@pytest.mark.parametrize("outcome", ["ask", "auto"])
@pytest.mark.parametrize("answer, code", [("allow", None), ("deny", "user_declined"), ("cancelled", "approval_cancelled")])
def test_a_view_call_that_would_ask_waits_for_the_person(two_servers, monkeypatch, outcome, answer, code):
    counter, _files = two_servers
    _allow(monkeypatch, outcome)
    asked = []
    monkeypatch.setattr(apps, "_ask_approval", lambda *a: asked.append(a) or answer)
    if code is None:
        asyncio.run(apps.call_from_app("s1", "counter", "increment", {"count": 2}, authority={}))
        assert counter.calls == [("increment", {"count": 2})]
    else:
        with pytest.raises(apps.AppCallRefused) as refused:
            asyncio.run(apps.call_from_app("s1", "counter", "increment", {"count": 2}, authority={}))
        assert refused.value.code == code
        assert counter.calls == []
    assert asked == [("s1", "counter", "counter__increment", {"count": 2})]


def test_a_view_reads_only_its_own_servers_resources(two_servers):
    counter, files = two_servers
    read = []
    counter.read_resource = lambda uri: asyncio.sleep(0, [read.append(uri) or {"uri": uri, "text": "count"}])
    assert asyncio.run(apps.read_for_app("counter", "counter://label")) == {
        "contents": [{"uri": "counter://label", "text": "count"}]}
    assert read == ["counter://label"]
    for bad in ("", None, "x" * 3000):
        with pytest.raises(apps.AppCallRefused):
            asyncio.run(apps.read_for_app("counter", bad))
    with pytest.raises(apps.AppCallRefused) as refused:
        asyncio.run(apps.read_for_app("gone", "files://etc/hosts"))
    assert refused.value.code == "server_unavailable"


def test_model_context_is_bounded_and_has_no_secrets():
    text = apps.context_text("counter", "show_counter", [
        {"type": "text", "text": "The counter shows 5. key sk-ant-api03-" + "a" * 40},
        {"type": "image", "data": "..."},
    ], {"count": 5, "api_key": "hunter2"})
    assert text.startswith("The show_counter view from the MCP server counter")
    assert "The counter shows 5." in text and "[image content not shown]" in text
    assert "hunter2" not in text and "sk-ant-api03-" + "a" * 40 not in text
    assert apps.context_text("s", "t", [], None) == ""
    long = apps.context_text("s", "t", [{"type": "text", "text": "x" * (apps.MAX_CONTEXT_CHARS * 2)}], None)
    assert len(long) < apps.MAX_CONTEXT_CHARS + 200


def test_model_context_goes_to_the_next_turn_once(monkeypatch):
    from openprogram.runtime.conversation import view_context

    meta: dict = {}

    class _Store:
        def update_session_dict(self, session_id, field, update):
            value = update(dict(meta.get(field) or {}))
            if value is not None:
                meta[field] = value
            return value

    monkeypatch.setattr(view_context, "_store", lambda: _Store())
    apps.update_model_context("s1", "counter", "show_counter", "call-1", [{"type": "text", "text": "shows 4"}], None)
    apps.update_model_context("s1", "counter", "show_counter", "call-1", [{"type": "text", "text": "shows 5"}], None)
    apps.update_model_context("s1", "counter", "show_counter", "call-2", [{"type": "text", "text": "other"}], None)
    taken = view_context.take_view_context("s1")
    assert "shows 5" in taken and "shows 4" not in taken and "other" in taken
    assert view_context.take_view_context("s1") == ""
    apps.update_model_context("s1", "counter", "show_counter", "call-1", [{"type": "text", "text": "x"}], None)
    apps.update_model_context("s1", "counter", "show_counter", "call-1", [], None)
    assert view_context.take_view_context("s1") == "", "an empty update withdraws the view's context"


def test_the_view_shows_while_its_call_runs(two_servers):
    """The adapter reads the view while the call runs and reports it as progress;
    the progress event becomes a ``tool_view`` stream event the tool block takes."""
    from openprogram.extensions.mcp.adapter import register_remote_tool
    from openprogram.programs._host import runtime as tool_registry
    from openprogram.runtime.conversation.event_parsing import agent_event_to_envelope

    counter, _files = two_servers
    gate = asyncio.Event()
    updates = []

    async def slow_call(name, args, *, on_progress=None):
        await gate.wait()
        return CallToolResult(content=[TextContent(type="text", text="ok")], structuredContent={"n": 1})

    counter.call_tool = slow_call
    tool = _tool("show", {"ui": {"resourceUri": "ui://counter/v.html"}})
    name = register_remote_tool(counter, tool)
    agent_tool = tool_registry.get(name)
    tool_registry.unregister(name)

    async def run():
        task = asyncio.ensure_future(agent_tool.execute("c1", {}, None, updates.append))
        for _ in range(50):
            await asyncio.sleep(0)
        assert len(updates) == 1 and "tool_result" not in updates[0].details["mcp_app"]
        gate.set()
        return await task

    result = asyncio.run(run())
    assert result.details["mcp_app"]["tool_result"]["structuredContent"] == {"n": 1}
    ev = SimpleNamespace(type="tool_execution_update", tool_name="counter__show", tool_call_id="c1",
                         partial_result=updates[0])
    event = agent_event_to_envelope(ev, SimpleNamespace(session_id="s1", user_msg_id="u1"))["data"]["event"]
    assert event["type"] == "tool_view" and event["mcp_app"]["html"] == "<p>view</p>"
    plain = SimpleNamespace(type="tool_execution_update", tool_name="bash", tool_call_id="c2",
                            partial_result=SimpleNamespace(details={}))
    assert agent_event_to_envelope(plain, SimpleNamespace(session_id="s1", user_msg_id="u1")) is None


def test_the_permission_decision_is_the_model_calls_one(monkeypatch):
    """The same ``permission_decision`` the turn's tool wrapper uses: Bypass runs, Ask asks."""
    from openprogram.runtime.permissions.authority import local_owner_authority
    from openprogram.runtime.permissions.modes import PermissionRules

    def req(mode, rules=None):
        return SimpleNamespace(session_id="s1", source="web", agent_id="main", permission_mode=mode,
                               _permission_version=0, permission_rules=rules or PermissionRules(),
                               **local_owner_authority())

    assert apps._decide("counter__increment", req("bypass"), {}).outcome == "allow"
    assert apps._decide("counter__increment", req("ask"), {}).outcome == "ask"
    assert apps._decide("counter__increment", req("ask", PermissionRules(allow=["counter__increment"])), {}).outcome == "allow"
    assert apps._decide("counter__increment", req("bypass", PermissionRules(deny=["counter__increment"])), {}).outcome == "deny"


def test_the_tool_block_takes_the_view_while_running_and_the_result_at_the_end(tmp_path, monkeypatch):
    from openprogram.runtime.agent.turns import request as turn_request
    from openprogram.runtime.context.session_database import SessionDB
    from openprogram.runtime.conversation.turn_runtime.stream_tap import make_stream_tap
    from openprogram.runtime.permissions.authority import local_owner_authority
    from openprogram.state.store import SessionNodeWriter
    from openprogram.state.store.session.nodes import Call

    db = SessionDB(tmp_path / "sessions-git")
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: db)
    monkeypatch.setattr("openprogram.state.store.session.session_store.default_store", lambda: db)
    monkeypatch.setattr("openprogram.state.store.default_store", lambda: db)
    db.create_session("c1", "main")
    writer = SessionNodeWriter(db, "c1")
    writer.append(Call(id="u", role="user", output="start"))
    writer.append(Call(id="u_reply", role="llm", output="", predecessor="u"))
    req = turn_request.TurnRequest(session_id="c1", agent_id="main", source="web", user_msg_id="u",
                                   user_text="start", permission_mode="bypass", **local_owner_authority())
    tap = make_stream_tap(on_event=lambda env: None, req=req, assistant_msg_id="u_reply",
                          placeholder_inserted=True, agentic_tool_names=set())

    def send(event):
        tap({"type": "chat_response", "data": {"type": "stream_event", "session_id": "c1",
                                               "msg_id": "u", "event": event}})

    view = {"server": "counter", "tool": "show", "resource_uri": "ui://counter/v.html", "html": "<p>v</p>"}
    send({"type": "tool_use", "tool": "counter__show", "tool_call_id": "c1", "input": "{}"})
    send({"type": "tool_view", "tool": "counter__show", "tool_call_id": "other", "mcp_app": view})
    [card] = [b for b in tap.blocks if b["type"] == "tool"]
    assert "mcp_app" not in card, "a view goes only to its own call"
    send({"type": "tool_view", "tool": "counter__show", "tool_call_id": "c1", "mcp_app": view})
    assert card["mcp_app"] == view and card["result"] is None
    done = {**view, "tool_result": {"content": [], "structuredContent": {"n": 1}}}
    send({"type": "tool_result", "tool": "counter__show", "tool_call_id": "c1", "result": "ok",
          "is_error": False, "mcp_app": done})
    assert card["mcp_app"] == done and card["result"] == "ok"
    send({"type": "tool_view", "tool": "counter__show", "tool_call_id": "c1", "mcp_app": view})
    assert card["mcp_app"] == done, "a late view never replaces the finished one"
