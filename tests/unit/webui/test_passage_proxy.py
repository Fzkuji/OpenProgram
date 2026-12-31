"""The way to a paired computer through a proxy of this computer."""
from __future__ import annotations

import asyncio

import httpx
import pytest

from openprogram.interfaces.server.remote_machines import passage


@pytest.mark.parametrize("proxy", ["http://127.0.0.1:7890", "https://proxy.example:443"])
def test_a_computer_reached_over_tls_through_either_kind_of_proxy(monkeypatch: pytest.MonkeyPatch, proxy: str) -> None:
    monkeypatch.setattr(passage, "_proxy_for", lambda _route: proxy)

    async def opened() -> bool:
        async with passage._client(httpx, "https://laptop.example:18100") as client:
            is_open = not client.is_closed
        await client.aclose()
        return is_open

    assert asyncio.run(opened())
