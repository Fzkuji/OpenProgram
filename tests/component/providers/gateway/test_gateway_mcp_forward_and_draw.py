"""MCP servers OpenProgram is signed in to, lent through the gateway, and
MiniMax's and ModelScope's own image APIs.

After yetone/magpie ``internal/gateway/mcp_test.go``,
``internal/library/mcp_signin_test.go``, ``desktop_managed_test.go``,
``internal/gateway/draw_minimax_test.go`` and ``draw_modelscope_test.go``
(MIT License, Copyright (c) yetone). The MCP server, its token endpoint and
the vendors are stood in for, so nothing leaves the machine.
"""
from __future__ import annotations

import base64
import json
import time
from urllib.parse import parse_qs

import httpx
import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient

from .conftest import MODELS
from .test_agent_claude_desktop import _json, _on, home  # noqa: F401 - fixture
from .test_gateway_magpie_gaps import Vendor, _app

LINEAR = {"type": "http", "url": "https://mcp.linear.app/mcp?team=core", "headers": {"X-Tenant": "acme"},
          "auth": {"kind": "oauth", "client_name": "OpenProgram"}}
TOKEN_URL = "https://auth.linear.app/token"


def _servers(entries: dict) -> None:
    from openprogram.extensions.mcp.config import parse_entry, save_configs
    save_configs([parse_entry(name, entry) for name, entry in entries.items()])


def _sign_in(name: str, access: str = "at-1", *, refresh: str = "rt-1", expires_in: float = 3600.0,
             resource: str = "https://mcp.linear.app/mcp") -> None:
    """OpenProgram's sign-in to ``name`` as the MCP SDK leaves it on disk."""
    from openprogram.extensions.mcp.config import get_tokens_dir
    data = {"tokens": {"access_token": access, "token_type": "Bearer", "refresh_token": refresh},
            "expires_at": time.time() + expires_in,
            "client_info": {"client_id": "client-9", "redirect_uris": ["http://127.0.0.1:5555/callback"]},
            "discovery": {"oauth_metadata": {"issuer": "https://auth.linear.app",
                                             "authorization_endpoint": "https://auth.linear.app/authorize",
                                             "token_endpoint": TOKEN_URL},
                          "protected_resource_metadata": {"resource": resource},
                          "auth_server_url": "https://auth.linear.app"}}
    (get_tokens_dir() / f"{name}.json").write_text(json.dumps(data))


def _tokens(name: str) -> dict:
    from openprogram.extensions.mcp.config import get_tokens_dir
    return json.loads((get_tokens_dir() / f"{name}.json").read_text())


# Claude Desktop is given the gateway's address (desktop_managed_test.go, mcp_signin_test.go)

def test_desktop_is_given_the_gateways_address_for_a_server_signed_in_to(home) -> None:
    from openprogram.models.gateway.keys import token_for
    home.dir.mkdir(parents=True)
    _servers({"linear": {**LINEAR, "headers": {"X-Tenant": "acme", "Authorization": "Bearer theirs"}},
              "notion": {"type": "http", "url": "https://mcp.notion.com/mcp", "auth": {"kind": "oauth"}},
              "moved": {"type": "http", "url": "https://mcp.example.com/mcp", "auth": {"kind": "oauth"}},
              "stream": {"type": "sse", "url": "https://mcp.example.org/sse", "auth": {"kind": "oauth"}}})
    _sign_in("linear")
    _sign_in("moved", resource="https://elsewhere.example.net/mcp")  # made at another address
    _sign_in("stream", resource="https://mcp.example.org/sse")
    _on()
    key = token_for("claude_desktop")
    assert _json(home.prof)["managedMcpServers"] == [
        {"name": "linear", "transport": "http", "url": "http://127.0.0.1:18100/gateway/mcp/linear",
         "headers": {"X-Tenant": "acme", "Authorization": f"Bearer {key}"}},
        {"name": "notion", "transport": "http", "url": "https://mcp.notion.com/mcp"},
        {"name": "moved", "transport": "http", "url": "https://mcp.example.com/mcp"},
        {"name": "stream", "transport": "sse", "url": "https://mcp.example.org/sse"},
    ]


def test_signing_in_changes_what_the_keeper_compares(home) -> None:
    from openprogram.models.gateway.agents import desktop_managed
    _servers({"linear": LINEAR})
    before = desktop_managed.fingerprint(desktop_managed.given())
    _sign_in("linear")
    after = desktop_managed.given()
    assert desktop_managed.fingerprint(after) != before
    assert after[0]["url"] == "http://127.0.0.1:18100/gateway/mcp/linear"
    assert desktop_managed.url_ok(after[0]["url"])


