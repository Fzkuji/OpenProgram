"""The record of one conversation."""
from __future__ import annotations

import hashlib
import os
import sqlite3
import threading
import weakref
from collections.abc import Iterator
from contextlib import AbstractContextManager
from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from openprogram.host._platform.filesystem import filesystem_path, plain_path

from . import reading, schema
from .database import WAIT, Damaged, Database, Deleted, NeedsNewer, Watcher, database_path
from .files import Files, Kept, Packed
from .nodes import Changes, Message, Node, Operation, Part, Row
from .schema import FEATURES
from .write import Write, now, operation_of

RECORD = "record.sqlite"
#: One read of a request or of a walk returns about this much text, so that it stays short.
_PIECE = 4_000_000

_WINDOWS_NAMES = {"con", "prn", "aux", "nul", *(f"{port}{n}" for port in ("com", "lpt") for n in range(10))}
_PLAIN = frozenset("abcdefghijklmnopqrstuvwxyz0123456789._-")


@lru_cache(maxsize=1024)     # asked several times in every read and write
def folder_name(session_id: str) -> str:
    """The folder of a conversation: its id, with ``%xx`` for what a file system treats specially.

    Capital letters are among that, because ``a`` and ``A`` are one name on
    macOS and Windows. A very long id is shortened to a digest.
    """
    if not session_id:
        raise ValueError("a conversation needs an id")
    name = "".join(character if character in _PLAIN else "".join(
        f"%{byte:02x}" for byte in character.encode("utf-8", "surrogatepass")) for character in session_id)
    if name[0] == "." or name.partition(".")[0] in _WINDOWS_NAMES:
        name = f"%{ord(name[0]):02x}{name[1:]}"     # `.deleted` and `.trash` are not conversations
    if name[-1] == ".":
        name = name[:-1] + "%2e"                    # Windows drops it
    if len(name) > 100:                             # Windows allows 260 characters for the whole path
        name = f"{name[:34]}%%{hashlib.sha256(session_id.encode('utf-8', 'surrogatepass')).hexdigest()}"
    return name


def id_of(name: str) -> str:
    """The id a folder name stands for. A shortened one stays as it is: the record itself says which it is."""
    return name if "%%" in name else unquote(name, errors="surrogatepass")


def conversations_root() -> Path:
    from openprogram.state.paths import get_state_dir
    return Path(get_state_dir()) / "conversations"


_open: "weakref.WeakValueDictionary[str, Record]" = weakref.WeakValueDictionary()
_watchers: dict[str, Watcher] = {}      # by the folder the conversations are in
_opening = threading.Lock()


def _after_fork() -> None:
    global _opening
    _opening = threading.Lock()     # another thread of the parent may have held it


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_after_fork)


def open_record(session_id: str, *, create: bool = False, root: str | os.PathLike[str] | None = None) -> "Record":
    """The record of a conversation, one object for this process.

    It needs no closing: what is unused for 30 s is folded into its one file
    and closed. ``FileNotFoundError`` when there is none and ``create`` is not
    set, :class:`Deleted` when its owner removed it. One that is there in the
    old form only is converted first (``old_form.bring``).
    """
    place = os.path.join(root if root is not None else conversations_root(), folder_name(session_id))
    key = plain_path(os.path.abspath(place))
    record = _open.get(key)
    if record is not None and os.path.exists(record.path):
        if _stays_deleted(key):
            raise Deleted(session_id)
        return record
    folder = Path(place)
    if not os.path.exists(database_path(folder / RECORD)) or _stays_deleted(key):
        if is_deleted(folder.parent, session_id):
            raise Deleted(session_id)
        from .old_form import bring

        bring(folder.parent, session_id)    # one of the form before this one gets its record now
    # Made outside `_opening`: another process may hold this one for a while, and the others must not wait for it.
    record = Record(folder, session_id=session_id, create=create)
    with _opening:
        first = _open.get(key)
        if first is None or not os.path.exists(first.path):
            _open[key] = first = record
            record.watcher = _watchers.get(os.path.dirname(key))
    if first is not record:
        record.close()
    return first


