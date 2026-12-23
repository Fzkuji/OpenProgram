"""Human turns take priority over automatic continuations in a conversation.

A client queue hint lives until admission or the grace period. An in-flight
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
_wakes: dict[str, dict[str, tuple[threading.Event, Callable[[], bool]]]] = {}


def _interrupt_locked(session_id: str) -> None:
    for interrupted, _ in _wakes.get(session_id, {}).values():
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


def user_waiting(session_id: str) -> bool:
    with _lock:
        return session_id in _waiting or session_id in _sending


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


def defer_for_user(session_id: str, grace_s: float) -> bool:
    with _lock:
        return _defer_locked(session_id, grace_s)


@contextmanager
def sending(session_id: str) -> Iterator[None]:
    """Cover the gap between receiving a send and reserving its slot."""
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
    """Register one wake, with the same cancellation check before and after waiting for a slot."""
    interrupted = threading.Event()

    def give_up() -> bool:
        # Never call the store or session reader under the priority lock.
        if not interrupted.is_set() and not allowed():
            interrupted.set()
        return interrupted.is_set()

    with _lock:
        if _defer_locked(session_id, USER_TURN_GRACE_S):
            interrupted.set()
        _wakes.setdefault(session_id, {})[owner] = (interrupted, give_up)
    try:
        yield give_up
    finally:
        with _lock:
            del _wakes[session_id][owner]
            if not _wakes[session_id]:
                del _wakes[session_id]


def wake_interrupted(session_id: str, owner: str) -> bool:
    """A host can block while reserving. Check again before admission."""
    with _lock:
        wake = _wakes.get(session_id, {}).get(owner)
    return wake is not None and wake[1]()
