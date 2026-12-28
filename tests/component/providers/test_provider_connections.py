"""What a connection to a provider costs, and when one must not be used again.

Counted on a server that speaks TLS and the real wire formats
(``tests/support/tls_provider.py``): connections, handshakes, requests, and
when a client left.
"""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import contextlib
from dataclasses import replace
import random
import socket
import threading
import time

import httpx
import pytest

from openprogram import Runtime
from openprogram.host.security.url_policy import OwnerURLException
from openprogram.models.auth.store import AuthStore, get_store, set_store_for_testing
from openprogram.models.auth.types import AuthEvent, AuthEventType, Credential, CredentialData
from openprogram.models.providers.catalog.register import register_builtins
from openprogram.models.providers.catalog.sources import models_dev
from openprogram.models.providers.failures.errors import ExecInterrupt
from openprogram.models.providers.http_transport import connections, http_client, link, provider_loop
from openprogram.models.providers.http_transport.connections import connections as owner
from openprogram.models.providers.streaming.stream import stream_simple
from openprogram.models.providers.types import Context, Model, SimpleStreamOptions, UserMessage
from tests.support import tls_provider as tls

THREAD = "openprogram-provider-loop"


@pytest.fixture(scope="module")
def material(tmp_path_factory):
    return tls.certificate(tmp_path_factory.mktemp("certificate"))


@pytest.fixture
def serve(monkeypatch, tmp_path, material):
    register_builtins()
    tls.trust(monkeypatch, material[0])
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setattr(models_dev, "list_providers", lambda: [])  # it is fetched from the Internet
    set_store_for_testing(AuthStore(root=tmp_path / "profile"))
    http_client._shared.clear()
    provider_loop.shutdown()
    made: list[tls.TlsProvider] = []

    def make(answer=lambda _number, _body: tls.anthropic("ok"), **options) -> tls.TlsProvider:
        made.append(tls.TlsProvider(material, answer, **options))
        return made[-1]

    yield make
    provider_loop.shutdown()
    http_client._shared.clear()
    set_store_for_testing(None)
    for server in made:
        server.close()


def _model(url: str) -> Model:
    return Model(id="claude-sonnet-4-5", name="x", api="anthropic-messages", provider="anthropic", base_url=url,
                 input=["text"], max_tokens=1000, context_window=200_000)


def _client(server: tls.TlsProvider, url: str = "", *, make=http_client.get_shared_async_client, **options):
    consumer, origin = "provider.anthropic.sdk", url or server.url
    return make(*(["test"] if make is http_client.get_shared_async_client else []),
                consumer=consumer, configured_origin=origin,
                owner_exception=OwnerURLException(consumer=consumer, origin=origin), **options)


async def _request(server: tls.TlsProvider, key: str = "a", url: str = "", **options) -> str:
    response = await _client(server, url, **options).post((url or server.url) + "/v1/messages", json={},
                                                          headers={"authorization": f"Bearer {key}"})
    return response.text


def _ask(server: tls.TlsProvider, key: str = "a", **options) -> str:
    """One request from an event loop of its own, as a turn makes it."""
    return asyncio.run(_request(server, key, **options))


@pytest.fixture
def named(monkeypatch):
    """Requests go to a name; returns the threads that resolved it."""
    asked: list[str] = []

    def resolve(_host, _port):
        asked.append(threading.current_thread().name)
        with pytest.raises(RuntimeError):
            asyncio.get_running_loop()
        return ("127.0.0.1",)

    configured = http_client._configured_security
    monkeypatch.setattr(http_client, "_configured_security",
                        lambda *a, **k: replace(configured(*a, **k), resolver=resolve))
    return asked


def _named(server: tls.TlsProvider) -> str:
    return server.url.replace("127.0.0.1", tls.NAME)


def _until(condition, seconds: float = 5.0) -> bool:
    end = time.monotonic() + seconds
    while not condition() and time.monotonic() < end:
        time.sleep(0.005)
    return bool(condition())


def _counts(server: tls.TlsProvider) -> tuple[int, int, int]:
    return len(server.requests), len(server.connections), server.handshakes


# -- how many are opened ----------------------------------------------------------

def test_a_program_of_ten_calls_opens_one_connection(serve):
    server = serve()
    with Runtime(model="default", max_retries=1) as runtime:
        runtime.api_model = _model(server.url)
        runtime.model, runtime.provider_id = "anthropic:claude-sonnet-4-5", "anthropic"
        assert [runtime.exec(content=f"call {n}", tools=[]) for n in range(10)] == ["ok"] * 10
    assert _counts(server) == (10, 1, 1)


