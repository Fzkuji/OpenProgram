"""A remote server whose stored sign-in is no longer accepted. The browser is for
a person who connects it; a tool call, a reconnect and OpenProgram's own start
say that a sign-in is needed and wait for nothing."""
from __future__ import annotations

import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
import time
import urllib.request

from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
import pytest

from openprogram.extensions.mcp import oauth_flow, registry
from openprogram.extensions.mcp.config import parse_entry, save_configs
from openprogram.extensions.mcp.token_storage import FileTokenStorage

NEEDED = "a sign-in in the browser is needed"


class _Server(BaseHTTPRequestHandler):
    """An MCP server and its own authorization server; ``accepted`` is the token it takes."""

    accepted = "good"

    def log_message(self, *_args):
        pass

    def _answer(self, status, body=None):
        payload = b"" if body is None else json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        self._answer(405 if self.path == "/mcp" else 404)

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        if self.path == "/token":
            if b"authorization_code" not in body:
                return self._answer(400, {"error": "invalid_grant"})
            type(self).accepted = "new"
            return self._answer(200, {"access_token": "new", "token_type": "Bearer", "expires_in": 3600})
        if self.headers.get("Authorization") != f"Bearer {self.accepted}":
            return self._answer(401)
        message = json.loads(body)
        result = {
            "initialize": lambda: {"protocolVersion": message["params"]["protocolVersion"],
                                   "capabilities": {"tools": {}}, "serverInfo": {"name": "svc", "version": "1"}},
            "tools/list": lambda: {"tools": [{"name": "echo", "inputSchema": {"type": "object"}}]},
            "tools/call": lambda: {"content": [{"type": "text", "text": "done"}]},
        }.get(message.get("method"), dict)
        if "id" not in message:
            return self._answer(202)
        return self._answer(200, {"jsonrpc": "2.0", "id": message["id"], "result": result()})


@pytest.fixture
def service(tmp_path, monkeypatch):
    """The configured service ``svc``, signed in to, and the pages opened in the browser."""
    state = tmp_path / ".openprogram"
    state.mkdir()
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: state)
    monkeypatch.setattr(registry, "_clients", {})
    monkeypatch.setattr(registry, "_registered_tool_names", {})
    monkeypatch.setattr(registry, "_loaded", False)
    monkeypatch.setattr(_Server, "accepted", "good")
    opened: list[str] = []

    def open_page(url, new=0):
        opened.append(url)
        return True

    def sign_in(url):
        query = dict(part.split("=", 1) for part in url.partition("?")[2].split("&"))
        address = f"{urllib.request.unquote(query['redirect_uri'])}?code=c&state={query['state']}"
        with urllib.request.urlopen(address, timeout=10) as response:
            assert response.status == 200

    wait = oauth_flow.LocalhostCallback.wait

    async def answer(callback):
        # The SDK opens the page before starting its listener. Submit the
        # simulated person's answer once listening, using the real HTTP route.
        assert len(opened) == 1
        await asyncio.to_thread(sign_in, opened[0])
        return await wait(callback)

    monkeypatch.setattr(oauth_flow, "_can_open_browser", lambda: True)
    monkeypatch.setattr(oauth_flow.webbrowser, "open", open_page)
    monkeypatch.setattr(oauth_flow.LocalhostCallback, "wait", answer)

    async def signed_in():
        storage = FileTokenStorage("svc")
        await storage.set_client_info(OAuthClientInformationFull(
            client_id="cid", token_endpoint_auth_method="none",
            redirect_uris=[f"http://127.0.0.1:{oauth_flow._pick_free_port('127.0.0.1')}/callback"]))
        await storage.set_tokens(OAuthToken(access_token="good", refresh_token="spent", expires_in=3600))

    with ThreadingHTTPServer(("127.0.0.1", 0), _Server) as httpd:
        config = parse_entry("svc", {"type": "http", "url": f"http://127.0.0.1:{httpd.server_port}/mcp",
                                     "timeout_seconds": 20, "auth": {"kind": "oauth"}})
        save_configs([config])
        asyncio.run(signed_in())
        listener = threading.Thread(target=httpd.serve_forever, daemon=True)
        listener.start()
        try:
            yield config, opened
        finally:
            httpd.shutdown()
            listener.join()


def _status():
    (status,) = registry.server_status()
    return status["ready"], status["error_kind"], status["error_detail"], status.get("sign_in_url")


def test_a_call_does_not_open_the_browser_and_connecting_again_does(service):
    from openprogram.programs._host.runtime import _registry

    config, opened = service
    pending = oauth_flow.get_all_pending_auth()

    async def run():
        try:
            assert (await registry.add_server(config))["ready"] and not opened
            tool = _registry["svc__echo"]
            assert not (await tool.execute("call", {}, None, None)).is_error
            _Server.accepted = "another"
            began = time.monotonic()
            answer = await asyncio.wait_for(tool.execute("call", {}, None, None), 15)
            assert answer.is_error and time.monotonic() - began < 10
            assert not opened and _status() == (False, "needs_reauth", NEEDED, None)
            assert oauth_flow.get_all_pending_auth() == pending
            assert (await registry.restart_server("svc"))["ready"] and len(opened) == 1
        finally:
            await registry.shutdown_mcp_servers()

    asyncio.run(run())


def test_a_connection_made_again_does_not_open_the_browser(service):
    config, opened = service

    async def run():
        try:
            assert (await registry.add_server(config))["ready"]
            _Server.accepted = "another"
            registry.get_client("svc")._signal_reconnect()
            deadline = time.monotonic() + 10
            while _status()[1] != "needs_reauth":
                assert time.monotonic() < deadline, _status()
                await asyncio.sleep(0.02)
            assert not opened and _status() == (False, "needs_reauth", NEEDED, None)
        finally:
            await registry.shutdown_mcp_servers()

    asyncio.run(run())


@pytest.mark.parametrize("how", ["startup", "plugin", "import"])
def test_a_start_nobody_waits_for_says_at_once_that_a_sign_in_is_needed(service, how):
    config, opened = service

    async def run():
        from openprogram.interfaces.server.routes.settings import app_import

        _Server.accepted = "another"
        try:
            await asyncio.wait_for({
                "startup": registry.load_mcp_servers,
                "plugin": lambda: registry.add_server(config, from_cache=True),
                "import": lambda: app_import._start_servers(["svc"]),
            }[how](), 15)
            assert not opened and _status() == (False, "needs_reauth", NEEDED, None)
        finally:
            await registry.shutdown_mcp_servers()

    asyncio.run(run())
