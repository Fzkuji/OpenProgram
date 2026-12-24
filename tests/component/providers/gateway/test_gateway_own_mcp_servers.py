"""OpenProgram's own MCP servers on the gateway: web search, image
recognition, images, the browser and OpenProgram's tools, and the agents
they are given to.

After yetone/magpie ``internal/gateway/mcp_test.go``, ``search_mcp_test.go``,
``search_mcp_bounds_test.go``, ``vision_mcp_test.go``, ``image_mcp_test.go``,
``image_mcp_models_test.go``, ``browser_one_test.go``, ``tools_mcp_test.go``,
``mcp_calls_test.go`` and ``internal/library/desktop_managed_test.go`` (MIT
License, Copyright (c) yetone). What the servers run above the models layer
(``own_mcp_port``), the models and the vendors are stood in for, so nothing
leaves the machine.
"""
from __future__ import annotations

import asyncio
import base64
import json
import struct
import zlib

import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient

from .test_agent_claude_desktop import _json, _on, home  # noqa: F401 - fixture


def _png(width: int = 4, height: int = 3) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    raw = b"".join(b"\x00" + b"\x00\x00\x00" * width for _ in range(height))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


PNG = _png()
PNG_URL = "data:image/png;base64," + base64.b64encode(PNG).decode("ascii")


@pytest.fixture
def ports(monkeypatch):
    """The upper layers' behaviours, stood in for and recorded."""
    from openprogram.models.gateway import own_mcp_port
    monkeypatch.setattr(own_mcp_port, "_behaviours", {})
    seen: dict[str, list] = {"search": [], "fetch": [], "browser": [], "tool": []}

    def search(query, count):
        seen["search"].append((query, count))
        return f"results for {query}", [{"title": "A", "url": "https://a.example"}]

    def fetch(url):
        seen["fetch"].append(url)
        return url + "#final", "# The Title\n\n" + "x" * 50

    def browsers():
        return [{"name": "chrome", "label": "Google Chrome", "ready": True},
                {"name": "edge", "label": "Microsoft Edge", "ready": True},
                {"name": "brave", "label": "Brave", "ready": False}]

    def browser(call, session):
        seen["browser"].append((call, session))
        if call["action"] == "get_state" and call["args"].get("include") == "screenshot":
            return {"text": "page", "images": [("image/png", "AAAA")], "is_error": False}
        return {"text": f"did {call['action']}", "images": [], "is_error": False}

    def runtime_tools(client):
        return [{"name": "read", "description": "Read a file", "inputSchema": {"type": "object"}},
                {"name": "grep", "description": "Search", "inputSchema": None}]

    async def call_runtime_tool(client, name, arguments):
        seen["tool"].append((client, name, arguments))
        if name not in ("read", "grep"):
            raise LookupError(name)
        if arguments.get("bad"):
            raise ValueError("schema")
        return {"content": [{"type": "text", "text": f"{name} ran"}], "isError": False}

    own_mcp_port.register(web_search=search, web_fetch=fetch, browsers=browsers, browser=browser,
                          runtime_tools=runtime_tools, call_runtime_tool=call_runtime_tool)
    return seen


@pytest.fixture
def client(tmp_path, monkeypatch, ports):
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "state"))
    from openprogram.interfaces.server.routes import gateway_mcp
    from openprogram.models.gateway import own_mcp_port
    behaviours = dict(own_mcp_port._behaviours)
    app = FastAPI()
    gateway_mcp.register(app)
    own_mcp_port._behaviours.clear()
    own_mcp_port._behaviours.update(behaviours)  # the stand-ins, not the real ones register put
    return TestClient(app)


def _rpc(client, server, method, params=None, *, ident=1, headers=None, sub=""):
    body = {"jsonrpc": "2.0", "id": ident, "method": method}
    if params is not None:
        body["params"] = params
    path = f"/gateway/mcp/openprogram/{server}" + (f"/{sub}" if sub else "")
    return client.post(path, json=body, headers=headers or {})


def _call(client, server, tool, arguments, **kw):
    reply = _rpc(client, server, "tools/call", {"name": tool, "arguments": arguments}, **kw)
    assert reply.status_code == 200, reply.text
    return reply.json()