def record_at(folder: str | os.PathLike[str]) -> "Record":
    """The record in ``folder``: the object this process has for it, or one of its own for a :func:`visit`."""
    key = plain_path(os.path.abspath(folder))
    record = _open.get(key)
    return record if record is not None and os.path.exists(record.path) else Record(key)


def watch(root: str | os.PathLike[str], watcher: Watcher | None) -> None:
    """Have ``watcher`` told of every conversation in ``root`` this process writes, from ``open_record`` on."""
    root = plain_path(os.path.abspath(root))
    with _opening:
        if watcher is None:
            _watchers.pop(root, None)
        else:
            _watchers[root] = watcher
        for record in list(_open.values()):
            if os.path.dirname(record.folder) == root:
                record.watcher = watcher


def is_deleted(root: str | os.PathLike[str], session_id: str) -> bool:
    """Whether the owner removed this conversation. An import does not bring it back."""
    return os.path.exists(filesystem_path(os.path.join(root, ".deleted", folder_name(session_id))))


def _stays_deleted(folder: str) -> bool:
    """Whether the record in this folder is one its owner deleted: Windows moves no folder another process has a file
    open in, so it stays until the upkeep. One that was put back from a backup has a mark, too, until then."""
    root, _, name = folder.rpartition(os.sep)
    if not os.path.exists(filesystem_path(f"{root}{os.sep}.deleted{os.sep}{name}")):
        return False
    try:
        # An object of its own, which holds no file open afterwards: the folder is still to be moved.
        return visit(Record(folder), lambda db: reading.item(db, "field", "removed")) is not None
    except (Damaged, Deleted, FileNotFoundError):
        return True


