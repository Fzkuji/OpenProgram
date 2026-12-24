"""``knowledge-index.sqlite``: the passages of a collection's documents and their words.

It holds only what the sources say and can be deleted at any time; the next
update fills it again. A document is replaced whole in one transaction, so a
search sees its old passages or its new ones, and an update that is stopped
keeps what it has read.

The words are split by :func:`openprogram.state.memory.retrieval.words.tokenize`:
a Chinese, Japanese or Korean text by characters and pairs of neighbours, an
identifier by its parts too.
"""
from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from openprogram.state.memory.retrieval.words import RULE as WORDS_RULE, tokenize
from openprogram.state.store.catalog.derived import STATE, Derived, set_state
from openprogram.state.store.record.database import Transaction

#: Raised when the same document gives other passages or words: every document is then read again.
RULE = f"1.{WORDS_RULE}"
_CONTENTLESS = "content='', contentless_delete=1, " if sqlite3.sqlite_version_info >= (3, 43) else ""

#: Pages of the word index merged in one transaction.
_MERGED = 500

#: What became of a document. ``ready`` ones have passages; ``partial`` ones the passages of their beginning.
READY, PARTIAL, EMPTY = "ready", "partial", "empty"
#: States without passages because the file could not be read; the next update tries the document again.
FAILED = ("too_large", "password", "needs_program", "damaged", "denied", "crashed", "away")

#: An update nobody asked for fetches a web page again after this long, and one that did not answer after this.
PAGE_SECONDS, PAGE_RETRY_SECONDS = 86_400, 3600


def page_wait(state: str) -> int:
    """How long a web page last found in ``state`` is left alone by the updates that begin by themselves."""
    return PAGE_RETRY_SECONDS if state == "failed" else PAGE_SECONDS

_TABLES = f"""
{STATE};
-- A source as it was found at the last look: ``ready``, ``missing`` or ``failed``.
CREATE TABLE source(
  id TEXT PRIMARY KEY, state TEXT NOT NULL, reason TEXT NOT NULL, checked_at REAL NOT NULL,
  left_out INTEGER NOT NULL) WITHOUT ROWID;
CREATE TABLE document(
  id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT NOT NULL, path TEXT NOT NULL UNIQUE, title TEXT NOT NULL,
  stamp TEXT NOT NULL, state TEXT NOT NULL, reason TEXT NOT NULL, size INTEGER NOT NULL, passages INTEGER NOT NULL,
  read_at REAL NOT NULL);
CREATE INDEX document_source ON document(source, path);
CREATE INDEX document_state ON document(state);
CREATE TABLE passage(
  id INTEGER PRIMARY KEY AUTOINCREMENT, document INTEGER NOT NULL, number INTEGER NOT NULL, place TEXT NOT NULL,
  heading TEXT NOT NULL, content TEXT NOT NULL);
CREATE UNIQUE INDEX passage_document ON passage(document, number);
CREATE VIRTUAL TABLE words USING fts5(content, place, {_CONTENTLESS}tokenize='ascii');
CREATE VIRTUAL TABLE vocabulary USING fts5vocab(words, 'row')
"""


@dataclass(frozen=True)
class Passage:
    """A piece of a document. ``place`` says where it is: ``page``, ``slide``, ``sheet`` with ``row``, ``line`` and
    ``end_line`` as the ``read`` tool counts them."""

    content: str
    place: dict[str, Any] = field(default_factory=dict)
    heading: str = ""


@dataclass(frozen=True)
class Document:
    """What was read of one file, page or note."""

    source: str
    path: str
    title: str
    stamp: str
    state: str = READY
    reason: str = ""
    size: int = 0
    passages: tuple[Passage, ...] = ()


_DOCUMENT = "id, source, path, title, stamp, state, reason, size, passages, read_at"


def _document_row(row: Iterable[Any]) -> dict[str, Any]:
    names = _DOCUMENT.split(", ")
    return dict(zip(names, row))


