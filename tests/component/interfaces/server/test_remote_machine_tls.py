"""Attempts to reach another computer keep their blocking work off the event loop."""
from __future__ import annotations

import asyncio
import ssl
import threading

import pytest

from openprogram.host.security import http_proxy
from openprogram.interfaces.server.remote_machines import links

WSS = ["https://a.tail1.ts.net", "https://b.tail1.ts.net"]


@pytest.fixture
def attempts(monkeypatch: pytest.MonkeyPatch) -> dict:
    """Refused connections; what each got, and the threads that did the slow work."""
    seen: dict = {"connects": [], "contexts": [], "lookups": [], "error": ConnectionRefusedError()}
    build = ssl.create_default_context

    def create(*args, **kwargs):
        seen["contexts"].append(threading.current_thread())
        return build(*args, **kwargs)

    def proxy(url: str):
        seen["lookups"].append(threading.current_thread())
        return seen.get("proxy")

    async def connect(url: str, **kwargs):
        seen["connects"].append((url, kwargs))
        raise seen["error"]

    monkeypatch.setattr(links, "_tls", None, raising=False)
    monkeypatch.setattr(ssl, "create_default_context", create)
    monkeypatch.setattr(http_proxy, "proxy_for_url", proxy)
    monkeypatch.setattr("websockets.asyncio.client.connect", connect)
    return seen


def _attempt(routes: list[str], times: int = 1) -> None:
    async def run() -> None:
        for _ in range(times):
            with pytest.raises(OSError):
                await links.open_best_socket(routes, "token")
    asyncio.run(run())


def test_repeated_attempts_load_the_trust_store_once_and_never_on_the_loop(attempts):
    _attempt(WSS, times=10)
    assert len(attempts["connects"]) == 20
    assert len(attempts["contexts"]) == 1
    assert len({id(kwargs["ssl"]) for _, kwargs in attempts["connects"]}) == 1
    assert threading.main_thread() not in [*attempts["contexts"], *attempts["lookups"]]
    # A proxy that changed must be seen by the next attempt.
    assert len(attempts["lookups"]) == 20


def test_only_encrypted_hops_get_a_context(attempts):
    attempts["proxy"] = "https://proxy.example:3128"
    attempts["error"] = OSError("host unreachable")
    _attempt(["http://192.168.1.20:18100"])
    _attempt(["http://node.example"])
    _attempt([WSS[0]])
    local, plain, secure = (kwargs for _, kwargs in attempts["connects"])
    assert "ssl" not in local and "proxy_ssl" not in local and local["proxy"] is None
    assert "ssl" not in plain and isinstance(plain["proxy_ssl"], ssl.SSLContext)
    assert secure["ssl"] is secure["proxy_ssl"]


def test_a_refused_certificate_reads_the_trust_store_again(attempts):
    attempts["error"] = ssl.SSLCertVerificationError("unknown authority")
    _attempt([WSS[0]], times=2)
    assert len(attempts["contexts"]) == 2