class Record(Database):
    """One conversation in one SQLite file. See the package for how to use it."""

    STEPS = schema.STEPS
    APPLICATION = schema.APPLICATION
    TRANSACTION = Write

    def __init__(self, folder: str | os.PathLike[str], *, session_id: str | None = None, create: bool = False,
                 scratch: bool = False) -> None:
        self.files = Files(os.path.abspath(folder), scratch=scratch)
        #: What readers keep for each other while this is open.
        self.kept: Any = None
        super().__init__(os.path.join(folder, RECORD), create=create, scratch=scratch)
        if create and session_id is not None and self.item("field", "id") is None:
            with self.write(durable=False) as w:
                w.put("field", "id", session_id)

    def _drop(self) -> None:
        self.kept = None
        super()._drop()

    @property
    def session_id(self) -> str:
        """The id of the conversation; the folder name may be a changed form of it."""
        return self.item("field", "id") or id_of(os.path.basename(self.folder))

    # -- writing ---------------------------------------------------------------

    def write(self, durable: bool = True, *, wait: float = WAIT) -> AbstractContextManager[Write]:
        """``with record.write() as w:`` writes one fact, see :class:`Write`.

        ``durable`` returns once it survives a power failure. Without it that
        takes up to a second: for streamed text, and for what has another
        source to read it from again.
        """
        return super().write(durable, wait=wait)

    def packed(self, value: Any) -> Packed:
        """A large value for ``Write.body`` or ``Write.part``, packed before the write so that nobody waits for it."""
        return self.files.packed(value)

    def keep(self, content: bytes | str | os.PathLike[str], *, name: str | None = None,
             type: str | None = None) -> Kept:
        """Bring a file to the disk before the write that attaches it with ``Write.file``."""
        return self.files.keep(content, name=name, type=type)

    def write_removed(self) -> AbstractContextManager[Write]:
        """:meth:`write` for the removal itself, which alone may still write a removed conversation."""
        return self._write(True, lambda connection: self._begin_write(connection, removed_too=True))

    def _begin_write(self, connection: sqlite3.Connection, removed_too: bool = False) -> int:
        node, item, removed, features = connection.execute(
            "SELECT (SELECT max(changed) FROM node), (SELECT max(changed) FROM item), "
            "(SELECT value FROM item WHERE space='field' AND key='removed'), "
            "EXISTS(SELECT 1 FROM item WHERE space='format')").fetchone()
        if features:
            self._check_features(connection, writing=True)
        if removed is not None and not removed_too:
            raise Deleted(self.folder)
        return max((node or 0) + 1, (item or 0) + 1, now())

    def _before_creation(self) -> None:
        # `delete` leaves its mark before it moves the folder away, so a new one is not made after it.
        if os.path.exists(filesystem_path(os.path.join(os.path.dirname(self.folder), ".deleted", os.path.basename(self.folder)))):
            raise Deleted(self.folder)

    def _begin_read(self, connection: sqlite3.Connection) -> None:
        self._check_features(connection, writing=False)

    def _check_features(self, connection: sqlite3.Connection, *, writing: bool) -> None:
        """Another program may add a feature while the file is open here, so every transaction asks."""
        for name, needs in connection.execute(
                "SELECT key, value FROM item WHERE space='format' AND value IS NOT NULL").fetchall():
            if name in FEATURES:
                continue
            needs = reading.json_cell(needs)
            if writing or needs.get("needs") != "write":
                raise NeedsNewer(f"{self.path} uses {name}, which version {needs.get('since')} understands")

    def _flush_more(self) -> None:
        self.files.flush()

    # -- reading ---------------------------------------------------------------

    def screen(self, at: str = "main", items: int = 60, before: tuple[str, int] | None = None) -> list[Message]:
        """The last messages of a branch, or before a message id, with about ``items`` parts in all.

        A long reply comes with its last parts only. ``before`` takes the
        ``place`` of the first message of the screen that follows. Calls have
        their brief and sizes, not their bodies.
        """
        return self.read(lambda db: reading.screen(db, self.files, at, items, before))

    def node(self, id: str, *, bodies: bool = True) -> Node | None:
        """One node by its public id."""
        def get(db: sqlite3.Connection) -> Node | None:
            node = reading.node_by_id(db, id)
            if node is not None and bodies:
                node.bodies = reading.bodies(db, self.files, node.n)
            return node
        return self.read(get)

    def parts(self, id: str, *, bodies: bool = False, last: int | None = None, after: int | None = None) -> list[Part]:
        """The parts of a node in order: the last ``last`` ones, or those behind part ``after``."""
        def get(db: sqlite3.Connection) -> list[Part]:
            node = reading.node_by_id(db, id)
            return [] if node is None else reading.parts(
                db, self.files, node, with_bodies=bodies, last=last, after=after)
        return self.read(get)

    def live(self, id: str, after: int = -1) -> dict[int, tuple[str, int]]:
        """What still arrives at a node, by ``idx``: the text behind piece ``after``, and the last piece.

        What a running call prints is under ``PRINTED``.
        """
        def get(db: sqlite3.Connection) -> dict[int, tuple[str, int]]:
            row = db.execute("SELECT n FROM node WHERE id=?", (id,)).fetchone()
            return {} if row is None else reading.streamed(db, row[0], after)
        return self.read(get)

    def chain(self, at: str = "main", *, to_summary: bool = True) -> list[Node]:
        """The messages of a branch, or up to a message id, first to last, without what was withdrawn.

        The summary in effect stands in place of the messages it covers,
        unless ``to_summary`` is false.
        """
        def get(db: sqlite3.Connection) -> list[Node]:
            head = reading.head_of(db, at)
            numbers = [] if head is None else reading.chain(db, head, to_summary=to_summary)
            return [node for n in numbers if (node := reading.node_by_n(db, n)) is not None]
        return self.read(get)

    def request(self, at: str = "main", *, until: int | None = None) -> Iterator[Message]:
        """What the model reads next on a branch, or after a message id: message by message, so that it needs little memory.

        Calls come with their seen sides and ``part.seen``, shortened where a
        view says so. ``until`` leaves out the parts of the last message from
        that ``idx`` on, and the summaries written later: the request that
        produced that round.
        """
        def plan(db: sqlite3.Connection) -> tuple[list[int], Any, dict[int, tuple[str, str | None]]]:
            head = reading.head_of(db, at)
            later = () if until is None or head is None else reading.summaries_after(db, head, until)
            numbers = [] if head is None else reading.chain(db, head, without=later)
            end = None if until is None or head is None else (head, until)
            return numbers, end, reading.views(db, self.files, numbers, end)
        numbers, end, states = self.read(plan)
        for message in self._messages(numbers, seen=True, until=end):
            message.parts = reading.sent(message.parts, states)
            yield message

    def walk(self, *, after: int = 0) -> Iterator[Message]:
        """Every node with its content, in the order of their numbers, behind number ``after``.

        For an export, an index or a comparison. A call is a node of its own
        here and has its bodies there.
        """
        while True:
            numbers = self.read(lambda db, after=after: [n for n, in db.execute(
                "SELECT n FROM node WHERE n>? ORDER BY n LIMIT 1000", (after,))])
            if not numbers:
                return
            yield from self._messages(numbers, own=True)
            after = numbers[-1]

    def _messages(self, numbers: list[int], *, seen: bool = False, own: bool = False,
                  until: tuple[int, int] | None = None) -> Iterator[Message]:
        """These nodes in several reads. What is finished is written once, so they fit together."""
        at = 0
        while at < len(numbers):
            def get(db: sqlite3.Connection, at: int = at) -> tuple[list[Message], int]:
                found: list[Message] = []
                size = 0
                while at < len(numbers) and size < _PIECE:
                    node = reading.node_by_n(db, numbers[at])
                    at += 1
                    if node is None:
                        continue
                    node.bodies = reading.bodies(db, self.files, node.n, seen=seen)
                    before = until[1] if until is not None and until[0] == node.n else None
                    parts = reading.parts(db, self.files, node, with_bodies=not own, seen=seen, before=before)
                    size += 200 + sum(sum(part.node.sizes.values()) if part.node is not None else len(part.text or "")
                                      for part in parts)
                    found.append(Message(node, parts))
                return found, at
            found, at = self.read(get)
            yield from found

    def structure(self) -> list[Row]:
        """Every node without content, for a map of the whole conversation."""
        return self.read(reading.structure)

    def unfinished(self) -> list[Node]:
        """The nodes that are not over: what a writer that ended without a word left behind."""
        return self.read(lambda db: [reading.node_of(row) for row in db.execute(
            f"SELECT {reading.NODE} FROM node WHERE ended IS NULL ORDER BY n")])

    def changes(self, stamp: int) -> Changes:
        """Every node and item changed after ``stamp``, as it is now, and the stamp to ask from next.

        Asking twice is harmless, and a reader may stay away for any time. A
        reply is named as a whole: ask ``parts(id, after=...)`` for its new
        parts, and again for those that were open.
        """
        return self.read(lambda db: reading.changes(db, stamp))

    def item(self, space: str, key: str) -> Any:
        """One named value, or ``None``."""
        return self.read(lambda db: reading.item(db, space, key))

    def items(self, space: str) -> dict[str, Any]:
        """The named values of a space."""
        return self.read(lambda db: reading.items(db, space))

    def operation(self, key: str) -> Operation | None:
        """What became of an operation of the owner."""
        found = self.item("op", key)
        return None if found is None else operation_of(key, found)

    def is_whole(self) -> bool:
        """Whether SQLite finds its file in order. Reads every page: for the bulk process."""
        return self.read(lambda db: db.execute("PRAGMA quick_check(1)").fetchone()[0], long=True) == "ok"


def visit(folder: str | os.PathLike[str] | Record, fn: Any, *, hold: bool = False) -> Any:
    """``fn(connection)`` on the record in ``folder``, for a look at many conversations at rest.

    Holds its lock meanwhile, with ``hold`` also when it is in use, and leaves no file beside it.
    """
    record = folder if isinstance(folder, Record) else record_at(folder)
    try:
        return record.visit(fn, hold=hold)
    finally:
        if _open.get(record.folder) is not record and (record._writer_connection is not None or record._readers):
            if hold:
                record.rest()       # the files beside it may be left by a process that was killed
            else:
                record.close()      # another process uses it, and would have to begin a new journal


__all__ = ["RECORD", "Record", "conversations_root", "folder_name", "is_deleted", "open_record", "visit", "watch"]
