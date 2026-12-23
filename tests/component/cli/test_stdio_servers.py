"""The servers and helpers whose client talks to them over standard input and output.

Each one runs as a real process without ``PYTHONUTF8``, as a client starts it, and
its standard input stays open while a request is answered.
"""
from __future__ import annotations

import http.server
import json
import os
import queue
import subprocess
import sys
import threading
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
TEXT = "我的 项目 → é"
_ANSWER_S = 90

# What a turn or a tool does: it starts a program, which looks at its standard input.
_CHILD = """
import subprocess, sys
def child():
    return subprocess.run([sys.executable, "-c", "import sys; print(repr(sys.stdin.read()))"],
                          capture_output=True, text=True).stdout.strip()
"""

_ACP = _CHILD + """
from openprogram.interfaces.acp import server
server.ACPServer._handle = lambda self, method, params: {"text": child() + params["text"]}
server.serve_stdio()
"""

_MCP = _CHILD + """
import types as python_types
import anyio, mcp.types as types
from mcp.server import Server
from openprogram.interfaces.mcp_server import server as module

def build(_context):
    server = Server("test")
    @server.list_tools()
    async def tools():
        return [types.Tool(name="echo", inputSchema={"type": "object"})]
    @server.call_tool()
    async def call(name, arguments):
        return [types.TextContent(type="text", text=await anyio.to_thread.run_sync(child) + arguments["text"])]
    async def aclose():
        pass
    server._openprogram_service = python_types.SimpleNamespace(aclose=aclose)
    return server

module.build_server = build
anyio.run(module.serve_stdio, None)
"""

_APP = _CHILD + """
from openprogram.interfaces.app import App
app = App("test")

@app.command
def echo(text: str) -> str:
    return child() + text

app.serve_mcp()
"""


class _Peer:
    """A process that is sent JSON lines, with a time limit on each answer."""

    def __init__(self, tmp_path: Path, *arguments: str) -> None:
        env = {name: value for name, value in os.environ.items()
               if name.upper() not in ("PYTHONUTF8", "PYTHONIOENCODING")}
        env.update(PYTHONPATH=str(REPO), OPENPROGRAM_STATE_DIR=str(tmp_path / "state"))
        self.process = subprocess.Popen([sys.executable, *arguments], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.DEVNULL, cwd=tmp_path, env=env)
        self._lines: queue.Queue[bytes] = queue.Queue()
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        for line in self.process.stdout:
            self._lines.put(line)
        self._lines.put(b"")

    def send(self, **message) -> None:
        self.process.stdin.write((json.dumps({"jsonrpc": "2.0", **message}, ensure_ascii=False) + "\n").encode("utf-8"))
        self.process.stdin.flush()

    def answer(self) -> dict:
        try:
            line = self._lines.get(timeout=_ANSWER_S)
        except queue.Empty:
            pytest.fail(f"no answer within {_ANSWER_S} s")
        assert line, "the process ended without an answer"
        return json.loads(line.decode("utf-8"))

    def __enter__(self) -> "_Peer":
        return self

    def __exit__(self, *_exc) -> None:
        self.process.kill()
        self.process.wait()
        self.process.stdin.close()


def test_a_program_an_acp_turn_starts_ends_and_the_request_is_utf8(tmp_path) -> None:
    with _Peer(tmp_path, "-c", _ACP) as peer:
        peer.send(id=1, method="session/prompt", params={"text": TEXT})
        assert peer.answer()["result"]["text"] == "''" + TEXT


@pytest.mark.parametrize("server", [_MCP, _APP], ids=["mcp serve", "app"])
def test_a_program_an_mcp_tool_starts_ends_and_the_request_is_utf8(tmp_path, server) -> None:
    with _Peer(tmp_path, "-c", server) as peer:
        peer.send(id=1, method="initialize", params={
            "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}})
        assert peer.answer()["id"] == 1
        peer.send(method="notifications/initialized")
        peer.send(id=2, method="tools/call", params={"name": "echo", "arguments": {"text": TEXT}})
        answer = peer.answer()["result"]
        assert not answer.get("isError"), answer
        assert "''" + TEXT in answer["content"][0]["text"]


def test_fast_tools_answers_in_utf8(tmp_path) -> None:
    script = "from openprogram.models.gateway.agents.fasttools import run; run(['mcp'])"
    with _Peer(tmp_path, "-c", script) as peer:
        peer.send(id=1, method="tools/call", params={"name": TEXT})
        assert TEXT in peer.answer()["result"]["content"][0]["text"]


def test_the_claude_plan_helper_takes_and_gives_utf8(tmp_path) -> None:
    import openprogram.models.gateway.claude_plan as package

    asked: list[dict] = []

    class Gateway(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            asked.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            body = json.dumps({"content": [{"type": "text", "text": TEXT}]}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args) -> None:
            pass

    gateway = http.server.HTTPServer(("127.0.0.1", 0), Gateway)
    threading.Thread(target=gateway.serve_forever, daemon=True).start()
    tools = tmp_path / "tools.json"
    tools.write_text(json.dumps([{"name": "read", "description": TEXT}], ensure_ascii=False), encoding="utf-8")
    helper = Path(package.__file__).with_name("mcp.py")
    try:
        with _Peer(tmp_path, str(helper), f"http://127.0.0.1:{gateway.server_port}/", str(tools)) as peer:
            peer.send(id=1, method="tools/list")
            assert peer.answer()["result"]["tools"][0]["description"] == TEXT
            peer.send(id=2, method="tools/call", params={"name": "read", "arguments": {"path": TEXT}})
            assert peer.answer()["result"]["content"][0]["text"] == TEXT
    finally:
        gateway.shutdown()
        gateway.server_close()
    assert asked[0]["arguments"] == {"path": TEXT}


def test_the_claude_status_line_is_written_in_utf8(tmp_path) -> None:
    script = ("import runpy, sys; sys.argv = ['line', '--db', 'missing.db']; "
              "runpy.run_module('openprogram.models.gateway.agents.claude_statusline', run_name='__main__')")
    env = {name: value for name, value in os.environ.items()
           if name.upper() not in ("PYTHONUTF8", "PYTHONIOENCODING")}
    env["PYTHONPATH"] = str(REPO)
    done = subprocess.run([sys.executable, "-c", script], input=json.dumps({"model": {"id": "opus"}}).encode(),
                          capture_output=True, cwd=tmp_path, env=env, timeout=_ANSWER_S)
    assert done.stdout.decode("utf-8").strip() == "→ opus", done.stderr.decode("utf-8", "replace")
