"""The conversations that wait for the user: a question or an approval is open there.

Every question and approval is a durable wait (``runtime/execution/waits.py``),
and the sidebar list reads the state of all its rows at once, so the set is
kept here and read again only when a wait opens or ends. The row of a
conversation that joins or leaves it is told to every client.
"""
from __future__ import annotations

import logging
import threading
import time

from openprogram.host._platform import changes
from openprogram.state.store.session.session_store.index import ROWS_TOPIC

_log = logging.getLogger(__name__)

_lock = threading.Lock()
_waiting: frozenset[str] | None = None


def _read() -> frozenset[str]:
    from openprogram.runtime.execution import default_store
    from openprogram.runtime.execution.waits import DurableWaitStore

    store = default_store()
    now = time.time()
    found: set[str] = set()
    for wait in DurableWaitStore(store).list_open():
        if wait.expires_at and wait.expires_at <= now:
            continue
        # A helper forked into a conversation of its own asks in its caller's.
        asked_in = wait.request.get("asked_in_session")
        if not asked_in:
            execution = store.get_execution(wait.execution_id)
            asked_in = execution.session_id if execution is not None else None
        if asked_in:
            found.add(str(asked_in))
    return frozenset(found)


def waiting_session_ids() -> frozenset[str]:
    """The conversations with an open question or approval."""
    global _waiting
    with _lock:
        if _waiting is None:
            from openprogram.runtime.execution.waits import register_wait_change_listener
            register_wait_change_listener(_wait_changed)
            try:
                _waiting = _read()
            except Exception:
                # The list is drawn without the mark; the next change of a wait reads them again.
                _log.warning("the open questions could not be read", exc_info=True)
                _waiting = frozenset()
        return _waiting


def _wait_changed(_event: str, _wait_id: str, _execution_id: str) -> None:
    global _waiting
    with _lock:
        before = _waiting or frozenset()
        _waiting = after = _read()
    changed = before ^ after
    if changed:
        changes.signal(ROWS_TOPIC, *changed)


__all__ = ["waiting_session_ids"]
