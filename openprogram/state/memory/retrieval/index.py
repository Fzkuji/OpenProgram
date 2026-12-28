"""``topics.sqlite``: the words of every Topic file, kept beside the memory.

It lies in the runtime directory of a workspace, holds only what the files
say and can be deleted at any time. A search reads the entries of its own
words and splits no paragraph again, and the file outlives the process: a new
Worker, a Program and the CLI find it ready.

:meth:`TopicIndex.follow` compares each file's time and size with those it was
read at, because people and Git edit the files too. A file that differs is read
again and its entries are replaced; one that a write only moved is recognised
by its content. The memory writer calls it when it has installed its files.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
import threading
import time
from collections.abc import Iterable, Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any, NamedTuple

from openprogram.state.store.catalog.derived import STATE, Derived, set_state
from openprogram.state.store.record.database import Transaction

from ..management import ownership
from ..markdown.parser import read_topic_file, settle_ids
from ..workspace_layout import ensure_runtime_dir, runtime_dir
from .events import MemoryEvent, temporal_bounds, unit_events
from .words import RULE as WORDS_RULE, tokenize

_log = logging.getLogger(__name__)

#: Raised when the same file gives other events or words: every file is then read again.
RULE = f"1.{WORDS_RULE}"
#: Files of one transaction, so that a search in another process waits for no more than these.
_PAGE = 100
#: How often the files are listed again when an install exchanged them meanwhile.
_LISTINGS = 3
#: A file or folder that raises one of these has nothing to index; after any other error (too many open files, a
#: network volume) nothing is known about it.
_NOT_THERE = (FileNotFoundError, NotADirectoryError, PermissionError)
_CONTENTLESS = "content='', contentless_delete=1, " if sqlite3.sqlite_version_info >= (3, 43) else ""

_TABLES = f"""
{STATE};
-- A Topic file as it was read. ``ids`` are its own block IDs, ``clashes`` those an earlier file holds.
CREATE TABLE file(
  id INTEGER PRIMARY KEY, path TEXT NOT NULL UNIQUE, stamp TEXT NOT NULL, sha256 TEXT NOT NULL, ids TEXT NOT NULL,
  cited INTEGER NOT NULL, outside INTEGER NOT NULL, clashes TEXT NOT NULL);
CREATE TABLE held(memory_id TEXT NOT NULL, file INTEGER NOT NULL, PRIMARY KEY(memory_id, file)) WITHOUT ROWID;
CREATE INDEX held_file ON held(file);

-- What a search returns. ``length`` counts the words of its row in ``words``. No number is used twice.
CREATE TABLE event(
  id INTEGER PRIMARY KEY AUTOINCREMENT, file INTEGER NOT NULL, length INTEGER NOT NULL, cited INTEGER NOT NULL, line INTEGER NOT NULL,
  date TEXT NOT NULL, path TEXT NOT NULL, event_id TEXT NOT NULL, content TEXT NOT NULL, headings TEXT NOT NULL,
  dates TEXT NOT NULL, refs TEXT NOT NULL, origin TEXT NOT NULL);
CREATE INDEX event_file ON event(file);
CREATE INDEX event_date ON event(date) WHERE date<>'';
-- The time an event names, from ``first`` up to but not including ``after``.
CREATE TABLE moment(event INTEGER NOT NULL, first TEXT NOT NULL, after TEXT NOT NULL);
CREATE INDEX moment_event ON moment(event);

