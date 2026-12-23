"""A conversation's Codex socket between its turns.

Each turn runs on an event loop of its own that ends with it. The socket
belongs to the process, so the next turn finds it and sends only what is new;
one that has died in the meantime is not written to.
"""
from __future__ import annotations

import asyncio
import ssl
import threading
import time

import pytest

from openprogram.models.auth.store import AuthStore, get_store, set_store_for_testing
from openprogram.models.auth.types import Credential, CredentialData
from openprogram.models.providers.adapters.openai_codex import openai_codex as oc
from openprogram.models.providers.adapters.openai_codex import websocket_transport as ws
from openprogram.models.providers.catalog.sources import models_dev
from openprogram.models.providers.http_transport import link, provider_loop
from openprogram.models.providers.streams.stream_retry import ProviderStreamError
from openprogram.models.providers.types import Context, Model, UserMessage
from tests.support import tls_provider as tls


@pytest.fixture
def serve(monkeypatch, tmp_path):
    material = tls.certificate(tmp_path)
    tls.trust(monkeypatch, material[0])
    monkeypatch.setenv("OPENPROGRAM_CODEX_WEBSOCKET", "1")
    monkeypatch.setenv("OPENPROGRAM_PROVIDER_STREAM_BACKOFF_S", "0.01")
    monkeypatch.setattr(oc, "_chatgpt_sign_in", lambda *_: True)
    monkeypatch.setattr(models_dev, "list_providers", lambda: [])  # it is fetched from the Internet
    set_store_for_testing(AuthStore(root=tmp_path / "profile"))
    provider_loop.shutdown()
    ws._shunned.clear()
    made: list[tls.TlsProvider] = []

    def make(frames=lambda number, _body: tls.responses(number), **options) -> tls.TlsProvider:
        made.append(tls.TlsProvider(material, lambda *_: [], frames=frames, **options))
        return made[-1]

    yield make
    provider_loop.shutdown()
    ws._shunned.clear()
    set_store_for_testing(None)
    for server in made:
        server.close()


class Conversation:
    def __init__(self, server: tls.TlsProvider, messages: int = 1, key: str = "token") -> None:
        self.model = Model(id="gpt-test", name="test", api="openai-codex", provider="openai-codex",
                           base_url=server.url, reasoning=False)
        self.messages: list = [UserMessage(content=f"message {n}: " + "word " * 40, timestamp=0)
                               for n in range(messages)]
        self.key = key

    def turn(self):
        """One turn on a loop of its own."""
        if not isinstance(self.messages[-1], UserMessage):
            self.messages.append(UserMessage(content="and now?", timestamp=0))

        async def ask():
            stream = oc.stream_openai_codex_responses(
                self.model, Context(system_prompt="Be brief.", messages=self.messages),
                {"api_key": self.key, "session_id": "conversation",
                 "headers": {"originator": "test", "chatgpt-account-id": "acct"}})
            self.events = [event.type async for event in stream]
            return await stream.result()

        reply = asyncio.run(ask())
        self.messages.append(reply)
        return reply


def _until(condition, seconds: float = 5.0) -> bool:
    end = time.monotonic() + seconds
    while not condition() and time.monotonic() < end:
        time.sleep(0.005)
    return bool(condition())


def test_the_first_request_of_the_next_turn_carries_only_what_is_new(serve):
    server = serve()
    talk = Conversation(server, messages=1000)
    for _ in range(3):
        assert talk.turn().stop_reason == "stop"
    whole, second, third = server.requests
    assert len(server.connections) == server.handshakes == 1
    assert "previous_response_id" not in whole.body and len(whole.body["input"]) == 1000
    assert [request.body["previous_response_id"] for request in (second, third)] == ["resp_0", "resp_1"]
    assert second.size < whole.size / 10 and third.size < whole.size / 10


def _closed_by_server(server, _monkeypatch):
    server.cut(server.connections[0])
    assert server.connections[0].left.wait(5)
    assert _until(lambda: not ws._pool()._kept)


def _slept(_server, monkeypatch):
    awake = link.suspended_s
    monkeypatch.setattr(link, "suspended_s", lambda: awake() + 3600)


def _moved(_server, monkeypatch):
    kept, = ws._pool()._kept.values()
    kept.connection.link = link.Link("192.0.2.7", "198.51.100.1", None, link.suspended_s())
    monkeypatch.setattr(link, "own_address", lambda _peer: "203.0.113.9")


def _signed_out(server, _monkeypatch):
    store = get_store()
    other = Credential(provider_id="openai", kind="api_key", payload=CredentialData(kind="api_key", auth_value="x"))
    store.add_credential(other)
    assert server.connections[0].left.wait(5)


