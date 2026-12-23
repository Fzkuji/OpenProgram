"""What a running call says of itself (``notifications/progress``), for its row in the chat."""
from __future__ import annotations

import asyncio
import contextvars
import logging
import math
from typing import Any, Callable

from openprogram.models.providers.types import AgentToolResult

_log = logging.getLogger(__name__)

#: The least time between two updates. A server may report every item it handles.
UPDATE_SECONDS = 0.25
#: A row shows one line.
_MAX_TEXT = 200


def _amount(value: float) -> str:
    return str(int(value)) if float(value).is_integer() else f"{value:.4g}"


def progress_line(progress: float, total: float | None, message: str | None) -> str:
    """``"45/100 · Indexing files"``. The message is the server's own text, so
    it is cut to one bounded line of printable characters."""
    said = " ".join((message or "")[:4 * _MAX_TEXT].split())
    said = "".join(char for char in said if char.isprintable())
    count = f"{_amount(progress)}/{_amount(total)}" if total and total > 0 else "" if said else _amount(progress)
    line = " · ".join(part for part in (count, said) if part)
    return line if len(line) <= _MAX_TEXT else line[:_MAX_TEXT - 1] + "…"


class ProgressUpdates:
    """Hands a call's progress to ``on_update``: the first at once, then the
    latest at most every ``UPDATE_SECONDS``, whatever the server sends.

    The notifications arrive in the connection's task; the updates run in the
    context of the call, whose conversation and execution they belong to.
    """

    def __init__(self, on_update: Callable[[AgentToolResult], Any]) -> None:
        self._on_update = on_update
        self._context = contextvars.copy_context()
        self._waiting: dict[str, Any] | None = None
        self._timer: asyncio.TimerHandle | None = None
        self._shown = ""
        self._closed = False

    async def heard(self, progress: float, total: float | None, message: str | None) -> None:
        if self._closed or not math.isfinite(progress):
            return  # NaN is no JSON for the page
        if total is not None and not math.isfinite(total):
            total = None
        self._waiting = {"text": progress_line(progress, total, message), "progress": progress, "total": total}
        if self._timer is None:
            self._pass_on()

    def close(self) -> None:
        """The call is over: nothing said before its result comes after it."""
        self._closed = True
        if self._timer is not None:
            self._timer.cancel()

    def _pass_on(self) -> None:
        self._timer = None
        said, self._waiting = self._waiting, None
        if self._closed or said is None:
            return
        self._timer = asyncio.get_running_loop().call_later(UPDATE_SECONDS, self._pass_on)
        if said["text"] == self._shown:
            return
        self._shown = said["text"]
        try:
            self._context.run(self._on_update, AgentToolResult(content=[], details={"progress": said}))
        except Exception:
            # The row is a view of the call: it must not fail with it.
            _log.warning("progress of a running MCP call could not be shown", exc_info=True)


__all__ = ["ProgressUpdates", "UPDATE_SECONDS", "progress_line"]
