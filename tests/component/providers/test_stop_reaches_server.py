"""A Stop reaches the server within a quarter of a second, whatever the request waits for.

Before the reply's headers, before its first event and between two events, for
every adapter that sends on the process's connections. The caller has its answer
at once in any case; what the server does until it sees the connection close is
paid for.
"""
from __future__ import annotations

import asyncio
import json
import threading
import time

import pytest

from openprogram.models.providers.adapters.openai_codex import openai_codex
from openprogram.models.providers.adapters.openai_codex import websocket_transport
from openprogram.models.providers.failures.errors import ExecInterrupt
from openprogram.models.providers.shared import responses_ws
from openprogram.models.providers.streaming.stream import stream_simple
from openprogram.models.providers.types import Context, Model, SimpleStreamOptions, UserMessage
from tests.component.providers.test_provider_connections import material, serve  # noqa: F401 — fixtures
from tests.support import tls_provider as tls


def _data(event: dict, name: str = "") -> bytes:
    return (f"event: {name}\n" if name else "").encode() + b"data: " + json.dumps(event).encode() + b"\n\n"


def _responses(count: int = 3) -> list[dict]:
    return tls.responses(0)[:count]


def _over_http() -> list[bytes]:
    return [_data(event, event["type"]) for event in _responses()]


def _chat() -> list[bytes]:
    return [_data({"id": "c", "object": "chat.completion.chunk", "created": 1, "model": "m", "choices": [
        {"index": 0, "delta": {"role": "assistant", "content": "ok"}, "finish_reason": None}]})]


def _google() -> list[bytes]:
    return [_data({"candidates": [{"content": {"parts": [{"text": "ok"}], "role": "model"}}]})]


#: Adapter: its API, its provider, the start of its reply, whether over a WebSocket.
ADAPTERS = {
    "anthropic": ("anthropic-messages", "anthropic", lambda: tls.anthropic("ok")[:3], False),
    "chat completions": ("openai-completions", "deepseek", _chat, False),
    "responses": ("openai-responses", "openai", _over_http, False),
    "responses socket": ("openai-responses", "openai", _responses, True),
    "codex": ("openai-codex", "openai-codex", _over_http, False),
    "codex socket": ("openai-codex", "openai-codex", _responses, True),
    "google": ("google-generative-ai", "google", _google, False),
}


@pytest.fixture
def adapter(monkeypatch):
    def choose(name: str) -> tuple[str, str, object, bool]:
        api, provider, begun, socket = ADAPTERS[name]
        monkeypatch.setattr(openai_codex, "_chatgpt_sign_in", lambda *_: True)
        for variable in ("OPENPROGRAM_CODEX_WEBSOCKET", "OPENPROGRAM_OPENAI_RESPONSES_WS"):
            monkeypatch.setenv(variable, str(int(socket)))
        monkeypatch.setenv("OPENPROGRAM_PROVIDER_STREAM_BACKOFF_S", "0.01")
        return api, provider, begun, socket

    websocket_transport._shunned.clear()
    responses_ws._shunned_hosts.clear()
    yield choose
    websocket_transport._shunned.clear()
    responses_ws._shunned_hosts.clear()


async def _read(server: tls.TlsProvider, api: str, provider: str, stop: threading.Event | None = None) -> list[str]:
    path = "/v1" if api in ("openai-completions", "openai-responses") else ""
    model = Model(id="m", name="x", api=api, provider=provider, base_url=server.url + path, input=["text"],
                  max_tokens=1000, context_window=200_000)
    options = SimpleStreamOptions(api_key="k", signal=stop, session_id="s")
    if provider == "openai-codex":
        options.headers = {"originator": "test", "chatgpt-account-id": "acct"}
    kinds = []
    try:
        async for event in stream_simple(
                model, Context(messages=[UserMessage(content="hi", timestamp=0)]), options):
            kinds.append(event.type)
    except ExecInterrupt:
        kinds.append("stopped")
    return kinds


@pytest.mark.parametrize("waits_for", ["headers", "first event", "next event"])
@pytest.mark.parametrize("name", list(ADAPTERS))
def test_a_stop_closes_the_connection_within_250_ms(serve, adapter, name, waits_for):  # noqa: F811
    api, provider, begun, socket = adapter(name)

    def answer(_number, _body):
        if waits_for == "next event":
            yield from begun()
        yield tls.HOLD

    def silent(connection, _request):
        server.streaming.set()
        connection.socket.recv(1)  # ends when the client leaves
        raise OSError

    async def once() -> float:
        stop = threading.Event()
        reading = asyncio.create_task(_read(server, api, provider, stop))
        assert await asyncio.to_thread(server.streaming.wait, 10)
        await asyncio.sleep(0.05)
        pressed = time.monotonic()
        stop.set()
        kinds = await reading
        assert kinds[-1] in ("stopped", "error")
        ended = time.monotonic()
        assert await asyncio.to_thread(server.connections[-1].left.wait, 5)
        assert len(server.requests) == 1
        return max(ended, server.connections[-1].left_at) - pressed

    took = []
    # Load on the machine only adds to a time, so the shortest one is the program's.
    while len(took) < 5 and (not took or min(took) >= 0.25):
        server = serve(answer, frames=answer if socket else None)
        if waits_for == "headers":
            server.on_request = silent
        took.append(asyncio.run(once()))
    assert min(took) < 0.25


@pytest.mark.parametrize("name", ["responses socket", "codex socket"])
def test_a_turn_a_new_socket_took_and_lost_is_the_retry_policys_and_goes_over_http(serve, adapter, name):  # noqa: F811
    """It may have been taken, so nobody sends it again without a word."""
    api, provider, *_ = adapter(name)
    server = serve(lambda number, _body: [_data(event, event["type"]) for event in tls.responses(number)],
                   frames=lambda *_: [tls.CUT])
    kinds = asyncio.run(_read(server, api, provider))
    assert kinds.count("retry") == 1 and kinds[-1] == "done"
    assert [server.connections[request.connection].websocket for request in server.requests] == [True, False]


@pytest.mark.parametrize("lost", ["before the reply", "in the reply"])
def test_a_responses_socket_that_breaks_is_a_lost_connection(serve, adapter, lost):  # noqa: F811
    api, provider, *_ = adapter("responses socket")
    server = serve(frames=lambda number, _body: tls.responses(number) if number != 1 else
                   [*(_responses() if lost == "in the reply" else []), tls.CUT])
    assert asyncio.run(_read(server, api, provider))[-1] == "done"
    kinds = asyncio.run(_read(server, api, provider))
    assert kinds.count("retry") == 1 and kinds[-1] == "done"
    assert [request.connection for request in server.requests] == [0, 0, 1]
