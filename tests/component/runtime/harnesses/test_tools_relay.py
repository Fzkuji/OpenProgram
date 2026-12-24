"""The process that passes an outside agent's tool calls on to the Worker: where it sends the
gateway's key, and what the agent hears when nobody answers."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

import openprogram.runtime.harnesses as harnesses

RELAY = Path(harnesses.__file__).with_name("tools_relay.py")
KEY = "RELAY-KEY-SECRET"


@pytest.fixture
def listener():
    """``listener(answer)`` starts a server on this computer; its port and the headers it was sent."""
    running = []

    def start(answer):
        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802 - the name the server calls
                body = self.rfile.read(int(self.headers["Content-Length"]))
                sent.append(dict(self.headers))
                answer(self, body)

            def do_GET(self):  # noqa: N802
                sent.append(dict(self.headers))
                self.send_error(404)

            def log_message(self, *_args):
                pass

        sent: list[dict] = []
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        running.append(server)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return server.server_address[1], sent

    yield start
    for server in running:
        server.shutdown()
        server.server_close()


def _json(handler, body: bytes) -> None:
    answer = json.dumps({"jsonrpc": "2.0", "id": json.loads(body)["id"], "result": {"served": True}}).encode()
    handler.send_response(200)
    handler.send_header("Content-Length", str(len(answer)))
    handler.end_headers()
    handler.wfile.write(answer)


def _ask(url: str, **more: str) -> tuple[dict, str]:
    """The relay's answer to one request, started as an agent starts it, and its standard error."""
    done = subprocess.run(
        [sys.executable, "-I", "-S", str(RELAY)], input=b'{"jsonrpc":"2.0","id":7,"method":"initialize"}\n',
        env={**os.environ, "OPENPROGRAM_TOOLS_URL": url, "OPENPROGRAM_TOOLS_KEY": KEY,
             "OPENPROGRAM_TOOLS_TURN": "turn", **more},
        capture_output=True, timeout=60)
    return json.loads(done.stdout), done.stderr.decode("utf-8", "replace")


def test_a_message_reaches_the_worker_past_a_proxy_of_the_agent(listener):
    port, sent = listener(_json)
    unused, asked = listener(_json)
    proxy = f"http://127.0.0.1:{unused}"
    answer, _ = _ask(f"http://127.0.0.1:{port}/mcp", HTTP_PROXY=proxy, http_proxy=proxy, NO_PROXY="", no_proxy="")
    assert answer == {"jsonrpc": "2.0", "id": 7, "result": {"served": True}}
    assert sent[0]["Authorization"] == f"Bearer {KEY}" and asked == []


def test_a_redirect_is_an_error_and_the_key_does_not_go_there(listener):
    port, asked = listener(_json)

    def redirect(handler, _body):
        handler.send_response(302)
        handler.send_header("Location", f"http://127.0.0.1:{port}/elsewhere")
        handler.send_header("Content-Length", "0")
        handler.end_headers()

    first, sent = listener(redirect)
    answer, errors = _ask(f"http://127.0.0.1:{first}/mcp")
    assert len(sent) == 1 and asked == []
    assert answer["id"] == 7 and "302" in answer["error"]["message"]
    assert KEY not in json.dumps(answer) + errors


@pytest.mark.parametrize("url", ["http://tools.example/mcp", "https://127.0.0.1/mcp", "file:///etc/hosts",
                                 "http://127.0.0.1@tools.example/mcp"])
def test_another_address_than_this_computers_is_refused(url):
    answer, errors = _ask(url)
    assert "not on this computer" in answer["error"]["message"] and KEY not in json.dumps(answer) + errors


def test_an_answer_that_is_no_http_is_an_error_of_the_request(listener):
    def garble(handler, _body):
        handler.wfile.write(b"garbage\r\n\r\n")
        handler.close_connection = True

    port, _ = listener(garble)
    answer, _ = _ask(f"http://127.0.0.1:{port}/mcp")
    assert answer["id"] == 7 and answer["error"]["message"].startswith("OpenProgram did not answer")