CREATE VIRTUAL TABLE words USING fts5(content, place, dates, {_CONTENTLESS}tokenize='ascii');
CREATE VIRTUAL TABLE occurrence USING fts5vocab(words, 'instance');
CREATE VIRTUAL TABLE vocabulary USING fts5vocab(words, 'row')
"""

EVENT = "event_id, path, line, headings, date, dates, content, refs, origin"


def event_of(row: Iterable[Any]) -> MemoryEvent:
    """The event of a row with the columns ``EVENT``."""
    event_id, path, line, headings, date, dates, content, refs, origin = row
    return MemoryEvent(event_id, path, line, json.loads(headings), date, json.loads(dates), content,
                       json.loads(refs), origin)


def place_words(event: MemoryEvent) -> str:
    """Where an event stands: the path under ``topics/`` and the headings."""
    return f"{event.path.removeprefix('topics/')} {' '.join(event.headings)}"


class _Topic(NamedTuple):
    """One file as it was read."""

    path: str
    stamp: str
    entry: dict[str, Any]       # ``ownership.file_entry``
    outside: bool
    clashes: list[str]
    events: list[MemoryEvent]


class TopicIndex(Derived):
    """The index of one memory workspace. Get it with ``TopicIndex.at(workspace)``."""

    NAME = "topics.sqlite"
    APPLICATION = 0x4F504D54    # OPMT
    PAGE = 4096
    LONGEST_JOURNAL = 4000 * (PAGE + 24)
    STEPS = (_TABLES,)

    def __init__(self, root: str | os.PathLike[str]) -> None:
        ensure_runtime_dir(root)
        super().__init__(root)
        self._following = threading.Lock()
        self._bg_lock = threading.Lock()
        self._in_background: threading.Thread | None = None

    @classmethod
    def place(cls, root: Path) -> Path:
        return runtime_dir(root) / cls.NAME

    # -- keeping it ------------------------------------------------------------

    def follow(self, seconds: float | None = None) -> bool:
        """Bring the index up to the files. Whether everything in them is in it now.

        With ``seconds`` it reads files for about that long and leaves the rest
        to a thread: a turn does not wait for a large memory that is indexed for
        the first time.
        """
        until = None if seconds is None else time.monotonic() + seconds
        if not self._following.acquire(timeout=-1 if seconds is None else seconds):
            return False
        try:
            if not self.place(self.root).parent.is_dir():
                ensure_runtime_dir(self.root)
            done = self._follow(until)
        finally:
            self._following.release()
        if not done and until is not None:
            self._go_on()
        return done

    def _go_on(self) -> None:
        with self._bg_lock:
            if self._in_background is None or not self._in_background.is_alive():
                self._in_background = threading.Thread(target=self._finish, daemon=True, name="memory-index")
                self._in_background.start()

    def _finish(self) -> None:
        try:
            self.follow()
        except Exception:  # noqa: BLE001 - the next search reads what is missing
            _log.warning("the memory index of %s is not complete", self.root, exc_info=True)

    def _follow(self, until: float | None) -> bool:
        listed = self._listed()
        if listed is None:
            return True     # an install is exchanging the files, and its end brings the index up to them; or no list now
        stamps, recorded_at = listed
        known: dict[str, tuple[int, str]] = {}
        rule = noted = unsettled = None

        def look(db: sqlite3.Connection) -> None:
            nonlocal known, rule, noted, unsettled
            known = {path: (id, stamp) for id, path, stamp in db.execute("SELECT id, path, stamp FROM file")}
            rule, noted, unsettled = (_value(db, key) for key in ("rule", "recorded", "unsettled"))
        self.ask(look)
        if rule != RULE:
            self.note(_empty)
            known = {}
        changed = [path for path, stamp in stamps.items() if path not in known or known[path][1] != stamp]
        gone = [path for path in known if path not in stamps]
        if not changed and not gone and recorded_at == noted and not unsettled:
            return True

        recorded = {ownership.path_key(name): entry for name, entry in ownership.load(self.root).items()}
        self._drop_files(gone)
        page: list[_Topic] = []
        same: list[tuple[str, str]] = []
        unread = 0
        content = self._contents(changed)
        for path in sorted(changed):
            try:
                topic = self._read(path, stamps[path], recorded, *content.get(path, ("", ())))
            except OSError as error:
                # What is known of it stays, and it still counts as changed: the next search tries again.
                _log.debug("%s is not read: %s", path, error)
                unread += 1
                continue
            if topic is None:
                same.append((stamps[path], path))
            else:
                page.append(topic)
            if len(page) >= _PAGE:
                self._write_topics(page)
                page = []
            if until is not None and time.monotonic() > until:
                break
        else:
            if unread == len(changed) and not gone and recorded_at == noted and not unsettled:
                return True
            self._write_topics(page)
            if same:
                self.note(lambda w: [w.sql("UPDATE file SET stamp=? WHERE path=?", row) for row in same])
            complete = recorded_at == noted or self._write_again(self._other_origin(stamps, recorded), stamps, recorded)
            if self._settle(stamps, recorded) and complete:
                def settled(w: Transaction) -> None:
                    set_state(w, "recorded", recorded_at)
                    set_state(w, "unsettled", None)
                self.note(settled)
            return True
        self._write_topics(page)
        return False

    def _listed(self) -> tuple[dict[str, str], str] | None:
        """Each Topic file with its stamp, and the stamp of the record of installed files."""
        topics = self.root / "topics"
        backup = self.root / f"{runtime_dir(self.root).name}-block-backup"
        for _ in range(_LISTINGS):
            before = _identity(topics)
            try:
                found = dict(_stamps(topics))
            except OSError as error:
                _log.debug("the Topic files of %s are not listed: %s", self.root, error)
                return None
            recorded = _stamp_at(runtime_dir(self.root) / ownership.INSTALLED_FILE)
            if backup.is_dir():
                return None
            if _identity(topics) == before:
                return found, recorded
        return None

    def _contents(self, paths: list[str]) -> dict[str, tuple[str, list[str]]]:
        """What is known of these files' content: its hash, and the IDs an earlier file holds."""
        if not paths:
            return {}
        unique = list(dict.fromkeys(paths))
        out: dict[str, tuple[str, list[str]]] = {}

        def load(db: sqlite3.Connection) -> None:
            for start in range(0, len(unique), 500):
                chunk = unique[start:start + 500]
                placeholders = ",".join("?" for _ in chunk)
                for path, sha256, clashes in db.execute(
                    f"SELECT path, sha256, clashes FROM file WHERE path IN ({placeholders})",
                    chunk,
                ):
                    out[path] = (sha256, json.loads(clashes))

        self.ask(load)
        return out

    def _read(self, path: str, stamp: str, recorded: dict[str, dict[str, Any]], sha256: str,
              clashes: Iterable[str]) -> _Topic | None:
        """Read a file; ``None`` when it still has the content ``sha256``. ``OSError`` when it cannot be read."""
        file = self.root / path
        relative = path.removeprefix("topics/")
        topics = self.root / "topics"
        data = file.read_bytes()
        if sha256 and hashlib.sha256(data).hexdigest() == sha256:
            return None
        units, _problem = read_topic_file(file, topics, data=data)
        entry = ownership.file_entry(data, units)
        outside = ownership.origin_of(relative, entry, recorded) == ownership.OUTSIDE
        if outside:
            units = [replace(unit, outside=True) for unit in units]
        clashes = sorted(set(clashes) & set(entry["ids"]))
        events = unit_events(settle_ids([(relative, units)], taken=frozenset(clashes)).units)
        return _Topic(path, stamp, entry, outside, clashes, events)

    def _write_again(self, clashes: dict[str, Iterable[str]], stamps: dict[str, str],
                     recorded: dict[str, dict[str, Any]]) -> bool:
        """Read these files again whatever their content, with the IDs that earlier files hold. Whether all could be."""
        topics = []
        for path in sorted(clashes):
            try:
                topics.append(self._read(path, stamps[path], recorded, "", clashes[path]))
            except OSError as error:
                _log.debug("%s is not read: %s", path, error)
        self._write_topics([topic for topic in topics if topic is not None])
        return len(topics) == len(clashes)

    def _other_origin(self, stamps: dict[str, str], recorded: dict[str, dict[str, Any]]) -> dict[str, list[str]]:
        """The files that changed hands since they were read, by the new record of installed files."""
        rows = self.ask(lambda db: db.execute("SELECT path, sha256, ids, cited, outside, clashes FROM file").fetchall())
        found = {}
        for path, sha256, ids, cited, outside, clashes in rows:
            entry = {"sha256": sha256, "ids": json.loads(ids), "cited": bool(cited)}
            origin = ownership.origin_of(path.removeprefix("topics/"), entry, recorded)
            if (origin == ownership.OUTSIDE) != bool(outside) and path in stamps:
                found[path] = json.loads(clashes)
        return found

    def _settle(self, stamps: dict[str, str], recorded: dict[str, dict[str, Any]]) -> bool:
        """Give an ID that several files hold to the first of them; the others keep the paragraph under another.

        Whether every file this changes could be read.
        """
        def look(db: sqlite3.Connection) -> tuple[list[tuple[str, str]], dict[str, set[str]]]:
            several = db.execute(
                "SELECT held.memory_id, file.path FROM held JOIN file ON file.id=held.file WHERE held.memory_id IN "
                "(SELECT memory_id FROM held GROUP BY memory_id HAVING count(*)>1)").fetchall()
            return sorted(several), {path: set(json.loads(clashes)) for path, clashes in db.execute(
                "SELECT path, clashes FROM file WHERE clashes<>'[]'")}
        several, have = self.ask(look)
        wanted: dict[str, set[str]] = {}
        for (memory_id, path), (earlier, _) in zip(several[1:], several):
            if memory_id == earlier:
                wanted.setdefault(path, set()).add(memory_id)
        return self._write_again({path: wanted.get(path, ()) for path in wanted.keys() | have.keys()
                                  if path in stamps and wanted.get(path, set()) != have.get(path, set())}, stamps, recorded)

    def _drop_files(self, paths: list[str]) -> None:
        def write(w: Transaction) -> None:
            for path in paths:
                _remove(w, path)
            set_state(w, "unsettled", 1)
        if paths:
            self.note(write)

    def _write_topics(self, topics: list[_Topic]) -> None:
        """Replace what is known of these files, in one transaction."""
        rows = [(topic, [_words(event) for event in topic.events]) for topic in topics]

        def write(w: Transaction) -> None:
            set_state(w, "unsettled", 1)
            for topic, words in rows:
                _remove(w, topic.path)
                _add(w, topic, words)
        if rows:
            self.note(write)

    # -- reading ---------------------------------------------------------------

    def events(self) -> list[MemoryEvent]:
        """Every event, in the order of the files and their lines."""
        return self.ask(lambda db: [event_of(row) for row in db.execute(
            f"SELECT {EVENT} FROM event ORDER BY path, line, id")], long=True)


