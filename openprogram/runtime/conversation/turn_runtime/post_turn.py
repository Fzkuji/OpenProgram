"""Bounded background work after the durable turn has been committed."""
from __future__ import annotations

import contextvars
import logging
import threading
from collections import deque
from collections.abc import Callable

from openprogram.runtime.conversation import side_work

_log = logging.getLogger(__name__)


class SessionJobs:
    """FIFO per session. Waiting sessions get a turn before a busy one repeats.

    A ready session has exactly one entry in the ready list. Running sessions
    stay off that list until their callback returns. No worker waits for a
    session lock or survives an empty ready list.
    """

    def __init__(self, *, workers: int = 4, capacity: int = 128):
        self._workers = workers
        self._capacity = capacity
        self._condition = threading.Condition()
        self._pending: dict[str, deque[Callable[[], None]]] = {}
        self._ready: deque[str] = deque()
        self._running = 0
        self._queued = 0

    def submit(self, session_id: str, callback: Callable[[str], None]) -> bool:
        if not session_id or not side_work.allowed():
            return False
        context = contextvars.copy_context()
        with self._condition:
            if self._queued >= self._capacity:
                _log.warning("memory queue full, deferring %s to idle scan", session_id)
                return False
            if session_id not in self._pending:
                if self._running < self._workers:
                    try:
                        threading.Thread(target=self._run, name="memory-turn-writer", daemon=True).start()
                    except RuntimeError:
                        _log.warning("writer unavailable, deferring %s to idle scan", session_id)
                        return False
                    self._running += 1
                self._pending[session_id] = deque()
                self._ready.append(session_id)
            self._pending[session_id].append(lambda: context.run(callback, session_id))
            self._queued += 1
            return True

    def _run(self) -> None:
        while True:
            with self._condition:
                if not self._ready:
                    self._running -= 1
                    self._condition.notify_all()
                    return
                sid = self._ready.popleft()
                job = self._pending[sid].popleft()
                self._queued -= 1
            try:
                job()
            except BaseException:
                # The callback runs on a dedicated worker. Cancellation
                # (asyncio.CancelledError, Cancelled, ExecInterrupt) must
                # end this job only, never orphan the other sessions.
                _log.exception("background write failed for %s", sid)
            finally:
                del job
                with self._condition:
                    if self._pending[sid]:
                        self._ready.append(sid)
                    else:
                        del self._pending[sid]

    def join(self) -> None:
        """Wait for this queue to drain outside the chat request path."""
        with self._condition:
            self._condition.wait_for(lambda: not self._running)


def _memory_write(session_id: str) -> None:
    """Offer the finished turn to memory (design/memory §"When writing
    happens": one call per turn, after it is persisted).

    Usually cheap — the provider counts what this session has left
    unwritten and does nothing until a batch is worth a model call. The
    turn's text is not passed: the provider reads the conversation back
    out of the session store, which is durable and ordered. Without the
    session id it can do nothing at all: that is what identifies the
    thread whose turns are being counted. Best-effort, memory never
    takes a turn down with it.

    Not in a process that holds side work (``side_work.held``, an
    ``openprogram --print`` run): a batch that crosses the threshold is a
    model run, which would be model work the command did not ask for and
    could be cut off mid-write when the command leaves. The idle watcher
    of the next worker folds the conversation in instead."""
    if not session_id:
        return
    if not side_work.allowed():
        return
    from openprogram.runtime.context.session_database import default_db

    if (default_db().get_session(session_id) or {}).get("private"):
        return
    from openprogram.state.memory import (
        MemoryWriteFailureCode,
        classify_memory_write_failure,
        get_backend,
    )
    from openprogram.state.memory.runtime.writer_status import (
        record_active_workspace_failure,
    )

    try:
        provider = get_backend()
    except Exception:
        record_active_workspace_failure(
            MemoryWriteFailureCode.MEMORY_PROVIDER_RESOLUTION_FAILED,
            retryable=False,
        )
        _log.debug("memory provider unavailable", exc_info=True)
        return
    try:
        left = provider.write(session_id=session_id)
    except Exception as exc:
        failure = classify_memory_write_failure(exc)
        record_active_workspace_failure(
            failure.reason_code,
            retryable=failure.retryable,
        )
        _log.debug("memory write failed for %s", session_id, exc_info=True)
        return
    if left is not None:
        record_active_workspace_failure(
            getattr(left, "reason_code", None),
            retryable=left.retryable,
        )
        # Nothing to do about it here — the next turn comes back around,
        # and the idle watcher is what finally has to finish the session.
        _log.debug("memory write incomplete for %s (%s)", session_id, left.reason)
