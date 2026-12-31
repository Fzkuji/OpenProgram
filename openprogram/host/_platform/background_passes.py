"""What a process does on its own: how often, why, and what processor time it takes.

Work nobody asked for runs in the Worker all day: loops on a timer, and loops
that wake when a file or a table changed. Each pass of one goes through
:func:`measured`, :func:`run` or :func:`follow` under its owner's name, or
begins where its thread's wait ends (:func:`wait`, ``changes.wait_for``), so
that the time the process uses at rest has names. ``operations/diagnostics/background_passes``
writes what is counted here to the performance log.

Processor time is that of the thread a step ran in, read inside that thread. A
pass that hands work to a thread of an :class:`Executor` has that work counted
as its own. An owner and a reason are names in the code, never data.
"""
from __future__ import annotations

import re
import threading
from collections import Counter
from collections.abc import Awaitable, Callable, Generator, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass, field
from time import monotonic, thread_time
from typing import Any, TypeVar

_R = TypeVar("_R")
NAME = re.compile(r"[a-z][a-z0-9_.-]{0,47}")
#: A process has a few dozen; a name made from data would show here.
MAX_OWNERS = 200
#: A loop that waited this long had finished a pass.
REST_SECONDS = 0.05
_NUMBER = re.compile(r"[-_ ]?\d+")
#: How the names begin that go on with an id or a name somebody gave: all behind it is left out.
_WITH_DATA = (
    "acp-check", "always-on-deliver", "always-on-mirror", "always-on-post", "always-on-recover", "always-on",
    "application-audio", "application", "artifact-send", "bound-reply", "channel-cmd", "channel-dispatch", "channel",
    "computer-use-audio", "diagnosis", "feature-size", "feature", "harness-read", "hooks", "live-control-check",
    "live-control-history", "live-control-job", "live-progress", "local-server", "lsp-err", "lsp-prewarm", "lsp",
    "machine-check", "op-cancel-grace", "openprogram-agent", "openprogram-fleet-hb", "openprogram-pipe-stdin",
    "openprogram-print",
    "openprogram-sched-workflow", "refresh", "reminder", "remote-list", "remove-instances", "shutdown", "source-repair",
    "stop-requests", "utility-host",
)


def thread_label(name: str, *, numbered: bool = False) -> str:
    """The part of a thread's name that is in the code; ``unnamed`` for one that does not look like it.

    The threads of one pool are one name unless they are asked for ``numbered``.
    """
    known = next((start for start in _WITH_DATA if name.startswith(start + "-")), None)
    # "Thread-5 (target)" is Python's own name, and data also follows a colon.
    label = known or name.split(":", 1)[0]
    if not numbered:
        label = _NUMBER.sub("", label)
    label = label.replace(" (", "-").rstrip(")-_")
    label = label.lower().removeprefix("openprogram-")
    return label if NAME.fullmatch(label) else "unnamed"


@dataclass
class Passes:
    """The passes of one owner since the last :func:`take`; times in seconds."""

    count: int = 0
    wall: float = 0.0
    cpu: float = 0.0
    reasons: Counter[str] = field(default_factory=Counter)


@dataclass
class Taken:
    owners: dict[str, Passes]
    #: Processor seconds inside passes, by the system's number of the thread.
    threads: dict[int, float]


_lock = threading.Lock()
_taken = Taken({}, {})
_owner: ContextVar[str | None] = ContextVar("background_owner", default=None)
_loop: ContextVar[_Steps[Any] | None] = ContextVar("background_loop", default=None)


class _Nested(threading.local):
    def __init__(self) -> None:
        # Per open stretch: the thread's time when it began, and what inner ones took of it.
        self.open: list[list[float]] = []
        # When the pass of this looping thread began, and why.
        self.thread: tuple[float, str] | None = None


_nested = _Nested()


def _begin() -> None:
    _nested.open.append([thread_time(), 0.0])


def _end(owner: str, *, wall: float = 0.0, reason: str = "") -> None:
    began, inner = _nested.open.pop()
    whole = thread_time() - began
    if _nested.open:
        _nested.open[-1][1] += whole
    thread = threading.get_native_id()
    with _lock:
        _passes(owner).cpu += whole - inner
        _taken.threads[thread] = _taken.threads.get(thread, 0.0) + whole - inner
        if reason:
            _count(owner, wall, reason)


def _passes(owner: str) -> Passes:
    passes = _taken.owners.get(owner)
    if passes is None:
        if len(_taken.owners) >= MAX_OWNERS:
            owner = "other"
        passes = _taken.owners.setdefault(owner, Passes())
    return passes


