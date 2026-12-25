"""A database that holds only what the records say: the catalog and the search index.

It can be deleted at any time and is made again, also while other processes
have it open. A damaged one is replaced by an empty one, which the next
comparison with the records fills.

Text that was removed from a record may stand here too: a title, a preview,
the words of the index. The mark ``unclean`` stands from the write that
removes it until :meth:`Derived.clean` has shown that no file holds it.
"""
from __future__ import annotations

import logging
import os
import sqlite3
import threading
import time
import weakref
from functools import partial
from pathlib import Path
from typing import Any, Callable, ClassVar, Self, TypeVar

from openprogram.host._platform.filesystem import is_sharing_violation, read_json_or_none, retry_sharing_violation
from openprogram.state.store.record.database import (
    _WINDOWS, WAIT, Damaged, Database, Deleted, Transaction, _Connection)
from openprogram.state.store.record.record import conversations_root, id_of
from openprogram.state.store.record.scrub import scrub

_log = logging.getLogger(__name__)
T = TypeVar("T")

#: Small facts of the file itself: when it was compared, and what is still to be cleaned.
STATE = "CREATE TABLE state(key TEXT PRIMARY KEY, value) WITHOUT ROWID"
#: Bytes overwritten in one hold of the lock, about 20 ms.
_SCRUB = 8 << 20
#: Between two pieces of the cleaning, in seconds. Who waits for the lock asks every 10 ms, and would never find it free.
_LET_IN = 0.02

_open: "weakref.WeakValueDictionary[tuple[type, str], Derived]" = weakref.WeakValueDictionary()
_opening = threading.Lock()


def _after_fork() -> None:
    global _opening
    _opening = threading.Lock()     # another thread of the parent may have held it


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_after_fork)


