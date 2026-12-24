"""Bringing the index of a collection up to its sources.

:func:`update` is a job of the Utility host (``operations/knowledge_updates``
starts it), so a document that uses up the memory or ends the reader does so in
a process of its own. What was read is written as it goes: an update that is
cancelled or cut off keeps it, and the next one goes on with the rest.

Only a file whose size or time changed is read again. A source that cannot be
reached, an unplugged drive or a server that is down, keeps its passages.
"""
from __future__ import annotations

import hashlib
import os
import sqlite3
import stat
import time
from collections.abc import Callable
from typing import Any

from openprogram.host._platform.disk_space import is_disk_full
from openprogram.host._platform.filesystem import filesystem_path
from openprogram.state.knowledge import collections as store
from openprogram.state.knowledge.collections import FILE, FOLDER, NOTE, PAGE, Collection, Source
from openprogram.state.knowledge.index import FAILED, PARTIAL, Document, KnowledgeIndex, page_wait
from openprogram.state.knowledge.search import stamp_of
from openprogram.state.knowledge.update_lock import update_lock

from . import reading

#: Files of one folder that are read, the first by path.
MOST_FILES = 50_000
#: Why the passages of a folder without any file are kept.
EMPTY_FOLDER = "the folder is empty; its drive may not be connected. Update takes its documents out"
#: Passages held before they are written, and the longest time they wait.
_BATCH, _BATCH_SECONDS = 200, 2.0
_LIST_SECONDS = 90.0
_REPORT_SECONDS = 0.2
#: ``OFFLINE`` and ``RECALL_ON_DATA_ACCESS`` of Windows: the content is in a cloud folder, and opening it downloads it.
_NOT_HERE = 0x1000 | 0x400000

#: One file to look at: its source, path, stat, and whether the source names the file itself.
_Found = tuple[str, str, os.stat_result, bool]


class _Told:
    """How far the update is, said at most every :data:`_REPORT_SECONDS`."""

    def __init__(self, report: Callable[[dict[str, Any]], object], collection: str) -> None:
        self._report = report
        self._at = 0.0
        self.value: dict[str, Any] = {"collection": collection, "phase": "listing", "done": 0, "total": 0, "file": "",
                                      "page": 0, "pages": 0}

    def say(self, **facts: Any) -> None:
        turned = facts.get("phase", self.value["phase"]) != self.value["phase"]
        if "file" in facts:
            self.value.update(page=0, pages=0)
        self.value.update(facts)
        now = time.monotonic()
        if turned or now - self._at >= _REPORT_SECONDS:
            self._at = now
            self._report(dict(self.value))


def update(collection: str, every: bool = False, starting: Callable[[Any], bool] = lambda _path: True,
           report: Callable[[dict[str, Any]], object] = lambda _value: None) -> dict[str, Any]:
    """Read what is new in ``collection``, an id. ``every`` also fetches each web page and tries again
    what could not be read before.

    The answer counts the documents ``read``, ``failed`` and ``gone``. It is
    ``{"error": {"code", "message"}}`` when the index could not be written.
    """
    told = _Told(report, collection)
    told.say()
    try:
        store.get(collection)
        folder = store.folder_of(collection)
        with update_lock(folder, lambda: told.say(phase="waiting")):
            index = KnowledgeIndex.at(folder)
            outcome = _Update(store.get(collection), index, every, starting, told).run()
            index.ended(outcome)
    except store.KnowledgeError as error:       # removed meanwhile
        return {"error": {"code": error.code, "message": str(error)}}
    except (OSError, sqlite3.Error) as error:
        full = is_disk_full(error)
        return {"error": {"code": "disk_full" if full else "failed",
                          "message": "The disk is full." if full else f"{type(error).__name__}: {error}"}}
    finally:
        starting(None)
    return outcome


