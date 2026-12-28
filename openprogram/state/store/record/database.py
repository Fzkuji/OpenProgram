"""One SQLite file that several processes read and write.

The record of a conversation, the catalog and the search index are each one
:class:`Database`. It owns everything about the file: the lock, the
connections, when the journal is folded into the file, when what was written
reaches the disk, and when an idle file is closed.

**The lock.** Every commit and every fold happens inside the lock file beside
the database. SQLite releases from 3.7.0 to 3.51.2 can damage the file when two
connections commit and checkpoint at the same instant (sqlite.org/wal.html).

**Three guards** against what a POSIX system does to SQLite's own locks: when
any code of this process opens and closes the database file or its ``-shm``,
every lock this process has on it is gone.

1. No connection folds or removes the journal when it closes. Only
   :meth:`Database.rest` removes it, inside the lock, once it is empty.
2. Before a write and around a read the identity of the journal is compared
   with the one that was opened. If it differs, the connection is replaced.
   Windows replaces no file that a kept connection has open (``_Connection``).
3. The lock file counts the folds, before and after each. A read compares the
   count before and after and runs again when it changed; the third time it
   runs inside the lock.

**The disk.** A commit is in the journal, but a power failure can still take
it. A durable write waits until the journal is on the drive; writers that wait
together share one flush. What is not durable is flushed within a second.
"""
from __future__ import annotations

import atexit
import errno
import io
import logging
import os
import sqlite3
import threading
import time
import weakref
from contextlib import AbstractContextManager, contextmanager, suppress
from typing import Any, Callable, Iterator, Protocol, Sequence, TypeVar
from urllib.parse import quote

import zstandard

from openprogram.host._platform import locking
from openprogram.host._platform.filesystem import (
    O_BINARY, deep_directory, filesystem_path, plain_path, remove_file, replace_file, restrict_directory_to_user, sync_directory,
)

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None

_log = logging.getLogger(__name__)
T = TypeVar("T")

WAIT = 30.0          # how long a write waits for the lock
FLUSH_WITHIN = 1.0   # a write that is not durable is on the disk after this long
REST_AFTER = 30.0    # an unused database is folded into its one file and closed
MOST_OPEN = 32       # databases with open connections in one process
LONGEST_READ = 1.0   # an open read keeps the journal from being folded
ASIDE = "-wal.old"   # the journal of a file that is being replaced by another
_READERS = 4         # idle read connections kept for each database
_ENDING = 2.0        # how long the end of another process is waited for
_STILL_MAPPED = {sqlite3.SQLITE_IOERR_TRUNCATE, sqlite3.SQLITE_IOERR_SHMOPEN, sqlite3.SQLITE_IOERR_SHMSIZE, sqlite3.SQLITE_IOERR_SHMMAP}
_PREAD = hasattr(os, "pread")     # not on Windows, where a kept connection has the lock file open (``_Connection``)
_WINDOWS = os.name == "nt"


class StoreError(Exception):
    """A database could not do what was asked. Full disks and the like stay ``sqlite3`` errors."""


class Deleted(StoreError):
    """The owner removed it. What was being written has not been saved."""


class Purged(StoreError):
    """The owner purged the message that is being written: the turn has nowhere to go on."""


class Busy(StoreError, TimeoutError):
    """Another process held the lock for the whole wait. Nothing was written."""


class NotSaved(StoreError):
    """The disk refused the flush: what was written may or may not survive a power failure."""


class NeedsNewer(StoreError):
    """A newer version wrote something here that this one would get wrong."""


class Damaged(StoreError):
    """SQLite cannot read the file. ``salvage`` reads what is left of it."""


def flush_file(descriptor: int) -> None:
    """Bring a file to the disk itself. On macOS ``fsync`` leaves it in the cache of the drive."""
    if fcntl is not None and hasattr(fcntl, "F_FULLFSYNC"):
        try:
            fcntl.fcntl(descriptor, fcntl.F_FULLFSYNC)
            return
        except OSError as error:
            if error.errno not in (errno.ENOTSUP, errno.EINVAL, errno.ENOTTY):
                raise  # a file system without it, such as a network volume, takes the plain call
    os.fsync(descriptor)


#: The longest a name beside the database is than its own: ``record.sqlite.new-journal``.
_BESIDE = len(".new-journal")


def database_path(path: str | os.PathLike[str]) -> str:
    """The one spelling of the path of a database, by which it is opened and compared.

    Windows opens a path near 260 characters only with a prefix, which the
    files beside the database need as well.
    """
    path = plain_path(os.path.abspath(os.fspath(path)))
    return path if os.name != "nt" or len(path) + _BESIDE < 248 else str(deep_directory(path))


def _identity(status: os.stat_result) -> tuple[int, int]:
    return status.st_dev, status.st_ino


def _identity_at(path: str) -> tuple[int, int] | None:
    try:
        return _identity(os.stat(path))
    except FileNotFoundError:
        return None


def _size_of(path: str) -> int:
    try:
        return os.path.getsize(path)
    except FileNotFoundError:
        return 0


def _is_damage(error: BaseException) -> bool:
    code = getattr(error, "sqlite_errorcode", None)
    return isinstance(error, zstandard.ZstdError) or (
        code is not None and code & 0xFF in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB))


