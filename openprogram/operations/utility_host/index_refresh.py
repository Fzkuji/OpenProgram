"""The Worker's side of the search index and the conversation facts.

It sends ids to the ``index.refresh`` job and holds no text. What is due:

* a conversation that changed, at once; it is due again only after :data:`REREAD_FACTOR`
  times what reading it took, unless a query asks: a followed app writes every second;
* one a turn runs in, at most every :data:`RUNNING_SECONDS`, and once when the turn ends.
  Its streamed text does not count as a change, so its files are looked at instead;
* once the first page is served and then every :data:`SWEEP_SECONDS`, every conversation of
  the registry: other processes write too. The job skips those whose rows and facts hold;
* what a query or a reader of facts misses, before the rest. They wait for it a moment.

One thread sends one call after another and rests between calls nobody waits for as long as
the last one took.
"""
from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections import deque
from collections.abc import Callable, Collection, Iterable
from typing import Any, Optional

from openprogram.state.store.session.reading import index_refresh as reading
from openprogram.state.store.session.session_store import facts

_log = logging.getLogger(__name__)

RUNNING_SECONDS = 10.0
SWEEP_SECONDS = 600.0
REREAD_FACTOR = 5
#: How often the running turns are looked at while there are any.
WATCH_SECONDS = 1.0
#: One call takes this long, except for a conversation that takes longer.
STEP_SECONDS = 2.0
#: Ids of one call: their number, too, bounds what a crash or a new request waits for.
BATCH = 200
#: A conversation that could not be read is tried again after this long.
UNREAD_SECONDS = 60.0
#: After a failed call nothing is sent this long, twice as long after each further one.
RETRY_SECONDS = 5.0


def _call(args: dict[str, Any]) -> dict[str, Any]:
    from openprogram.state.relational import configured_relational_dialect

    if configured_relational_dialect() == "postgres":
        # The database takes the writes; a second process would only add its connections.
        return reading.refresh_here(**args)
    from .service import bulk

    return bulk.call("index.refresh", args)