class KnowledgeIndex(Derived):
    """The index of one collection. Get it with ``KnowledgeIndex.at(folder)``."""

    NAME = "knowledge-index.sqlite"
    APPLICATION = 0x4F504B49    # OPKI
    PAGE = 4096
    LONGEST_JOURNAL = 4000 * (PAGE + 24)
    STEPS = (_TABLES,)

    @classmethod
    def place(cls, root: Path) -> Path:
        return Path(root) / cls.NAME

    @classmethod
    def existing(cls, folder: Path) -> "KnowledgeIndex | None":
        """The index when there is one: looking at a collection makes no file."""
        return cls.at(folder) if cls.place(folder).exists() else None

    # -- writing ---------------------------------------------------------------

    def begin(self) -> None:
        """An update begins. The index is emptied when its passages were made by another rule."""
        if self.state("rule") != RULE:
            self.note(_empty)

        def write(w: Transaction) -> None:
            set_state(w, "begun", time.time())
            set_state(w, "stopped", None)
        self.note(write)

    def stopped(self) -> None:
        """The person ended the update: it does not go on by itself, also after a restart."""
        self.note(lambda w: set_state(w, "stopped", time.time()))

    def known(self) -> dict[str, tuple[int, str, str, str]]:
        """``path → (id, source, stamp, state)`` of every document."""
        return self.ask(lambda db: {
            path: (number, source, stamp, state)
            for number, source, path, stamp, state in db.execute("SELECT id, source, path, stamp, state FROM document")
        }, long=True)

    def put(self, documents: list[Document]) -> None:
        """Replace these documents, in one transaction."""
        rows = [(document, [(" ".join(tokenize(passage.content)),
                             " ".join(tokenize(f"{document.title} {passage.heading}"))) for passage in document.passages])
                for document in documents]

        def write(w: Transaction) -> None:
            replaced = [_remove(w, document.path) for document, _words in rows]
            for document, words in rows:
                _add(w, document, words)
            if any(replaced):
                self.unclean(w)
            set_state(w, "changed", time.time_ns())
        if rows:
            self.note(write)

    def drop(self, paths: Iterable[str]) -> None:
        gone = list(paths)

        def write(w: Transaction) -> None:
            for path in gone:
                _remove(w, path)
            self.unclean(w)
            set_state(w, "changed", time.time_ns())
        if gone:
            self.note(write)

    def drop_source(self, source: str) -> None:
        """Forget a source and all its documents."""
        self.drop(self.ask(lambda db: [path for path, in db.execute(
            "SELECT path FROM document WHERE source=?", (source,))]))
        self.note(lambda w: w.sql("DELETE FROM source WHERE id=?", (source,)))

    def found(self, source: str, state: str, reason: str = "", *, left_out: int = 0) -> None:
        """Note how a source was found."""
        self.note(lambda w: w.sql(
            "INSERT INTO source(id, state, reason, checked_at, left_out) VALUES(?,?,?,?,?) "
            "ON CONFLICT(id) DO UPDATE SET state=excluded.state, reason=excluded.reason, checked_at=excluded.checked_at, "
            "left_out=excluded.left_out",
            (source, state, reason, time.time(), left_out)))

    def ended(self, outcome: dict[str, Any]) -> None:
        """How the update ended."""
        def write(w: Transaction) -> None:
            set_state(w, "outcome", json.dumps({**outcome, "at": time.time()}, ensure_ascii=False))
            set_state(w, "begun", None)
        self.note(write)

    def _expel(self, w: Transaction) -> bool:
        """A deleted row of FTS5 is only marked: its words go when the blocks of the index are merged into one."""
        before = w._db.total_changes
        w.sql("INSERT INTO words(words, rank) VALUES('merge', ?)", (-_MERGED,))
        return w._db.total_changes - before < 2

    # -- reading ---------------------------------------------------------------

    def outcome(self) -> dict[str, Any] | None:
        text = self.state("outcome")
        return json.loads(text) if text else None

    def summary(self) -> dict[str, Any]:
        """Counts for a list: documents by state, passages, bytes, and each source with its own counts.
        ``begun`` says that an update has not ended: it goes on, or was cut off. ``stopped``: by the person."""
        def look(db: sqlite3.Connection) -> dict[str, Any]:
            states = dict(db.execute("SELECT state, count(*) FROM document GROUP BY state"))
            passages, size = db.execute("SELECT coalesce(sum(passages), 0), coalesce(sum(size), 0) FROM document").fetchone()
            sources = {row[0]: {"state": row[1], "reason": row[2], "checked_at": row[3], "left_out": row[4],
                                "documents": 0, "not_read": 0, "passages": 0, "size": 0}
                       for row in db.execute("SELECT id, state, reason, checked_at, left_out FROM source")}
            for source, documents, not_read, held, bytes_ in db.execute(
                    "SELECT source, count(*), sum(passages=0), sum(passages), sum(size) FROM document GROUP BY source"):
                sources.setdefault(source, {"state": "ready", "reason": "", "checked_at": 0, "left_out": 0}).update(
                    documents=documents, not_read=not_read, passages=held, size=bytes_)
            marks = {key for key, in db.execute("SELECT key FROM state WHERE key IN ('begun', 'stopped')")}
            return {"begun": "begun" in marks, "stopped": "stopped" in marks, "states": states, "documents": sum(states.values()), "passages": passages, "size": size,
                    "sources": sources}
        return self.ask(look, long=True)

    def documents(self, source: str = "", *, problems: bool = False, text: str = "", offset: int = 0,
                  limit: int = 100) -> dict[str, Any]:
        """A page of documents, by path; ``problems`` leaves only those without all their text."""
        where, values = ["1"], []
        if source:
            where.append("source=?")
            values.append(source)
        if problems:
            where.append(f"state<>'{READY}'")
        if text:
            where.append("(path LIKE ? ESCAPE '\\' OR title LIKE ? ESCAPE '\\')")
            like = "%" + text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            values += [like, like]
        rule = " AND ".join(where)

        def look(db: sqlite3.Connection) -> dict[str, Any]:
            total = db.execute(f"SELECT count(*) FROM document WHERE {rule}", values).fetchone()[0]
            rows = db.execute(f"SELECT {_DOCUMENT} FROM document WHERE {rule} ORDER BY path LIMIT ? OFFSET ?",
                              [*values, limit, offset]).fetchall()
            return {"total": total, "documents": [_document_row(row) for row in rows]}
        return self.ask(look, long=True)

    def passages(self, document: int, *, offset: int = 0, limit: int = 50) -> dict[str, Any] | None:
        """What was read of one document: the document and a page of its passages."""
        def look(db: sqlite3.Connection) -> dict[str, Any] | None:
            row = db.execute(f"SELECT {_DOCUMENT} FROM document WHERE id=?", (document,)).fetchone()
            if row is None:
                return None
            held = db.execute("SELECT number, place, heading, content FROM passage WHERE document=? AND number>=? "
                              "ORDER BY number LIMIT ?", (document, offset, limit)).fetchall()
            return {"document": _document_row(row), "passages": [
                {"number": number, "place": json.loads(place), "heading": heading, "content": content}
                for number, place, heading, content in held]}
        return self.ask(look)