def test_three_turns_one_of_them_with_ten_tool_steps_use_one_connection(serve, monkeypatch, tmp_path, request):
    from openprogram.programs._host.runtime import function, unregister
    from openprogram.runtime.agent.turns.request import TurnRequest
    from openprogram.runtime.context.session_database import SessionDB
    from openprogram.runtime.conversation import turn_runtime
    from openprogram.runtime.permissions.authority import local_owner_authority

    @function(name="provider_connection_clock", description="time", toolset=["provider_connection_test"])
    def provider_connection_clock() -> str:
        ticks.append(1)
        return f"tick {len(ticks)}"

    request.addfinalizer(lambda: unregister("provider_connection_clock"))
    ticks: list[int] = []
    database = SessionDB(tmp_path / "sessions")
    request.addfinalizer(database.close)
    for name in ("openprogram.runtime.context.session_database.default_db",
                 "openprogram.state.store.session.session_store.default_store",
                 "openprogram.state.store.default_store"):
        monkeypatch.setattr(name, lambda: database)
    server = serve(lambda number, _body: tls.anthropic("ok", tool="provider_connection_clock" if number < 10 else ""))
    monkeypatch.setattr(turn_runtime, "_resolve_model", lambda *_: _model(server.url))
    monkeypatch.setattr(turn_runtime, "_load_agent_profile", lambda agent: {
        "id": agent, "system_prompt": "x", "tools": ["provider_connection_clock"]})
    database.create_session("s", "main", title="t")
    for _ in range(3):
        result = turn_runtime.process_user_turn(
            TurnRequest(session_id="s", user_text="go", agent_id="main", source="web", permission_mode="bypass",
                        **local_owner_authority()), on_event=lambda _event: None)
        assert not result.failed, result.error
    assert len(ticks) == 10
    assert _counts(server) == (13, 1, 1)


def test_a_request_the_gateway_passes_on_uses_the_connection_of_the_adapters(serve, monkeypatch):
    from openprogram.host.security import safe_http
    from openprogram.models.gateway import native

    configured = safe_http._configured_security
    monkeypatch.setattr(safe_http, "_configured_security", lambda consumer, origin, _exception, **options: configured(
        consumer, origin, OwnerURLException(consumer=consumer, origin=origin), **options))

    async def passed_on():
        async with native._client(server.url) as client:
            return await client.post(server.url + "/v1/messages", json={}, headers={"authorization": "Bearer a"})

    server = serve()
    _ask(server)
    for _ in range(2):
        assert "message_stop" in asyncio.run(passed_on()).text
    assert _counts(server) == (3, 1, 1)


def test_requests_at_the_same_time_open_one_each_and_at_most_eight_stay(serve):
    gate = threading.Barrier(12)

    def answer(number, _body):
        if number < 12:
            gate.wait(10)
        return tls.anthropic("ok")

    server = serve(answer)

    async def all_at_once():
        await asyncio.gather(*(_request(server) for _ in range(12)))

    asyncio.run(all_at_once())
    assert len(server.connections) == 12
    assert _until(lambda: len(server.open) == connections.IDLE_PER_HOST)
    _ask(server)
    assert len(server.connections) == 12


def test_a_host_gets_so_many_requests_at_a_time_and_the_next_waits(serve, monkeypatch):
    monkeypatch.setattr(connections, "MAX_CONNECTIONS_PER_HOST", 2)
    release = threading.Event()

    def answer(_number, _body):
        release.wait(10)
        return tls.anthropic("ok")

    server = serve(answer)

    async def five():
        # Different accounts: the limit is the host's.
        asked = [asyncio.create_task(_request(server, key)) for key in "abcde"]
        await asyncio.to_thread(_until, lambda: len(server.requests) == 2)
        await asyncio.sleep(0.1)
        assert len(server.requests) == 2
        with pytest.raises(httpx.PoolTimeout):
            await _request(server, "f", timeout=httpx.Timeout(10, pool=0.05))
        release.set()
        return await asyncio.gather(*asked)

    assert len(asyncio.run(five())) == 5
    assert len(server.requests) == 5


# -- when a kept one is not used -----------------------------------------------------

def test_one_the_server_closed_is_not_written_to(serve):
    server = serve(idle_close_s=0.05)
    _ask(server)
    assert server.connections[0].left.wait(5)
    _ask(server)
    assert _counts(server) == (2, 2, 2)


