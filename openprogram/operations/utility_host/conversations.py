"""The Worker's side of the conversion and of the upkeep of the conversations.

It asks for steps and hears which conversations became records. It opens none
of the old ones: what a list shows of them comes from a small file the bulk
process writes (:func:`waiting`).
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Callable
from concurrent.futures import Future
from typing import Any

from openprogram.state.paths import get_state_dir
from openprogram.state.store.record import old_form
from openprogram.state.store.record.record import conversations_root

from . import service
from .service import JobFailed

_log = logging.getLogger(__name__)

#: One step takes this long, except for a conversation that takes longer.
STEP_SECONDS = 2.0
#: How often there is a look for something to do.
LOOK_SECONDS = 3600.0
#: After a failed step, or while an older program holds a conversation.
RETRY_SECONDS = 300.0


def waiting() -> list[dict[str, Any]]:
    """What a list shows of the conversations that are not converted yet, with ``state`` ``waiting`` or ``refused``."""
    from openprogram.operations.convert_records import waiting as listed

    return listed(get_state_dir())


def open_next(id: str) -> Future | None:
    """Convert this conversation before the others, because somebody opened it. The answer comes when it is done.

    ``None`` when it does not wait, so that every opening may ask.
    """
    root = conversations_root()
    if not old_form.is_old(root, id) or id in old_form.noted(root)["refused"]:
        return None
    return service.bulk.ask("conversations.convert", {"state": str(get_state_dir()), "first": [id], "seconds": 0})


def convert_now(id: str) -> bool:
    """Convert this conversation if it waits, and wait for that. Whether it did. Never on the event loop."""
    job = open_next(id)
    if job is None:
        return False
    try:
        job.result()
    except JobFailed:
        _log.warning("conversation %s was not converted when it was opened", id, exc_info=True)
        return False
    return True


async def run(stopping: asyncio.Event, changed: Callable[[list[str]], None]) -> None:
    """Convert what waits, then look after the records now and then. ``changed`` hears whose content is new."""
    jobs = (("conversations.convert", {"state": str(get_state_dir()), "first": []}),
            ("conversations.keep", {"root": str(conversations_root())}))
    while not stopping.is_set():
        good = [await _steps(stopping, changed, name, args) for name, args in jobs]
        left = await asyncio.to_thread(waiting)
        again = all(good) and not any(about["state"] == "waiting" for about in left)
        await _pause(stopping, LOOK_SECONDS if again else RETRY_SECONDS)


async def _steps(stopping: asyncio.Event, changed: Callable[[list[str]], None], name: str, args: dict[str, Any]) -> bool:
    """Run a job until nothing is left; between two steps it rests as long as the last one took. Whether it worked."""
    while not stopping.is_set():
        began = time.monotonic()
        try:
            answer = await asyncio.wrap_future(service.bulk.ask(name, {**args, "seconds": STEP_SECONDS}))
        except JobFailed as failed:
            if failed.code != "stopping":
                _log.warning("%s; it is tried again", failed)
            return False
        ids = [*(answer.get("converted") or ()), *(answer.get("repaired") or ())]
        if ids:
            await asyncio.to_thread(changed, ids)
        if not answer.get("more"):
            return True
        await _pause(stopping, time.monotonic() - began)
    return False


async def _pause(stopping: asyncio.Event, seconds: float) -> None:
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(stopping.wait(), seconds)


__all__ = ["convert_now", "open_next", "run", "waiting"]
