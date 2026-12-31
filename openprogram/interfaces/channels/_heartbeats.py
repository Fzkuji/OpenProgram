"""Channel adapter running marks.

Each channel adapter runs in its own daemon thread inside the worker
process. The channel supervisor (``operations/worker/runner.py``) stamps a
wall-clock time here when an adapter thread starts and clears it when the
thread ends, which the thread announces as it returns. The webui
``/api/channels/.../status`` endpoint reads the mark to answer "is this
adapter running?" without touching adapter code at all.

A running thread is not yet a working connection: the adapter's own loop
retries for hours without ending. So an adapter also says when it lost the
platform and when the platform answered again (``Channel.disconnected`` and
``Channel.connected``), and the endpoint answers "reconnecting" in between.

Every change that makes the status endpoint answer differently signals
``channels`` keyed ``<channel>:<account>`` (a mark when it appears, not on
a repeat stamp), so an open window reads the status when it changes
instead of on a timer.
"""
from __future__ import annotations

import threading
import time
from typing import Optional

from openprogram.host._platform.changes import publish, signal


_LOCK = threading.Lock()
_HEARTBEATS: dict[tuple[str, str], float] = {}
_STOPS: dict[tuple[str, str], str] = {}
_RETRIES: set[tuple[str, str]] = set()

#: A stamp this much newer than the last one is announced again.
STALE_AFTER_SECONDS = 30.0

publish("channels")


def _changed(channel: str, account_id: str) -> None:
    signal("channels", f"{channel}:{account_id}")

#: The adapter returned on its own: its login no longer works.
STOP_SIGNED_OUT = "signed_out"
#: The adapter could not be built, or its thread died on an error.
STOP_FAILED = "failed"


def heartbeat(channel: str, account_id: str, ts: Optional[float] = None) -> None:
    """Record that ``(channel, account_id)``'s adapter was alive at ``ts``."""
    now = ts if ts is not None else time.time()
    with _LOCK:
        previous = _HEARTBEATS.get((channel, account_id))
        _HEARTBEATS[(channel, account_id)] = now
    if previous is None or now - previous >= STALE_AFTER_SECONDS:
        _changed(channel, account_id)


def get_last_seen(channel: str, account_id: str) -> Optional[float]:
    """Return the last heartbeat timestamp, or ``None`` if never recorded."""
    with _LOCK:
        return _HEARTBEATS.get((channel, account_id))


def clear(channel: str, account_id: str) -> None:
    """Drop the heartbeat entry (called when the adapter thread exits)."""
    with _LOCK:
        removed = _HEARTBEATS.pop((channel, account_id), None)
    if removed is not None:
        _changed(channel, account_id)


def record_stop(channel: str, account_id: str, reason: str) -> None:
    """Remember why an adapter stopped for good, until the next start."""
    with _LOCK:
        previous = _STOPS.get((channel, account_id))
        _STOPS[(channel, account_id)] = reason
    if previous != reason:
        _changed(channel, account_id)


def get_stop(channel: str, account_id: str) -> Optional[str]:
    """Return why the adapter stopped, or ``None`` if it has not."""
    with _LOCK:
        return _STOPS.get((channel, account_id))


def clear_stop(channel: str, account_id: str) -> bool:
    """Forget a stop and a retry (a new adapter thread, or the platform
    answered); whether there was one."""
    key = (channel, account_id)
    with _LOCK:
        changed = key in _STOPS or key in _RETRIES
        _STOPS.pop(key, None)
        _RETRIES.discard(key)
    if changed:
        _changed(channel, account_id)
    return changed


def record_retry(channel: str, account_id: str) -> None:
    """The adapter has no connection and keeps trying; its thread is alive."""
    key = (channel, account_id)
    with _LOCK:
        new = key not in _RETRIES
        _RETRIES.add(key)
    if new:
        _changed(channel, account_id)


def is_retrying(channel: str, account_id: str) -> bool:
    """Return whether the adapter is trying to reach its platform again."""
    with _LOCK:
        return (channel, account_id) in _RETRIES