class IndexRefresh:
    def __init__(self, store: Callable[[], Any], running: Callable[[], Collection[str]],
                 call: Callable[[dict[str, Any]], dict[str, Any]] = _call) -> None:
        self._get_store = store
        self._running = running
        self._call = call
        #: Guards what follows and tells who waits that a call ended.
        self._cond = threading.Condition()
        self._thread: Optional[threading.Thread] = None
        self._stopping = False
        #: Ids to send and from when on, and those somebody waits for.
        self._due: dict[str, float] = {}
        self._asked: set[str] = set()
        #: Those whose turn ended since they were last sent: their rest does not count.
        self._ended: set[str] = set()
        self._deleted: set[str] = set()
        #: The ids of the call now running, and those of them that were due.
        self._sent: frozenset[str] = frozenset()
        self._sent_as_due: frozenset[str] = frozenset()
        #: What is only looked at because all are, not sent yet; and when all are again.
        self._sweep: deque[str] = deque()
        self._sweep_at = float("inf")
        #: No earlier than this an id is due again; and when what nobody waits for is sent.
        self._held: dict[str, float] = {}
        self._rest_until = 0.0
        self._failures = 0
        #: The conversations with a turn at the last look, and their files when they were sent.
        self._turns: frozenset[str] = frozenset()
        self._files: dict[str, str] = {}
        #: Why conversations could not be read, so that each reason is logged once.
        self._unread: dict[str, str] = {}

    # What the Worker asks for

    def search(self, store: Any, unindexed: list[str], wait: float) -> bool:
        """Before a query (``reading.SearchRefresher``)."""
        if store is not self._get_store():
            return False
        self._collect()
        with self._cond:
            now = time.monotonic()
            if len(unindexed) <= BATCH:
                for session_id in unindexed:
                    self._add(session_id, now)
            else:  # The index is new. What changed goes before this many, and nobody waits for them.
                known = {*self._sweep, *self._sent}
                self._sweep.extend(session_id for session_id in unindexed
                                   if session_id not in known and self._held.get(session_id, 0.0) <= now)
            for session_id in self._due.keys() - self._turns - self._unread.keys():
                self._due[session_id] = now
            asked = {session_id for session_id, due in self._due.items() if due <= now}
            asked |= self._sent_as_due - self._turns
        self._wait_for(asked, wait)
        return True

    def facts(self, store: Any, session_ids: list[str], wait: float) -> dict[str, Optional[dict]]:
        """For ``facts_for`` (``FactsRefresher``), which reads the files again afterwards."""
        if store is not self._get_store():
            return facts._refresh_here(store, session_ids, wait)
        self._collect()
        with self._cond:
            now = time.monotonic()
            for session_id in session_ids:
                self._add(session_id, now)
            asked = {session_id for session_id in session_ids if self._due[session_id] <= now + wait}
        self._wait_for(asked, wait)
        return {}

    async def run(self, stopping: asyncio.Event) -> None:
        """Also what nobody asked for, from the first page on until the Worker stops."""
        with self._cond:
            self._sweep_at = time.monotonic()
            self._start()
        self._wake()
        await stopping.wait()
        self.stop()

    def stop(self) -> None:
        with self._cond:
            self._stopping = True
            self._cond.notify_all()
            started = self._thread is not None
        if started:
            self._wake()

    # The one thread that sends

    def _start(self) -> None:
        if self._thread is None and not self._stopping:
            self._thread = threading.Thread(target=self._serve, name="openprogram-index-refresh", daemon=True)
            self._thread.start()

    def _wake(self) -> None:
        self._get_store()._search_changed.set()

    def _wait_for(self, asked: set[str], wait: float) -> None:
        if not asked:
            return
        with self._cond:
            self._asked |= asked
            self._start()
        self._wake()
        with self._cond:
            self._cond.wait_for(
                lambda: self._stopping or not (asked & (self._due.keys() | self._sent)), timeout=wait)
            self._asked -= asked  # What is left of it rests between calls like the others.

    def _serve(self) -> None:
        changed = self._get_store()._search_changed
        while not self._stopping:
            changed.clear()
            try:
                self._collect()
                ids, deleted, pause = self._next()
                if ids or deleted:
                    self._send(ids, deleted)
                    continue
            except Exception:  # noqa: BLE001 - a later look works again
                _log.exception("the search index is not brought up to date for now")
                pause = RETRY_SECONDS
            changed.wait(pause)

    def _add(self, session_id: str, now: float) -> None:
        """Make an id due. Called with the lock."""
        self._due[session_id] = min(self._due.get(session_id, float("inf")), max(now, self._held.get(session_id, 0.0)))

    def _collect(self) -> None:
        """Take in what changed since the last look."""
        store = self._get_store()
        with self._cond:
            now = time.monotonic()
            dirty, deleted = store._drain_search_queues()
            turns = frozenset(self._running())
            for session_id in self._turns - turns:
                self._ended.add(session_id)
                self._held.pop(session_id, None)
                self._files.pop(session_id, None)
                self._add(session_id, now)
            self._turns = turns
            for session_id in dirty:
                self._add(session_id, now)
            for session_id in turns - self._due.keys():
                if now >= self._held.get(session_id, 0.0):
                    files = reading.session_fingerprint(store, session_id)
                    if files != self._files.get(session_id):
                        self._add(session_id, now)
            for session_id in deleted:
                self._due.pop(session_id, None)
                self._held.pop(session_id, None)
                self._unread.pop(session_id, None)
            self._deleted.update(deleted)
            if now >= self._sweep_at:
                self._sweep_at = now + SWEEP_SECONDS
                listed = [str(row["id"]) for row in store.list_sessions(limit=None, include_archived=True)]
                self._sweep = deque(listed)
                self._deleted |= store.get_search_index().fingerprints().keys() - set(listed)

    def _next(self) -> tuple[list[str], list[str], Optional[float]]:
        """The ids of the next call and the deleted ones, or how long to wait for some."""
        with self._cond:
            now = time.monotonic()
            due = [session_id for session_id, at in self._due.items() if at <= now]
            ids = [session_id for session_id in due if session_id in self._asked]
            if not ids and now >= self._rest_until:
                # The registry names the newest conversation first.
                ids = due or [self._sweep.popleft() for _ in range(min(BATCH, len(self._sweep)))]
            del ids[BATCH:]
            if ids or (self._deleted and now >= self._rest_until):
                for session_id in ids:
                    self._due.pop(session_id, None)
                self._ended.difference_update(ids)
                deleted, self._deleted = list(self._deleted), set()
                self._sent = frozenset(ids)
                self._sent_as_due = self._sent.intersection(due)
                return ids, deleted, None
            at = min(self._due.values(), default=float("inf"))
            if self._sweep or self._deleted:
                at = now
            at = min(max(at, self._rest_until), self._sweep_at)
            if self._turns:
                at = min(at, now + WATCH_SECONDS)
            return [], [], None if at == float("inf") else max(0.0, at - now)

    def _send(self, ids: list[str], deleted: list[str]) -> None:
        from .service import JobFailed

        store = self._get_store()
        for session_id in self._turns & self._sent:
            self._files[session_id] = reading.session_fingerprint(store, session_id)
        root = str(store.root_path) if store._explicit_root else None
        began = time.monotonic()
        answer: dict[str, Any] = {}
        failed = None
        try:
            answer = self._call({"root": root, "changed": ids, "deleted": deleted, "seconds": STEP_SECONDS})
        except JobFailed as exc:
            failed = exc.code
        except Exception as exc:  # noqa: BLE001 - the index is out of date meanwhile, nothing is lost
            failed = type(exc).__name__
            _log.warning("the search index was not brought up to date", exc_info=True)
        now = time.monotonic()
        left = set(answer.get("left") or ())
        read = [session_id for session_id in ids if session_id not in left]
        with self._cond:
            self._sent = self._sent_as_due = frozenset()
            self._held = {session_id: at for session_id, at in self._held.items() if at > now}
            if failed is None:
                self._failures = 0
                self._rest_until = now + (now - began)
                # Only one conversation at most is begun after its time was over.
                for session_id in read:
                    self._held[session_id] = began + max(
                        RUNNING_SECONDS if session_id in self._turns else 0.0, REREAD_FACTOR * (now - began))
                    if session_id in self._due.keys() - self._ended:  # It changed while it was read.
                        self._due[session_id] = max(self._due[session_id], self._held[session_id])
                for session_id in ids:
                    if session_id in left:
                        self._add(session_id, now)
                self._note_unread(answer.get("unread") or {}, read, now)
            elif failed != "stopping":
                self._deleted.update(deleted)
                self._rest_until = now + min(SWEEP_SECONDS, RETRY_SECONDS * 2 ** min(self._failures, 10))
                self._failures += 1
                self._due.update(dict.fromkeys(ids, self._rest_until))
            else:
                self._stopping = True
            self._asked -= set(ids) - left
            self._cond.notify_all()

    def _note_unread(self, unread: dict[str, str], read: Iterable[str], now: float) -> None:
        """Log what could not be read, and leave it alone for a while."""
        for session_id in read:
            reason = unread.get(session_id)
            if reason is None:
                self._unread.pop(session_id, None)
                continue
            self._held[session_id] = now + UNREAD_SECONDS
            if self._unread.get(session_id) != reason:
                self._unread[session_id] = reason
                _log.warning("conversation %s is not in the search index: %s", session_id, reason)


_installed: Optional[IndexRefresh] = None


def install(running: Callable[[], Collection[str]]) -> IndexRefresh:
    """Searches and readers of facts in this Worker ask the Utility host from now on."""
    from openprogram.state.store.session import default_store

    global _installed
    uninstall()
    _installed = IndexRefresh(default_store, running)
    reading.set_search_refresher(_installed.search)
    facts.set_facts_refresher(_installed.facts)
    return _installed


def uninstall() -> None:
    global _installed
    if _installed is None:
        return
    reading.set_search_refresher(None)
    facts.set_facts_refresher(None)
    _installed.stop()
    _installed = None


__all__ = ["IndexRefresh", "install", "uninstall"]
