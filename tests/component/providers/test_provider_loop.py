"""The model requests of a Program share the process's connections.

``Runtime.exec`` is synchronous: each call runs its agent loop on an event loop
of its own. The connections belong to the process's provider loop
(``http_transport/provider_loop.py``), so a Program's calls find the one of the
previous call open, and a stop, the usage record and the end of the process are
what they were with a connection per call. The rules of the connections
themselves are in ``test_provider_connections.py``.
"""
from __future__ import annotations

import asyncio
import contextvars
import gc
import os
import socket
import subprocess
import sys
import textwrap
import threading
import time
from dataclasses import replace

import pytest

from openprogram import Cancelled, Runtime, cancel_scope
from openprogram.host.security.url_policy import OwnerURLException
from openprogram.models.auth.store import AuthStore, set_store_for_testing
from openprogram.models.providers.catalog.register import register_builtins
from openprogram.models.providers.http_transport import connections, http_client, provider_loop
from openprogram.models.providers.types import Model
from openprogram.models.usage import usage_scope
from openprogram.runtime.agent.runtime import _run_async
from tests.component.providers import _sse_server as wire
from tests.support import request_wire

REPLY = wire.anthropic_start() + wire.anthropic_text("ok") + wire.anthropic_stop()


class Provider:
    """An HTTP/1.1 endpoint with keep-alive that counts connections and notes when a client leaves."""

    def __init__(self, reply: bytes = REPLY, *, hold: bool = False, kind: str = "text/event-stream",
                 left_open: bool = False) -> None:
        self.connections = 0
        self.requests = 0
        self.streaming = threading.Event()
        self.left = threading.Event()
        self.left_at = 0.0
        self._reply, self._hold, self._kind, self._left_open = reply, hold, kind, left_open
        self._listener = socket.create_server(("127.0.0.1", 0))
        self._open: list[socket.socket] = []
        threading.Thread(target=self._accept, daemon=True).start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._listener.getsockname()[1]}"

    def _accept(self) -> None:
        while True:
            try:
                connection, _ = self._listener.accept()
            except OSError:
                return
            self.connections += 1
            self._open.append(connection)
            threading.Thread(target=self._serve, args=(connection,), daemon=True).start()

    def _serve(self, connection: socket.socket) -> None:
        with connection, connection.makefile("rb") as read:
            try:
                while self._take(read):
                    self.requests += 1
                    head = f"HTTP/1.1 200 OK\r\ncontent-type: {self._kind}\r\ntransfer-encoding: chunked\r\n\r\n".encode()
                    connection.sendall(head + b"%x\r\n" % len(self._reply) + self._reply + b"\r\n")
                    if self._hold:  # the reply goes on: only the client can end it
                        self.streaming.set()
                        read.read(1)
                        break
                    if not self._left_open:
                        # On its own, as after the last flush of a server.
                        time.sleep(0.01)
                        connection.sendall(b"0\r\n\r\n")
            except OSError:
                pass
            self.left_at = time.monotonic()
            self.left.set()

    @staticmethod
    def _take(read) -> bool:
        length = 0
        if not read.readline():
            return False
        while (line := read.readline().strip()):
            if line.lower().startswith(b"content-length:"):
                length = int(line.split(b":")[1])
        read.read(length)
        return True

    def close(self) -> None:
        self._listener.close()
        for connection in self._open:
            with_shutdown(connection)


def with_shutdown(connection: socket.socket) -> None:
    try:
        connection.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass


@pytest.fixture
def provider(monkeypatch, tmp_path):
    register_builtins()
    for name in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "AZURE_OPENAI_API_KEY", "GEMINI_API_KEY",
                 "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"):
        monkeypatch.setenv(name, "test-key")
    # Keys in the environment are read once per profile, so each test has its own.
    set_store_for_testing(AuthStore(root=tmp_path / "profile"))
    provider_loop.shutdown()
    made: list[Provider] = []

    def make(*args, **options) -> Provider:
        made.append(Provider(*args, **options))
        return made[-1]

    yield make
    provider_loop.shutdown()
    set_store_for_testing(None)
    for server in made:
        server.close()