def test_the_time_the_server_keeps_one_is_respected(serve):
    """``Keep-Alive: timeout``: written to at that moment, the request would meet the close."""
    server = serve(headers={"keep-alive": "timeout=1, max=100"})
    _ask(server)
    assert server.connections[0].left.wait(5)  # by this end: the server would wait for ever
    _ask(server)
    assert len(server.connections) == 2


def test_an_unused_one_is_closed_after_the_idle_time_with_nobody_asking(serve, monkeypatch):
    monkeypatch.setattr(connections, "IDLE_S", 0.1)
    server = serve()
    _ask(server)
    assert server.connections[0].left.wait(5)
    assert not owner()._places
    assert not owner()._slots


def test_origin_limit_stays_only_for_the_server_with_a_reusable_connection(serve):
    kept = serve()
    _ask(kept)
    limit, = owner()._slots.values()
    for _ in range(3):
        server = serve(headers={"Connection": "close"})
        assert "message_stop" in _ask(server)
        assert server.connections[0].left.wait(5)
    assert list(owner()._slots.values()) == [limit]


def test_one_given_up_after_it_was_chosen_costs_the_request_nothing(serve, monkeypatch):
    """Between the choice and the first byte lie loop passes in which its idle time can end."""
    server = serve()
    _ask(server)
    write = connections._Stream.write

    async def writes(self, *args, **options):
        if self.unused_since is not None:
            owner()._close([self])
        await write(self, *args, **options)

    monkeypatch.setattr(connections._Stream, "write", writes)
    assert "message_stop" in _ask(server)
    assert _counts(server) == (2, 2, 2)


def test_none_opened_before_the_computer_slept_is_used(serve, monkeypatch):
    server = serve()
    _ask(server)
    monkeypatch.setattr(connections, "_CHECKED_S", -1)  # each time, also within one step of the clock
    awake = link.suspended_s
    monkeypatch.setattr(link, "suspended_s", lambda: awake() + 3600)
    _ask(server)
    _ask(server)
    assert _counts(server) == (3, 2, 2)
    assert server.connections[0].left.wait(5)


def test_none_opened_on_another_network_is_used(serve, monkeypatch):
    server = serve()
    _ask(server)
    place, = owner()._places.values()
    stream, = place.streams
    # On this computer itself no address changes, so the server is made a distant one.
    stream.link = link.Link("192.0.2.7", "198.51.100.1", None, stream.link.suspended)
    monkeypatch.setattr(connections, "_CHECKED_S", -1)  # each time, also within one step of the clock
    monkeypatch.setattr(link, "own_address", lambda _peer: "198.51.100.1")
    _ask(server)
    assert len(server.connections) == 1
    stream.link = link.Link("192.0.2.7", "198.51.100.1", None, stream.link.suspended)
    monkeypatch.setattr(link, "own_address", lambda _peer: "203.0.113.9")
    _ask(server)
    assert len(server.connections) == 2


class Tunnels:
    """An HTTP proxy whose every tunnel leads to ``server``."""

    def __init__(self, server: tls.TlsProvider) -> None:
        self.asked: list[str] = []
        self._to = ("127.0.0.1", int(server.url.rpartition(":")[2]))
        self._listener = socket.create_server(("127.0.0.1", 0))
        self.url = f"http://127.0.0.1:{self._listener.getsockname()[1]}"
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        while True:
            try:
                near, _ = self._listener.accept()
            except OSError:
                return
            self.asked.append(near.recv(4096).split(b" ")[1].decode())
            far = socket.create_connection(self._to)
            near.sendall(b"HTTP/1.1 200 OK\r\n\r\n")
            for one, other in ((near, far), (far, near)):
                threading.Thread(target=self._pass_on, args=(one, other), daemon=True).start()

    @staticmethod
    def _pass_on(one: socket.socket, other: socket.socket) -> None:
        with contextlib.suppress(OSError):
            while data := one.recv(65536):
                other.sendall(data)
        with contextlib.suppress(OSError):
            other.shutdown(socket.SHUT_RDWR)

    def close(self) -> None:
        self._listener.close()


