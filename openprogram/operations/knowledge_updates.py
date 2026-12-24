"""Updates of the knowledge collections, one after another, in a process of their own.

:func:`update_soon` puts collections in the queue and returns; a thread has
them updated by the Utility host's ``knowledge`` process. :func:`running` says how
far each is, :func:`cancel` takes one out or ends it. Nothing runs while the
queue is empty, and nothing begins at the Worker's start: an update that was cut
off goes on when its collection is searched, or when the person asks for it.

:func:`update_and_wait` is the same for the command line, which has no Worker.
:func:`view` is a collection as every client shows it.
"""
from __future__ import annotations

import logging
import os
import sqlite3
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

from openprogram.host._platform import changes
from openprogram.state.knowledge import collections as store
from openprogram.state.knowledge.collections import NOTE, PAGE, TOPIC, Collection, KnowledgeError
from openprogram.state.knowledge.index import KnowledgeIndex, page_wait
from openprogram.state.knowledge.update_lock import is_updating

_log = logging.getLogger(__name__)

SETTING = "knowledge.automatic_update"
#: A search has its collection updated again when the last look at the sources is older than this.
DUE_SECONDS = 600.0

_FAILED = {
    "crashed": "The reading process ended several times. The log says more.",
    "interrupted": "OpenProgram stopped before the update was finished.",
}


@dataclass(eq=False)
class _Update:
    collection: str
    every: bool
    queued_at: float
    host: Any = None
    cancelled: bool = False


_lock = threading.Lock()
_queue: list[_Update] = []
_now: _Update | None = None
_worker: threading.Thread | None = None
#: Why the last update of a collection failed in this process, by its id, and when.
_failed: dict[str, tuple[dict[str, str], float]] = {}


def update_soon(collections: Iterable[str], *, every: bool = False) -> None:
    """Update these collections, by id. One that waits already is not queued twice; one that is being updated is
    updated once more, because its sources may have changed since."""
    global _worker
    with _lock:
        for collection in dict.fromkeys(collections):
            waiting = next((one for one in _queue if one.collection == collection), None)
            if waiting is not None:
                waiting.every = waiting.every or every
            else:
                _queue.append(_Update(collection, every, time.time()))
        if _queue and _worker is None:
            _worker = threading.Thread(target=_work, name="knowledge-update", daemon=True)
            _worker.start()
    changes.signal(TOPIC)


def _work() -> None:
    global _now, _worker
    while True:
        with _lock:
            if not _queue:
                _now = _worker = None
                return
            now = _now = _queue.pop(0)
        failed = None
        try:
            failed = _update(now).get("error")
        except Exception as error:  # noqa: BLE001 - the page says why, and the next one is updated
            _log.warning("knowledge collection %s was not updated", now.collection, exc_info=True)
            failed = {"code": "failed", "message": f"{type(error).__name__}: {error}"}
        if failed and failed["code"] == "cancelled":
            _note_stopped(now.collection)
        with _lock:
            _now = None
            if failed and failed["code"] not in ("cancelled", "not_found"):
                _failed[now.collection] = failed, time.time()
            else:
                _failed.pop(now.collection, None)
        changes.signal(TOPIC, now.collection)
        try:
            store.clean_up()
        except OSError:
            _log.debug("removed collections are not deleted yet", exc_info=True)


def _update(now: _Update) -> dict[str, Any]:
    from openprogram.operations.utility_host.service import JobFailed, own_process

    try:
        with own_process("knowledge") as host:
            now.host = host
            if now.cancelled:
                raise JobFailed("knowledge.update", "stopping")
            return host.call("knowledge.update", {"collection": now.collection, "every": now.every})
    except JobFailed as error:
        code = error.code if error.code != "stopping" else "cancelled" if now.cancelled else "interrupted"
        return {"error": {"code": code, "message": _FAILED.get(code, str(error))}}


def update_and_wait(collection: str, *, every: bool = False,
                    progress: Callable[[dict[str, Any]], None] = lambda _value: None) -> dict[str, Any]:
    """Update one collection now and answer as ``updating.update`` does. ``KeyboardInterrupt`` ends it."""
    now = _Update(collection, every, time.time())
    done: list[dict[str, Any]] = []

    def run() -> None:
        try:
            done.append(_update(now))
        except Exception as error:  # noqa: BLE001 - said by the caller
            done.append({"error": {"code": "failed", "message": f"{type(error).__name__}: {error}"}})

    thread = threading.Thread(target=run, name="knowledge-update-now", daemon=True)
    thread.start()
    try:
        while thread.is_alive():
            thread.join(0.2)
            said = now.host.progress("knowledge.update") if now.host is not None else None
            if said:
                progress(said)
    except KeyboardInterrupt:
        _end(now)
        thread.join(5.0)
        _note_stopped(collection)
        raise
    return done[0]


