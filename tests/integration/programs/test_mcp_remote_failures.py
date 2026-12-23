"""What is told of a remote server that refuses: its status code and reason,
and never what its address, its headers or its own words hold."""
from __future__ import annotations

import asyncio
import contextlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import socket
import threading

import httpx
import pytest

from openprogram.extensions.mcp import disclosure, registry
from openprogram.extensions.mcp.client import MCPCallUnanswered, MCPClient
from openprogram.extensions.mcp.config import MCPServerConfig

SECRET = "address-secret-value"


@contextlib.contextmanager
def _server(refuse):
    """Answers in JSON; ``refuse(method)`` is the HTTP status of a refusal, or None."""
    answers = {
        "initialize": {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}},
                       "serverInfo": {"name": "remote", "version": "1"}},
        "tools/list": {"tools": [{"name": "write", "inputSchema": {"type": "object"}}]},
    }

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["content-length"])))
            code = refuse(request["method"])
            if code:
                self._answer(code, f"refused {self.path}".encode())
            elif "id" in request:
                self._answer(200, json.dumps({
                    "jsonrpc": "2.0", "id": request["id"], "result": answers.get(request["method"], {})}).encode())
            else:
                self._answer(202, b"")

        def do_GET(self):
            self._answer(405, b"")

        do_DELETE = do_GET

        def _answer(self, code, body):
            # The reason phrase is the peer's to choose: here it repeats the address.
            self.send_response(code, None if code < 400 else f"no {self.path}")
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def _client(origin):
    client = MCPClient(MCPServerConfig(name="remote", type="http", url=f"{origin}/mcp?token={SECRET}",
                                       headers={"X-Key": SECRET}, timeout_seconds=10), reconnect_backoff_s=0.05)
    client._first_boot_transient_retries = 0
    return client


@pytest.mark.parametrize(("code", "words"), [
    (401, "HTTP 401 Unauthorized"), (403, "HTTP 403 Forbidden"),
    (404, "HTTP 404 Not Found"), (503, "HTTP 503 Service Unavailable")])
def test_a_refused_start_keeps_the_status_code(code, words):
    async def body(origin):
        client = _client(origin)
        await client.start()
        try:
            return registry._status_dict("remote", client)
        finally:
            await client.stop()

    with _server(lambda method: code) as origin:
        status = asyncio.run(body(origin))
    assert status["ready"] is False
    assert status["error_detail"] == f"{words} ({origin})"
    assert SECRET not in json.dumps(status)


def test_a_call_refused_in_the_middle_says_with_what():
    async def body(origin):
        client = _client(origin)
        await client.start()
        try:
            assert client.is_ready, client.error_detail
            with pytest.raises(MCPCallUnanswered) as refused:
                await client.call_tool("write", {})
            return str(refused.value)
        finally:
            await client.stop()

    with _server(lambda method: 503 if method == "tools/call" else None) as origin:
        text = asyncio.run(asyncio.wait_for(body(origin), 50))
    assert f"HTTP 503 Service Unavailable ({origin})" in text and "it was not sent again" in text
    assert SECRET not in text


def test_a_host_name_nobody_knows_is_named_as_that():
    config = MCPServerConfig(name="remote", type="http", url=f"https://gone.example/mcp?token={SECRET}")
    error = httpx.ConnectError("[Errno 8] nodename nor servname provided")
    error.__cause__ = socket.gaierror(8, "nodename nor servname provided")
    assert disclosure.failure_text(config, error) == "host name not found (https://gone.example)"
