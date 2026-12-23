"""A window on this computer gets its frames and replies as they are; every other client gets them compressed."""
from __future__ import annotations

import asyncio
import base64
import gzip
import hashlib
import json
import sys
import threading
import time
from pathlib import Path

import pytest
import uvicorn
from starlette.websockets import WebSocket
from websockets.asyncio.client import connect
from websockets.datastructures import Headers

from openprogram.interfaces.server import frontend, server, ws_protocol, wsl_listener
from openprogram.interfaces.server.owner_auth import OwnerAuthState
from openprogram.interfaces.server.server import create_app
from openprogram.interfaces.server.ws_protocol import REMOTE_HOP_HEADER, crosses_a_network, listener_config

LOCAL = {}
#: What makes a connection to the loopback listener one of another computer, or possibly one.
REMOTE = [
    {"X-Forwarded-For": "100.64.0.7"},
    {"X-Forwarded-Proto": "https"},
    {"Forwarded": "for=100.64.0.7"},
    {"X-Real-IP": "192.168.1.20"},
    {"Host": "computer.tailnet.ts.net"},
    {"Host": "192.168.1.5:18100"},
    {REMOTE_HOP_HEADER: "1"},
]
_CONVERSATION = json.dumps({"type": "session_loaded", "data": {"session_id": "s", "rows": [
    {"id": number, "text": "".join(
        f"def step_{number * line}(value, *, limit={line * 31 % 97}):\n    return value + {number * line * 7919}\n"
        for line in range(20))} for number in range(680)]}})


class _Served:
    """An ASGI application on a real listener with its own loop, as the Worker has."""

    def __init__(self, config: uvicorn.Config) -> None:
        self.server = uvicorn.Server(config)
        self.thread = threading.Thread(target=lambda: asyncio.run(self.server.serve()), daemon=True)

    def __enter__(self) -> int:
        self.thread.start()
        deadline = time.monotonic() + 20
        while not self.server.started and time.monotonic() < deadline:
            time.sleep(0.01)
        return self.server.servers[0].sockets[0].getsockname()[1]

    def __exit__(self, *_error) -> None:
        self.server.should_exit = True
        self.thread.join(20)


async def _extension(port: int, headers: dict) -> str | None:
    async with connect(f"ws://127.0.0.1:{port}/", additional_headers=headers) as socket:
        return socket.response.headers.get("Sec-WebSocket-Extensions")


async def _accepting(scope, receive, send) -> None:
    await WebSocket(scope, receive, send).accept()
    while (await receive())["type"] != "websocket.disconnect":
        pass


def test_only_a_direct_local_socket_goes_without_compression():
    with _Served(listener_config(_accepting, "127.0.0.1", 0, lifespan="off")) as port:
        assert asyncio.run(_extension(port, LOCAL)) is None
        for headers in REMOTE:
            # The client writes the Host itself; the next test covers it.
            if "Host" not in headers:
                assert "permessage-deflate" in (asyncio.run(_extension(port, headers)) or ""), headers


def _scope(client: str, **headers: str) -> dict:
    fields = {"Host": "127.0.0.1:18100", **headers}
    return {"type": "http", "client": (client, 5000),
            "headers": [(name.lower().encode(), value.encode()) for name, value in fields.items()]}


def test_doubt_counts_as_a_network():
    for headers in REMOTE:
        assert crosses_a_network(_scope("127.0.0.1", **headers)), headers
    assert crosses_a_network(_scope("192.168.1.20"))
    assert crosses_a_network({**_scope("127.0.0.1"), "client": None})
    assert not crosses_a_network(_scope("127.0.0.1"))
    assert not crosses_a_network(_scope("127.0.0.1", Host="localhost:18100"))
    assert not crosses_a_network(_scope("::1", Host="[::1]:18100"))