def _runtime(server: Provider) -> Runtime:
    runtime = Runtime(model="default", max_retries=1)
    runtime.api_model = Model(id="claude-sonnet-4-5", name="x", api="anthropic-messages", provider="anthropic",
                              base_url=server.url, input=["text"], max_tokens=1000, context_window=200_000)
    runtime.model, runtime.provider_id = "anthropic:claude-sonnet-4-5", "anthropic"
    return runtime


#: Wire API -> the path its adapter expects behind the origin.
_BASE_PATH = {"openai-completions": "/v1", "openai-responses": "/v1", "azure-openai-responses": "/openai/v1",
              "google-generative-ai": "/v1beta"}


def _runtime_of(monkeypatch, api: str, server: Provider) -> Runtime:
    monkeypatch.setenv("AWS_ENDPOINT_URL", server.url)
    monkeypatch.setenv("OPENPROGRAM_OPENAI_RESPONSES_WS", "0")
    runtime = Runtime(model="default", max_retries=1)
    runtime.api_model = request_wire.api_model(api, base_url=server.url + _BASE_PATH.get(api, ""))
    runtime.provider_id = runtime.api_model.provider
    runtime.model = f"{runtime.provider_id}:{runtime.api_model.id}"
    return runtime


def _ask(runtime: Runtime, text: str = "hi", **options) -> str:
    return runtime.exec(content=text, tools=[], **options)


def test_ten_calls_of_a_program_open_one_connection(provider):
    server = provider()
    with _runtime(server) as runtime:
        assert [_ask(runtime, f"call {n}") for n in range(10)] == ["ok"] * 10
        # An async caller's calls, made from inside its loop, take the same one.
        async def from_a_running_loop():
            return _ask(runtime)
        assert asyncio.run(from_a_running_loop()) == "ok"
    assert (server.requests, server.connections) == (11, 1)


@pytest.mark.parametrize("api", request_wire.APIS)
def test_every_adapter_gives_its_connection_back(provider, monkeypatch, api):
    """HTTP/1.1 loses a connection whose reply was not read to its last byte."""
    kind, reply = request_wire._replies()[api]
    server = provider(reply, kind=kind)
    with _runtime_of(monkeypatch, api, server) as runtime:
        assert [_ask(runtime, f"call {n}") for n in range(4)] == ["ok"] * 4
    assert (server.requests, server.connections) == (4, 1)