def _text(answer) -> str:
    return "\n".join(block["text"] for block in answer["result"]["content"] if block["type"] == "text")


# Serving (search_mcp.go serveMCP, mcp_test.go)

def test_each_server_initializes_and_lists_its_tools(client) -> None:
    expected = {"web-search": ["web_search", "web_fetch"], "vision": ["analyze_image"],
                "image": ["generate_image", "generate_video", "generation_result"], "browser": ["browser"],
                "tools": ["read", "grep"]}
    for server, tools in expected.items():
        reply = _rpc(client, server, "initialize", {"protocolVersion": "2025-06-18"})
        assert reply.status_code == 200
        assert reply.headers.get("mcp-session-id")
        result = reply.json()["result"]
        assert result["protocolVersion"] == "2025-06-18"
        assert result["serverInfo"]["name"] == "openprogram-" + server
        listed = _rpc(client, server, "tools/list").json()["result"]["tools"]
        assert [tool["name"] for tool in listed] == tools
    assert _rpc(client, "vision", "initialize", {"protocolVersion": "1999-01-01"}).json()["result"][
        "protocolVersion"] == "2025-11-25"


def test_requests_the_servers_refuse(client) -> None:
    assert client.get("/gateway/mcp/openprogram/web-search").status_code == 405
    assert client.post("/gateway/mcp/openprogram/nowhere", json={}).status_code == 404
    bad = client.post("/gateway/mcp/openprogram/web-search", content=b"{not json")
    assert bad.status_code == 400 and bad.json()["error"]["code"] == -32700
    page = _rpc(client, "web-search", "ping", headers={"Origin": "https://evil.example"})
    assert page.status_code == 403
    assert _rpc(client, "web-search", "resources/list").json()["error"]["code"] == -32601
    # a notification, and an answer to nothing asked, are answered 202
    note = client.post("/gateway/mcp/openprogram/web-search",
                       json={"jsonrpc": "2.0", "method": "notifications/initialized"})
    assert note.status_code == 202
    big = client.post("/gateway/mcp/openprogram/web-search", content=b"[" + b" " * (1 << 20) + b"]")
    assert big.status_code == 413