def _content_of(status: os.stat_result) -> tuple[int, int, int]:
    """What tells one content of a journal from another."""
    return status.st_ino, status.st_size, status.st_mtime_ns


class Watcher(Protocol):
    """Told when this process begins and ends to write a database: what keeps a list of those that are in use.

    Both are called inside the lock of the database, with the connection that
    writes it, and only read there.
    """

    def begins(self, database: "Database", connection: sqlite3.Connection) -> bool:
        """Before the first write since it was opened or closed. ``False``: ask again at the next write."""

    def ends(self, database: "Database", connection: sqlite3.Connection) -> bool:
        """It is about to be closed at rest, with everything on the disk. ``False``: it is still counted as in use."""


class _Connection(sqlite3.Connection):
    """A connection that keeps the lock file open with it, on Windows, while it is not in use.

    Windows refuses to replace, rename or remove a file that is open, unless
    all who have it open allow that, and its folder with it. Neither SQLite
    nor Python allows it. So as long as this connection is open, the
    database, its journal and the lock file at their paths are those it has
    open: guard 2 holds without a look at the paths, and guard 3 reads the
    count here. That is so only where the path leads to the files by itself
    (``_leads_by_itself``); elsewhere there is no lock file here and the paths
    are looked at. Only the thread that took the connection out of the kept
    ones uses the lock file, so its position is that thread's.
    """

    lock_file: io.FileIO | None = None
    kept_before = False

    def folds(self) -> bytes | None:
        """How often the journal was folded; nothing when that cannot be read, as with a network drive that went away."""
        try:
            self.lock_file.seek(0)
            return self.lock_file.read(8)
        except (OSError, ValueError):
            return None

    def close(self) -> None:
        if self.lock_file is not None:
            self.lock_file.close()
        super().close()


def _leads_by_itself(path: str) -> bool:
    """Whether a path on Windows has no link, no mapped or substituted drive and no other computer in it.

    A link and such a drive can lead elsewhere while a file behind them is open, and another computer
    may replace a file that is open here.
    """
    try:
        real = plain_path(os.path.realpath(path, strict=True))
    except OSError:
        return False
    return not real.startswith("\\\\") and os.path.normcase(real) == os.path.normcase(plain_path(path))


class Transaction:
    """What ``with database.write() as w`` gives: one transaction, valid until the block ends."""

    def __init__(self, database: "Database", connection: sqlite3.Connection, stamp: int) -> None:
        self.database = database
        self.stamp = stamp
        self._connection: sqlite3.Connection | None = connection

    @property
    def _db(self) -> sqlite3.Connection:
        if self._connection is None:
            raise RuntimeError("this write is over")
        return self._connection

    def sql(self, statement: str, values: Sequence[Any] | dict[str, Any] = ()) -> sqlite3.Cursor:
        return self._db.execute(statement, values)

    def _finish(self) -> None:
        """What a subclass has to add before the commit."""