def _chat(*, usage: bool, done: bool) -> bytes:
    choice = {"index": 0, "delta": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}
    counts = {"usage": {"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7}} if usage else {}
    chunk = {"id": "c", "object": "chat.completion.chunk", "created": 0, "model": "m", "choices": [choice], **counts}
    return wire.data(chunk) + (b"data: [DONE]\n\n" if done else b"")


@pytest.mark.parametrize("reply,left_open,connections", [
    (_chat(usage=False, done=True), False, 1),  # the SDK stops reading at [DONE]
    (_chat(usage=True, done=False), False, 1),  # the adapter stops at the usage
    (_chat(usage=True, done=True), True, 3),    # a server that never ends its body
], ids=["no-usage", "no-done", "left-open"])
def test_chat_completions_connection_after_each_kind_of_end(provider, monkeypatch, reply, left_open, connections):
    server = provider(reply, left_open=left_open)
    with _runtime_of(monkeypatch, "openai-completions", server) as runtime:
        assert [_ask(runtime, f"call {n}") for n in range(3)] == ["ok"] * 3
    assert (server.requests, server.connections) == (3, connections)


def test_a_changed_network_setting_does_not_cut_a_reply_in_progress(provider, monkeypatch):
    """The connection of the earlier setting ends with the reply on it."""
    server = provider(wire.anthropic_start(), hold=True)

    async def read():
        def client():
            return http_client.get_shared_async_client(
                "t", consumer="provider.anthropic.sdk", configured_origin=server.url,
                owner_exception=OwnerURLException(consumer="provider.anthropic.sdk", origin=server.url))

        first = client()
        async with first.stream("POST", server.url + "/v1/messages", content=b"") as response:
            settings = http_client._configured_security
            monkeypatch.setattr(http_client, "_configured_security",
                                lambda *a, **k: replace(settings(*a, **k), socket_options=()))
            second = client()
            assert second is not first
            async with second.stream("POST", server.url + "/v1/messages", content=b""):
                assert server.connections == 2
                assert not server.left.is_set() and not response.is_closed
                assert await anext(response.aiter_bytes())
        assert await asyncio.to_thread(server.left.wait, 5)

    asyncio.run(read())


def _requests_open() -> int:
    return sum(len(place.running) for place in connections.connections()._places.values())


def _settled() -> bool:
    end = time.monotonic() + 5
    while _requests_open() and time.monotonic() < end:
        gc.collect()  # an abandoned response is part of a cycle
        time.sleep(0.02)
    return not _requests_open()


def _stop_during_a_reply(server: Provider) -> float:
    """Seconds from a stop to the end of both the call and its connection."""
    stop, stopped_at = threading.Event(), []

    def press() -> None:
        if server.streaming.wait(20):
            time.sleep(0.1)
            stopped_at.append(time.monotonic())
            stop.set()

    threading.Thread(target=press, daemon=True).start()
    with _runtime(server) as runtime, cancel_scope(stop), pytest.raises(Cancelled):
        _ask(runtime)
    returned = time.monotonic()
    assert server.left.wait(5)
    assert _settled()
    return max(returned, server.left_at) - stopped_at[0]


def test_a_stop_ends_the_request_and_its_connection(provider):
    script = wire.anthropic_start() + wire.anthropic_text("The ans", stop=False)
    # Load on the machine only adds to a time, so the shortest one is the program's.
    took = min(_stop_during_a_reply(provider(script, hold=True)) for _ in range(3))
    assert took < 0.25


def test_a_call_that_runs_out_of_time_leaves_no_request_behind(provider):
    server = provider(wire.anthropic_start(), hold=True)
    with _runtime(server) as runtime, pytest.raises(Exception, match="(?i)deadline|time"):
        _ask(runtime, timeout_s=3)
    assert server.left.wait(5)


def test_calls_at_the_same_time_are_recorded_for_their_own_execution(provider, monkeypatch):
    from openprogram.models.usage import recorder

    server = provider()
    recorded, on_loop = [], set()
    monkeypatch.setattr(recorder.default_ledger, "append",
                        lambda event: recorded.append((event.agent_id, event.call_label, event.prefix_hash)))
    from openprogram.models.providers.recording import capture

    def observe(_request) -> None:
        from openprogram.models.usage.context import current_usage_context

        context = current_usage_context()
        on_loop.add((threading.current_thread().name, context.agent_id, context.call_label))

    def call(name: str) -> None:
        with usage_scope(agent_id=f"agent-{name}", call_label=f"label-{name}"):
            for _ in range(5):
                _ask(runtime, f"of {name}")

    with _runtime(server) as runtime, capture.observing(observe):
        threads = [threading.Thread(target=contextvars.copy_context().run, args=(call, name)) for name in "ab"]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)
    # The adapter ran on its caller's loop, with the context of the call it served.
    assert {(agent, label) for _, agent, label in on_loop} == {(f"agent-{name}", f"label-{name}") for name in "ab"}
    assert "openprogram-provider-loop" not in {thread for thread, *_ in on_loop}
    assert sorted((agent, label) for agent, label, _ in recorded) == sorted(
        [(f"agent-{name}", f"label-{name}") for name in "ab"] * 5)
    assert all(prefix for *_, prefix in recorded), "the request the adapter sent reached the caller's record"


def test_connections_close_after_an_idle_time(provider, monkeypatch):
    monkeypatch.setattr(connections, "IDLE_S", 0.2)
    server = provider()
    with _runtime(server) as runtime:
        assert _ask(runtime) == "ok"
        assert server.left.wait(5)
        assert _ask(runtime) == "ok"
    assert server.connections == 2


def test_nothing_is_left_when_the_loop_ends(provider):
    server = provider()
    with _runtime(server) as runtime:
        _ask(runtime)
        owner = provider_loop.provider_loop()
        assert connections.connections()._places
        provider_loop.shutdown()
        assert not owner.thread.is_alive() and owner.loop.is_closed()
        assert server.left.wait(5)
        assert _ask(runtime) == "ok"  # another loop starts with the next call


def test_a_process_ends_with_a_stream_still_open(provider, tmp_path):
    """The thread does not hold up the exit, and says nothing on the way."""
    server = provider(wire.anthropic_start() + wire.anthropic_text("The ans", stop=False), hold=True)
    script = textwrap.dedent(f"""
        import asyncio, threading
        from openprogram.models.providers.catalog.register import register_builtins
        from openprogram.models.providers.streaming.stream import stream_simple
        from openprogram.models.providers.types import Context, Model, SimpleStreamOptions, UserMessage
        register_builtins()
        model = Model(id="claude-sonnet-4-5", name="x", api="anthropic-messages", provider="anthropic",
                      base_url={server.url!r}, input=["text"], max_tokens=1000, context_window=200000)
        reading = threading.Event()

        async def read():
            async for event in stream_simple(model, Context(messages=[UserMessage(content="hi", timestamp=0)]),
                                             SimpleStreamOptions(api_key="k")):
                if event.type == "text_delta":
                    reading.set()

        threading.Thread(target=lambda: asyncio.run(read()), daemon=True).start()
        assert reading.wait(20)
        print("ending", flush=True)
    """)
    done = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=60,
                          env={**os.environ, "HOME": str(tmp_path)}, cwd=os.getcwd())
    assert (done.returncode, done.stdout.strip()) == (0, "ending"), done.stderr
    assert done.stderr == ""
    assert server.left.wait(5)