# The relay (mcp_test.go)

class Upstream:
    """The MCP server and its token endpoint: each request answered by
    ``answer(request)``, all of them kept."""

    def __init__(self) -> None:
        self.seen: list[httpx.Request] = []
        self.answers: list = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        request.read()
        self.seen.append(request)
        answer = self.answers.pop(0)
        return answer(request) if callable(answer) else answer

    def to(self, host: str) -> list[httpx.Request]:
        return [r for r in self.seen if r.url.host == host]


@pytest.fixture
def upstream(tmp_path, monkeypatch) -> Upstream:
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "state"))
    from openprogram.models.gateway.mcp import forward as mcp_forward
    fake = Upstream()
    clients: list[str] = []

    def client(url, *, same_host=True, stream=False):
        clients.append(url)
        return httpx.AsyncClient(transport=httpx.MockTransport(fake.handler), follow_redirects=False)

    monkeypatch.setattr(mcp_forward, "_client", client)
    monkeypatch.setattr(mcp_forward, "_dead", {})
    monkeypatch.setattr(mcp_forward, "_cooling", {})
    monkeypatch.setattr(mcp_forward, "_locks", {})
    _servers({"linear": LINEAR, "plain": {"type": "http", "url": "https://mcp.plain.dev/mcp"},
              "stream": {"type": "sse", "url": "https://mcp.example.org/sse", "auth": {"kind": "oauth"}}})
    fake.clients = clients
    return fake


def test_a_request_goes_to_the_server_with_openprograms_token(upstream) -> None:
    from openprogram.models.gateway.keys import token_for
    _sign_in("linear")
    upstream.answers.append(httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {}},
                                           headers={"Mcp-Session-Id": "s-1", "WWW-Authenticate": "Bearer x"}))
    reply = _app().post("/gateway/mcp/linear?cursor=2", content=b'{"jsonrpc":"2.0","id":1,"method":"initialize"}',
                        headers={"Authorization": "Bearer desktop-key", "x-api-key": token_for("claude_desktop"),
                                 "X-Tenant": "acme", "Mcp-Session-Id": "s-1", "X-Forwarded-For": "10.0.0.9",
                                 "Content-Type": "application/json", "Accept": "application/json, text/event-stream"})
    assert reply.status_code == 200 and reply.json()["id"] == 1
    assert reply.headers["mcp-session-id"] == "s-1" and "www-authenticate" not in reply.headers
    [sent] = upstream.seen
    assert str(sent.url).startswith("https://mcp.linear.app/mcp?") and parse_qs(sent.url.query.decode()) == {
        "team": ["core"], "cursor": ["2"]}
    assert sent.method == "POST" and sent.content == b'{"jsonrpc":"2.0","id":1,"method":"initialize"}'
    assert sent.headers["authorization"] == "Bearer at-1"
    assert sent.headers["x-tenant"] == "acme" and sent.headers["mcp-session-id"] == "s-1"
    assert "x-api-key" not in sent.headers and "x-forwarded-for" not in sent.headers
    assert upstream.clients == ["https://mcp.linear.app/mcp?team=core&cursor=2"]


def test_an_event_stream_comes_back_as_it_streams(upstream) -> None:
    _sign_in("linear")
    events = b"event: message\ndata: {\"jsonrpc\":\"2.0\",\"id\":2,\"result\":{}}\n\n"
    upstream.answers.append(httpx.Response(200, content=events, headers={"Content-Type": "text/event-stream"}))
    with _app().stream("GET", "/gateway/mcp/linear", headers={"Accept": "text/event-stream"}) as reply:
        assert reply.status_code == 200 and reply.headers["content-type"].startswith("text/event-stream")
        assert b"".join(reply.iter_bytes()) == events
    assert upstream.seen[0].method == "GET" and upstream.seen[0].headers["authorization"] == "Bearer at-1"