def _count(owner: str, wall: float, reason: str) -> None:
    passes = _passes(owner)
    passes.count += 1
    passes.wall += wall
    passes.reasons[reason] += 1


def _named(owner: str, reason: str) -> None:
    if not NAME.fullmatch(owner) or not NAME.fullmatch(reason):
        raise ValueError("an owner and a reason are short lower-case names")


@contextmanager
def measured(owner: str, reason: str = "interval") -> Iterator[None]:
    """One pass of ``owner`` that runs in this thread from start to end."""
    _named(owner, reason)
    token = _owner.set(owner)
    began = monotonic()
    _begin()
    try:
        yield
    finally:
        _end(owner, wall=monotonic() - began, reason=reason)
        _owner.reset(token)


def wait(event: threading.Event, timeout: float | None) -> bool:
    """``event.wait(timeout)`` of a thread that loops: from here to its next wait is one pass.

    Its owner is the thread, by name. ``changes.wait_for`` does the same.
    """
    rest()
    asked = event.wait(timeout)
    woke("signal" if asked else "interval")
    return asked


def rest() -> None:
    """The pass of this looping thread is over; it waits now."""
    thread = _nested.thread
    if thread is not None and len(_nested.open) == 1:
        _nested.thread = None
        began, reason = thread
        _end(thread_label(threading.current_thread().name), wall=monotonic() - began, reason=reason)


def woke(reason: str) -> None:
    """This looping thread begins a pass."""
    if not _nested.open:
        _nested.thread = monotonic(), reason
        _begin()


async def run(owner: str, work: Awaitable[_R], reason: str = "interval") -> _R:
    """One pass of ``owner`` on an event loop: only its own steps count, not what runs while it waits."""
    _named(owner, reason)
    return await _Steps(owner, work, reason)


async def follow(owner: str, loop: Awaitable[_R], reason: str = "interval") -> _R:
    """A loop of ``owner`` that goes on until the process stops.

    A pass begins each time it goes on after :data:`REST_SECONDS` of waiting,
    for ``reason`` unless the loop says otherwise (:func:`because`).
    """
    _named(owner, reason)
    return await _Steps(owner, loop, reason, rest=REST_SECONDS)


def because(reason: str) -> None:
    """Why the pass began that the followed loop calling this is in."""
    _named("loop", reason)
    loop = _loop.get()
    if loop is not None:
        loop.reason = reason


class _Steps(Awaitable[_R]):
    def __init__(self, owner: str, work: Awaitable[_R], reason: str, rest: float = float("inf")) -> None:
        self._name = owner
        self._work = work
        self._usual = self.reason = reason
        self._rest = rest

    def __await__(self) -> Generator[Any, Any, _R]:
        steps = self._work.__await__()
        answer: Any = None
        failure: BaseException | None = None
        began = ended = monotonic()
        token, loop = _owner.set(self._name), _loop.set(self)
        try:
            while True:
                now = monotonic()
                if now - ended >= self._rest:
                    self._passed(ended - began)
                    began = now
                _begin()
                try:
                    waited = steps.send(answer) if failure is None else steps.throw(failure)  # type: ignore[attr-defined]
                except StopIteration as done:
                    return done.value
                finally:
                    _end(self._name)
                    ended = monotonic()
                answer = failure = None
                try:
                    answer = yield waited
                except BaseException as error:  # noqa: BLE001 - it belongs to the work, a cancellation too
                    failure = error
        finally:
            with suppress(ValueError):  # Closed from another task when the loop ends.
                _loop.reset(loop)
                _owner.reset(token)
            self._passed(ended - began)

    def _passed(self, wall: float) -> None:
        with _lock:
            _count(self._name, wall, self.reason)
        self.reason = self._usual


class Executor(ThreadPoolExecutor):
    """Threads whose work counts for the pass that hands it over.

    As a loop's default executor it covers ``asyncio.to_thread``.
    """

    def submit(self, fn: Callable[..., _R], /, *args: Any, **kwargs: Any) -> Future[_R]:
        owner = _owner.get()
        if owner is None:
            return super().submit(fn, *args, **kwargs)
        return super().submit(_in_thread, owner, fn, args, kwargs)


def _in_thread(owner: str, fn: Callable[..., _R], args: tuple[Any, ...], kwargs: dict[str, Any]) -> _R:
    _begin()
    try:
        return fn(*args, **kwargs)
    finally:
        _end(owner)


def take() -> Taken:
    """What was counted since the last call; counting starts again."""
    global _taken
    with _lock:
        taken, _taken = _taken, Taken({}, {})
    return taken