def _empty(w: Transaction) -> None:
    for table in ("source", "document", "passage", "state"):
        w.sql(f"DELETE FROM {table}")
    w.sql("INSERT INTO words(words) VALUES('delete-all')" if _CONTENTLESS else "DELETE FROM words")
    set_state(w, "rule", RULE)


def _remove(w: Transaction, path: str) -> bool:
    """Delete a document with its passages. Whether it was there."""
    row = w.sql("SELECT id FROM document WHERE path=?", (path,)).fetchone()
    if row is None:
        return False
    w.sql("DELETE FROM words WHERE rowid IN (SELECT id FROM passage WHERE document=?)", row)
    w.sql("DELETE FROM passage WHERE document=?", row)
    w.sql("DELETE FROM document WHERE id=?", row)
    return True


def _add(w: Transaction, document: Document, words: list[tuple[str, str]]) -> None:
    number = w.sql(
        "INSERT INTO document(source, path, title, stamp, state, reason, size, passages, read_at) VALUES(?,?,?,?,?,?,?,?,?)",
        (document.source, document.path, document.title, document.stamp, document.state, document.reason, document.size,
         len(document.passages), time.time())).lastrowid
    for at, (passage, (content, place)) in enumerate(zip(document.passages, words, strict=True)):
        row = w.sql("INSERT INTO passage(document, number, place, heading, content) VALUES(?,?,?,?,?)",
                    (number, at, json.dumps(passage.place, ensure_ascii=False), passage.heading, passage.content)).lastrowid
        w.sql("INSERT INTO words(rowid, content, place) VALUES(?,?,?)", (row, content, place))


__all__ = ["Document", "EMPTY", "FAILED", "KnowledgeIndex", "PAGE_RETRY_SECONDS", "PAGE_SECONDS", "PARTIAL", "Passage",
           "READY", "RULE", "page_wait"]
