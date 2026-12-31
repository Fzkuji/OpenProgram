"""The runs beside a connection: none until it is turned on, then at once, and again after a change here."""
from __future__ import annotations

import asyncio

from openprogram.host._platform import changes
from openprogram.interfaces.server.remote_machines import own_computers


def test_it_waits_until_turned_on_and_follows_changes(monkeypatch):
    ran, on = [], False
    monkeypatch.setattr(own_computers, "SETTLE_SECONDS", 0.01)
    monkeypatch.setattr(own_computers, "_is_on", lambda _machine: on)

    def run(machine: str) -> None:
        ran.append(machine)
        if len(ran) == 2:
            changes.signal("settings")  # The person changes another setting while the two are compared.

    monkeypatch.setattr(own_computers, "_run", run)

    async def until(count: int) -> None:
        for _ in range(500):
            if len(ran) >= count:
                return
            await asyncio.sleep(0.01)
        raise AssertionError(f"{len(ran)} runs, not {count}")

    async def connected() -> None:
        nonlocal on
        task = asyncio.create_task(own_computers.while_connected("laptop"))
        await asyncio.sleep(0.1)
        changes.signal("settings")
        await asyncio.sleep(0.1)
        assert ran == []
        on = True
        changes.signal("own.computers")
        await until(1)
        await asyncio.sleep(0.1)
        assert len(ran) == 1
        changes.signal("settings")
        await until(3)
        await asyncio.sleep(0.1)
        assert len(ran) == 3, "once more for the change made meanwhile, and no more"
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        changes.signal("settings")
        await asyncio.sleep(0.1)
        assert len(ran) == 3

    asyncio.run(connected())
