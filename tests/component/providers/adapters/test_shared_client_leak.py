"""The shared provider clients: one per consumer, origin and network settings.

A turn, a title and each model call of a Program run on a loop of their own.
A client was once bound to the loop that made it, so it was built again for
each and, unless every loop reaped it, left in the cache until no provider
call got one. It holds no connection now (``http_transport/connections.py``)
and serves every loop.
"""

import asyncio
import threading

import pytest

from openprogram.models.providers.http_transport import http_client as hc
from openprogram.host.security.url_policy import OwnerURLException


_SCOPE = {
    "consumer": "provider.openai.sdk",
    "configured_origin": "https://api.openai.com",
}


class _FakeAsyncClient:
    """Stand-in for httpx.AsyncClient that records aclose() without any I/O."""

    def __init__(self, **_kwargs):
        self.kwargs = _kwargs
        self.closed = False
        self.is_closed = False

    async def aclose(self):
        self.closed = True
        self.is_closed = True


@pytest.fixture(autouse=True)
def _clean_shared_and_patch(monkeypatch):
    """Empty the module cache around each test; build fake clients (no sockets)."""
    hc._shared.clear()
    monkeypatch.setattr(hc, "build_async_client", lambda **kw: _FakeAsyncClient(**kw))
    yield
    hc._shared.clear()


def test_same_loop_reuses_client():
    async def _body():
        a = hc.get_shared_async_client("openai-codex", **_SCOPE)
        b = hc.get_shared_async_client("openai-codex", **_SCOPE)
        assert a is b, "same loop + key must reuse the cached client"
        assert len(hc._shared) == 1

    asyncio.run(_body())


def _in_asyncio_run(use):
    async def call():
        return use()

    asyncio.run(call())


def _on_a_loop_closed_by_hand(use):
    """As a chat turn drives its own: ``close()`` cancels nothing."""
    async def call():
        return use()

    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(call())
    finally:
        loop.close()


def _in_a_program(use):
    from openprogram.runtime.agent.runtime import _run_async

    async def call():
        return use()

    _run_async(call())


@pytest.mark.parametrize("on_a_loop", [_in_asyncio_run, _on_a_loop_closed_by_hand, _in_a_program])
def test_short_lived_loops_share_one_client(on_a_loop):
    """A client holds no connection and belongs to no loop, so none is left behind by one."""
    got = []
    for _ in range(hc._MAX_SHARED_CLIENTS * 2):
        on_a_loop(lambda: got.append(hc.get_shared_async_client("openai-codex", **_SCOPE)))
    assert len(set(map(id, got))) == 1 and not got[0].closed
    assert list(hc._shared.values()) == [got[0]]


def test_concurrent_loops_keep_within_the_cache_limit_and_none_is_refused(monkeypatch):
    total = hc._MAX_SHARED_CLIENTS + 8
    gate = threading.Barrier(total)
    accepted = []

    def _build(**kwargs):
        gate.wait(timeout=10)
        return _FakeAsyncClient(**kwargs)

    monkeypatch.setattr(hc, "build_async_client", _build)

    async def _one_call(index):
        accepted.append(hc.get_shared_async_client(f"concurrent-{index}", **_SCOPE))

    threads = [threading.Thread(target=lambda index=index: asyncio.run(_one_call(index))) for index in range(total)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=15)
    assert len(accepted) == total
    assert len(hc._shared) == hc._MAX_SHARED_CLIENTS
    # One that left the cache may be sending a request: it is dropped, not closed.
    assert not any(client.closed for client in accepted)