def _note_stopped(collection: str) -> None:
    """Note that the person ended the update: only the person begins it again."""
    try:
        KnowledgeIndex.at(store.folder_of(store.get(collection).id)).stopped()
    except (KnowledgeError, OSError, sqlite3.Error):    # removed meanwhile, or the disk is full
        _log.debug("the end of the update of %s is not noted", collection, exc_info=True)


def _end(now: _Update) -> None:
    now.cancelled = True
    if now.host is not None:
        now.host.begin_stop()


def cancel(collection: str) -> bool:
    """End the update of a collection, or take it out of the queue; whether there was one.
    What it has read stays."""
    with _lock:
        found = [one for one in _queue if one.collection == collection]
        for one in found:
            _queue.remove(one)
        now = _now if _now is not None and _now.collection == collection else None
    if now is not None:
        _end(now)
    if found:
        _note_stopped(collection)
        changes.signal(TOPIC, collection)
    return bool(found or now)


def running(collection: str) -> dict[str, Any] | None:
    """How far the update of a collection is: ``phase``, ``done`` of ``total`` documents and the ``file`` it is at.
    ``None`` when it is neither updated nor waiting in this process."""
    with _lock:
        now = _now
        waiting = any(one.collection == collection for one in _queue)
    if now is not None and now.collection == collection:
        said = now.host.progress("knowledge.update") if now.host is not None else None
        return said or {"collection": collection, "phase": "listing", "done": 0, "total": 0, "file": ""}
    return {"collection": collection, "phase": "queued", "done": 0, "total": 0, "file": ""} if waiting else None


def update_if_due(collections: Iterable[Collection]) -> list[str]:
    """Have collections updated that a search used and whose sources were not looked at for a while; their ids.

    Only in the Worker: a command ends before an update would.
    """
    from openprogram.state.settings import setting_value

    if not _in_worker() or setting_value(SETTING) is False:
        return []
    due = [item.id for item in collections if running(item.id) is None and _is_due(item)]
    if due:
        update_soon(due)
    return due


def _in_worker() -> bool:
    return os.environ.get("OPENPROGRAM_WORKER_PROCESS_PID") == str(os.getpid())


def _is_due(item: Collection) -> bool:
    failed = _failed.get(item.id)
    if failed is not None and time.time() - failed[1] < DUE_SECONDS:
        return False
    if not item.sources:
        return False
    index = KnowledgeIndex.existing(store.folder_of(item.id))
    if index is None:
        return True
    summary = index.summary()
    if summary["stopped"]:
        return False
    now = time.time()
    return summary["begun"] or any(
        now - found.get("checked_at", 0) >= (page_wait(found.get("state", "")) if source.kind == PAGE else DUE_SECONDS)
        for source in item.sources for found in (summary["sources"].get(source.id, {}),))


# -- what is shown ----------------------------------------------------------------


def view(item: Collection) -> dict[str, Any]:
    """A collection with what its index holds.

    ``status`` is ``empty`` (no sources), ``updating``, ``interrupted``, ``failed``,
    ``attention`` (a source or a document that could not be read) or ``ready``.
    """
    index = KnowledgeIndex.existing(store.folder_of(item.id))
    held = index.summary() if index is not None else {"begun": False, "stopped": False, "states": {}, "documents": 0, "passages": 0,
                                                      "size": 0, "sources": {}}
    now = running(item.id)
    if now is None and held["begun"] and is_updating(store.folder_of(item.id)):
        now = {"collection": item.id, "phase": "elsewhere", "done": 0, "total": 0, "file": ""}
    failed = _failed.get(item.id)
    sources = []
    for source in item.sources:
        found = held["sources"].get(source.id)
        sources.append({
            "id": source.id, "kind": source.kind, "target": source.target, "title": _title(source),
            "added_at": source.added_at, **({"state": "waiting", "reason": "", "checked_at": 0, "left_out": 0,
                                             "documents": 0, "not_read": 0, "passages": 0, "size": 0} | (found or {}))})
    not_read = held["documents"] - held["states"].get("ready", 0)
    waiting = any(source["state"] == "waiting" for source in sources)
    status = ("updating" if now else "failed" if failed else "empty" if not sources
              else "interrupted" if held["begun"] or waiting else "attention" if not_read
              or any(source["state"] != "ready" for source in sources) else "ready")
    return {
        "id": item.id, "name": item.name, "description": item.description, "everywhere": item.everywhere,
        "projects": list(item.projects), "agents": list(item.agents), "created_at": item.created_at,
        "updated_at": item.updated_at, "status": status, "running": now, "error": failed[0] if failed else None,
        "documents": held["documents"], "not_read": not_read, "passages": held["passages"], "size": held["size"],
        "stopped": held["stopped"], "checked_at": max((source["checked_at"] for source in sources), default=0), "sources": sources,
    }


def _title(source: store.Source) -> str:
    if source.title or source.kind in (NOTE, PAGE):
        return source.title or source.target
    return os.path.basename(source.target.rstrip("/\\")) or source.target


__all__ = ["DUE_SECONDS", "KnowledgeError", "SETTING", "cancel", "running", "update_and_wait", "update_if_due",
           "update_soon", "view"]