def test_a_model_call_inside_an_adapter_gets_its_answer(provider):
    """A Program's own adapter may block its loop on another model call, and that one on a third."""
    server = provider()

    def nested(depth: int) -> str:
        if not depth:
            return _ask(runtime)

        async def adapter():
            yield nested(depth - 1)

        async def read():
            return [answer async for answer in adapter()]

        return _run_async(read())[0]

    with _runtime(server) as runtime:
        assert nested(2) == "ok"


def test_a_reply_nobody_reads_on_is_closed(provider):
    """Its caller's loop has ended without closing it."""
    server = provider(wire.anthropic_start(), hold=True)

    async def read():
        client = http_client.get_shared_async_client(
            "t", consumer="provider.anthropic.sdk", configured_origin=server.url,
            owner_exception=OwnerURLException(consumer="provider.anthropic.sdk", origin=server.url))
        response = await client.send(client.build_request("POST", server.url + "/v1/messages", content=b""), stream=True)
        assert _requests_open() == 1
        return response.status_code

    loop = asyncio.new_event_loop()
    assert loop.run_until_complete(read()) == 200
    loop.close()
    assert _settled() and server.left.wait(5)


@pytest.mark.parametrize("cancels", [1, 2])
def test_a_cancelled_read_ends_its_connection(provider, cancels):
    """Also when the caller does not wait for it, as a loop that is ending does not."""
    server = provider(wire.anthropic_start(), hold=True)

    async def read():
        client = http_client.get_shared_async_client(
            "t", consumer="provider.anthropic.sdk", configured_origin=server.url,
            owner_exception=OwnerURLException(consumer="provider.anthropic.sdk", origin=server.url))

        async def reading():
            async with client.stream("POST", server.url + "/v1/messages", content=b"") as response:
                async for _ in response.aiter_bytes():
                    got.set()

        got = asyncio.Event()
        task = asyncio.ensure_future(reading())
        await asyncio.wait_for(got.wait(), 5)
        for _ in range(cancels):
            task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(read())
    assert server.left.wait(5) and _settled()
