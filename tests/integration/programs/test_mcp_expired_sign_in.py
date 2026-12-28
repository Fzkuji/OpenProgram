"""A remote server whose stored sign-in is no longer accepted. The browser is for
a person who connects it; a tool call, a reconnect and OpenProgram's own start
say that a sign-in is needed and wait for nothing."""
from __future__ import annotations

import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import socket
import threading
import time
import urllib.parse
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
        # A browser with an existing session may redirect before open() returns.
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
        answer = urllib.parse.urlencode({"code": "c", "state": query["state"][0]})
        with urllib.request.urlopen(f"{query['redirect_uri'][0]}?{answer}", timeout=5) as response:
            return response.status == 200

    monkeypatch.setattr(oauth_flow, "_can_open_browser", lambda: True)
    monkeypatch.setattr(oauth_flow.webbrowser, "open", open_page)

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
            restarted = await asyncio.wait_for(registry.restart_server("svc"), 15)
            assert restarted["ready"] and len(opened) == 1
            assert _status()[3] is None and oauth_flow.get_all_pending_auth() == pending
        finally:
            await registry.shutdown_mcp_servers()

    asyncio.run(run())


@pytest.mark.parametrize("answer", ["paste", "timeout"])
def test_a_browser_that_waits_for_its_window_does_not_hold_up_sign_in(service, monkeypatch, answer):
    config, opened = service
    pending = oauth_flow.get_all_pending_auth()
    started, release, finished = threading.Event(), threading.Event(), threading.Event()

    def browser(url, new=0):
        opened.append(url)
        started.set()
        try:
            return release.wait(15)
        finally:
            finished.set()

    monkeypatch.setattr(oauth_flow.webbrowser, "open", browser)
    if answer == "timeout":
        listener = oauth_flow.LocalhostCallback
        monkeypatch.setattr(oauth_flow, "LocalhostCallback", lambda port, timeout: listener(port=port, timeout=0.2))

    async def run():
        _Server.accepted = "another"
        connecting = asyncio.create_task(registry.add_server(config))
        try:
            assert await asyncio.to_thread(started.wait, 10)
            if answer == "paste":
                url, = opened
                assert _status()[3] == url
                state = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)["state"][0]
                registry.answer_sign_in("svc", urllib.parse.urlencode({"code": "c", "state": state}))
            await asyncio.wait_for(connecting, 5)
            assert not finished.is_set()
            assert _status()[0] == (answer == "paste")
            if answer == "timeout":
                assert _status()[1:3] == ("needs_reauth", "the sign-in was not finished in time")
            assert _status()[3] is None and oauth_flow.get_all_pending_auth() == pending
        finally:
            release.set()
            await registry.shutdown_mcp_servers()
            await asyncio.gather(connecting, return_exceptions=True)
            assert await asyncio.to_thread(finished.wait, 5)

    asyncio.run(run())


@pytest.mark.parametrize("cancel_while", ["binding", "waiting"])
def test_cancelling_restart_closes_its_sign_in(service, monkeypatch, cancel_while):
    config, opened = service
    pending = oauth_flow.get_all_pending_auth()
    monkeypatch.setattr(oauth_flow.webbrowser, "open", lambda url, **kw: opened.append(url) or True)
    listener = oauth_flow.LocalhostCallback

    async def run():
        reached, resume = asyncio.Event(), asyncio.Event()
        callbacks = []

        class PausingListener(listener):
            async def start(self):
                await super().start()
                callbacks.append(self)
                if cancel_while == "binding":
                    reached.set()
                    await resume.wait()

            async def wait(self):
                reached.set()
                return await super().wait()

        monkeypatch.setattr(oauth_flow, "LocalhostCallback", PausingListener)
        _Server.accepted = "another"
        restart = asyncio.create_task(registry.restart_server("svc", new_cfg=config))
        try:
            await asyncio.wait_for(reached.wait(), 10)
            assert bool(_status()[3]) == (cancel_while == "waiting")
            restart.cancel()
            with pytest.raises(asyncio.CancelledError):
                await restart
            resume.set()
            assert callbacks[0]._server is None
            assert _status()[3] is None and oauth_flow.get_all_pending_auth() == pending
            if cancel_while == "binding":
                assert not opened
        finally:
            resume.set()
            await registry.shutdown_mcp_servers()
            await asyncio.gather(restart, return_exceptions=True)

    asyncio.run(run())


def test_an_occupied_redirect_port_does_not_open_a_page(service, monkeypatch):
    config, opened = service
    pending = oauth_flow.get_all_pending_auth()
    monkeypatch.setattr(oauth_flow.webbrowser, "open", lambda url, **kw: opened.append(url) or True)

    async def run():
        _Server.accepted = "another"
        try:
            await asyncio.wait_for(registry.add_server(config), 15)
            assert _status() == (False, "needs_reauth", "the local port for the sign-in's answer is in use", None)
            assert not opened and oauth_flow.get_all_pending_auth() == pending
        finally:
            await registry.shutdown_mcp_servers()

    with socket.socket() as occupied:
        occupied.bind(("127.0.0.1", FileTokenStorage("svc").stored_redirect_port()))
        occupied.listen()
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