class Database:
    """One file with its lock, for all threads of this process.

    A subclass names its tables in ``STEPS`` and may check each transaction in
    :meth:`_begin_write` and :meth:`_begin_read`.
    """

    #: Statements that make the tables. A later version appends a step that adds
    #: a column, a table or an index; ``user_version`` counts the steps a file has.
    STEPS: tuple[str, ...] = ()
    APPLICATION = 0
    PAGE = 2048
    #: The journal is folded when it is longer: 4,000 pages.
    LONGEST_JOURNAL = 4000 * (PAGE + 24)
    TRANSACTION: type[Transaction] = Transaction
    #: Whether a file that is gone is made again at the next use: one that holds only what can be derived.
    MADE_AGAIN = False

    watcher: Watcher | None = None

    # A test switches guard 1 or 2 off to show what it is for.
    _keeps_journal = True
    _checks_journal = True

    def __init__(self, path: str | os.PathLike[str], *, create: bool = False, scratch: bool = False) -> None:
        #: It is made under a name nobody looks at and thrown away after a kill, so no write waits for the disk.
        #: Whoever gives it its name flushes the whole file first.
        self.scratch = scratch
        self.path = database_path(path)
        self.folder = plain_path(os.path.dirname(self.path))
        self._journal = self.path + "-wal"
        self._lock_path = os.path.splitext(self.path)[0] + ".lock"
        self._create = create or self.MADE_AGAIN
        self._writer_connection: sqlite3.Connection | None = None
        self._written_journal: tuple[int, int] | None = None   # what the writer connection has open
        self._flushed_journal: tuple[int, int] | None = None   # what a flush has found in its folder
        self._flushed_content: tuple[int, int, int] | None = None   # of the journal, whoever wrote it
        self._fold_from = self.LONGEST_JOURNAL
        self._commits = self._flushed = 0
        self._unsure = False           # a flush failed: only a complete fold proves anything again
        self._reset_locks()
        _databases.add(self)
        if create:
            self._make_folder()
            with self._locked():
                self._writer()
        elif not os.path.exists(self.path):
            raise FileNotFoundError(self.path)

    def _reset_locks(self) -> None:
        self._readers: list[tuple[_Connection, tuple[int, int]]] = []
        #: The lock file, open to read how often the journal was folded (``_folds``), as long as there are readers.
        self._fold_counts: list[int] = []
        self._thread = threading.RLock()
        self._flushing = threading.Lock()
        self._inside = False
        self._watched = False          # the watcher counts this process among those that write
        self._gate: int | None = None

    def _make_folder(self) -> None:
        folder = filesystem_path(self.folder)
        if not os.path.isdir(folder):
            os.makedirs(folder, exist_ok=True)
            restrict_directory_to_user(folder)

    # -- writing ---------------------------------------------------------------

    def write(self, durable: bool = True, *, wait: float = WAIT) -> AbstractContextManager[Any]:
        """One fact in one transaction, seen by others whole or not at all.

        With ``durable`` it has reached the disk when the block ends without
        an error; otherwise it does within a second. Nothing slow belongs
        inside: no model call, no network, no packing of a large value.
        ``wait`` is how long another writer is waited for.
        """
        return self._write(durable, self._begin_write, wait)

    @contextmanager
    def _write(self, durable: bool, begin: Callable[[sqlite3.Connection], int], wait: float = WAIT) -> Iterator[Any]:
        with self._locked(wait):
            if self.watcher is not None and not self._watched:
                self._watched = self.watcher.begins(self, self._writer())
            with self._transaction(begin) as transaction:
                yield transaction
            mine = self._commits
            self._fold_when_long()
        _upkeep.used(self)
        if durable:
            self.flush(mine)
        else:
            _upkeep.flush_soon(self)

    @contextmanager
    def _transaction(self, begin: Callable[[sqlite3.Connection], int]) -> Iterator[Any]:
        """The transaction of a write, inside the lock."""
        process = os.getpid()
        connection = self._writer()
        transaction = None
        try:
            connection.execute("BEGIN IMMEDIATE")
            transaction = self.TRANSACTION(self, connection, 0)
            transaction.stamp = begin(connection)
            yield transaction
            transaction._finish()
            if os.getpid() != process:
                raise RuntimeError("a forked child cannot end the write of its parent")
            connection.execute("COMMIT")
        except BaseException as error:
            if os.getpid() == process:
                self._roll_back(connection)
            named = self._named(error)
            if named is not error:
                raise named from error
            raise
        finally:
            if transaction is not None:
                transaction._connection = None
        self._commits += 1

    def _roll_back(self, connection: sqlite3.Connection) -> None:
        try:
            if connection.in_transaction:
                connection.execute("ROLLBACK")
        except sqlite3.Error:
            pass  # the caller gets the error that made this necessary
        if connection.in_transaction:
            self._drop()

    def _begin_write(self, connection: sqlite3.Connection) -> int:
        """Check that this program may write here, and give the transaction its stamp."""
        return time.time_ns() // 1_000_000

    def _begin_read(self, connection: sqlite3.Connection) -> None:
        """Check that this program may read here."""

    def _before_creation(self) -> None:
        """Check, inside the lock, that this file may be made."""

    # -- reading ---------------------------------------------------------------

    def read(self, fn: Callable[[sqlite3.Connection], T], *, long: bool = False) -> T:
        """``fn(connection)`` on one state of the file. It waits for no writer.

        ``fn`` may run again, so it only reads and returns. A read takes at
        most a second: while it runs the journal cannot be folded. Read a long
        conversation in pieces. ``long`` is for a check or a copy of the whole file.
        """
        began = time.monotonic()
        try:
            for _ in range(2):
                kept = self._kept_with_lock_file() if _WINDOWS else None
                if kept is not None:
                    connection, journal, folds = kept
                else:
                    folds = self._folds()
                    connection, journal = self._reader()
                error = None
                try:
                    connection.execute("BEGIN")
                    self._begin_read(connection)
                    result = fn(connection)
                except Exception as failure:  # what a torn state makes of it is not known
                    error = failure
                except BaseException:
                    connection.close()
                    raise
                if connection.in_transaction:
                    connection.execute("ROLLBACK")
                if connection.folds() == folds if kept is not None else (
                        self._folds() == folds and _identity_at(self._journal) == journal):
                    self._keep(connection, journal)
                    if error is None:
                        return result
                    named = self._named(error)
                    raise named from (None if named is error else error)
                connection.close()
            return self._read_locked(fn)
        finally:
            _upkeep.used(self)
            took = time.monotonic() - began
            if took > LONGEST_READ and not long:
                _log.warning("a read of %s took %.1f s; read it in pieces", self.path, took)

    def _read_locked(self, fn: Callable[[sqlite3.Connection], T]) -> T:
        with self._locked():
            return self._read_inside(fn)

    def _read_inside(self, fn: Callable[[sqlite3.Connection], T]) -> T:
        connection = self._writer()
        try:
            connection.execute("PRAGMA query_only=1")
            connection.execute("BEGIN")
            self._begin_read(connection)
            return fn(connection)
        except Exception as error:
            named = self._named(error)
            if named is not error:
                raise named from error
            raise
        finally:
            if connection.in_transaction:
                connection.execute("ROLLBACK")
            connection.execute("PRAGMA query_only=0")

    def visit(self, fn: Callable[[sqlite3.Connection], T], *, hold: bool = False) -> T:
        """:meth:`read` for a look at a database that is likely at rest: it leaves no file beside it.

        It holds the lock meanwhile, so nobody starts to write. One that is in
        use is read without the lock, unless ``hold`` says that nobody may
        write until ``fn`` has returned: for what is compared and then noted elsewhere.
        """
        if not hold and (self._writer_connection is not None or self._readers):
            return self.read(fn)    # and a thread that writes is not waited for
        with self._locked():
            if self._writer_connection is None and not self._readers and not _size_of(self._journal):
                try:
                    connection = sqlite3.connect(self._address("mode=ro&immutable=1"), uri=True, isolation_level=None)
                    try:
                        if self._ready(connection) >= len(self.STEPS):
                            self._begin_read(connection)
                            return fn(connection)
                    finally:
                        connection.close()
                        self._close_gate()
                except sqlite3.DatabaseError as error:
                    named = self._named(error)
                    raise named from (None if named is error else error)
            if hold:
                try:
                    return self._read_inside(fn)
                finally:
                    _upkeep.used(self)
        return self.read(fn)

    def _named(self, error: BaseException) -> BaseException:
        """What an error of SQLite means for the caller, where that is known."""
        if _is_damage(error):
            return Damaged(self.path)
        if isinstance(error, sqlite3.OperationalError) and not os.path.exists(self.path):
            return Deleted(self.folder)
        return error

    # -- the disk --------------------------------------------------------------

    def flush(self, upto: int | None = None, *, of_all: bool = False) -> None:
        """Return when everything committed so far survives a power failure.

        With ``of_all`` also what other processes committed, such as what this
        one has read and is about to note in another database.
        """
        upto = self._commits if upto is None else upto
        if self.scratch:
            return
        with self._flushing:
            if self._flushed >= upto and not (of_all and self._journal_grew()):
                return
            commits = self._commits
            try:
                self._flush_more()
                if self._unsure:
                    self._settle()
                else:
                    self._flush_journal()
            except (OSError, sqlite3.Error) as error:
                self._unsure = True
                with self._thread:
                    self._drop()
                raise NotSaved(f"{self.path}: {error}") from error
            self._flushed = commits

    def _journal_grew(self) -> bool:
        """Whether the journal holds anything that no flush of this process covered."""
        try:
            status = os.stat(self._journal)
        except FileNotFoundError:
            return False    # folded into the file, and the fold flushed it
        return status.st_size > 0 and _content_of(status) != self._flushed_content

    def _flush_journal(self) -> None:
        try:
            # Not to read: Windows scans a changed file that is opened for reading, which takes longer than the flush.
            descriptor = os.open(self._journal, os.O_WRONLY | O_BINARY)
        except FileNotFoundError:
            return  # folded into the file meanwhile; the fold flushed it
        try:
            status = os.fstat(descriptor)
            journal = _identity(status)
            if journal != self._flushed_journal:
                # A new file is found after a power failure only when its folder is on the disk too.
                sync_directory(self.folder)
            flush_file(descriptor)
            self._flushed_journal, self._flushed_content = journal, _content_of(status)
        finally:
            os.close(descriptor)

    def _flush_more(self) -> None:
        """What a subclass has to bring to the disk before the journal that mentions it."""

    def _settle(self) -> None:
        """After a failed flush: a second one that succeeds proves nothing, a complete fold does."""
        with self._locked():
            self._writer()
            busy, length, folded = self._fold("PASSIVE")
            if busy or length != folded:
                raise OSError("a reader keeps the journal from being folded")
        self._unsure = False

    def _fold_when_long(self) -> None:
        size = _size_of(self._journal)
        if size <= self.LONGEST_JOURNAL:
            self._fold_from = self.LONGEST_JOURNAL
        elif size > self._fold_from:
            # A reader may keep part of it: try again when it has grown, not at each write.
            self._fold_from = size + self.LONGEST_JOURNAL // 4
            try:
                self._fold("PASSIVE")
            except (sqlite3.Error, OSError):
                pass  # the write is committed; a full disk stops the fold, not the write

    def _fold(self, mode: str) -> tuple[int, int, int]:
        """Copy the journal into the file, inside the lock. ``(busy, pages in it, pages copied)``.

        It waits for no reader: what one still needs stays for the next time.
        """
        assert self._inside and self._gate is not None and self._writer_connection is not None
        connection = self._writer_connection
        self._count_fold()
        connection.execute("PRAGMA busy_timeout=0")
        try:
            busy, length, folded = connection.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
            # A read that began during the copying may still look into the journal, which can be written over
            # from now on. One that begins after a complete copy reads only the file.
            self._count_fold()
            if mode == "PASSIVE" or busy or length != folded:
                return busy or int(mode != "PASSIVE" and length != folded), length, folded
            return connection.execute(f"PRAGMA wal_checkpoint({mode})").fetchone()
        except sqlite3.OperationalError as error:
            if (error.sqlite_errorcode or 0) & 0xFF in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                return 1, -1, -1
            raise
        finally:
            connection.execute("PRAGMA busy_timeout=10000")

    def _count_fold(self) -> None:
        assert self._gate is not None
        os.lseek(self._gate, 0, os.SEEK_SET)
        count = int.from_bytes(os.read(self._gate, 8), "big") + 1
        os.lseek(self._gate, 0, os.SEEK_SET)
        os.write(self._gate, count.to_bytes(8, "big"))

    def rest(self, wait: float = WAIT) -> bool:
        """Fold the journal into the file and close it: at rest a database is one file and its lock.

        ``False`` when somebody still reads it; the journal then stays for the next time.
        """
        with self._locked(wait):
            commits = self._commits
            # Pure reads open mode=rw with NO_CKPT_ON_CLOSE=True and leave a 0-byte -wal and -shm.
            # When nothing was written here or in the journal, closing our readers with
            # NO_CKPT_ON_CLOSE=False on the last one lets SQLite unlink the empty -wal/-shm with
            # zero writer open, zero PRAGMAs, zero fullfsync checkpoint, and zero fold-count bumps.
            if (self._writer_connection is None and not self._watched and not self._unsure
                    and self._flushed >= commits and not _size_of(self._journal)):
                if not os.path.exists(self._journal):
                    self._drop()
                    self._close_gate()
                    return True
                readers: list[_Connection] = []
                while self._readers:
                    try:
                        readers.append(self._readers.pop()[0])
                    except IndexError:
                        break
                if readers:
                    try:
                        readers[-1].setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, False)
                    finally:
                        for reader in readers:
                            reader.close()
                        self._drop()
                        self._close_gate()
                    return True
            try:
                connection = self._writer()
                self._close_readers()
                done = not self._fold("TRUNCATE")[0]
                if done:
                    # The journal is empty, so the last connection that closes may remove it.
                    connection.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, False)
                    self._flushed = max(self._flushed, commits)
                    self._unsure = False
                    if self._watched:
                        self._watched = self.watcher is not None and not self.watcher.ends(self, connection)
            finally:
                self._drop()
                self._close_gate()
        return done

    def _used(self) -> None:
        _upkeep.used(self)

    def close(self) -> None:
        """Close what this object has open, without folding. The next use opens it again."""
        _upkeep.forget(self)
        with self._thread:
            self._drop()
            self._close_gate()

    # -- the lock --------------------------------------------------------------

    @contextmanager
    def _locked(self, wait: float = WAIT) -> Iterator[None]:
        end = time.monotonic() + wait
        thread = self._thread  # a forked child gets a new one
        if not thread.acquire(timeout=max(0.0, wait)):
            raise Busy(f"another thread holds {self.path}")
        try:
            if self._inside:
                raise RuntimeError("a write inside a write")
            self._take_gate(end)
            self._inside = True
            try:
                yield
            finally:
                self._inside = False
                if self._gate is not None:
                    locking.flock(self._gate, locking.LOCK_UN)
        finally:
            thread.release()

    def _take_gate(self, end: float) -> None:
        while True:
            if self._gate is None:
                try:
                    self._gate = self._open_gate()
                except FileNotFoundError:
                    self._drop()
                    raise Deleted(self.folder) from None
            pause = 0.0005
            while True:
                try:
                    locking.flock(self._gate, locking.LOCK_EX | locking.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= end:
                        raise Busy(f"another process holds {self.path}") from None
                time.sleep(pause)
                pause = min(pause * 1.5, 0.01)
            if _identity(os.fstat(self._gate)) == _identity_at(self._lock_path):
                return
            self._close_gate()  # the folder was removed or replaced while this waited

    def _open_gate(self) -> int:
        """The lock file. One that is there is opened as it is: Windows takes twice as long to open one it may make."""
        try:
            return os.open(self._lock_path, os.O_RDWR | O_BINARY)
        except FileNotFoundError:
            # The lock file of a database that is there may have been left out of a backup.
            if not self._create and not os.path.exists(self.path):
                raise
            return os.open(self._lock_path, os.O_RDWR | O_BINARY | os.O_CREAT, 0o600)

    def _close_gate(self) -> None:
        gate, self._gate = self._gate, None
        if gate is not None:
            os.close(gate)

    def _folds(self) -> tuple[int, int, bytes] | None:
        """How often the journal was folded, and in which lock file that is counted."""
        for kept in self._fold_counts[:1]:
            # Another thread may close it meanwhile, and its number be given to another file.
            try:
                identity, count = _identity(os.fstat(kept)), os.pread(kept, 8, 0)
                if identity == _identity_at(self._lock_path) and self._fold_counts == [kept]:
                    return *identity, count
            except OSError:
                pass
        try:
            descriptor = os.open(self._lock_path, os.O_RDONLY | O_BINARY)
        except FileNotFoundError:
            return None
        try:
            found = *_identity(os.fstat(descriptor)), os.read(descriptor, 8)
            if _PREAD and self._thread.acquire(blocking=False):
                try:
                    if self._readers and not self._fold_counts:
                        self._fold_counts.append(descriptor)
                        descriptor = None
                finally:
                    self._thread.release()
            return found
        finally:
            if descriptor is not None:
                os.close(descriptor)

    # -- connections -----------------------------------------------------------

    def _address(self, options: str) -> str:
        return "file:" + quote(self.path) + "?" + options

    def _connect(self, mode: str) -> _Connection:
        end = time.monotonic() + _ENDING
        while True:
            try:
                return self._connect_once(mode)
            except sqlite3.OperationalError as error:
                # The locks of a process that is killed are gone before its view of the -shm file is. SQLite then
                # begins that file anew, which Windows refuses as long as it is mapped.
                if os.name != "nt" or getattr(error, "sqlite_errorcode", None) not in _STILL_MAPPED or time.monotonic() >= end:
                    raise
            time.sleep(0.01)

    def _connect_once(self, mode: str) -> _Connection:
        connection = sqlite3.connect(
            self._address(f"mode={mode}"), uri=True, isolation_level=None, check_same_thread=False,
            timeout=10, cached_statements=256, factory=_Connection)
        try:
            if self._keeps_journal:
                connection.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
            for setting in ("wal_autocheckpoint=0", "journal_size_limit=0",
                            f"synchronous={'OFF' if self.scratch else 'NORMAL'}", "checkpoint_fullfsync=ON",
                            "secure_delete=ON", "cache_size=-2000", "temp_store=MEMORY"):
                connection.execute("PRAGMA " + setting)
        except BaseException:
            connection.close()
            raise
        return connection

    def _writer(self) -> sqlite3.Connection:
        """The one connection that writes, opened again when the journal is no longer the one it has."""
        if self._writer_connection is not None and self._checks_journal \
                and _identity_at(self._journal) != self._written_journal:
            self._drop()
        if self._writer_connection is None:
            try:
                connection = self._open_writer()
            except sqlite3.DatabaseError as error:
                named = self._named(error)
                raise named from (None if named is error else error)    # a cause that is itself makes a circle
            self._writer_connection = connection
            self._written_journal = _identity_at(self._journal)
            self._create = self.MADE_AGAIN
        return self._writer_connection

    def _open_writer(self) -> sqlite3.Connection:
        if self._create and not os.path.exists(self.path):
            self._before_creation()
            self._make()
        connection = self._connect("rw")
        try:
            self._step_up(connection, self._ready(connection))
            return connection
        except BaseException:
            connection.close()
            raise

    def _make(self) -> None:
        """Make the file beside its place and then give it its name: one that is there has its tables."""
        made = self._made_beside()
        for beside in (self._journal, self.path + "-shm"):
            remove_file(beside)     # of a file that was deleted alone: it would be applied to the new one
        replace_file(made, self.path)
        if self.scratch:
            return
        # Its name and those of its folders, or a power failure takes the file with all that is flushed into it.
        for folder in (self.folder, os.path.dirname(self.folder), os.path.dirname(os.path.dirname(self.folder))):
            sync_directory(folder)

    def _empty_in_place(self) -> None:
        """Turn the file into an empty one while other processes have it open, inside the lock.

        For Windows, where such a file cannot be removed: SQLite opens it
        without the right to delete it. Until the last step a read of another
        process finds no database and reports damage; it never finds rows of
        both files.
        """
        assert self._inside and self._writer_connection is None
        made = self._made_beside()
        with open(made, "rb") as handle:
            content = handle.read()
        magic = 16      # the length of what every SQLite file begins with
        self._count_fold()
        with open(self.path, "rb+", buffering=0) as handle:
            handle.write(bytes(magic))
            # A journal and an index of it without their headers make SQLite begin both anew. The journal
            # goes first: an index is made again from a journal that can be read.
            for beside, header in ((self._journal, 32), (self.path + "-shm", 96)):
                try:
                    with open(beside, "rb+", buffering=0) as other:
                        other.write(bytes(header))
                except FileNotFoundError:
                    pass
            handle.write(content[magic:])
            handle.truncate(len(content))
            flush_file(handle.fileno())
            handle.seek(0)
            handle.write(content[:magic])
            flush_file(handle.fileno())
        self._count_fold()
        remove_file(made)
        # A connection keeps the pages it has read until the index of the journal differs, which a write brings about.
        self._writer().execute(f"PRAGMA user_version={len(self.STEPS)}")

    def _made_beside(self) -> str:
        """The path of a new file with its tables, beside the place of this one and on the disk."""
        made = self.path + ".new"
        for left in (made, made + "-journal"):
            remove_file(left)       # by a process that was killed here
        os.close(os.open(made, os.O_RDWR | os.O_CREAT | O_BINARY, 0o600))
        connection = sqlite3.connect(made, isolation_level=None)
        try:
            for setting in ("synchronous=OFF", f"page_size={self.PAGE}", "auto_vacuum=INCREMENTAL"):
                connection.execute("PRAGMA " + setting)
            self._step_up(connection, 0)
            connection.execute("PRAGMA journal_mode=WAL")
        finally:
            connection.close()
        if not self.scratch:
            with open(made, "rb+") as handle:
                flush_file(handle.fileno())
        return made

    def _step_up(self, connection: sqlite3.Connection, have: int) -> None:
        if have < len(self.STEPS):
            steps = ";".join(self.STEPS[have:])
            connection.executescript(
                f"BEGIN IMMEDIATE;{steps};PRAGMA application_id={self.APPLICATION};"
                f"PRAGMA user_version={len(self.STEPS)};COMMIT;")

    def _ready(self, connection: sqlite3.Connection) -> int:
        """Make SQLite open the journal. The steps the file has; a file without any is not one of this program."""
        have = connection.execute("PRAGMA user_version").fetchone()[0]
        if not have:
            raise Damaged(self.path)
        return have

    def _reader(self) -> tuple[_Connection, tuple[int, int] | None]:
        journal = _identity_at(self._journal)
        while journal is not None:
            try:
                connection, opened = self._readers.pop()
            except IndexError:
                break
            if opened == journal:
                return connection, journal
            connection.close()
        try:
            connection = self._connect("rw")  # SQLite may have to make the -shm file
            try:
                if self._ready(connection) < len(self.STEPS):
                    with self._locked():
                        self._writer()  # brings an older file up to date
                connection.execute("PRAGMA query_only=1")
            except BaseException:
                connection.close()
                raise
        except sqlite3.DatabaseError as error:
            named = self._named(error)
            raise named from (None if named is error else error)
        return connection, _identity_at(self._journal)

    def _kept_with_lock_file(self) -> tuple[_Connection, tuple[int, int], bytes] | None:
        """On Windows, a kept connection, its journal and how often that was folded."""
        while True:
            try:
                connection, journal = self._readers.pop()
            except IndexError:
                break
            if connection.lock_file is None:
                self._readers.append((connection, journal))
                break
            folds = connection.folds()
            if folds is not None:
                return connection, journal, folds
            connection.close()
        return None

    def _keep(self, connection: _Connection, journal: tuple[int, int] | None) -> None:
        if journal is not None and len(self._readers) < _READERS:
            try:
                if _WINDOWS and not connection.kept_before:
                    connection.kept_before = True
                    if _leads_by_itself(self._lock_path):
                        connection.lock_file = open(self._lock_path, "rb", buffering=0)
                self._readers.append((connection, journal))
                return
            except OSError:
                pass
        connection.close()

    def _is_held(self) -> bool:
        """Whether a kept connection makes sure that the files are those it has open."""
        return any(connection.lock_file is not None for connection, _journal in self._readers[-1:])

    def _close_readers(self) -> None:
        while self._readers:
            try:
                self._readers.pop()[0].close()
            except IndexError:
                break   # another thread took the last one
        while self._fold_counts:
            try:
                os.close(self._fold_counts.pop())
            except IndexError:
                return

    def _drop(self) -> None:
        """Close every connection that is not in use."""
        connection, self._writer_connection = self._writer_connection, None
        # A later journal may get the number of this one, once nobody has it open.
        self._flushed_journal = self._flushed_content = None
        if connection is not None:
            connection.close()
        self._close_readers()

    def _forget(self) -> None:
        """In a forked child: a connection belongs to the process that opened it, so it is not even closed."""
        _left_by_fork.append((self._writer_connection, self._readers))
        self._writer_connection = None
        gate, counts = self._gate, self._fold_counts
        self._reset_locks()
        for descriptor in counts:
            os.close(descriptor)
        if gate is not None:
            # A copy kept here would hold the lock on after the parent died in a write.
            os.close(gate)


class _Upkeep:
    """The one thread of a process that flushes what is not durable and closes what is idle.

    It starts with the first use and ends when no database is open.
    """

    def __init__(self) -> None:
        self._changed = threading.Condition()
        self._flushes: dict[Database, float] = {}
        self._uses: dict[Database, float] = {}      # in the order of their last use
        self._thread: threading.Thread | None = None
        self._ending = False    # the process ends: whoever is used now is closed by that, not by a new thread

    def used(self, database: Database) -> None:
        with self._changed:
            self._uses.pop(database, None)
            self._uses[database] = time.monotonic()
            if self._ending:
                return
            if self._thread is None:
                self._start()
            elif len(self._uses) > MOST_OPEN:
                self._changed.notify()

    def flush_soon(self, database: Database) -> None:
        with self._changed:
            if database not in self._flushes:
                self._flushes[database] = time.monotonic() + FLUSH_WITHIN
                self._changed.notify()
            if self._thread is None and not self._ending:
                self._start()

    def forget(self, database: Database) -> None:
        with self._changed:
            self._uses.pop(database, None)
            self._flushes.pop(database, None)

    def _start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="record-upkeep", daemon=True)
        self._thread.start()

    def _due(self) -> tuple[Database, bool] | float | None:
        """A database and whether it is to be flushed (else closed), or how long until one is, or nothing at all."""
        now = time.monotonic()
        wait = None
        for database, at in self._flushes.items():
            if at <= now:
                return database, True
            wait = at - now if wait is None else min(wait, at - now)
        for database, at in self._uses.items():
            if at + REST_AFTER <= now or len(self._uses) > MOST_OPEN:
                return database, False
            return at + REST_AFTER - now if wait is None else min(wait, at + REST_AFTER - now)
        return wait

    def _run(self) -> None:
        while True:
            with self._changed:
                due = self._due()
                if due is None:
                    self._thread = None
                    return
                if isinstance(due, float):
                    self._changed.wait(due)
                    continue
                database, flush = due
                self._flushes.pop(database, None)
                if not flush:
                    self._uses.pop(database, None)
            self._do(database, flush)
            del database, due  # the thread is not what keeps it alive

    def _do(self, database: Database, flush: bool) -> None:
        try:
            if flush:
                database.flush()
            elif not database.rest(wait=1.0) or database._watched:
                self.used(database)  # a reader kept the journal, or the watcher was not told: try again later
        except Deleted:
            pass
        except Busy:
            self.used(database)
        except Exception:
            # Its next durable write, or closing it, folds the journal and so makes up for a failed flush.
            _log.warning("could not %s %s", "flush" if flush else "close", database.path, exc_info=True)

    def close_all(self, wait: float) -> None:
        with self._changed:
            open_now, self._uses = self._uses, {}
            self._flushes.clear()
            self._ending = True
            thread = self._thread
            self._changed.notify()
        while open_now:
            # A watched one is noted in another database as it closes, so that one comes after it.
            database = next((database for database in open_now if database.watcher is not None), next(iter(open_now)))
            del open_now[database]
            try:
                database.rest(wait)
            except Deleted:
                pass
            except (StoreError, OSError, sqlite3.Error):
                _log.warning("could not close %s", database.path, exc_info=True)
            with self._changed:
                open_now.update(self._uses)
                self._uses.clear()
        with self._changed:
            self._ending = False
            self._flushes.clear()   # what was closed is on the disk
            self._changed.notify()  # it may have gone to sleep over a database that was used once more as it closed
        if thread is not None and thread is not threading.current_thread():
            thread.join(wait)