def _words(event: MemoryEvent) -> tuple[str, str, str, int]:
    parts = [tokenize(text) for text in (event.content, place_words(event), " ".join(event.dates))]
    content, place, dates = (" ".join(part) for part in parts)
    return content, place, dates, sum(map(len, parts))


def _empty(w: Transaction) -> None:
    for table in ("file", "held", "event", "moment", "state"):
        w.sql(f"DELETE FROM {table}")
    w.sql("INSERT INTO words(words) VALUES('delete-all')" if _CONTENTLESS else "DELETE FROM words")
    set_state(w, "rule", RULE)
    set_state(w, "made", os.urandom(8).hex())


def _remove(w: Transaction, path: str) -> None:
    row = w.sql("SELECT id FROM file WHERE path=?", (path,)).fetchone()
    if row is None:
        return
    count, length = w.sql("SELECT count(*), coalesce(sum(length), 0) FROM event WHERE file=?", row).fetchone()
    _count(w, -count, -length)
    w.sql("DELETE FROM words WHERE rowid IN (SELECT id FROM event WHERE file=?)", row)
    w.sql("DELETE FROM moment WHERE event IN (SELECT id FROM event WHERE file=?)", row)
    w.sql("DELETE FROM event WHERE file=?", row)
    w.sql("DELETE FROM held WHERE file=?", row)
    w.sql("DELETE FROM file WHERE id=?", row)