class Derived(Database):
    """One file beside the folder of the conversations, ``root``."""

    NAME: ClassVar[str]
    MADE_AGAIN = True

    def __init__(self, root: str | os.PathLike[str]) -> None:
        self.root = Path(os.path.abspath(root))
        self._opened: int | None = None     # which file the connections have open
        try:
            super().__init__(self.place(self.root), create=True)
        except Damaged:
            self.renew(_inode(self.path))

    @classmethod
    def place(cls, root: Path) -> Path:
        """Where the file for ``root`` is."""
        return root.parent / cls.NAME

    @classmethod
    def at(cls, root: str | os.PathLike[str] | None = None) -> Self:
        """The one object of this process for the conversations in ``root``."""
        key = cls, os.path.abspath(root if root is not None else conversations_root())
        with _opening:
            found = _open.get(key)
            if found is None:
                found = _open[key] = cls(key[1])
        return found    # type: ignore[return-value]

    def _connect(self, mode: str) -> _Connection:
        while True:
            self._opened = _inode(self.path)
            connection = super()._connect(mode)
            # A read on a kept connection does not look again (``_Connection``).
            if not _WINDOWS or _inode(self.path) == self._opened:
                return connection
            connection.close()

    def _writer(self) -> sqlite3.Connection:
        if self._writer_connection is not None and _inode(self.path) != self._opened:
            self._drop()    # somebody deleted the file and left its journal
        return super()._writer()

    def _reader(self) -> tuple[_Connection, tuple[int, int] | None]:
        if self._readers and _inode(self.path) != self._opened:
            self._close_readers()
        return super()._reader()

    # -- use -------------------------------------------------------------------

    def ask(self, fn: Callable[[sqlite3.Connection], T], *, long: bool = False) -> T:
        """:meth:`read`, on a new empty file when this one is gone or damaged."""
        file = self._opened if self._is_held() else _inode(self.path)
        try:
            return self.read(fn, long=long)
        except (Damaged, Deleted):
            self.renew(file)
            return self.read(fn, long=long)

    def note(self, fn: Callable[[Transaction], T], *, durable: bool = False, wait: float = WAIT) -> T:
        """``fn(transaction)`` in one write, in a new empty file when this one is damaged.

        What is lost here is found again by a comparison, so few writes have to be durable.
        """
        file = _inode(self.path)
        try:
            with self.write(durable, wait=wait) as w:
                return fn(w)
        except (Damaged, Deleted):
            self.renew(file)
            with self.write(durable, wait=wait) as w:
                return fn(w)

    def renew(self, file: int | None) -> None:
        """Begin with an empty file in place of ``file``, unless somebody else has already done so."""
        folds = self._folds()
        with self._locked():
            self._drop()
            if file is not None and _inode(self.path) == file:
                _log.warning("%s cannot be read; it is made again from what it was made of", self.path)
                folded_since = self._folds() != folds
                self._count_fold()
                try:
                    self._remove_files()
                except OSError as error:
                    if not is_sharing_violation(error) or not os.path.exists(self.path):
                        raise
                    # Another process has it open, on Windows. One that was emptied in its place is
                    # still the same file, and only the count tells that somebody did so meanwhile.
                    if not folded_since:
                        self._empty_in_place()
            self._writer()
        self._used()

    def _remove_files(self) -> None:
        for path in (self.path, self._journal, self.path + "-shm"):
            try:
                retry_sharing_violation(partial(os.unlink, path))
            except FileNotFoundError:
                pass

    def state(self, key: str) -> Any:
        """A fact of the file itself."""
        return self.ask(lambda db: _state(db, key))

    # -- removed text ----------------------------------------------------------

    def unclean(self, w: Transaction) -> None:
        """Note in the write that removes text that it may still stand in the file."""
        set_state(w, "unclean", 0)

    def clean(self, end: float | None = None) -> bool | None:
        """``True`` when no file holds what was removed. For the bulk process: it reads the whole file.

        It works in pieces that let writers in between, and goes on where it
        stopped. ``None`` when it stopped at ``end`` on the monotonic clock,
        ``False`` while a reader keeps the journal, or the disk is full.
        """
        file = _inode(self.path)
        try:
            while True:
                done = self._clean_piece()
                if done is not None:
                    return done
                if end is not None and time.monotonic() >= end:
                    return None
                time.sleep(_LET_IN)
        except (Damaged, Deleted):
            self.renew(file)
            return True
        except (sqlite3.OperationalError, OSError) as error:
            _log.warning("what was removed from %s is not gone from the disk yet: %s", self.path, error)
            return False
        finally:
            self._used()

    def _clean_piece(self) -> bool | None:
        with self._locked():
            connection = self._writer()
            at = _state(connection, "unclean")      # 0, or the page the overwriting goes on from
            if at is None:
                return True
            if at == 0:
                with self._transaction(self._begin_write) as w:
                    if self._expel(w):
                        set_state(w, "unclean", 1)
                self._fold_when_long()
                return None
            if at == 1:
                connection.execute("PRAGMA incremental_vacuum").fetchall()
            if self._fold("TRUNCATE")[0]:
                return False
            self._drop()    # what it has read of these pages is no longer what they hold
            following = scrub(self.path, self.PAGE, at, _SCRUB // self.PAGE)
            # In the same hold of the lock: it also makes every other connection read the pages again.
            with self._transaction(self._begin_write) as w:
                set_state(w, "unclean", following)
            return None

    # A subclass that moves removed text about in more than its own rows says how it gets rid of it.
    def _expel(self, w: Transaction) -> bool:
        """One step of bringing the removed text into the unused parts of the pages; whether it was the last."""
        return True


def id_in_mark(folder: str | os.PathLike[str]) -> str:
    """The id of a conversation whose record is gone: its deletion noted it, and else the name of its folder tells."""
    folder = Path(folder)
    mark = read_json_or_none(folder.parent / ".deleted" / folder.name) or {}
    return mark.get("id") or id_of(folder.name)


def _inode(path: str) -> int | None:
    try:
        return os.stat(path).st_ino
    except FileNotFoundError:
        return None


def _state(db: sqlite3.Connection, key: str) -> Any:
    row = db.execute("SELECT value FROM state WHERE key=?", (key,)).fetchone()
    return None if row is None else row[0]


def set_state(w: Transaction, key: str, value: Any) -> None:
    """Set a fact of the file; ``None`` removes it."""
    if value is None:
        w.sql("DELETE FROM state WHERE key=?", (key,))
    else:
        w.sql("INSERT INTO state(key, value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
              (key, value))


__all__ = ["Derived", "STATE", "id_in_mark", "set_state"]