@pytest.mark.parametrize("happens", [_closed_by_server, _slept, _moved, _signed_out])
def test_a_socket_that_died_between_two_turns_costs_one_whole_request_and_no_retry(serve, monkeypatch, happens):
    server = serve()
    talk = Conversation(server, messages=50)
    talk.turn()
    happens(server, monkeypatch)
    talk.turn()
    assert "retry" not in talk.events
    assert [request.connection for request in server.requests] == [0, 1]
    assert "previous_response_id" not in server.requests[1].body
    assert server.connections[0].left.wait(5)


def test_a_dial_reads_no_certificates_on_the_provider_loop(serve, monkeypatch):
    """That takes 10 to 30 ms, in which it would serve no other stream."""
    read_on = []
    make = ssl.create_default_context
    monkeypatch.setattr(ssl, "create_default_context",
                        lambda *a, **k: (read_on.append(threading.current_thread().name), make(*a, **k))[1])
    Conversation(serve()).turn()
    assert read_on and "openprogram-provider-loop" not in read_on


def test_a_changed_token_opens_another_socket(serve):
    server = serve()
    talk = Conversation(server, messages=5)
    talk.turn()
    talk.key = "renewed"
    talk.turn()
    assert [request.connection for request in server.requests] == [0, 1]
    assert [request.headers["authorization"] for request in server.requests] == ["Bearer token", "Bearer renewed"]


def test_a_kept_socket_that_breaks_after_the_turn_was_written_is_the_retry_policys(serve):
    """The backend may have taken the turn, so the transport does not send it again by itself."""
    server = serve(lambda number, _body: tls.responses(number) if number != 1 else [tls.CUT])
    talk = Conversation(server, messages=5)
    talk.turn()
    assert talk.turn().stop_reason == "stop"
    assert talk.events.count("retry") == 1
    assert len(server.requests) == 3


def test_that_break_is_a_retryable_error(serve):
    server = serve(lambda number, _body: tls.responses(number) if not number else [tls.CUT])
    body = {"model": "m", "stream": True, "prompt_cache_key": "c", "input": [{"role": "user", "content": "hi"}]}

    async def turn():
        opened = await ws.open_turn(base_url=server.url, headers={"authorization": "Bearer t"}, body=body,
                                    receive_next=lambda connection: connection.recv())
        return [frame["type"] async for frame in opened.events(lambda connection: connection.recv())]

    assert asyncio.run(turn())[-1] == "response.completed"
    with pytest.raises(ProviderStreamError) as broke:
        asyncio.run(turn())
    assert broke.value.retryable
    time.sleep(0.05)
    assert len(server.requests) == 2


def test_a_stop_closes_this_turns_socket_within_250_ms_and_no_other(serve):
    def frames(number, _body):
        yield from tls.responses(number)[:3]
        if number == 0:
            yield tls.HOLD
            return
        assert release.wait(10)
        yield from tls.responses(number)[3:]

    release = threading.Event()

    def once() -> float:
        release.clear()
        server = serve(frames)
        stop = threading.Event()
        stopped, other = Conversation(server), Conversation(server, key="other")

        async def ask():
            stream = oc.stream_openai_codex_responses(
                stopped.model, Context(system_prompt="x", messages=stopped.messages),
                {"api_key": "token", "session_id": "c", "signal": stop,
                 "headers": {"originator": "test", "chatgpt-account-id": "acct"}})
            try:
                async for _ in stream:
                    pass
            except BaseException:  # how a stop is told is not the subject
                pass
            ended.append(time.monotonic())

        ended: list[float] = []
        first = threading.Thread(target=lambda: asyncio.run(ask()))
        first.start()
        assert server.streaming.wait(10)
        second = threading.Thread(target=other.turn)
        second.start()
        assert _until(lambda: len(server.requests) == 2)
        pressed = time.monotonic()
        stop.set()
        first.join(10)
        assert server.connections[0].left.wait(5)
        assert not server.connections[1].left.is_set()
        release.set()
        second.join(10)
        assert other.messages[-1].stop_reason == "stop"
        return max(ended[0], server.connections[0].left_at) - pressed

    # Load on the machine only adds to a time, so the shortest one is the program's.
    assert min(once() for _ in range(3)) < 0.25


def test_no_socket_is_left_when_the_connections_end(serve):
    server = serve()
    Conversation(server).turn()
    assert len(server.open) == 1
    provider_loop.shutdown()
    assert _until(lambda: not server.open)
