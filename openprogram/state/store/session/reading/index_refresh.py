"""Brings the search rows and the facts of changed conversations up to date.

One read of a conversation writes both: its rows in ``search_index.sqlite`` and
``checkpoint/facts.json``. The node index a page opens the conversation from
(``checkpoint/nodes.json``) is brought up to date first when it is missing or far
behind. What holds already costs a look at the files. ``refresh`` is
the one function for it; who calls it depends on the process:

* a Worker sends the ids to the Utility host (``operations/utility_host/index_refresh``),
  whose child runs ``refresh_in_child``; with the host off or PostgreSQL configured the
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

from ..files.session_log import SessionLog
from .search import _visible_searchable_rows
from .search_index import is_corruption, session_fingerprint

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
) -> dict[str, Any]:
    """Bring the rows and facts of ``changed`` up to date, in their order.

    Stops after ``seconds``, but not before the first one that needs reading. Answers
    ``left``, the ids it did not come to, and ``unread``, the ids that could not be read
    with the reason. ``starting`` is asked before a conversation's files are read
    (``utility_host/jobs.Job.reads_files``). Without ``for_facts`` a conversation whose rows
    hold is not read. A failure of the index itself is raised.
    """
    from ..session_store.shared import UnfinishedRewindError

    deadline = float("inf") if seconds is None else time.monotonic() + seconds
    changed = list(changed)
    index = store.get_search_index()
    unread: dict[str, str] = {}
    read_one = False
    try:
        index.delete_sessions(deleted)
        written_from = index.fingerprints()
        if not written_from and changed:
            index.prepare()  # An earlier version's rows are converted, not written again.
            written_from = index.fingerprints()
        for place, session_id in enumerate(changed):
            if read_one and time.monotonic() >= deadline:
                return {"left": changed[place:], "unread": unread}
            rows_hold = written_from.get(session_id) == session_fingerprint(store, session_id)
            try:
                log = SessionLog(store._session_dir(session_id))
                nodes_due = for_facts and log.nodes_due()
                if rows_hold and not nodes_due and not (
                        for_facts and store.facts_for([session_id], wait=0)[session_id] is None):
                    continue
                if starting is not None and not starting(store._session_dir(session_id) / "main.jsonl"):
                    unread[session_id] = "skipped"
                    continue
                read_one = True
                if nodes_due:
                    log.write_nodes()
                with store.passing_through(session_id):
                    store._open(session_id)  # In memory from here on, so both use this one read.
                    # Answers from the file while that holds; it is written otherwise.
                    store.conversation_facts(session_id)
                    if not rows_hold:
                        index._reindex_one(store, session_id, visible_extractor=_visible_searchable_rows)
            except sqlite3.Error:
                raise
            except UnfinishedRewindError:
                unread[session_id] = "unfinished_rewind"
            except Exception as exc:  # noqa: BLE001 - the others are still brought up to date
                _log.warning("conversation %s was not indexed", session_id, exc_info=True)
                unread[session_id] = type(exc).__name__
    except sqlite3.DatabaseError as exc:
        if is_corruption(exc):
            _log.warning("the search index is damaged and is made again: %s", exc)
            index.discard()
        raise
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
    from openprogram.state.store.session.files import session_log
    from ..session_store import SessionStore

    global _child_store
    session_log.forbid_writes()
    if _child_store is None or (root is not None and str(_child_store.root_path) != root):
        _child_store = SessionStore(root and Path(root), read_only=True)
    _child_store.get_search_index().open_file()
    return refresh(_child_store, changed, deleted, seconds=seconds, starting=starting)


def refresh_here(
    root: Optional[str], changed: list[str], deleted: list[str], seconds: float,
    starting: Optional[Callable[[Optional[Path]], bool]] = None,
) -> dict[str, Any]:
    """``refresh`` in the Worker, on the store it writes with. ``root`` is that store's."""
    from ..session_store import default_store

    store = default_store()
    store.get_search_index().open_file()
    return refresh(store, changed, deleted, seconds=seconds, starting=starting)


def bring_up_to_date(store: "SessionStore", session_id: Optional[str] = None) -> None:
    """Before a query: include what changed, as far as the time allows.

    ``session_id`` limits it to the one conversation searched; only a process that
    brings the index up to date itself makes use of that.
    """
    index = store.get_search_index()
    listed = store.list_sessions(limit=None, include_archived=True)
    if _refresher is not None and _refresher(store, index.unindexed(listed), QUERY_WAIT_SECONDS):
        return
    ids = [str(row["id"]) for row in listed if row.get("id")]
    _changed, deleted = store._drain_search_queues()
    deleted = {*deleted, *(index.fingerprints().keys() - set(ids))}
    if session_id is not None:
        ids = [session_id] if session_id in ids else []
    try:
        refresh(store, ids, deleted, seconds=HERE_SECONDS, for_facts=False)
    except sqlite3.Error:
        _log.warning("the search index was not brought up to date", exc_info=True)


__all__ = [
    "HERE_SECONDS", "QUERY_WAIT_SECONDS", "SearchRefresher", "bring_up_to_date", "refresh",
    "refresh_here", "refresh_in_child", "set_search_refresher",
]