class _Update:
    def __init__(self, collection: Collection, index: KnowledgeIndex, every: bool,
                 starting: Callable[[Any], bool], told: _Told) -> None:
        self.collection, self.index, self.every, self.starting, self.told = collection, index, every, starting, told
        self.counts = {"read": 0, "failed": 0, "gone": 0}
        self._batch: list[Document] = []
        self._held = 0
        self._since = time.monotonic()

    def run(self) -> dict[str, Any]:
        self.index.begin()
        summary = self.index.summary()["sources"]
        wanted = {source.id for source in self.collection.sources}
        dropped = [source for source in summary if source not in wanted]
        for source in dropped:
            self.index.drop_source(source)
        self.known = self.index.known()
        files, seen = self._files()
        pages = [source for source in self.collection.sources if source.kind == PAGE
                 and self._is_due(source, summary.get(source.id))]
        self._drop_gone(seen)
        todo = [found for found in files if self._is_new(found)]
        total = len(todo) + len(pages)
        for done, found in enumerate(todo):
            self.told.say(phase="reading", done=done, total=total, file=found[1])
            self._put(self._read(found))
        for done, source in enumerate(pages, len(todo)):
            self.told.say(phase="fetching", done=done, total=total, file=source.target)
            self._fetch(source)
        self._write()
        if dropped or self.every:
            self.told.say(phase="cleaning", done=total, total=total, file="")
            self.index.clean()
        return dict(self.counts)

    # -- what there is -----------------------------------------------------------

    def _files(self) -> tuple[list[_Found], dict[str, set[str] | None]]:
        """The files of all sources, each once, and by source the paths that are there (``None``: not known)."""
        files: list[_Found] = []
        there: dict[str, set[str] | None] = {}
        taken: set[str] = set()
        # A file added by itself belongs to that source, not to a folder that holds it too.
        for source in sorted(self.collection.sources, key=lambda one: one.kind == FOLDER):
            if source.kind == PAGE:
                continue
            if source.kind == FOLDER:
                there[source.id] = self._folder(source, files, taken)
                continue
            path = str(store.note_path(self.collection.id, source.id)) if source.kind == NOTE else source.target
            try:
                info = os.stat(filesystem_path(path))
            except OSError as error:
                there[source.id] = None
                self._found(source, "missing", _reason(error, "the file"))
                continue
            taken.add(os.path.normcase(path))
            files.append((source.id, path, info, True))
            there[source.id] = {path}
            self._found(source, "ready")
        return files, there

    def _folder(self, source: Source, files: list[_Found], taken: set[str]) -> set[str] | None:
        from openprogram.host._platform.ripgrep import ripgrep
        from openprogram.state.files.search_scope import SearchScope, SearchTimeout

        root = source.target
        try:
            with os.scandir(filesystem_path(root)) as entries:
                bare = next(entries, None) is None
        except OSError as error:
            self._found(source, "missing", _reason(error, "the folder"))
            return None
        if bare and not self.every and any(known[1] == source.id for known in self.known.values()):
            # What Linux leaves of a drive that is not mounted; the person's own update takes it as it is.
            self._found(source, "missing", EMPTY_FOLDER)
            return None
        self.told.say(phase="listing", file=root)
        scope = SearchScope(root)
        try:
            names = scope.rg_files(ripgrep(), _LIST_SECONDS)
        except SearchTimeout:
            names = None
        if names is None:
            names = scope.walk(86_400, lambda: self.told.say(file=root))
        kept: list[str] = []
        left_out = 0
        for name in names:
            if reading.is_left_out(name.rpartition("/")[2]):
                left_out += 1
            else:
                kept.append(name)
        kept.sort()
        there: set[str] = set()
        for name in kept[:MOST_FILES]:
            path = scope.absolute(name)
            key = os.path.normcase(path)
            if key in taken:
                continue
            try:
                info = os.stat(filesystem_path(path))
            except OSError:     # gone since it was listed
                continue
            if stat.S_ISREG(info.st_mode):
                taken.add(key)
                there.add(path)
                files.append((source.id, path, info, False))
                if not len(files) % 500:
                    self.told.say(file=path)
        more = f"it has {len(kept):,} files; the first {MOST_FILES:,} are read" if len(kept) > MOST_FILES else ""
        self._found(source, "ready", more, left_out)
        return there

    def _found(self, source: Source, state: str, reason: str = "", left_out: int = 0) -> None:
        self.index.found(source.id, state, reason, left_out=left_out)

    def _drop_gone(self, there: dict[str, set[str] | None]) -> None:
        closed: dict[str, bool] = {}
        gone = [path for path, (_id, source, _stamp, _state) in self.known.items()
                if there.get(source) is not None and path not in there[source] and not _is_closed(os.path.dirname(path), closed)]
        self.index.drop(gone)
        self.counts["gone"] = len(gone)

    def _is_new(self, found: _Found) -> bool:
        source, path, info, _named = found
        known = self.known.get(path)
        if known is None or known[1] != source or known[2] != stamp_of(info):
            return True
        # A document read in part is tried again too: the pages that are pictures may be readable now.
        return known[3] == "denied" or self.every and (known[3] in FAILED or known[3] == PARTIAL)

    # -- reading -----------------------------------------------------------------

    def _read(self, found: _Found) -> Document:
        source, path, info, named = found
        note = named and self.collection.source(source)
        title = note.title if note and note.kind == NOTE else os.path.basename(path)

        def failed(code: str, why: str) -> Document:
            return Document(source, path, title, stamp_of(info), code, why, info.st_size)

        if not named and getattr(info, "st_file_attributes", 0) & _NOT_HERE:
            return failed("away", "its content is in the cloud only; open it once, or keep the folder on this computer")
        if not self.starting(filesystem_path(path)):
            return failed("crashed", "reading it ended the reader twice: it is damaged, or it needs more than 2 GB of memory")
        try:
            got = reading.read_file(path, info.st_size, self.told.say)
        except reading.CannotRead as error:
            return failed(error.code, str(error))
        except FileNotFoundError:
            return failed("damaged", "it was deleted while the collection was updated")
        except OSError as error:
            return failed("denied", error.strerror or str(error))
        except (ValueError, KeyError, IndexError, TypeError, AttributeError, RecursionError, ArithmeticError,
                MemoryError, RuntimeError, LookupError) as error:
            # A reader's fault with one odd document ends the reading of that document only.
            return failed("damaged", f"it cannot be read ({type(error).__name__}: {error})"[:300])
        return Document(source, path, title if note and note.kind == NOTE else got.title, stamp_of(info),
                        got.state, got.reason, info.st_size, got.passages)

    def _put(self, document: Document) -> None:
        self.counts["failed" if document.state in FAILED else "read"] += 1
        self._batch.append(document)
        self._held += len(document.passages)
        if self._held >= _BATCH or time.monotonic() - self._since >= _BATCH_SECONDS:
            self._write()

    def _write(self) -> None:
        self.index.put(self._batch)
        self._batch, self._held, self._since = [], 0, time.monotonic()

    # -- web pages ---------------------------------------------------------------

    def _is_due(self, source: Source, known: dict[str, Any] | None) -> bool:
        return (self.every or not known or not known["documents"] and known["state"] != "failed"
                or time.time() - known["checked_at"] >= page_wait(known["state"]))

    def _fetch(self, source: Source) -> None:
        """Fetch a page and keep its text; without an answer what was kept before stays."""
        kept = store.page_path(self.collection.id, source.id)
        title = source.title or source.target
        try:
            title, text = reading.fetch_page(source.target)
        except reading.CannotRead as error:
            self._found(source, "failed", str(error))
            self.counts["failed"] += 1
            try:
                text = kept.read_text(encoding="utf-8")
            except OSError:
                return
        else:
            store.write_page(self.collection.id, source.id, text)
            store.set_source_title(self.collection.id, source.id, title)
            self._found(source, "ready")
        stamp = hashlib.sha256(f"{title}\0{text}".encode("utf-8", "replace")).hexdigest()[:32]
        known = self.known.get(source.target)
        if known is not None and known[1] == source.id and known[2] == stamp:
            return
        got = reading.page_passages(title, text)
        self._put(Document(source.id, source.target, got.title, stamp, got.state, got.reason,
                           len(text.encode("utf-8", "replace")), got.passages))


def _is_closed(folder: str, seen: dict[str, bool]) -> bool:
    """Whether ``folder`` is there and cannot be listed, so that its files are not gone but out of reach."""
    if folder not in seen:
        try:
            with os.scandir(filesystem_path(folder)):
                seen[folder] = False
        except (FileNotFoundError, NotADirectoryError):
            seen[folder] = False
        except OSError:
            seen[folder] = True
    return seen[folder]


def _reason(error: OSError, what: str) -> str:
    if isinstance(error, (FileNotFoundError, NotADirectoryError)):
        return f"{what} is not there; it was moved or deleted, or its drive is not connected"
    if isinstance(error, PermissionError):
        return f"the system refuses to open {what}"
    return f"{what} cannot be reached ({error.strerror or type(error).__name__})"


__all__ = ["EMPTY_FOLDER", "MOST_FILES", "update"]