def test_every_listener_uses_the_same_protocol(monkeypatch):
    """A phone on the same network and a WSL distribution are other computers to these addresses."""
    monkeypatch.setattr(ws_protocol, "listener", lambda config: config)
    config = wsl_listener._server(_accepting, "172.20.0.1", 18100)
    config.load()

    async def negotiated(client: str) -> bool:
        protocol = config.ws_protocol_class(config, uvicorn.server.ServerState(), {})
        protocol.scope = _scope(client)
        offered = Headers()
        offered["Sec-WebSocket-Extensions"] = "permessage-deflate"
        answered, extensions = protocol.process_extensions(offered, protocol.available_extensions)
        assert bool(answered) is bool(extensions)
        return bool(answered)

    assert asyncio.run(negotiated("172.20.0.9"))
    assert not asyncio.run(negotiated("127.0.0.1"))
    # The Worker's own address and Same Wi-Fi take their configuration from the same function.
    package = Path(server.__file__).parent
    assert [path.name for path in package.rglob("*.py")
            if "uvicorn.Config(" in path.read_text(encoding="utf-8")] == ["ws_protocol.py"]


def test_a_listener_at_rest_does_not_wake_the_loop_and_its_answers_carry_the_time():
    """uvicorn itself wakes ten times a second for both."""
    turns, answered = [], []

    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 204, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    async def ask(port: int) -> str:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(b"GET / HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n")
        answer = (await reader.read()).decode()
        writer.close()
        return next(line for line in answer.lower().splitlines() if line.startswith("date: "))

    async def main():
        served = ws_protocol.listener(listener_config(app, "127.0.0.1", 0, lifespan="off"))
        # As a listener of its own loop, not of a program that takes signals.
        serving = asyncio.create_task(served._serve())
        while not served.started:
            await asyncio.sleep(0.01)
        loop = asyncio.get_running_loop()
        once = loop._run_once
        loop._run_once = lambda: (turns.append(1), once())
        await asyncio.sleep(1.0)
        turns.append("rested")
        port = served.servers[0].sockets[0].getsockname()[1]
        answered.append(await ask(port))
        await asyncio.sleep(1.1)
        answered.append(await ask(port))
        threading.Thread(target=setattr, args=(served, "should_exit", True)).start()
        await asyncio.wait_for(serving, 5)

    asyncio.run(main())
    assert turns.index("rested") <= 3
    assert answered[0] != answered[1]


_INLINE = "document.documentElement.className = 'dark'"


def _get(app, path: str, client: str, headers: dict) -> tuple[dict, bytes]:
    sent = []

    async def send(message):
        sent.append(message)

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    fields = {"host": "127.0.0.1:18100", **headers}
    asyncio.run(app({
        "type": "http", "method": "GET", "path": path, "query_string": b"", "scheme": "http", "root_path": "",
        "http_version": "1.1", "client": (client, 5000), "server": ("127.0.0.1", 18100),
        "headers": [(name.encode(), value.encode()) for name, value in fields.items()]}, receive, send))
    assert sent[0]["status"] == 200, sent
    return dict(sent[0]["headers"]), b"".join(message.get("body", b"") for message in sent[1:])


@pytest.fixture(scope="module")
def app(tmp_path_factory):
    out = tmp_path_factory.mktemp("export")
    chunks = out / "_next" / "static"
    chunks.mkdir(parents=True)
    (chunks / "app.js").write_text("run()\n" * 1_000, encoding="utf-8")
    (chunks / "app.js.gz").write_bytes(gzip.compress(b"run()\n" * 1_000))
    for page in ("index.html", "chat.html"):
        (out / page).write_text(f"<html><script>{_INLINE}</script></html>" + " " * 2_000, encoding="utf-8")
        # Even with compressed files beside it, as an earlier build left them.
        for suffix in (".br", ".gz"):
            (out / (page + suffix)).write_bytes(gzip.compress((out / page).read_bytes()))
    patch = pytest.MonkeyPatch()
    patch.setattr(frontend, "out_dir", lambda: out)
    yield create_app(owner_auth=OwnerAuthState.from_raw_token(
        bytes(range(32)), owner_principal_id="owner/install/0123456789abcdef", bind_host="127.0.0.1", port=18100,
        allowed_origins=("https://computer.tailnet.ts.net",)))
    patch.undo()


@pytest.mark.parametrize("path", ["/chat", "/_next/static/app.js"])
def test_a_reply_to_this_computer_is_not_compressed(app, path):
    def encoding(client: str, headers: dict) -> str | None:
        got, _body = _get(app, path, client, {"accept-encoding": "gzip", **headers})
        return got.get(b"content-encoding", b"").decode() or None

    assert encoding("127.0.0.1", {}) is None
    assert encoding("127.0.0.1", {"x-forwarded-for": "100.64.0.7"}) == "gzip"
    assert encoding("127.0.0.1", {"x-forwarded-proto": "https", "host": "computer.tailnet.ts.net"}) == "gzip"
    assert encoding("127.0.0.1", {REMOTE_HOP_HEADER: "1"}) == "gzip"
    assert encoding("192.168.1.20", {}) == "gzip"