def close_all(wait: float = 5.0) -> None:
    """Flush and close every database this process has open. A process does this as it ends."""
    _upkeep.close_all(wait)


_databases: "weakref.WeakSet[Database]" = weakref.WeakSet()
_left_by_fork: list[Any] = []
_upkeep = _Upkeep()
atexit.register(close_all, 1.0)


def _after_fork() -> None:
    global _upkeep
    _upkeep = _Upkeep()
    for database in list(_databases):
        database._forget()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_after_fork)


def close_here(path: str) -> None:
    """Close what this process has open of one database. Windows moves and replaces no file that is open."""
    def spelled(name: str) -> str:
        return os.path.normcase(plain_path(name))   # with the extended-length prefix it is the same file

    path = spelled(path)
    for database in list(_databases):
        if spelled(database.path) == path:
            database.close()


def close_below(folder: str | os.PathLike[str]) -> None:
    """Fold and close what this process has open in ``folder`` and below it. Windows removes no folder
    that holds an open file."""
    inside = os.path.join(os.path.normcase(plain_path(os.path.abspath(folder))), "")
    found = [database for database in list(_databases)
             if os.path.normcase(plain_path(database.path)).startswith(inside)]
    # A watched one is noted in another database as it closes, so that one comes after it.
    for database in sorted(found, key=lambda each: each.watcher is None):
        try:
            if database.rest():
                _upkeep.forget(database)
        except Deleted:
            pass
        except (StoreError, OSError, sqlite3.Error):
            _log.warning("could not close %s", database.path, exc_info=True)


