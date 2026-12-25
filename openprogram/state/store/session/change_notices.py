"""What this process tells itself about the conversations it writes, and whether it may write them.

After each committed write of a conversation the store says which nodes and
which fields it touched (:func:`tell`). When it finds that another process
wrote one, it says only that (:func:`report_foreign_change`).
"""
from __future__ import annotations

import logging
import os
from collections.abc import Callable, Iterable
from typing import Optional

_log = logging.getLogger(__name__)

#: A conversation's nodes or fields were written in this process, keyed by the
#: session (``host/_platform/changes.py``).
RECORDS_TOPIC = "session.records"
#: What the shown branch of a conversation holds moved in this process: its head
#: went to another message, or messages were deleted, withdrawn or brought back.
LINE_MOVED_TOPIC = "session.line_moved"
#: ``observer(session_id, kind, node_ids, changed_keys)``; the kinds are
#: ``node.put``, ``node.patch``, ``node.delete`` and ``meta.patch``.
RecordObserver = Callable[[str, str, tuple[str, ...], frozenset[str]], None]
Notice = tuple[str, tuple[str, ...], frozenset[str]]

_record_observer: Optional[RecordObserver] = None
_record_observer_pid: Optional[int] = None
_foreign_change_observer: Optional[Callable[[str], None]] = None
_writes_forbidden = False


class ConversationWriteForbidden(RuntimeError):
    """A conversation was to be written in a process that only reads them."""


def set_record_observer(observer: Optional[RecordObserver]) -> None:
    """``observer`` is called after each write of a conversation that is not the text of a running reply."""
    global _record_observer, _record_observer_pid
    _record_observer = observer
    _record_observer_pid = os.getpid()


def set_foreign_change_observer(observer: Optional[Callable[[str], None]]) -> None:
    """``observer(session_id)`` when this process finds another process's writes."""
    global _foreign_change_observer
    _foreign_change_observer = observer


def report_foreign_change(session_id: str) -> None:
    observer = _foreign_change_observer
    if observer is not None:
        observer(session_id)


def tell(session_id: str, notices: Iterable[Notice]) -> None:
    """Hand the observer what one committed write changed, on the writer's thread. A forked child has no observer."""
    observer = _record_observer
    if observer is None or os.getpid() != _record_observer_pid:
        return
    for kind, ids, keys in notices:
        try:
            observer(session_id, kind, ids, keys)
        except Exception:  # noqa: BLE001 - the write is already durable
            _log.exception("the observer of conversation writes failed")


def line_moved(notices: Iterable[Notice]) -> bool:
    """Whether one of these writes moved the shown branch (:data:`LINE_MOVED_TOPIC`)."""
    return any(kind == "node.delete" or (kind == "meta.patch" and not keys.isdisjoint(("head_id", "hidden")))
               for kind, _ids, keys in notices)


def forbid_writes() -> None:
    """From here on this process, and what it forks, writes no conversation.

    For a process that reads conversations to derive something from them. The
    catalog and the search index are derived and stay writable.
    """
    global _writes_forbidden
    _writes_forbidden = True


def check_may_write(session_id: str) -> None:
    if _writes_forbidden:
        raise ConversationWriteForbidden(f"this process only reads conversations, and was to write {session_id}")


__all__ = [
    "ConversationWriteForbidden", "LINE_MOVED_TOPIC", "Notice", "RECORDS_TOPIC", "RecordObserver", "check_may_write",
    "forbid_writes", "line_moved", "report_foreign_change", "set_foreign_change_observer", "set_record_observer", "tell",
]
