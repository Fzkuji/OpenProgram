"""How a connection to another computer chooses its route and its proxy (``remote_machines.links``,
``remote_access.Anywhere``)."""
from __future__ import annotations

import asyncio
import time

import pytest

from openprogram.host.security import http_proxy, remote_access as ways
from openprogram.interfaces.server.remote_machines import links


def test_the_proxy_is_for_public_routes_only(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(http_proxy, "proxy_for_url", lambda url: "http://127.0.0.1:7890" if "ts.net" in url else None)
    assert links._ws_proxy_for("https://node.tail1.ts.net") == "http://127.0.0.1:7890"
    assert links._ws_proxy_for("http://192.168.1.20:18100") is None
    assert links._ws_proxy_for("http://[::1]:18100") is None


def test_a_route_that_hangs_holds_nothing_up_and_a_near_one_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    class _FakeSock:
        def __init__(self, name: str) -> None:
            self.name = name
            self.closed = False

        async def close(self) -> None:
            self.closed = True

    async def _test_race() -> None:
        hang_ev = asyncio.Event()
        closed_socks: list[_FakeSock] = []

        async def _fake_open_socket(route: str, _token: str) -> _FakeSock:
            if "192.168." in route:
                await hang_ev.wait()
            sock = _FakeSock(route)
            closed_socks.append(sock)
            return sock

        monkeypatch.setattr(links, "open_socket", _fake_open_socket)
        t0 = time.monotonic()
        win_route, win_sock = await links.open_best_socket(
            ["http://192.168.1.99:18100", "https://fast-direct.example:18100"],
            "tok",
            local_prefer_s=0.08,
        )
        elapsed = time.monotonic() - t0
        assert win_route == "https://fast-direct.example:18100"
        assert isinstance(win_sock, _FakeSock) and not win_sock.closed
        assert elapsed < 1.0  # did NOT stall 8 seconds on dead LAN route
        hang_ev.set()

        # Case B: when LAN responds within local_prefer_s (20ms < 300ms), LAN beats remote & closes remote loser!
        rem_sock = _FakeSock("https://slow.example")
        lan_sock = _FakeSock("http://192.168.1.20:18100")

        async def _fake_local_prefer(route: str, _token: str) -> _FakeSock:
            if route.startswith("https://"):
                return rem_sock
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            return lan_sock

        monkeypatch.setattr(links, "open_socket", _fake_local_prefer)
        w2, s2 = await links.open_best_socket(
            ["https://slow.example", "http://192.168.1.20:18100"],
            "tok",
            local_prefer_s=0.25,
        )
        assert w2 == "http://192.168.1.20:18100" and s2 is lan_sock
        assert rem_sock.closed is True

    asyncio.run(_test_race())


def test_a_proxy_seen_once_starts_nothing_again(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Proc:
        def __init__(self) -> None:
            self.returncode: int | None = None

        def poll(self):
            return self.returncode

    restarts: list[bool] = []
    mgr = ways.Anywhere()
    proc = _Proc()
    mgr._process = proc  # type: ignore[assignment]
    mgr._proxy = ()
    mgr._restart_for_proxy = lambda _p: restarts.append(True)  # type: ignore[method-assign]

    seq = [
        {"https": "http://127.0.0.1:7890"},  # transient flap tick 1
        {},                                  # reverts -> streak reset!
        {"https": "http://127.0.0.1:7891"},  # sustained tick 1
        {"https": "http://127.0.0.1:7891"},  # sustained tick 2 -> restart!
    ]
    idx = [0]

    def _next_env() -> dict[str, str]:
        i = idx[0]
        idx[0] += 1
        if i >= len(seq):
            proc.returncode = 0
            return {}
        val = seq[i]
        return {"HTTPS_PROXY": val["https"]} if "https" in val else {}

    monkeypatch.setattr(ways, "child_env", _next_env)
    monkeypatch.setattr(ways, "_PROXY_CHECK_SECONDS", 0.001)
    monkeypatch.setattr(ways, "_PROXY_DEBOUNCE_TICKS", 2)

    class _InstantEvent:
        def wait(self, _timeout: float) -> bool:
            return idx[0] >= len(seq)

    mgr._watch_proxy(proc, _InstantEvent())  # type: ignore[arg-type]
    assert restarts == [True]  # restarted ONCE (only on the 2-tick sustained change), NOT on tick 0 flap!


def test_which_routes_are_near() -> None:
    assert links._is_local_route("http://192.168.1.5:18100") is True
    assert links._is_local_route("http://[::1]:18100") is True
    assert links._is_local_route("http://[2409:8a55:1::5]:18100") is False
    assert links._is_local_route("https://studio.tail1.ts.net") is False
