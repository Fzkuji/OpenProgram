"""Brings the search rows and the facts of changed conversations up to date.

``search.sqlite`` gets what changed of a conversation since the last time, by its
stamp, and ``facts.json`` is made again when its values no longer hold. The stamps
come from the catalog, so what holds already opens no record. ``refresh`` is the one
function for it; who calls it depends on the process:

* a Worker sends the ids to the Utility host (``operations/utility_host/index_refresh``),
  whose child runs ``refresh_in_child``; with the host off the
  Worker runs ``refresh_here`` itself;
* any other process, such as a search on the command line, does it before it searches
  (``bring_up_to_date``).

docs/reference/design/runtime/operations/worker-processes.html#index-refresh
"""
from __future__ import annotations

import logging
import sqlite3
import time
from collections.abc import Callable, Collection, Iterable
from pathlib import Path
from typing import Any, Optional, TYPE_CHECKING

from openprogram.state.store.record.database import WAIT, Deleted, StoreError, close_here
from openprogram.state.store.record.record import RECORD, open_record
from .. import change_notices
from ..session_store.shared import UnfinishedRewindError

if TYPE_CHECKING:
    from ..session_store import SessionStore

_log = logging.getLogger(__name__)

#: The longest a query waits for its answer to include the last changes.
QUERY_WAIT_SECONDS = 0.3
#: The longest a search in a process without a refresher brings the index up to date.
HERE_SECONDS = 30.0

#: ``refresher(store, unindexed, wait)`` brings what changed, and the ``unindexed``
#: conversations, up to date for at most ``wait`` seconds; False for a store it does not
#: serve. A Worker sets one that asks another process; None does it in this one.
SearchRefresher = Callable[[Any, list[str], float], bool]
_refresher: Optional[SearchRefresher] = None


def set_search_refresher(refresher: Optional[SearchRefresher]) -> None:
    """Replace what brings the index up to date for a query; None restores the default."""
    global _refresher
    _refresher = refresher


def refresh(
    store: "SessionStore",
    changed: Iterable[str],
    deleted: Collection[str] = (),
    *,
    seconds: Optional[float] = None,
    starting: Optional[Callable[[Optional[Path]], bool]] = None,
    for_facts: bool = True,
    wait: float = WAIT,
) -> dict[str, Any]:
    """Bring the search rows and facts of ``changed`` up to date, in their order.

    Stops after ``seconds``, but not before the first one that needs reading. Answers
    ``left``, the ids it did not come to, and ``unread``, the ids that could not be read
    with the reason. ``starting`` is asked before a conversation is read
    (``utility_host/jobs.Job.reads_files``); ``wait`` is for another writer of the index.
    Without ``for_facts`` a conversation whose rows hold is not read. A failure of the
    index itself is raised.
    """
    deadline = float("inf") if seconds is None else time.monotonic() + seconds
    changed = list(changed)
    index = store.get_search_index()
    unread: dict[str, str] = {}
    read_one = False
    try:
        for session_id in deleted:
            index.forget(session_id, wait=wait)
        stamps = store.catalog.stamps()
        due = set(index.due({session_id: stamps[session_id] for session_id in changed if session_id in stamps}))
        # A record that is written now may be ahead of the catalog; its own stamp decides.
        due |= set(changed) & (stamps.keys() - store.catalog.stamps(at_rest=True).keys())
        for place, session_id in enumerate(changed):
            if read_one and time.monotonic() >= deadline:
                return {"left": changed[place:], "unread": unread}
            try:
                facts_due = for_facts and store.facts_for([session_id], wait=0)[session_id] is None
                if session_id not in due and not facts_due:
                    continue
                if starting is not None and not starting(store._session_dir(session_id) / RECORD):
                    unread[session_id] = "skipped"
                    continue
                if session_id in due:
                    record = open_record(session_id, root=store.conversations_path)
                    read_one = index.update(record, wait=wait) or read_one
                if facts_due:
                    read_one = True
                    store.conversation_facts(session_id)
            except (FileNotFoundError, Deleted):
                index.forget(session_id, wait=wait)
            except UnfinishedRewindError:
                unread[session_id] = "unfinished_rewind"
            except Exception as exc:  # noqa: BLE001 - the others are still brought up to date
                _log.warning("conversation %s was not indexed", session_id, exc_info=True)
                unread[session_id] = type(exc).__name__
    finally:
        if starting is not None:
            starting(None)
    return {"left": [], "unread": unread}


_child_store: Optional["SessionStore"] = None


def refresh_in_child(
    root: Optional[str], changed: list[str], deleted: list[str], seconds: float,
    starting: Optional[Callable[[Optional[Path]], bool]] = None,
) -> dict[str, Any]:
    """``refresh`` in the Utility host's child, which writes no conversation."""
    from ..session_store import SessionStore

    global _child_store
    change_notices.forbid_writes()
    if _child_store is None or (root is not None and str(_child_store.root_path) != root):
        _child_store = SessionStore(root and Path(root), read_only=True)
    try:
        return refresh(_child_store, changed, deleted, seconds=seconds, starting=starting)
    finally:
        # Windows moves no folder with an open file, and the Worker deletes a conversation by moving its folder.
        for session_id in changed:
            close_here(str(_child_store._session_dir(session_id) / RECORD))


def refresh_here(
    root: Optional[str], changed: list[str], deleted: list[str], seconds: float,
    starting: Optional[Callable[[Optional[Path]], bool]] = None,
) -> dict[str, Any]:
    """``refresh`` in the Worker, on the store it writes with. ``root`` is that store's."""
    from ..session_store import default_store

    return refresh(default_store(), changed, deleted, seconds=seconds, starting=starting)


def bring_up_to_date(store: "SessionStore", session_id: Optional[str] = None) -> None:
    """Before a query: include what changed, as far as the time allows.

    ``session_id`` limits it to the one conversation searched; only a process that
    brings the index up to date itself makes use of that.
    """
    index = store.get_search_index()
    stamps = store.catalog.stamps()
    store._look_for_other_writers()     # the refresher hears of this process's own writes
    if _refresher is not None and _refresher(store, index.unindexed(stamps), QUERY_WAIT_SECONDS):
        return
    due = index.due(stamps)
    gone = [id for id in due if id not in stamps]
    due = [id for id in due if id in stamps and session_id in (None, id)]
    try:
        refresh(store, due, gone, seconds=HERE_SECONDS, for_facts=False, wait=QUERY_WAIT_SECONDS)
    except (sqlite3.Error, StoreError, OSError):
        _log.warning("the search index was not brought up to date", exc_info=True)


__all__ = [
    "HERE_SECONDS", "QUERY_WAIT_SECONDS", "SearchRefresher", "bring_up_to_date", "refresh",
    "refresh_here", "refresh_in_child", "set_search_refresher",
]
