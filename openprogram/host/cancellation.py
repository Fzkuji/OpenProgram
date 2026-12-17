"""The cancellation primitive: the error a stop raises and the checkpoint that raises it.

Cancellation reaches below the runtime: a command the host collects polls the
same checkpoint an Agent method does. So the primitive lives here, under
both. Two things can cancel the code running in this context:

* the cancel event bound to the in-flight tool or ``_execute`` call
  (``_current_cancel``; an ``asyncio.Event`` or anything with ``is_set`` /
  ``aborted``), which the Agent method wrapper sets;
* the checkpoint the driving host installs with :func:`set_cancellation_check`
  (the runtime's stop button, at ``runtime.conversation.run_control`` import).

A script binds its own stop signal with :func:`cancel_scope`: an event that,
once set, cancels the code inside the same way.

Exactly one host owns the checkpoint at a time: installing a second one
replaces the first. Without one, nothing but the bound event cancels.

A blocking wait (a command the host collects) does not look at the
checkpoint on a timer: it registers with :func:`on_cancel` and is woken when
a stop is fired, then calls :func:`check_cancelled`. The same host installs
how that registration reaches its stop signals
(:func:`set_cancellation_waker`).
"""
from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any


class Cancelled(BaseException):
    """Raised to abort an Agent method call or a command the user stopped.

    Like ``KeyboardInterrupt`` and ``asyncio.CancelledError``, it inherits from
    BaseException (not Exception), so an ``except Exception`` in an Agent
    method or a command does not swallow it. It is not
    ``asyncio.CancelledError``: cancelling an awaiting task raises that one.
    """


# The 1.x name; ``from openprogram import CancelledError`` warns and gives this class.
CancelledError = Cancelled


class OwnWorkCancelled(RuntimeError):
    """Something failed because work it had started itself was cancelled.

    A cancellation does not say whom it was meant for. One that comes out of
    a run nobody stopped is an error of that run, not its end
    (:func:`run_was_stopped`).
    """


def _no_cancellation() -> None:
    """Default cancel checkpoint: nothing can cancel an embedded run."""


_cancellation_check: Callable[[], None] = _no_cancellation

# Cancel event for the in-flight tool/_execute invocation (asyncio.Event
# or any object with is_set/aborted). Nested exec() reads this via
# check_cancelled().
_current_cancel: ContextVar = ContextVar("_current_cancel", default=None)

# Events a caller bound with cancel_scope, outermost first. Kept apart from
# _current_cancel so a tool's own binding inside does not hide them.
_scope_cancels: ContextVar[tuple[Any, ...]] = ContextVar("_scope_cancels", default=())


def _is_set(event: Any) -> bool:
    return bool(getattr(event, "is_set", lambda: False)()) or bool(getattr(event, "aborted", False))


@contextmanager
def cancel_scope(event: Any) -> Iterator[Any]:
    """Cancel the code inside once ``event`` is set.

    ``event`` is a ``threading.Event``, an ``asyncio.Event``, or anything
    with ``is_set()``. Once it is set, :func:`check_cancelled` raises
    :class:`Cancelled`; an Agent call stops at its next checkpoint (before
    the next model request, between tool calls), and a long step in your
    own code can call :func:`check_cancelled` to stop sooner::

        stop = threading.Event()
        with cancel_scope(stop):
            report = researcher.run(topic)   # stop.set() from another thread

    Scopes nest: any bound event that is set cancels. Yields ``event``.
    """
    token = _scope_cancels.set((*_scope_cancels.get(), event))
    try:
        yield event
    finally:
        _scope_cancels.reset(token)


def set_cancellation_check(hook: Callable[[], None] | None) -> None:
    """Install the checkpoint the exec loop calls before each LLM attempt.

    The hook raises (typically Cancelled) to abort. Passing None restores
    the never-cancelled default.
    """
    global _cancellation_check
    _cancellation_check = hook or _no_cancellation


_cancellation_waker: Callable[[Callable[[], None]], Callable[[], None]] | None = None


def set_cancellation_waker(hook: Callable[[Callable[[], None]], Callable[[], None]] | None) -> None:
    """Install how :func:`on_cancel` registers: ``hook(callback)`` arranges
    for ``callback`` to run when this context's stop is fired and returns
    the function that undoes it."""
    global _cancellation_waker
    _cancellation_waker = hook


def on_cancel(callback: Callable[[], None]) -> Callable[[], None]:
    """Run ``callback`` (from any thread) when the code running in this
    context may have been cancelled, so a blocking wait looks at
    :func:`check_cancelled` then; returns the unregister. Without a host's
    waker nothing calls it, and nothing but the waiter's own timeout ends
    the wait early."""
    hook = _cancellation_waker
    if hook is None:
        return lambda: None
    return hook(callback)


def run_cancellation_check() -> None:
    """Run only the installed checkpoint, not the bound cancel event."""
    _cancellation_check()


def scope_cancelled() -> bool:
    """Whether an event bound with :func:`cancel_scope` around this code is set.

    What a conversation's turn asks: it has a stop of its own, so the stop of
    a tool call it was started from is none of its business.
    """
    return any(_is_set(event) for event in _scope_cancels.get())


def run_was_stopped(signal: Any, raise_if_stopped: Callable[[], None]) -> bool:
    """Whether a cancellation that just came out of a run was meant for that run.

    ``signal`` is the run's cancel event, if it has one, and
    ``raise_if_stopped`` raises when the run was stopped another way. The
    task it runs in being cancelled stops it too.
    """
    try:
        task = asyncio.current_task()
    except RuntimeError:
        task = None  # no event loop runs here
    return bool(task is not None and task.cancelling()) or stop_was_asked_for(signal, raise_if_stopped)


def stop_was_asked_for(signal: Any, raise_if_stopped: Callable[[], None]) -> bool:
    """:func:`run_was_stopped` without the task, which a time limit on one call cancels too."""
    if signal is not None and _is_set(signal):
        return True
    try:
        raise_if_stopped()
    except BaseException:  # whatever it raises, it is the stop
        return True
    return False


def check_cancelled() -> None:
    """Raise :class:`Cancelled` if this code was stopped; otherwise do nothing.

    It was stopped when an event bound with :func:`cancel_scope` is set,
    when the host stopped the call (its stop button, the tool's cancel
    event), or when the host's checkpoint says so. Outside any of these it
    never raises.
    """
    if scope_cancelled():
        raise Cancelled("Cancelled by the caller")
    ev = _current_cancel.get()
    if ev is not None and _is_set(ev):
        raise Cancelled("Cancelled by user")
    _cancellation_check()


__all__ = [
    "Cancelled",
    "CancelledError",
    "OwnWorkCancelled",
    "cancel_scope",
    "check_cancelled",
    "on_cancel",
    "run_cancellation_check",
    "run_was_stopped",
    "scope_cancelled",
    "set_cancellation_check",
    "set_cancellation_waker",
    "stop_was_asked_for",
]