def test_a_token_the_server_refuses_is_renewed_and_the_request_sent_again(upstream) -> None:
    _sign_in("linear")
    upstream.answers += [
        httpx.Response(401, headers={"WWW-Authenticate": 'Bearer error="invalid_token"'}),
        httpx.Response(200, json={"access_token": "at-2", "token_type": "Bearer", "expires_in": 3600}),
        httpx.Response(200, json={"ok": True}),
    ]
    reply = _app().post("/gateway/mcp/linear", json={"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
    assert reply.status_code == 200 and reply.json() == {"ok": True}
    [renewal] = upstream.to("auth.linear.app")
    assert str(renewal.url) == TOKEN_URL and parse_qs(renewal.content.decode()) == {
        "grant_type": ["refresh_token"], "refresh_token": ["rt-1"], "client_id": ["client-9"],
        "resource": ["https://mcp.linear.app/mcp"]}
    assert "authorization" not in renewal.headers  # the access token never goes to the token endpoint
    assert [r.headers["authorization"] for r in upstream.to("mcp.linear.app")] == ["Bearer at-1", "Bearer at-2"]
    kept = _tokens("linear")
    # the refresh token stays when the endpoint sends none
    assert kept["tokens"]["access_token"] == "at-2" and kept["tokens"]["refresh_token"] == "rt-1"
    assert kept["expires_at"] > time.time() + 3000


def test_a_token_about_to_run_out_is_renewed_first(upstream) -> None:
    _sign_in("linear", expires_in=30)
    upstream.answers += [
        httpx.Response(200, json={"access_token": "at-3", "refresh_token": "rt-3", "expires_in": 7200}),
        httpx.Response(200, json={"ok": True}),
    ]
    assert _app().post("/gateway/mcp/linear", json={}).status_code == 200
    assert upstream.to("mcp.linear.app")[0].headers["authorization"] == "Bearer at-3"
    assert _tokens("linear")["tokens"]["refresh_token"] == "rt-3"


def test_a_refused_renewal_ends_the_sign_in_and_is_no_401(upstream) -> None:
    _sign_in("linear", expires_in=-10)
    upstream.answers.append(httpx.Response(400, json={"error": "invalid_grant"}))
    client = _app()
    reply = client.post("/gateway/mcp/linear", json={})
    assert reply.status_code == 502 and "sign in to it again" in reply.text
    # the run-out sign-in isn't renewed again
    again = client.post("/gateway/mcp/linear", json={})
    assert again.status_code == 502 and len(upstream.seen) == 1


def test_a_renewal_another_process_made_first_is_used(upstream) -> None:
    _sign_in("linear", expires_in=-10)

    def refused(_request):
        _sign_in("linear", "at-7", refresh="rt-7")
        return httpx.Response(400, json={"error": "invalid_grant"})

    upstream.answers += [refused, httpx.Response(200, json={"ok": True})]
    assert _app().post("/gateway/mcp/linear", json={}).status_code == 200
    assert upstream.to("mcp.linear.app")[0].headers["authorization"] == "Bearer at-7"


def test_an_encrypted_sign_in_is_lent_too(upstream, monkeypatch) -> None:
    from openprogram.extensions.mcp.token_storage import FileTokenStorage
    from openprogram.state.secrets.envelope import is_envelope

    _sign_in("linear", expires_in=30)
    monkeypatch.setenv("OPENPROGRAM_ENCRYPT_SECRETS", "1")
    FileTokenStorage("linear")._update(lambda data: None)
    assert is_envelope(_tokens("linear"))
    upstream.answers += [httpx.Response(200, json={"access_token": "at-2", "expires_in": 7200}),
                         httpx.Response(200, json={"ok": True})]
    assert _app().post("/gateway/mcp/linear", json={}).status_code == 200
    assert upstream.to("mcp.linear.app")[0].headers["authorization"] == "Bearer at-2"
    assert is_envelope(_tokens("linear"))


def test_a_server_that_refuses_a_token_just_renewed_says_sign_in_again(upstream) -> None:
    _sign_in("linear")
    upstream.answers += [httpx.Response(401), httpx.Response(200, json={"access_token": "at-2"}),
                         httpx.Response(401, headers={"WWW-Authenticate": "Bearer"})]
    reply = _app().post("/gateway/mcp/linear", json={})
    assert reply.status_code == 502 and "sign in to it again" in reply.text
    assert "www-authenticate" not in reply.headers


def test_a_rate_limited_renewal_tells_the_agent_how_long_to_wait(upstream) -> None:
    _sign_in("linear", expires_in=-10)
    upstream.answers.append(httpx.Response(429, headers={"Retry-After": "30"}, json={"error": "slow_down"}))
    client = _app()
    reply = client.post("/gateway/mcp/linear", json={})
    assert reply.status_code == 429 and 25 <= int(reply.headers["retry-after"]) <= 30
    # while it waits, the endpoint isn't asked again
    assert client.post("/gateway/mcp/linear", json={}).status_code == 429 and len(upstream.seen) == 1


def test_web_pages_servers_not_signed_in_to_and_sse_are_not_lent(upstream) -> None:
    _sign_in("linear")
    _sign_in("stream", resource="https://mcp.example.org/sse")
    client = _app()
    page = client.post("/gateway/mcp/linear", json={}, headers={"Origin": "https://evil.example"})
    assert page.status_code == 403
    assert client.post("/gateway/mcp/plain", json={}).status_code == 404
    assert client.post("/gateway/mcp/stream", json={}).status_code == 404
    assert client.post("/gateway/mcp/nothing", json={}).status_code == 404
    assert upstream.seen == []


def test_a_server_down_is_a_502(upstream) -> None:
    _sign_in("linear")

    def down(request):
        raise httpx.ConnectError("refused", request=request)
    upstream.answers.append(down)
    reply = _app().post("/gateway/mcp/linear", json={})
    assert reply.status_code == 502 and "couldn't reach the MCP server linear" in reply.text


def test_the_requests_leave_on_the_mcp_clients_own_consumer() -> None:
    from openprogram.host.security.safe_http import CONSUMER_REGISTRY
    from openprogram.models.gateway.mcp import forward as mcp_forward
    client = mcp_forward._client("https://mcp.linear.app/mcp")
    assert mcp_forward.CONSUMER in CONSUMER_REGISTRY and client.follow_redirects is False


# Who is let in (owner_auth.py)

@pytest.fixture
def guarded(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "state"))
    from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState
    app = FastAPI()

    @app.api_route("/gateway/mcp/{name:path}", methods=["GET", "POST", "DELETE"])
    def lent(name: str):
        return {"name": name}

    state = OwnerAuthState.from_raw_token(bytes(range(32)), owner_principal_id="owner/install/0123456789abcdef",
                                          bind_host="127.0.0.1", port=18100, allowed_origins=())
    return OwnerAuthMiddleware(app, auth_state=state)


def test_desktops_key_lets_it_in_and_a_page_or_app_window_is_kept_out(guarded) -> None:
    from openprogram.models.gateway.keys import token_for
    key = token_for("claude_desktop")
    with TestClient(guarded, base_url="http://127.0.0.1:18100", client=("127.0.0.1", 50000)) as client:
        ok = client.post("/gateway/mcp/linear", headers={"Authorization": f"Bearer {key}"})
        assert ok.status_code == 200 and ok.json() == {"name": "linear"}
        assert client.post("/gateway/mcp/linear").status_code == 401
        page = client.post("/gateway/mcp/linear", headers={"Authorization": f"Bearer {key}",
                                                            "Origin": "http://127.0.0.1:18100"})
        assert page.status_code == 403
        # Obsidian's window, let into its own path with no key, isn't lent a sign-in
        window = client.post("/gateway/agent/obsidian/mcp/linear", headers={"Origin": "app://obsidian.md"})
        assert window.status_code == 403


# MiniMax's own image APIs (draw_minimax_test.go)

ROWS = {"minimax": [{"id": "MiniMax-M2"}], "modelscope": [{"id": "Qwen/Qwen-Image"}, {"id": "Qwen/Qwen3-32B"}]}
BASES = {"minimax": "https://api.minimax.io/anthropic", "modelscope": "https://api-inference.modelscope.cn/v1"}
APIS = {"minimax": "anthropic-messages", "modelscope": "openai-completions"}
PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 16


@pytest.fixture
def vendor(monkeypatch, models) -> Vendor:
    from openprogram.models.gateway import media
    fake = Vendor()
    monkeypatch.setattr(media, "_providers", lambda: list(ROWS))
    monkeypatch.setattr(media, "_provider_rows", lambda p: [dict(r) for r in ROWS.get(p, [])])
    monkeypatch.setattr(media, "_provider_label", lambda p: p.title())
    monkeypatch.setattr(media, "_api", lambda p: APIS[p])
    monkeypatch.setattr(media, "native_base", lambda p: BASES[p])
    monkeypatch.setattr(media, "_key", lambda p: "key-" + p)
    monkeypatch.setattr(media, "_send", fake.send)
    monkeypatch.setattr(media, "_record", lambda *a: fake.recorded.append(a))
    monkeypatch.setattr(media, "MODELSCOPE_POLL", 0.0)
    monkeypatch.setattr(media, "MODELSCOPE_BUSY", (0.0, 0.0, 0.0))
    models(MODELS)
    return fake


def test_a_minimax_key_lists_its_image_models(vendor) -> None:
    from openprogram.models.gateway import media
    ids = [m["id"] for m in media.media_models("image")]
    assert ids[:4] == ["minimax/image-01", "minimax/image-01-live", "minimax/MiniMax-H3-Image",
                       "minimax/MiniMax-H3-Image-Highspeed"]
    assert "minimax/MiniMax-H3" in [m["id"] for m in media.media_models("video")]
    assert media.draws_minimax("minimax", "IMAGE-01") and not media.draws_minimax("modelscope", "image-01")


def test_image_01_draws_on_image_generation(vendor) -> None:
    vendor.replies.append((200, {"data": {"image_base64": [base64.b64encode(PNG).decode()]},
                                 "metadata": {"success_count": "1", "failed_count": "0"},
                                 "base_resp": {"status_code": 0, "status_msg": "success"}}))
    reply = _app().post("/gateway/openai/v1/images/generations", json={
        "model": "minimax/image-01", "prompt": "a lighthouse", "size": "1280x720", "seed": 7,
        "image": "data:image/png;base64," + base64.b64encode(PNG).decode()})
    assert reply.status_code == 200, reply.text
    [call] = vendor.calls
    assert call["url"] == "https://api.minimax.io/v1/image_generation"
    assert call["headers"] == {"Authorization": "Bearer key-minimax"}
    assert call["json"] == {"model": "image-01", "prompt": "a lighthouse", "n": 1, "response_format": "base64",
                            "aspect_ratio": "16:9", "seed": 7,
                            "subject_reference": [{"type": "character",
                                                   "image_file": "data:image/png;base64,"
                                                                 + base64.b64encode(PNG).decode()}]}
    data = reply.json()["data"]
    assert data == [{"b64_json": base64.b64encode(PNG).decode(), "mime_type": "image/png"}]
    assert vendor.recorded[0][2] == "https://api.minimax.io/anthropic"


def test_minimax_shapes_and_h3_sizes_as_magpie_does() -> None:
    from openprogram.models.gateway.media import minimax_h3_size, minimax_shape
    assert minimax_shape("image-01", "1024x1024") == {"aspect_ratio": "1:1"}
    assert minimax_shape("image-01", "1001x512") == {"aspect_ratio": "16:9"}
    assert minimax_shape("image-01", "800x600") == {"width": 800, "height": 600}
    assert minimax_shape("image-01-live", "800x600") == {"aspect_ratio": "4:3"}
    assert minimax_shape("image-01-live", "21:9") == {}
    assert minimax_shape("image-01", "21:9") == {"aspect_ratio": "21:9"}
    assert minimax_shape("image-01", "auto") == {}

    def h3(size):
        out: dict = {}
        minimax_h3_size(out, size)
        return out
    assert h3("2048x1024") == {"size": "2048x1024"}
    assert h3("512x512") == {"aspect_ratio": "1:1", "area": "1K"}
    assert h3("4000x1000") == {"aspect_ratio": "3:1", "area": "2K"}
    assert h3("2k") == {"area": "2K"} and h3("16:9") == {"aspect_ratio": "16:9"} and h3("1:5") == {}
    assert h3("") == {} and h3("auto") == {}


def test_h3_image_draws_on_its_images_api_and_edits_by_url(vendor) -> None:
    vendor.replies += [(200, {"data": [{"url": "https://cdn.minimax.io/a.png"}]}),
                       (200, {"data": [{"url": "https://cdn.minimax.io/b.png"}]})]
    client = _app()
    first = client.post("/gateway/openai/v1/images/generations", json={
        "model": "minimax/MiniMax-H3-Image", "prompt": "a fox", "size": "512x512", "output_format": "webp"})
    assert first.status_code == 200 and first.json()["data"] == [{"url": "https://cdn.minimax.io/a.png"}]
    assert vendor.calls[0]["url"] == "https://api.minimax.io/v1/images/generations"
    assert vendor.calls[0]["json"] == {"model": "MiniMax-H3-Image", "prompt": "a fox", "n": 1,
                                       "aspect_ratio": "1:1", "area": "1K", "output_format": "webp"}
    second = client.post("/gateway/openai/v1/images/edits", json={
        "model": "minimax/MiniMax-H3-Image-Highspeed", "prompt": "make it night", "resolution": "2k",
        "images": ["https://example.com/day.png"]})
    assert second.status_code == 200
    assert vendor.calls[1]["url"] == "https://api.minimax.io/v1/images/edits"
    assert vendor.calls[1]["json"] == {"model": "MiniMax-H3-Image-Highspeed", "prompt": "make it night", "n": 1,
                                       "area": "2K", "images": [{"image_url": "https://example.com/day.png"}]}


def test_minimax_refusals_say_what_they_mean(vendor) -> None:
    client = _app()
    vendor.replies.append((200, {"base_resp": {"status_code": 1008, "status_msg": "insufficient balance"}}))
    out = client.post("/gateway/openai/v1/images/generations", json={"model": "minimax/image-01", "prompt": "x"})
    assert out.status_code == 402 and "out of balance" in out.text
    vendor.replies.append((200, {"data": {"image_base64": []}, "metadata": {"failed_count": "2"},
                                 "base_resp": {"status_code": 0}}))
    held = client.post("/gateway/openai/v1/images/generations", json={"model": "minimax/image-01", "prompt": "x"})
    assert held.status_code == 400 and "held back 2 as sensitive content" in held.text
    vendor.replies.append((401, {"base_resp": {"status_code": 1004, "status_msg": "login fail"}}))
    key = client.post("/gateway/openai/v1/images/generations", json={"model": "minimax/image-01", "prompt": "x"})
    assert key.status_code == 502 and "turned the API key away" in key.text
    masked = client.post("/gateway/openai/v1/images/edits", json={
        "model": "minimax/image-01", "prompt": "x", "image": "https://e.x/a.png", "mask": "https://e.x/m.png"})
    assert masked.status_code == 400 and "take no mask" in masked.text
    assert len(vendor.calls) == 3


# ModelScope's own images API (draw_modelscope_test.go)

def test_modelscope_draws_on_a_task_it_asks_after(vendor) -> None:
    vendor.replies += [
        (429, {"errors": {"message": "user queue is full"}}),
        (200, {"task_id": "t-1", "request_id": "r"}),
        (200, {"task_status": "PENDING"}),
        (503, {"errors": {"message": "busy"}}),
        (200, {"task_status": "SUCCEED", "output_images": ["https://ms.example/1.png"]}),
    ]
    reply = _app().post("/gateway/openai/v1/images/generations", json={
        "model": "modelscope/Qwen/Qwen-Image", "prompt": "a cat", "size": "1024x1024"})
    assert reply.status_code == 200, reply.text
    assert reply.json()["data"] == [{"url": "https://ms.example/1.png"}]
    start, again, *polls = vendor.calls
    assert start["url"] == again["url"] == "https://api-inference.modelscope.cn/v1/images/generations"
    assert again["headers"] == {"Authorization": "Bearer key-modelscope", "X-ModelScope-Async-Mode": "true"}
    assert again["json"] == {"model": "Qwen/Qwen-Image", "prompt": "a cat", "size": "1024x1024"}
    assert [p["url"] for p in polls] == ["https://api-inference.modelscope.cn/v1/tasks/t-1"] * 3
    assert polls[0]["method"] == "GET" and polls[0]["headers"]["X-ModelScope-Task-Type"] == "image_generation"


def test_modelscope_draws_one_at_a_time_and_keeps_what_was_drawn(vendor) -> None:
    vendor.replies += [
        (200, {"images": [{"url": "https://ms.example/sync.png"}]}),
        (200, {"task_id": "t-2"}),
        (200, {"task_status": "FAILED", "errors": {"message": "nsfw"}}),
    ]
    reply = _app().post("/gateway/openai/v1/images/edits", json={
        "model": "modelscope/Qwen/Qwen-Image", "prompt": "edit", "n": 2, "images": ["https://e.x/a.png"]})
    assert reply.status_code == 200 and reply.json()["data"] == [{"url": "https://ms.example/sync.png"}]
    assert vendor.calls[0]["json"]["image_url"] == ["https://e.x/a.png"]
    vendor.replies += [(200, {"task_id": "t-3"}), (200, {"task_status": "FAILED", "errors": {"message": "nsfw"}})]
    failed = _app().post("/gateway/openai/v1/images/generations", json={
        "model": "modelscope/Qwen/Qwen-Image", "prompt": "x"})
    assert failed.status_code == 502 and "image task failed: nsfw" in failed.text
