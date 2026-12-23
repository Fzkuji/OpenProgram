"""The Worker's side of the conversion and of the upkeep of the conversations.

It asks for steps and hears which conversations became records. It opens none
of the old ones: their rows in the catalog say what a list shows of them.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import time
from collections.abc import Callable
from concurrent.futures import Future
from pathlib import Path
from typing import Any

from openprogram.state.paths import get_state_dir
from openprogram.state.store.catalog.removal import after_deletions
from openprogram.state.store.record import old_form
from openprogram.state.store.record.record import conversations_root

from . import service
from .service import JobFailed

_log = logging.getLogger(__name__)

#: One step of the upkeep takes about this long: other jobs wait behind it.
STEP_SECONDS = 2.0
#: One step of the conversion. Nobody waits behind it, and each begins with a look at all of them.
CONVERT_SECONDS = 10.0
#: So many processes convert in the background, where there are processors enough: most of the time each waits
#: for the disk.
LANES = 2 if (os.cpu_count() or 1) >= 4 else 1
#: The pause of each for a second of processor time it used.
REST = 0.25
#: How often there is a look for something to do.
LOOK_SECONDS = 3600.0
#: After a failed step, or while an older program holds a conversation. One that failed says itself when it is tried again.
RETRY_SECONDS = 300.0

#: Ends the pause of :func:`run`, on the loop it runs on.
_asked: tuple[asyncio.AbstractEventLoop, asyncio.Event] | None = None


def soon() -> None:
    """Have the upkeep look now: a conversation was deleted, and what was made from it is still to be cleaned.

    From any thread. Without a running upkeep nothing happens: it looks when it starts.
    """
    if (asked := _asked) is not None:
        with contextlib.suppress(RuntimeError):     # its loop has ended
            asked[0].call_soon_threadsafe(asked[1].set)


def open_next(id: str, state: str | Path | None = None) -> Future | None:
    """Convert this conversation now, because somebody opened it. The answer comes when it is done.

    It waits for no other one, unless three are being opened at once. ``None`` when it does not wait, so that every opening may ask.
    """
    state = Path(state or get_state_dir())
    root = state / conversations_root().name
    if not old_form.is_old(root, id) or id in old_form.noted(root)["refused"]:
        return None
    return service.converting.ask(0, {"state": str(state), "first": [id], "seconds": 0})


def convert_now(id: str, state: str | Path | None = None) -> bool:
    """Convert this conversation if it waits, and wait for that. Whether it did.

    On the event loop it only begins: nothing else would be answered meanwhile. Where no process can be started for
    it, this one converts it.
    """
    try:
        job = open_next(id, state)
        if job is None:
            return False
        if asyncio._get_running_loop() is not None:
            _log.warning("conversation %s is opened on the event loop before it is converted", id, stack_info=True)
            return False
        return id in job.result()["converted"]
    except JobFailed as failed:
        if failed.code == "unavailable":
            from openprogram.operations.convert_records import convert_here

            return convert_here(Path(state or get_state_dir()) / conversations_root().name, id)
        _log.warning("conversation %s was not converted when it was opened", id, exc_info=True)
        return False


async def run(stopping: asyncio.Event, changed: Callable[[list[str]], None]) -> None:
    """Convert what waits, then look after the records now and then. ``changed`` hears whose content is new."""
    global _asked
    _asked = asyncio.get_running_loop(), (asked := asyncio.Event())
    after_deletions(soon)
    while not stopping.is_set():
        asked.clear()
        good = await _convert_all(stopping, changed)
        good = await _steps(stopping, changed, _keep) and good
        seconds = await asyncio.to_thread(_until_next)
        if good and seconds is None:
            await asyncio.to_thread(service.converting.end)
        await _pause(stopping, RETRY_SECONDS if not good else LOOK_SECONDS if seconds is None else seconds, asked)


def _until_next() -> float | None:
    """Seconds until a conversation should be converted that waits; ``None`` when none does."""
    try:
        due = old_form.due(conversations_root())
    except OSError:
        _log.warning("it cannot be seen which conversations wait", exc_info=True)
        due = 0.0
    if due is None:
        return None
    # One that is due although a step just ended is held by another program.
    return RETRY_SECONDS if (seconds := due - time.time()) <= 0 else min(seconds, LOOK_SECONDS)


async def _convert_all(stopping: asyncio.Event, changed: Callable[[list[str]], None]) -> bool:
    """Several processes convert at once until nothing is left. The first begins with one conversation: it is that
    process that brings the rest of the old state into order, and it tells whether the others are needed."""
    if not await asyncio.to_thread(old_form.needs_a_pass, conversations_root()):
        return True
    if await asyncio.to_thread(old_form.any_left, conversations_root()):
        # The process for opened ones starts now: its start takes longer than most conversions.
        with contextlib.suppress(JobFailed):
            service.converting.ask(0, {"state": str(get_state_dir()), "first": [""], "seconds": 0})
    answer = await _step(changed, lambda: _convert(1, 0.0))
    if answer is None or not answer.get("more"):
        return answer is not None
    return all(await asyncio.gather(*(
        _steps(stopping, changed, lambda lane=lane: _convert(lane, CONVERT_SECONDS))
        for lane in range(1, (LANES if service.bulk.in_child else 1) + 1))))     # threads of one process would only share it


def _convert(lane: int, seconds: float) -> Future:
    return service.converting.ask(lane, {"state": str(get_state_dir()), "first": [], "seconds": seconds, "rest": REST})


def _keep() -> Future:
    return service.bulk.ask("conversations.keep", {"root": str(conversations_root()), "seconds": STEP_SECONDS})


async def _steps(stopping: asyncio.Event, changed: Callable[[list[str]], None], ask: Callable[[], Future]) -> bool:
    """Run a job until nothing is left. Whether it worked."""
    while not stopping.is_set():
        answer = await _step(changed, ask)
        if answer is None or not answer.get("more"):
            return answer is not None
        if ask is _keep:
            await _pause(stopping, STEP_SECONDS)     # the other jobs of that process come between
    return False


async def _step(changed: Callable[[list[str]], None], ask: Callable[[], Future]) -> dict[str, Any] | None:
    """The answer of one step, ``None`` when it failed."""
    try:
        answer = await asyncio.wrap_future(ask())
    except JobFailed as failed:
        if failed.code != "stopping":
            _log.warning("%s; it is tried again", failed)
        return None
    if ids := [*(answer.get("converted") or ()), *(answer.get("repaired") or ())]:
        await asyncio.to_thread(changed, ids)
    return answer


async def _pause(stopping: asyncio.Event, seconds: float, *others: asyncio.Event) -> None:
    waits = [asyncio.ensure_future(event.wait()) for event in (stopping, *others)]
    try:
        await asyncio.wait(waits, timeout=seconds, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for each in waits:
            each.cancel()


__all__ = ["convert_now", "open_next", "run", "soon"]