def test_a_changed_proxy_is_used_by_the_next_request_and_the_earlier_connection_closed(serve, monkeypatch):
    # An address outside: nothing but the proxies leads to the server.
    configured = http_client._configured_security
    monkeypatch.setattr(http_client, "_configured_security", lambda *a, **k: replace(
        configured(*a, **k), resolver=lambda host, _port: ("127.0.0.1" if host == "127.0.0.1" else "192.0.2.7",)))
    for name in ("NO_PROXY", "no_proxy", "https_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    server = serve()
    first, second = Tunnels(server), Tunnels(server)
    monkeypatch.setenv("HTTPS_PROXY", first.url)
    for _ in range(2):
        _ask(server, url=f"https://{tls.PROXIED}")
    assert _counts(server) == (2, 1, 1)
    monkeypatch.setenv("HTTPS_PROXY", second.url)
    for _ in range(2):
        _ask(server, url=f"https://{tls.PROXIED}")
    assert _counts(server) == (4, 2, 2)
    assert first.asked == second.asked == [f"{tls.PROXIED}:443"]
    assert server.connections[0].left.wait(5)
    first.close()
    second.close()


def test_a_changed_credential_has_a_connection_of_its_own(serve):
    server = serve()
    for key in ("old", "new", "new", "old"):
        _ask(server, key)
    assert [request.connection for request in server.requests] == [0, 1, 1, 0]


def _key(secret: str) -> Credential:
    return Credential(provider_id="anthropic", kind="api_key", payload=CredentialData(kind="api_key", auth_value=secret))


@pytest.mark.parametrize("change", ["removed", "renewed"])
def test_the_connection_of_a_credential_that_is_gone_is_closed(serve, change):
    server = serve()
    store = get_store()
    row, other = _key("old"), _key("other")
    store.add_credential(row)
    store.add_credential(other)
    _ask(server, "old")
    _ask(server, "other")
    assert len(server.open) == 2
    if change == "removed":
        store.remove_credential("anthropic", row.id)
    else:
        store.update("anthropic", row.id, lambda kept: setattr(kept.payload, "auth_value", "renewed"))
        store.emit(AuthEvent(type=AuthEventType.REFRESH_SUCCEEDED, provider_id="anthropic"))
    assert server.connections[0].left.wait(5)
    time.sleep(0.05)
    assert not server.connections[1].left.is_set()


def test_a_reply_under_way_outlives_the_removal_of_its_credential(serve):
    release = threading.Event()

    def answer(_number, _body):
        yield tls.anthropic("ok")[0]
        server.streaming.set()
        release.wait(10)
        yield from tls.anthropic("ok")[1:]

    server = serve(answer)
    row = _key("old")
    get_store().add_credential(row)
    with ThreadPoolExecutor(1) as pool:
        reply = pool.submit(_ask, server, "old")
        assert server.streaming.wait(5)
        get_store().remove_credential("anthropic", row.id)
        assert _until(lambda: not owner()._places)
        release.set()
        assert "message_stop" in reply.result(10)
    assert server.connections[0].left.wait(5)


def test_origin_limit_covers_the_request_and_its_waiter_after_credential_removal(serve, monkeypatch):
    monkeypatch.setattr(connections, "MAX_CONNECTIONS_PER_HOST", 1)
    release = [threading.Event(), threading.Event()]

    def answer(number, _body):
        if number < len(release):
            release[number].wait(10)
        return tls.anthropic("ok")

    server = serve(answer)
    row = _key("old")
    get_store().add_credential(row)
    with ThreadPoolExecutor(2) as pool:
        try:
            first = pool.submit(_ask, server, "old")
            assert _until(lambda: len(server.requests) == 1)
            place, = owner()._places.values()
            second = pool.submit(_ask, server, "old")
            assert _until(lambda: len(place.running) == 2)
            get_store().remove_credential("anthropic", row.id)
            assert _until(lambda: not owner()._places)
            for i, reply in enumerate((first, second)):
                assert _until(lambda: len(server.requests) == i + 1)
                with pytest.raises(httpx.PoolTimeout):
                    _ask(server, "new", timeout=httpx.Timeout(2, pool=0.05))
                release[i].set()
                assert "message_stop" in reply.result(5)
        finally:
            for event in release:
                event.set()
    assert len(server.requests) == 2
    assert not owner()._slots


def test_the_connection_a_request_counted_on_can_go_before_it_starts(serve, monkeypatch):
    """Its idle time ends between the look for one and the request."""
    server = serve()
    _ask(server)
    known = connections.Connections.known

    def then_gone(self, *args):
        answers = known(self, *args)
        assert answers is not None
        gone = threading.Event()
        self.loop.soon(lambda: ([self._retire(key) for key in tuple(self._places)], gone.set()))
        assert gone.wait(5)
        return answers

    monkeypatch.setattr(connections.Connections, "known", then_gone)
    assert "message_stop" in _ask(server)
    assert _counts(server) == (2, 2, 2)


def test_a_route_that_cannot_be_built_is_the_callers_error(serve, monkeypatch):
    """Not a request that waits for ever."""
    def cannot(*_):
        raise RuntimeError("no such proxy")

    monkeypatch.setattr(connections, "_Backend", cannot)
    with pytest.raises(RuntimeError, match="no such proxy"):
        asyncio.run(asyncio.wait_for(_request(serve()), 10))


def test_a_connection_carries_one_request_at_a_time_where_http2_is_installed(serve, monkeypatch):
    from openprogram.host.security import safe_http

    monkeypatch.setattr(safe_http, "_HTTP2_AVAILABLE", True)
    server = serve()
    server._context.set_alpn_protocols(["h2", "http/1.1"])
    assert "message_stop" in _ask(server)


# -- never sent twice, never in another's way ----------------------------------------

@pytest.mark.parametrize("kept", [False, True])
def test_a_request_the_server_dropped_is_not_sent_again(serve, kept):
    """It may have been taken: whether to repeat it is the retry policy's decision."""
    server = serve(lambda number, _body: tls.anthropic("ok") if number < kept else [tls.CUT])
    if kept:
        _ask(server)
    with pytest.raises(httpx.HTTPError):
        _ask(server)
    time.sleep(0.05)
    assert _counts(server) == (1 + kept, 1, 1)


def test_a_retry_can_ask_for_a_new_connection(serve):
    server = serve()
    _ask(server)
    _ask(server, make=http_client.build_async_client, new_connections=True)
    _ask(server)
    assert [request.connection for request in server.requests] == [0, 1, 1]


def test_a_stop_ends_one_request_within_250_ms_and_no_other(serve):
    release = threading.Event()

    def answer(number, _body):
        yield tls.anthropic("ok")[0]
        if number == 0:
            yield tls.HOLD
        release.wait(10)
        yield from tls.anthropic("ok")[1:]

    server = serve(answer)

    async def read(stopped):
        kinds = []
        try:
            async for event in stream_simple(
                    _model(server.url), Context(messages=[UserMessage(content="hi", timestamp=0)]),
                    SimpleStreamOptions(api_key="k", signal=stopped)):
                kinds.append(event.type)
        except ExecInterrupt:
            kinds.append("stopped")
        return kinds[-1], time.monotonic()

    async def both():
        stop = threading.Event()
        first = asyncio.create_task(read(stop))
        await asyncio.to_thread(_until, server.streaming.is_set)
        second = asyncio.create_task(read(threading.Event()))
        await asyncio.to_thread(_until, lambda: len(server.requests) == 2)
        pressed = time.monotonic()
        stop.set()
        kind, ended = await first
        assert kind == "stopped"
        assert await asyncio.to_thread(server.connections[0].left.wait, 5)
        release.set()
        assert (await second)[0] == "done"
        return max(ended, server.connections[0].left_at) - pressed

    def once() -> float:
        nonlocal server
        release.clear()
        server = serve(answer)
        return asyncio.run(both())

    # Load on the machine only adds to a time, so the shortest one is the program's.
    assert min(once() for _ in range(3)) < 0.25


def test_requests_given_up_at_any_moment_leave_nothing_open(serve):
    """During the TCP connect, the TLS handshake, the request, the reply or the
    return of the connection. The other requests get their own replies."""
    def answer(_number, body):
        for part in range(20):
            yield f"{body['id']}:{part};".encode()
            if part % 5 == 0:
                yield 0.002

    server = serve(answer)
    moments = random.Random(1)

    async def one(number: int, leave_after: float | None) -> None:
        async def read() -> str:
            async with _client(server).stream("POST", server.url + "/v1/messages", json={"id": number},
                                              headers={"authorization": f"Bearer {number % 3}"}) as response:
                return (await response.aread()).decode()

        reading = asyncio.create_task(read())
        if leave_after is not None:
            await asyncio.sleep(leave_after)
            reading.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            assert await reading == "".join(f"{number}:{part};" for part in range(20))

    def turn(numbers: range) -> None:
        async def together() -> None:
            await asyncio.gather(*(one(number, moments.random() * 0.03 if moments.random() < 0.4 else None)
                                   for number in numbers))

        asyncio.run(together())

    with ThreadPoolExecutor(12) as pool:
        list(pool.map(turn, [range(start, start + 6) for start in range(0, 600, 6)], timeout=50))
    assert _until(lambda: not owner().loop._tasks)
    assert _until(lambda: len(server.open) <= connections.IDLE_PER_HOST), "a connection nobody uses is open"
    assert not any(place.running or place.pool._requests for place in owner()._places.values())
    assert {slots._value for slots in owner()._slots.values()} == {connections.MAX_CONNECTIONS_PER_HOST}


def test_a_reader_that_does_not_read_holds_up_its_own_reply_only(serve):
    """Its loop may run a tool. The server is slowed down instead of filling the memory."""
    piece, sent = b"x" * (64 << 10), []

    def answer(number, _body):
        if number:
            yield from tls.anthropic("ok")
            return
        for _ in range(128):
            yield piece
            sent.append(len(piece))

    server = serve(answer)

    async def slow():
        async with _client(server).stream("POST", server.url + "/v1/messages", json={},
                                          headers={"authorization": "Bearer a"}) as response:
            body = response.aiter_raw()
            got = len(await anext(body))
            began = time.monotonic()
            while time.monotonic() - began < 0.5:  # this loop serves nothing
                if len(server.requests) < 2:
                    others.append(pool.submit(_ask, server))
                    while not others[0].done():
                        time.sleep(0.005)
            ahead = sum(sent)
            async for chunk in body:
                got += len(chunk)
        return ahead, got

    others: list = []
    with ThreadPoolExecutor(1) as pool:
        ahead, got = asyncio.run(slow())
        assert "message_stop" in others[0].result(5)
    assert got == 128 * len(piece)
    # What is read ahead and what the two sockets hold.
    assert ahead < got / 2


# -- the provider loop does input and output, in few passes ----------------------------

@pytest.fixture
def passes(monkeypatch):
    """Event loop passes, by thread."""
    counted: dict[str, int] = {}
    once = asyncio.BaseEventLoop._run_once

    def counting(self):
        name = threading.current_thread().name
        counted[name] = counted.get(name, 0) + 1
        once(self)

    monkeypatch.setattr(asyncio.BaseEventLoop, "_run_once", counting)
    return counted


@pytest.mark.parametrize("together,own,caller", [(1, 2.2, 3.4), (10, 0.4, 0.5)])
def test_loop_passes_for_a_streamed_event(serve, passes, together, own, caller):
    deltas = 600
    parts = tls.anthropic(*[f"w{n} " for n in range(deltas)])

    def answer(_number, _body):
        yield parts[0] + parts[1]
        for start in range(2, len(parts), together):
            yield b"".join(parts[start:start + together])
            yield 0.002

    server = serve(answer)

    async def read():
        return [event.type async for event in stream_simple(
            _model(server.url), Context(messages=[UserMessage(content="hi", timestamp=0)]),
            SimpleStreamOptions(api_key="k", signal=threading.Event()))].count("text_delta")

    passes.clear()
    assert asyncio.run(read()) == deltas
    assert passes[THREAD] / deltas < own
    assert sum(count for name, count in passes.items() if name != THREAD) / deltas < caller


def test_a_name_is_resolved_off_every_loop_and_only_for_a_new_connection(serve, named):
    server = serve()
    for _ in range(3):
        _ask(server, url=_named(server))
    assert len(named) == 1 and THREAD not in named
    place, = owner()._places.values()
    place.resolved -= connections.FRESH_S
    server.cut(server.connections[0])
    assert server.connections[0].left.wait(5)
    _ask(server, url=_named(server))
    assert len(named) == 2
    assert _counts(server) == (4, 2, 2)


def test_nothing_is_left_when_the_process_ends_its_connections(serve):
    server = serve()
    for key in "abc":
        _ask(server, key)
    assert len(server.open) == 3
    active = owner()
    provider_loop.shutdown()
    assert not active._slots
    assert _until(lambda: not server.open)
    assert THREAD not in {thread.name for thread in threading.enumerate()}


def test_data_that_is_not_acknowledged_ends_a_connection(serve):
    """Without it a request on a dead connection waits for the read timeout of ten minutes."""
    options = link.socket_options()
    assert options[-1][0] == socket.IPPROTO_TCP and options[-1][2] in (20, 20_000)
    with socket.socket() as probe:
        for option in options:
            probe.setsockopt(*option)