def test_failed_shared_client_construction_restores_capacity(monkeypatch):
    attempts = 0

    def _build(**kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("construction failed")
        return _FakeAsyncClient(**kwargs)

    monkeypatch.setattr(hc, "build_async_client", _build)

    async def _body():
        with pytest.raises(RuntimeError, match="construction failed"):
            hc.get_shared_async_client("failed", **_SCOPE)
        clients = [
            hc.get_shared_async_client(f"replacement-{index}", **_SCOPE)
            for index in range(hc._MAX_SHARED_CLIENTS)
        ]
        overflow_client = hc.get_shared_async_client("overflow", **_SCOPE)
        assert len(hc._shared) == hc._MAX_SHARED_CLIENTS
        kept = list(hc._shared.values())
        assert overflow_client in kept and clients[0] not in kept and clients[1] in kept

    asyncio.run(_body())


def test_shared_cache_does_not_inherit_owner_authorization():
    async def _body():
        authorized = hc.get_shared_async_client(
            "same",
            **_SCOPE,
            owner_exception=OwnerURLException(
                consumer=_SCOPE["consumer"], origin=_SCOPE["configured_origin"]
            ),
        )
        ordinary = hc.get_shared_async_client("same", **_SCOPE)
        assert authorized is not ordinary

    asyncio.run(_body())


def test_shared_cache_separates_effective_transport_configuration():
    async def _body():
        normal = hc.get_shared_async_client("same", **_SCOPE, force_ipv4=False)
        ipv4 = hc.get_shared_async_client("same", **_SCOPE, force_ipv4=True)
        assert normal is not ipv4

    asyncio.run(_body())


def test_a_changed_owner_policy_gives_another_client(
    monkeypatch,
):
    state = {
        "security": {
            "outbound_url": {
                "policy_proxy": {
                    "url": "http://127.0.0.1:3111",
                    "enforces_target_policy": True,
                }
            }
        }
    }
    monkeypatch.setattr("openprogram.state.user.config.read_config", lambda: state)

    async def _body():
        first = hc.get_shared_async_client("same", **_SCOPE)
        state["security"]["outbound_url"]["policy_proxy"]["url"] = (
            "http://127.0.0.1:3222"
        )
        second = hc.get_shared_async_client("same", **_SCOPE)

        assert first is not second
        assert not first.closed  # it may be sending a request
        assert second.kwargs["security"].policy_proxy.url == "http://127.0.0.1:3222"

        state["security"]["outbound_url"] = {"exceptions": []}
        third = hc.get_shared_async_client("same", **_SCOPE)
        assert third is not second
        assert third.kwargs["security"].policy_proxy is None

    asyncio.run(_body())


def test_a_revoked_owner_exception_gives_another_client(
    monkeypatch,
):
    exception = {
        "consumer": _SCOPE["consumer"],
        "origin": _SCOPE["configured_origin"],
    }
    state = {"security": {"outbound_url": {"exceptions": [exception]}}}
    monkeypatch.setattr("openprogram.state.user.config.read_config", lambda: state)

    async def _body():
        authorized = hc.get_shared_async_client("same", **_SCOPE)
        state["security"]["outbound_url"]["exceptions"] = []
        revoked = hc.get_shared_async_client("same", **_SCOPE)

        assert authorized is not revoked
        assert revoked.kwargs["security"].owner_exceptions == ()

    asyncio.run(_body())


def test_a_closed_client_is_not_handed_out_again():
    """An SDK's own ``close()`` closes the client it was given."""
    async def _body():
        first = hc.get_shared_async_client("same", **_SCOPE)
        await first.aclose()
        second = hc.get_shared_async_client("same", **_SCOPE)
        assert second is not first and not second.is_closed
        assert list(hc._shared.values()) == [second]

    asyncio.run(_body())


def test_concurrent_same_key_cold_miss_gives_one_client(monkeypatch):
    built = []
    reentered = []

    def _reentrant_build(**kwargs):
        c = _FakeAsyncClient(**kwargs)
        built.append(c)
        if len(built) == 1:
            # Simulate a second caller populating the same key mid-construction.
            reentered.append(hc.get_shared_async_client("same-cold", **_SCOPE))
        return c

    monkeypatch.setattr(hc, "build_async_client", _reentrant_build)

    async def _same_key_race():
        client = hc.get_shared_async_client("same-cold", **_SCOPE)
        assert len(built) == 2
        assert client is reentered[0]
        assert list(hc._shared.values()) == [client]

    asyncio.run(_same_key_race())
