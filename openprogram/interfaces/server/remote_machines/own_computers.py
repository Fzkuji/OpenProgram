"""Keeping the setup the same with a paired computer for as long as it is connected.

``links`` runs :func:`while_connected` beside each connection. It waits
without a deadline while the person has not turned this on for the computer.
Then it runs once when the connection is made, soon after something changed
here, and every few minutes for what changed there.
"""
from __future__ import annotations

import asyncio
import logging

from openprogram.host._platform import changes

_log = logging.getLogger(__name__)

EVERY_SECONDS = 300.0
#: A setting is often followed by the next one.
SETTLE_SECONDS = 5.0
#: Announced when a setting, a skill, an MCP server or the configuration file changed here.
_TOPICS = ("settings", "configuration", "skills.files", "mcp.configuration")


def _run(machine_id: str) -> None:
    from openprogram.operations.own_computers import sharing
    from openprogram.operations.own_computers.computer import Away

    try:
        sharing.same_now(machine_id, by_itself=True)
    except Away as exc:
        _log.info("the setup was not compared with %s: %s", machine_id, exc)
    except Exception:  # noqa: BLE001 - remembered with the computer, and tried again
        _log.warning("the setup was not compared with %s", machine_id, exc_info=True)


def _is_on(machine_id: str) -> bool:
    from openprogram.host.machines import get_machine
    from openprogram.operations.own_computers import kept

    machine = get_machine(machine_id)
    return machine is not None and bool(machine.mine and kept.computer(machine_id).get("on"))


async def while_connected(machine_id: str) -> None:
    loop, changed, asked = asyncio.get_running_loop(), asyncio.Event(), asyncio.Event()

    def tell(event: asyncio.Event):
        def told(_keys: tuple[str, ...]) -> None:
            if not loop.is_closed():
                loop.call_soon_threadsafe(event.set)
        return told

    ends = [changes.subscribe(topic, tell(changed)) for topic in _TOPICS]
    # The configuration says whose the computer is.
    ends += [changes.subscribe(topic, tell(asked)) for topic in ("own.computers", "configuration")]
    try:
        while True:
            asked.clear()
            if not await asyncio.to_thread(_is_on, machine_id):
                await asked.wait()
                continue
            changed.clear()
            await asyncio.to_thread(_run, machine_id)
            # A change made meanwhile goes next. What the run itself wrote here announces itself too: one more
            # comparison, which finds nothing to write.
            try:
                await asyncio.wait_for(changed.wait(), EVERY_SECONDS)
                await asyncio.sleep(SETTLE_SECONDS)
            except TimeoutError:
                pass
    finally:
        for end in ends:
            end()


__all__ = ["while_connected"]