class _Unopened(Database):
    """A place for a database: its folder and its lock, without a file being made in it."""

    def _writer(self) -> Any:
        return None


@contextmanager
def taking_place(path: str | os.PathLike[str]) -> Iterator[Callable[[str | os.PathLike[str]], None]]:
    """Hold the lock of ``path`` and get the function that makes another file the database there."""
    database = _Unopened(path, create=True)
    close_here(database.path)

    def put(file: str | os.PathLike[str]) -> None:
        with open(filesystem_path(file), "rb+") as handle:
            flush_file(handle.fileno())
        database._count_fold()
        # An old journal would be applied to the new file. It may hold writes that are nowhere else, so it is
        # only moved aside until the file is replaced: Windows refuses that while another program has it open.
        aside = database.path + ASIDE
        remove_file(aside)      # of a process that was killed here
        try:
            with suppress(FileNotFoundError):
                replace_file(database._journal, aside)
            remove_file(database.path + "-shm")
            replace_file(file, database.path)
        except BaseException:
            # An interrupt can also come once the file is replaced. The journal of the one before would damage it.
            if os.path.exists(filesystem_path(file)) and os.path.exists(aside):
                replace_file(aside, database._journal)
            else:
                remove_file(aside)
            raise
        remove_file(aside)
        sync_directory(database.folder)
        sync_directory(os.path.dirname(database.folder))

    try:
        with database._locked():
            yield put
    finally:
        database._close_gate()


def put_in_place(file: str | os.PathLike[str], path: str | os.PathLike[str]) -> None:
    """Make ``file``, which is on the same volume and is moved, the database at ``path``: a restored backup, say."""
    with taking_place(path) as put:
        put(file)


__all__ = [
    "Busy", "Damaged", "Database", "Deleted", "NeedsNewer", "NotSaved", "Purged", "StoreError", "Transaction",
    "Watcher", "close_all", "close_below", "close_here", "database_path", "flush_file", "put_in_place", "taking_place",
]