def test_a_page_may_run_its_own_scripts_on_every_computer(app):
    """The policy names them by their hash, taken from the page: without it another computer shows an empty page."""
    allowed = base64.b64encode(hashlib.sha256(_INLINE.encode()).digest())
    for headers in ({}, {"x-forwarded-for": "100.64.0.7"}):
        got, body = _get(app, "/chat", "127.0.0.1", {"accept-encoding": "gzip, br", **headers})
        assert b"'sha256-" + allowed + b"'" in got[b"content-security-policy"], headers
        if got.get(b"content-encoding"):
            assert headers and got[b"content-encoding"] == b"gzip"
            body = gzip.decompress(body)
        assert _INLINE.encode() in body


def test_a_local_window_costs_the_loop_a_fifth_of_a_compressed_one():
    """Processor time of the loop thread for one conversation of about 900 KB, so load does not matter."""
    assert 850_000 < len(_CONVERSATION) < 1_100_000
    used: list[float] = []

    async def conversation(scope, receive, send) -> None:
        socket = WebSocket(scope, receive, send)
        await socket.accept()
        while (await receive())["type"] != "websocket.disconnect":
            began = time.thread_time()
            await socket.send_text(_CONVERSATION)
            used.append(time.thread_time() - began)

    async def ask(port: int) -> float:
        used.clear()
        async with connect(f"ws://127.0.0.1:{port}/", max_size=None) as client:
            for _ in range(7):
                await client.send("load")
                assert await client.recv() == _CONVERSATION
        return sorted(used)[len(used) // 2]

    with _Served(uvicorn.Config(conversation, port=0, log_level="warning", lifespan="off")) as port:
        usual = asyncio.run(ask(port))
    with _Served(listener_config(conversation, "127.0.0.1", 0, lifespan="off")) as port:
        local = asyncio.run(ask(port))
    assert local <= usual / 5, f"{usual * 1000:.1f} ms compressed, {local * 1000:.1f} ms plain"


@pytest.mark.parametrize("reads", [True, False])
def test_a_reply_over_4_mb_on_a_real_socket(reads):
    """The kernel's buffers fill at once; the client that reads gets it, the other is closed at the timeout.

    Windows takes one write of any size into the kernel and holds the next
    ones back, so there the client that does not read is found at a later reply.
    """
    from openprogram.interfaces.server.ws_delivery import MAX_QUEUE_BYTES, QueuedWebSocket

    reply = json.dumps({"type": "session_loaded", "data": {"text": "x" * 4_500_000}})
    assert len(reply) > MAX_QUEUE_BYTES
    ended, replies = {}, []

    async def large(scope, receive, send) -> None:
        raw = WebSocket(scope, receive, send)
        await raw.accept()
        managed = QueuedWebSocket(raw, asyncio.get_running_loop(), send_timeout_s=10 if reads else 0.3)
        managed.start()
        await receive()
        try:
            for _ in range(1 if reads or sys.platform != "win32" else 5):
                await managed.send_text(reply)
                replies.append(len(reply))
        except Exception:  # noqa: BLE001 - the reason is read from the metrics
            pass
        ended.update(managed.delivery_metrics)
        await managed.stop()

    async def client(port: int) -> int:
        async with connect(f"ws://127.0.0.1:{port}/", max_size=None, max_queue=1, close_timeout=0.1) as socket:
            await socket.send("load")
            if reads:
                return len(await asyncio.wait_for(socket.recv(), 20))
            socket.transport.pause_reading()
            deadline = time.monotonic() + 20
            while not ended and time.monotonic() < deadline:
                await asyncio.sleep(0.02)
            socket.transport.abort()
            return 0

    with _Served(listener_config(large, "127.0.0.1", 0, lifespan="off")) as port:
        got = asyncio.run(client(port))
    if reads:
        assert got == len(reply) and ended["disconnect_reason"] is None
    else:
        assert ended["disconnect_reason"] == "send_failure", replies
