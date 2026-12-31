"""Human turns take priority over automatic continuations in a conversation.

A message that waits in the conversation (``waiting_messages``) goes first for
as long as it can start; the conversation says so, nothing is kept here. A
client queue hint lives until admission or the grace period. An in-flight
send has an exact lifetime. A wake that was waiting when a person sent or
stopped a turn stays interrupted even if the queue is empty at its next poll.
"""
from __future__ import annotations

import threading
import time
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager

USER_TURN_GRACE_S = 15.0

_lock = threading.Lock()
_waiting: dict[str, float | None] = {}
_sending: Counter[str] = Counter()
_wakes: dict[str, dict[str, threading.Event]] = {}


def _interrupt_locked(session_id: str) -> None:
    for interrupted in _wakes.get(session_id, {}).values():
        interrupted.set()


def interrupt_wakes(session_id: str) -> None:
    """A Stop of the foreground owner supersedes already waiting wakes."""
    with _lock:
        _interrupt_locked(session_id)


def note_user_waiting(session_id: str, waiting: bool) -> None:
    with _lock:
        if waiting:
            _waiting.setdefault(session_id, None)
            _interrupt_locked(session_id)
        else:
            _waiting.pop(session_id, None)


def _in_line(session_id: str, branch_id: str | None) -> bool:
    """Whether a message waits for the branch. It reads the conversation: never under the priority lock."""
    from openprogram.state.store.session import waiting_messages

    return waiting_messages.in_line(session_id, branch_id)


def user_waiting(session_id: str, branch_id: str | None = None) -> bool:
    with _lock:
        if session_id in _waiting or session_id in _sending:
            return True
    return _in_line(session_id, branch_id)


def _defer_locked(session_id: str, grace_s: float) -> bool:
    if session_id in _sending:
        return True
    if session_id not in _waiting:
        return False
    # The grace period starts on first deferral, not when the client queued.
    now = time.monotonic()
    deferred = _waiting[session_id]
    if deferred is None:
        deferred = now
        _waiting[session_id] = now
    if now - deferred < grace_s:
        return True
    del _waiting[session_id]
    return False


def defer_for_user(session_id: str, grace_s: float, branch_id: str | None = None) -> bool:
    """Whether a turn on ``branch_id`` (``None``: the selected branch) gives way. The grace period
    limits only what a client said it has; a message the conversation keeps starts by itself."""
    with _lock:
        if _defer_locked(session_id, grace_s):
            return True
    return _in_line(session_id, branch_id)


@contextmanager
def sending(session_id: str) -> Iterator[None]:
    """Cover a send from its receipt to the admission of its turn."""
    with _lock:
        _sending[session_id] += 1
        _interrupt_locked(session_id)
    try:
        yield
    finally:
        with _lock:
            _sending[session_id] -= 1
            if not _sending[session_id]:
                del _sending[session_id]


@contextmanager
def pending_wake(session_id: str, owner: str, allowed: Callable[[], bool]) -> Iterator[Callable[[], bool]]:
    """Register one wake; what it yields says whether to give up waiting for the branch."""
    interrupted = threading.Event()

    def give_up() -> bool:
        # Never call the store or session reader under the priority lock.
        if not interrupted.is_set() and not allowed():
            interrupted.set()
        return interrupted.is_set()

    with _lock:
        if _defer_locked(session_id, USER_TURN_GRACE_S):
            interrupted.set()
        _wakes.setdefault(session_id, {})[owner] = interrupted
    try:
        if _in_line(session_id, None):      # a wake runs on the selected branch
            interrupted.set()
        yield give_up
    finally:
        with _lock:
            del _wakes[session_id][owner]
            if not _wakes[session_id]:
                del _wakes[session_id]