def _add(w: Transaction, topic: _Topic, words: list[tuple[str, str, str, int]]) -> None:
    ids = topic.entry["ids"]
    file = w.sql(
        "INSERT INTO file(path, stamp, sha256, ids, cited, outside, clashes) VALUES(?,?,?,?,?,?,?)",
        (topic.path, topic.stamp, topic.entry["sha256"], json.dumps(ids), topic.entry["cited"], topic.outside,
         json.dumps(topic.clashes))).lastrowid
    for memory_id in ids:
        w.sql("INSERT INTO held VALUES(?,?)", (memory_id, file))
    for event, (content, place, dates, length) in zip(topic.events, words):
        number = w.sql(
            "INSERT INTO event(file, length, cited, line, date, path, event_id, content, headings, dates, refs, origin) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (file, length, bool(event.refs), event.line, event.date, event.path, event.event_id, event.content,
             _json(event.headings), _json(event.dates), _json(event.refs), event.origin)).lastrowid
        w.sql("INSERT INTO words(rowid, content, place, dates) VALUES(?,?,?,?)", (number, content, place, dates))
        for value in event.dates:
            try:
                first, after = temporal_bounds(value)
            except ValueError:
                continue
            w.sql("INSERT INTO moment VALUES(?,?,?)", (number, first.isoformat(), after.isoformat()))
    _count(w, len(topic.events), sum(row[3] for row in words))


def _count(w: Transaction, events: int, words: int) -> None:
    """How many events there are and how many words they have, which every score depends on."""
    for key, change in (("events", events), ("words", words)):
        set_state(w, key, (_value(w._db, key) or 0) + change)
    set_state(w, "changed", time.time_ns())


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def _value(db: sqlite3.Connection, key: str) -> Any:
    row = db.execute("SELECT value FROM state WHERE key=?", (key,)).fetchone()
    return None if row is None else row[0]


def _stamps(topics: Path) -> Iterator[tuple[str, str]]:
    """Every ``.md`` file below ``topics`` that is no link, as ``topics/…`` with its time and size."""
    folders = [(os.fspath(topics), "topics")]
    while folders:
        folder, relative = folders.pop()
        try:
            with os.scandir(folder) as entries:
                for entry in entries:
                    name = f"{relative}/{entry.name}"
                    if entry.is_dir(follow_symlinks=False):
                        folders.append((entry.path, name))
                    elif entry.name[-3:].lower() == ".md" and entry.is_file(follow_symlinks=False):
                        try:
                            yield name, _stamp(entry.stat(follow_symlinks=False))
                        except _NOT_THERE:
                            continue    # removed since the folder was listed
        except _NOT_THERE:
            continue


def _stamp(found: os.stat_result) -> str:
    return f"{found.st_mtime_ns}.{found.st_ctime_ns}.{found.st_size}.{found.st_ino}"


def _stamp_at(path: Path) -> str:
    try:
        return _stamp(path.stat())
    except OSError:
        return ""


def _identity(folder: Path) -> tuple[int, int] | None:
    try:
        found = folder.stat()
    except OSError:
        return None
    return found.st_dev, found.st_ino


def has_topics(root: Path) -> bool:
    """Whether there is anything to index, asked before a file is made for it."""
    return next(_stamps(Path(root) / "topics"), None) is not None


__all__ = ["EVENT", "RULE", "TopicIndex", "event_of", "has_topics", "place_words"]
