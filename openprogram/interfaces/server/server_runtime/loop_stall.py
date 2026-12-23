"""Record what the Worker was doing when it stopped answering.

Every WebSocket action is served from one event loop. While that loop is
busy in a single call, every action waits together: a conversation opens
late, the file tree fills late, a send is acknowledged late, and the slow
action log names all of them without naming the cause. When the loop's
heartbeat (``loop_lag``, whose outside thread calls this) is a second late,
the log gets the code the loop thread is in at that moment, and a line once
it runs again.
"""
from __future__ import annotations

import logging
import sys
import threading
import traceback
from typing import Callable

from openprogram.host._platform import background_passes

_log = logging.getLogger(__name__)

STALL_SECONDS = 1.0
_FRAMES = 12
_PLACES = 40
# Innermost calls of a thread that is waiting, not working.
_IDLE_CALLS = frozenset({"wait", "_worker", "select", "get", "accept", "readinto", "recv"})


def _place(filename: str, line: int | None, name: str) -> str:
    """A call by its file's name alone, whichever way the platform writes a path."""
    file = filename.replace("\\", "/").rsplit("/", 1)[-1]
    return f"{file}:{line} {name}"


def loop_stack(thread_id: int) -> str:
    """The innermost calls of one thread, outermost first."""
    frame = sys._current_frames().get(thread_id)
    if frame is None:
        return "(thread gone)"
    calls = traceback.extract_stack(frame)[-_FRAMES:]
    return " > ".join(_place(call.filename, call.lineno, call.name) for call in calls)


def busy_threads(loop_thread_id: int) -> str:
    """Where the other threads are, for a loop that waits without running.

    A loop thread that sits in its selector while its answer is late is
    not the one working: another thread holds the interpreter. Each place a
    thread is at is named once with its threads: which of them work and which
    sleep in a call cannot be told apart, so none may be crowded out by a
    pool of helpers asleep at the same line. A thread has the name the code
    gave it: what follows of it can be a conversation's or a program's.
    """
    names = {thread.ident: background_passes.thread_label(thread.name, numbered=True) for thread in threading.enumerate()}
    me = threading.get_ident()
    places: dict[str, list[str]] = {}
    for thread_id, frame in sys._current_frames().items():
        if thread_id in (loop_thread_id, me):
            continue
        code = frame.f_code
        if code.co_name in _IDLE_CALLS:
            continue
        place = _place(code.co_filename, frame.f_lineno, code.co_name)
        places.setdefault(place, []).append(str(names.get(thread_id, thread_id)))
    calls = sorted(f"{min(there)}{f' and {len(there) - 1} more' if len(there) > 1 else ''} in {place}"
                   for place, there in places.items())
    return "; ".join(calls[:_PLACES]) or "none"


class LoopStallWatch:
    """Says once for each stall where the loop is, and once that it answers again."""

    def __init__(self, loop_thread_id: int, *,
                 stack: Callable[[int], str] = loop_stack,
                 others: Callable[[int], str] = busy_threads) -> None:
        self._thread_id = loop_thread_id
        self._stack = stack
        self._others = others
        self._reported = False

    def late(self, seconds: float) -> None:
        """The loop has been awaited for ``seconds``; from the outside thread."""
        if self._reported or seconds < STALL_SECONDS:
            return
        self._reported = True
        _log.warning(
            "the Worker has not answered for %.1fs; it is in: %s; other threads: %s",
            seconds, self._stack(self._thread_id), self._others(self._thread_id))

    def answered(self) -> None:
        """The loop runs."""
        if self._reported:
            self._reported = False
            _log.warning("the Worker answers again")