def test_a_batch_is_answered_with_a_batch(client) -> None:
    reply = client.post("/gateway/mcp/openprogram/web-search", json=[
        {"jsonrpc": "2.0", "id": 1, "method": "ping"},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": "b", "method": "tools/list"}])
    assert [m["id"] for m in reply.json()] == [1, "b"]


def test_each_tool_call_is_a_row_of_the_call_log(client) -> None:
    from openprogram.models.gateway.mcp import serve as mcp_serve
    before = len(mcp_serve.calls())
    _call(client, "web-search", "web_search", {"query": ""})
    _call(client, "web-search", "web_search", {"query": "rust"})
    rows = mcp_serve.calls()[before:]
    assert [(r["server"], r["tool"]) for r in rows] == [("web-search", "web_search")] * 2
    assert rows[0]["error"] == "web_search needs a query" and rows[1]["error"] == ""
    assert rows[1]["endpoint"] == "/gateway/mcp/openprogram/web-search"
    assert mcp_serve.failure_of(None, {"message": "nope"}) == "nope"
    assert mcp_serve.failure_of(mcp_serve.tool_result("ok"), None) == ""


def test_asking_the_client_waits_for_its_answer() -> None:
    from openprogram.models.gateway.mcp import serve as mcp_serve

    async def scenario():
        exchange = mcp_serve._Exchange(True)
        call = mcp_serve.Call(request=None, method="tools/call", params={}, id=1, exchange=exchange)
        asked = asyncio.ensure_future(mcp_serve.ask_client(call, "roots/list", wait=2))
        sent = await exchange.events.get()
        assert sent["method"] == "roots/list" and exchange.streamed.is_set()
        mcp_serve._answered({"jsonrpc": "2.0", "id": sent["id"], "result": {"roots": []}})
        assert await asked == {"result": {"roots": []}}
        with pytest.raises(mcp_serve.CantAsk):
            await mcp_serve.ask_client(mcp_serve.Call(request=None, method="x", params={}, id=2,
                                                      exchange=mcp_serve._Exchange(False)), "roots/list")
        with pytest.raises(TimeoutError):
            await mcp_serve.ask_client(call, "roots/list", wait=0.05)
    asyncio.run(scenario())


def test_a_server_that_asks_answers_with_an_event_stream(client) -> None:
    from openprogram.models.gateway.mcp import serve as mcp_serve

    async def handle(call):
        if call.method == "tools/call":
            try:
                await mcp_serve.ask_client(call, "roots/list", wait=0.05)
            except TimeoutError as exc:
                return mcp_serve.tool_result(str(exc), True), None
        return {}, None
    mcp_serve.register(mcp_serve.Server("asking", "a test server", handle))
    try:
        reply = client.post("/gateway/mcp/openprogram/asking", json={
            "jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "x"}},
            headers={"Accept": "application/json, text/event-stream"})
        assert reply.headers["content-type"].startswith("text/event-stream")
        events = [json.loads(line[6:]) for line in reply.text.splitlines() if line.startswith("data: ")]
        assert events[0]["method"] == "roots/list"
        assert events[-1]["id"] == 7 and "didn't answer roots/list" in events[-1]["result"]["content"][0]["text"]
    finally:
        mcp_serve._servers.pop("asking", None)


# Web search (search_mcp_test.go, search_mcp_bounds_test.go, search_fetch_test.go)

def test_web_search_holds_the_count_and_scopes_the_sites(client, ports) -> None:
    answer = _call(client, "web-search", "web_search", {"query": " rust ", "count": "50",
                                                         "allowed_domains": ["https://docs.rs/x", "crates.io"],
                                                         "blocked_domains": ["spam.example"]})
    assert _text(answer) == 'results for rust (site:docs.rs OR site:crates.io) -site:spam.example'
    assert ports["search"][-1][1] == 20
    _call(client, "web-search", "web_search", {"query": "go", "count": 0})
    _call(client, "web-search", "web_search", {"query": "go", "count": "many"})
    assert [count for _, count in ports["search"][-2:]] == [1, 6]
    tool = _rpc(client, "web-search", "tools/list").json()["result"]["tools"][0]
    assert tool["inputSchema"]["properties"]["count"]["maximum"] == 20


def test_web_search_says_why_it_could_not(client, ports, monkeypatch) -> None:
    from openprogram.models.gateway import own_mcp_port

    def refused(query, count):
        raise LookupError("every web search backend failed")
    monkeypatch.setitem(own_mcp_port._behaviours, "web_search", refused)
    answer = _call(client, "web-search", "web_search", {"query": "x"})
    assert answer["result"]["isError"] and "every web search backend failed" in _text(answer)
    unknown = _call(client, "web-search", "nope", {})
    assert unknown["error"]["code"] == -32602


def test_web_fetch_reads_a_page_in_parts(client, ports) -> None:
    first = _text(_call(client, "web-search", "web_fetch", {"url": "https://a.example/p", "max_chars": 20}))
    assert first.startswith("URL: https://a.example/p#final\nTitle: The Title\n\n# The Title")
    assert "call web_fetch with offset=20 to read on" in first
    last = _text(_call(client, "web-search", "web_fetch", {"url": "https://a.example/p", "offset": 20}))
    assert "more characters" not in last
    past = _text(_call(client, "web-search", "web_fetch", {"url": "https://a.example/p", "offset": 999}))
    assert "none from offset 999" in past
    refused = _call(client, "web-search", "web_fetch", {"url": "file:///etc/passwd"})
    assert refused["result"]["isError"] and "only http:// and https://" in _text(refused)
    negative = _call(client, "web-search", "web_fetch", {"url": "https://a.example", "offset": -1})
    assert "can't be negative" in _text(negative)


def test_the_web_fetch_port_reads_openprograms_answer(monkeypatch) -> None:
    from openprogram.interfaces.server.routes import gateway_mcp
    from openprogram.programs.tools.web import web_fetch
    monkeypatch.setattr(web_fetch, "execute", lambda **kw: "# https://b.example/x\n(content-type: text/html)\n\nhello")
    assert gateway_mcp._web_fetch("https://b.example") == ("https://b.example/x", "hello")
    monkeypatch.setattr(web_fetch, "execute", lambda **kw: "Error: HTTP 404 Not Found for https://b.example")
    with pytest.raises(ValueError, match="HTTP 404"):
        gateway_mcp._web_fetch("https://b.example")


# Image recognition (vision_mcp_test.go)

def _call_of(local: bool = True):
    from openprogram.models.gateway.mcp.serve import Call
    return Call(request=None, method="tools/call", params={}, id=1, agent="codex", local=local)


def test_an_image_is_taken_as_a_url_a_data_url_or_a_local_file(tmp_path) -> None:
    from openprogram.models.gateway.mcp.serve import ToolFailed
    from openprogram.models.gateway.mcp.vision import image_source
    assert image_source(_call_of(), "https://x.example/a.png", "t") == "https://x.example/a.png"
    assert image_source(_call_of(), PNG_URL, "t") == PNG_URL
    picture = tmp_path / "shot.png"
    picture.write_bytes(PNG)
    assert image_source(_call_of(), str(picture), "t") == PNG_URL
    assert image_source(_call_of(), "file://" + str(picture), "t") == PNG_URL
    text = tmp_path / "notes.txt"
    text.write_text("hello")
    for image, said in [("data:text/plain;base64,aGk=", "data URL of an image"),
                        ("shot.png", "absolute file path"),
                        (str(tmp_path), "is a folder"),
                        (str(text), "isn't an image"),
                        (str(tmp_path / "missing.png"), "couldn't read")]:
        with pytest.raises(ToolFailed, match=said):
            image_source(_call_of(), image, "t")
    with pytest.raises(ToolFailed, match="only for an agent on the computer"):
        image_source(_call_of(local=False), str(picture), "t")


def test_an_image_no_model_takes_is_looked_at(tmp_path, monkeypatch) -> None:
    """Its bytes say what it is, and the request converts it (``providers/shared/refused_images.py``)."""
    from PIL import Image

    from openprogram.models.gateway import conversion, stream
    from openprogram.models.gateway.mcp import vision as mcp_vision
    picture = tmp_path / "scan.tiff"
    Image.new("RGB", (30, 20), "red").save(picture)
    sent = {}

    class Reply:
        async def final(self):
            from openprogram.models.providers.types import AssistantMessage, TextContent, Usage
            return AssistantMessage(content=[TextContent(text="red")], api="a", provider="p", model="m",
                                    usage=Usage(), stop_reason="stop", timestamp=0)

    async def _open(model, context, options, **_kw):
        sent["block"] = context.messages[0].content[0]
        return Reply()

    monkeypatch.setattr(mcp_vision, "seer", lambda: "p/m")
    monkeypatch.setattr(conversion, "resolve_model", lambda ref: ref)
    monkeypatch.setattr(stream.UpstreamCall, "open", _open)
    assert asyncio.run(mcp_vision.look(_call_of(), str(picture), "")) == "red"
    assert sent["block"].mime_type == "image/tiff"


def test_the_cheapest_model_that_sees_looks(monkeypatch) -> None:
    from openprogram.models.gateway import conversion
    from openprogram.models.gateway.mcp import vision as mcp_vision
    rows = [{"id": "a/text", "vision": False, "price": {"input": 0.1, "output": 0.1}},
            {"id": "b/unpriced", "vision": True, "price": None},
            {"id": "c/dear", "vision": True, "price": {"input": 5, "output": 15}},
            {"id": "d/cheap", "input": ["text", "image"], "price": {"input": 0.5, "output": 2}}]
    monkeypatch.setattr(conversion, "enabled_model_refs", lambda: rows)
    assert mcp_vision.seer() == "d/cheap"
    monkeypatch.setattr(conversion, "enabled_model_refs", lambda: rows[:2])
    assert mcp_vision.seer() == "b/unpriced"
    monkeypatch.setattr(conversion, "enabled_model_refs", lambda: rows[:1])
    assert mcp_vision.seer() == ""


def test_analyze_image_asks_the_model_with_the_image(client, monkeypatch) -> None:
    from openprogram.models.gateway import conversion, stream
    from openprogram.models.gateway.mcp import serve as mcp_serve
    from openprogram.models.providers.types import AssistantMessage, TextContent
    monkeypatch.setattr(conversion, "enabled_model_refs",
                        lambda: [{"id": "openai/gpt-5", "vision": True, "price": None}])
    monkeypatch.setattr(conversion, "resolve_model", lambda ref: ref)
    sent = {}

    class Upstream:
        async def final(self):
            return AssistantMessage(content=[TextContent(text="A red error dialog says: disk full")],
                                    api="x", provider="openai", model="gpt-5", timestamp=0)

    async def open_call(model, context, options, *, harness, level_asked=False):
        sent.update(model=model, context=context, harness=harness)
        return Upstream()
    monkeypatch.setattr(stream.UpstreamCall, "open", staticmethod(open_call))
    answer = _call(client, "vision", "analyze_image", {"image": PNG_URL, "prompt": "What does it say?"})
    assert _text(answer) == "A red error dialog says: disk full"
    message = sent["context"].messages[0]
    assert message.content[0].mime_type == "image/png" and message.content[1].text == "What does it say?"
    assert "answer what it asks" in sent["context"].system_prompt
    assert mcp_serve.calls()[-1]["model"] == "gpt-5"
    _call(client, "vision", "analyze_image", {"image": PNG_URL})
    assert sent["context"].system_prompt.startswith("You describe images")
    monkeypatch.setattr(conversion, "enabled_model_refs", lambda: [])
    none = _call(client, "vision", "analyze_image", {"image": PNG_URL})
    assert none["result"]["isError"] and "no model that sees images" in _text(none)
    remote = _call(client, "vision", "analyze_image", {"image": "/tmp/shot.png"})
    assert "only for an agent on the computer" in _text(remote)  # the test client isn't this computer


# Images and videos (image_mcp_test.go, image_mcp_models_test.go)

@pytest.fixture
def drawing(monkeypatch):
    from openprogram.models.gateway import image_models, media
    monkeypatch.setattr(media, "media_models", lambda kind: [
        {"id": f"openai/{m}", "provider": "openai", "model": m, "name": m, "row": {}}
        for m in (["gpt-image-1", "dall-e-3"] if kind == "image" else ["sora-2"])])
    monkeypatch.setattr(image_models, "drawer", lambda: "openai/gpt-image-1")
    asked = []

    async def draw(body, *, harness, pictures=None, mask=None):
        asked.append((body, harness))
        if body.get("prompt") == "slow":
            await asyncio.sleep(0.3)
        return {"model": body["model"], "data": [{"b64_json": base64.b64encode(PNG).decode("ascii"),
                                                  "revised_prompt": "a cat, drawn"}]}
    monkeypatch.setattr(media, "draw", draw)
    return asked


def test_generate_image_answers_with_the_image_and_a_url_that_opens_without_a_key(client, drawing) -> None:
    answer = _call(client, "image", "generate_image", {"prompt": "a cat", "n": 9, "size": "1024x1024"})
    result = answer["result"]
    body, _ = drawing[-1]
    assert body["n"] == 4 and body["model"] == "openai/gpt-image-1" and body["size"] == "1024x1024"
    assert result["content"][1] == {"type": "image", "data": base64.b64encode(PNG).decode("ascii"),
                                    "mimeType": "image/png"}
    text = result["content"][0]["text"]
    assert "Generated with openai/gpt-image-1" in text and "The image is 4x3 pixels" in text
    assert "The model drew from this prompt: a cat, drawn" in text
    url = result["_meta"]["openprogram.io/files"][0]["url"]
    path = url.split("://", 1)[1].split("/", 1)[1]
    opened = client.get("/" + path)
    assert opened.status_code == 200 and opened.content == PNG and opened.headers["content-type"] == "image/png"
    forged = "/" + path.rsplit("=", 1)[0] + "=1.deadbeef"
    assert client.get(forged).status_code == 404


def test_an_image_file_is_let_past_the_owner_check_only_with_its_token() -> None:
    from openprogram.interfaces.server.owner_auth import _gateway_image_file
    files = "/gateway/mcp/openprogram/image/files/"
    assert _gateway_image_file({"type": "http", "method": "GET", "path": files + "ab.png", "query_string": b"t=1.x"})
    assert not _gateway_image_file({"type": "http", "method": "POST", "path": files + "ab.png",
                                    "query_string": b"t=1.x"})
    assert not _gateway_image_file({"type": "http", "method": "GET", "path": files + "ab.png", "query_string": b""})
    assert not _gateway_image_file({"type": "http", "method": "GET", "path": "/gateway/mcp/openprogram/image",
                                    "query_string": b"t=1"})


def test_a_slow_image_is_waited_on_by_its_id(client, drawing, monkeypatch) -> None:
    from openprogram.models.gateway.mcp import image as mcp_image
    monkeypatch.setattr(mcp_image, "WITHIN", 0.05)
    pending = _call(client, "image", "generate_image", {"prompt": "slow"})["result"]
    ident = pending["_meta"]["openprogram.io/pending"]
    assert ident.startswith("img_") and "generation_result" in pending["content"][0]["text"]
    monkeypatch.setattr(mcp_image, "WITHIN", 2.0)
    done = _call(client, "image", "generation_result", {"id": ident})["result"]
    assert done["content"][1]["type"] == "image"
    gone = _call(client, "image", "generation_result", {"id": "img_nothing"})
    assert gone["result"]["isError"] and "generate it again" in _text(gone)


def test_the_model_asked_for_is_one_set_up(client, drawing) -> None:
    from openprogram.models.gateway.mcp import image as mcp_image
    tools = {t["name"]: t for t in mcp_image.tools()}
    assert tools["generate_image"]["inputSchema"]["properties"]["model"]["enum"] == [
        "openai/gpt-image-1", "openai/dall-e-3"]
    _call(client, "image", "generate_image", {"prompt": "x", "model": "dall-e-3"})
    assert drawing[-1][0]["model"] == "openai/dall-e-3"
    wrong = _call(client, "image", "generate_image", {"prompt": "x", "model": "midjourney"})
    assert wrong["result"]["isError"] and "Pick one of: openai/gpt-image-1, openai/dall-e-3" in _text(wrong)
    tier = _call(client, "image", "generate_image", {"prompt": "x", "resolution": "8K"})
    assert "resolution is 1K, 2K or 4K" in _text(tier)
    asked = _rpc(client, "image", "openprogram/media_model", {"tool": "generate_video", "model": "sora-2"})
    assert asked.json()["result"] == {"model": "openai/sora-2"}


def test_generate_video_waits_then_names_where_to_download(client, drawing, monkeypatch) -> None:
    from openprogram.models.gateway.mcp import image as mcp_image
    from openprogram.models.gateway import videos
    monkeypatch.setattr(mcp_image, "POLL", 0.01)
    monkeypatch.setattr(mcp_image, "WITHIN", 0.2)
    states = iter([{"status": "queued"}, {"status": "completed", "model": "openai/sora-2", "seconds": "8"}])
    started = {}

    async def create(fields, files, *, harness, form=False):
        started.update(fields)
        return {"id": "video_openai.abc.1.k"}

    async def get(ident):
        return next(states)
    monkeypatch.setattr(videos, "create", create)
    monkeypatch.setattr(videos, "get", get)
    answer = _call(client, "image", "generate_video", {"prompt": "waves", "seconds": "8", "image": PNG_URL})
    assert started["seconds"] == "8" and started["input_reference"] == PNG_URL
    text = _text(answer)
    assert "Generated a 8-second video with openai/sora-2" in text
    assert "/gateway/openai/v1/videos/video_openai.abc.1.k/content" in text
    bad = _call(client, "image", "generate_video", {"prompt": "waves", "seconds": 2.5})
    assert "whole number from 1 to 15" in _text(bad)


def test_pixels_are_read_from_each_kind() -> None:
    from openprogram.models.gateway.mcp.image import pixels_of, pixels_said
    assert pixels_of(_png(1536, 1024)) == "1536x1024"
    assert pixels_of(b"GIF89a" + struct.pack("<HH", 7, 9)) == "7x9"
    assert pixels_of(b"nothing") == ""
    assert "smaller than the 2K asked" in pixels_said(["1024x1024"], "2K")


# The browser (browser_one_test.go)

def test_browser_actions_unfold_to_computer_use() -> None:
    from openprogram.models.gateway.mcp.browser import unfold
    assert unfold({"action": "click", "ref": "e3", "double": True, "button": "right"})[1:3] == (
        "click", {"element": "e3", "click_count": 2, "mouse_button": "right"})
    assert unfold({"action": "type", "ref": "e1", "text": "hi", "submit": True})[1:3] == (
        "type_text", {"element": "e1", "text": "hi", "submit": True})
    assert unfold({"action": "drag", "from": "e1", "to": "e2"})[1:3] == (
        "drag", {"element": "e1", "to_element": "e2"})
    assert unfold({"action": "console", "level": "network"})[1] == "read_network_requests"
    assert unfold({"action": "screenshot"})[1:3] == ("get_state", {"include": "screenshot"})
    assert unfold({"action": "navigate", "url": "x.com", "screenshot": True})[3] is True
    with pytest.raises(Exception, match="BAD_ARGS"):
        unfold({"action": "fly"})


def test_the_browser_acts_for_agents_on_this_computer_alone(client, ports, monkeypatch) -> None:
    from openprogram.models.gateway.mcp import browser as mcp_browser, serve as mcp_serve
    remote = _call(client, "browser", "browser", {"action": "tabs"})
    assert remote["result"]["isError"] and "not another computer's" in _text(remote)
    monkeypatch.setattr(mcp_serve, "local", lambda request: True)
    mcp_browser._chosen.clear()
    tabs = _call(client, "browser", "browser", {"action": "tabs", "tab": "t9"})
    call, session = ports["browser"][-1]
    assert call == {"type": "browser", "app": "chrome", "title": "t9", "action": "list_tabs", "args": {}}
    assert session.startswith("gateway-mcp:") and _text(tabs) == "did list_tabs"
    listed = _text(_call(client, "browser", "browser", {"action": "browsers"}))
    assert "chrome (Google Chrome) ← calls go here" in listed and "brave" not in listed
    assert "Calls now go to edge" in _text(_call(client, "browser", "browser",
                                                  {"action": "use_browser", "browser": "Microsoft Edge"}))
    shot = _call(client, "browser", "browser", {"action": "navigate", "url": "https://x.example",
                                                "screenshot": True})["result"]
    assert ports["browser"][-2][0]["app"] == "edge"
    assert shot["content"][-1] == {"type": "image", "data": "AAAA", "mimeType": "image/png"}
    old = _call(client, "browser", "browser_click", {"ref": "e4"})
    assert ports["browser"][-1][0]["args"] == {"element": "e4"} and not old["result"]["isError"]
    dialog = _call(client, "browser", "browser", {"action": "dialog"})
    assert "NOT_SUPPORTED" in _text(dialog)


# OpenProgram's tools (tools_mcp_test.go, tools_mcp_one_test.go)

def test_the_tools_server_lists_and_runs_the_exposed_tools(client, ports) -> None:
    listed = _rpc(client, "tools", "tools/list").json()["result"]["tools"]
    assert listed[1]["inputSchema"] == {"type": "object", "properties": {}}
    ran = _call(client, "tools", "read", {"path": "/x"})
    assert ran["result"] == {"content": [{"type": "text", "text": "read ran"}], "isError": False}
    client_id, name, arguments = ports["tool"][-1]
    assert len(client_id) == 16 and name == "read" and arguments == {"path": "/x"}
    assert _call(client, "tools", "write", {})["error"]["code"] == -32601
    assert _call(client, "tools", "read", {"bad": True})["error"]["code"] == -32602
    one = _rpc(client, "tools", "tools/list", sub="grep").json()["result"]["tools"]
    assert [tool["name"] for tool in one] == ["grep"]
    assert _call(client, "tools", "read", {}, sub="grep")["error"]["code"] == -32602


# The agents they are given to (desktop_managed_test.go, mcp_on.go)

def test_picked_servers_are_given_as_each_agent_takes_them(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "state"))
    from openprogram.models.gateway.agents import own_mcp
    assert own_mcp.picked("codex") == []
    own_mcp.pick("codex", ["vision", "web-search", "nonsense"])
    assert own_mcp.picked("codex") == ["web-search", "vision"]
    sets, owns = own_mcp.toml_sets("codex", "http://127.0.0.1:18100", "k1")
    assert sets["mcp_servers.openprogram-vision"] == {
        "url": "http://127.0.0.1:18100/gateway/mcp/openprogram/vision",
        "http_headers": {"Authorization": "Bearer k1"}}
    assert owns == tuple(sets)
    own_mcp.pick("claude_code", ["browser"])
    sets, _ = own_mcp.json_sets("claude_code", "http://127.0.0.1:18100", "k2")
    assert sets == {"mcpServers.openprogram-browser": {
        "type": "http", "url": "http://127.0.0.1:18100/gateway/mcp/openprogram/browser",
        "headers": {"Authorization": "Bearer k2"}}}
    rows = {row["name"]: row for row in own_mcp.rows("codex")}
    assert rows["vision"]["given"] and not rows["image"]["given"]
    own_mcp.unpick("codex")
    assert own_mcp.picked("codex") == []


def test_claude_desktop_is_given_the_servers_picked_for_it(home) -> None:  # noqa: F811 - fixture
    from openprogram.models.gateway.agents import own_mcp
    from openprogram.models.gateway.keys import token_for
    home.dir.mkdir(parents=True)
    own_mcp.pick("claude_desktop", ["web-search", "image"])
    _on()
    key = token_for("claude_desktop")
    assert _json(home.prof)["managedMcpServers"] == [
        {"name": "openprogram-image", "transport": "http",
         "url": "http://127.0.0.1:18100/gateway/mcp/openprogram/image", "headers": {"Authorization": f"Bearer {key}"}},
        {"name": "openprogram-web-search", "transport": "http",
         "url": "http://127.0.0.1:18100/gateway/mcp/openprogram/web-search",
         "headers": {"Authorization": f"Bearer {key}"}},
    ]


def test_the_picks_route_sets_what_an_agent_is_given(client) -> None:
    from openprogram.models.gateway.agents import own_mcp
    put = client.put("/api/harnesses/codex/mcp-servers", json={"servers": ["tools"]})
    assert put.status_code == 200 and put.json()["rewired"] is False
    assert own_mcp.picked("codex") == ["tools"]
    shown = client.get("/api/harnesses/codex/mcp-servers").json()["servers"]
    assert [row["name"] for row in shown if row["given"]] == ["tools"]
    assert client.put("/api/harnesses/codex/mcp-servers", json={"servers": "all"}).status_code == 400
    assert client.put("/api/harnesses/nobody/mcp-servers", json={"servers": []}).status_code == 404
    client.put("/api/harnesses/codex/mcp-servers", json={"servers": None})
    assert own_mcp.picked("codex") == []


def test_mcp_settings_toggle_preserves_other_servers(client):
    path = "/api/harnesses/codex/mcp-servers"
    cli_path = "/api/harnesses/codex_cli/mcp-servers"
    offered = {a["id"] for a in client.get("/api/harnesses/builtin-mcp").json()["agents"]}
    assert {"codex", "codex_cli"} <= offered
    assert client.patch(cli_path, json={"server": "vision", "given": True}).is_success
    assert client.put(path, json={"servers": ["memory"]}).is_success
    assert client.patch(path, json={"server": "vision", "given": True}).is_success
    assert client.patch(path, json={"server": "vision", "given": False}).is_success
    assert [s["name"] for s in client.get(path).json()["servers"] if s["given"]] == ["memory"]
    assert [s["name"] for s in client.get(cli_path).json()["servers"] if s["given"]] == ["vision"]


def test_gateway_tools_list_real_runtime_port_succeeds_inside_asgi_event_loop(tmp_path, monkeypatch) -> None:
    """POST /gateway/mcp/openprogram/tools (tools/list) with the real MCPService port must not crash with -32603."""
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "state"))
    from openprogram.interfaces.server.routes import gateway_mcp
    from openprogram.models.gateway import own_mcp_port

    monkeypatch.setattr(own_mcp_port, "_behaviours", {})
    app = FastAPI()
    gateway_mcp.register(app)
    tc = TestClient(app)

    reply = _rpc(tc, "tools", "tools/list")
    assert reply.status_code == 200, reply.text
    body = reply.json()
    assert "error" not in body, body
    assert isinstance(body["result"]["tools"], list)
    assert "live_status" not in [tool["name"] for tool in body["result"]["tools"]]
