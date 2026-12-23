"""``catalog.sqlite``: the list of conversations, and what leads to one of them.

Each row is made from a record by :func:`row_of` and by nothing else, so a
rebuild gives the same rows. It is written after what it says has reached the
disk, and an older state of a record never replaces a newer one. Only
:meth:`Catalog.compare` may do that, inside the lock of the record: after a
power failure or with a restored backup the record is older than its row.
"""
from __future__ import annotations

import logging
import os
import sqlite3
import time
from collections.abc import Callable, Iterable, Mapping
from typing import Any, NamedTuple

from openprogram.host._platform.filesystem import read_json_or_none
from openprogram.host._platform.processes import process_start_token, process_started_as
from openprogram.state.store.record import reading
from openprogram.state.store.record.database import (
    Busy, Damaged, Database, Deleted, NeedsNewer, StoreError, Transaction)
from openprogram.state.store.record.packing import dumps, loads, plain
from openprogram.state.store.record.record import RECORD, Record, folder_name, id_of, record_at, visit, watch
from openprogram.state.store.record.write import now

from .derived import STATE, Derived, id_in_mark, set_state
from .texts import is_drawn, said

_log = logging.getLogger(__name__)

#: Raised when :func:`row_of` gives another row for the same record: every row is then made again.
RULE = 1
#: The fields of a conversation a list shows or filters by, besides those with a column of their own.
SHOWN = ("channel", "account_id", "peer_display", "peer_id", "group", "sort_at", "sort_since", "agent_trial",
         "harness", "model_override", "external_archive_sync")
_FIELDS = ("title", "project", "agent_id", "source", "created", "updated", "archived", "pinned", "unread", "status",
           "removed", "branch", *SHOWN)
#: The tables of the run rows and of the followed sources, as spaces of a record.
EXECUTIONS = "run.executions"
SOURCES = "source"
#: A conversation waits so many seconds for the catalog as it begins or ends to be written. When a process that was
#: stopped holds the lock, the others go on, and begin to ask again after a while.
_PATIENCE, _ASK_AGAIN = 1.0, 10.0
#: A row that is gone is still named to who asks for changes, this long.
_GONE_FOR = 30 * 86_400_000

# The user messages up the chain, newest first. A goal that runs for days has thousands that no person wrote.
_ASKED = """WITH RECURSIVE chain(n, predecessor, role, hidden, attrs) AS (
  SELECT n, predecessor, role, hidden, attrs FROM node WHERE n=? UNION ALL
  SELECT node.n, node.predecessor, node.role, node.hidden, node.attrs FROM chain JOIN node ON node.n=chain.predecessor)
SELECT n FROM chain WHERE role='user' AND hidden IS NULL AND json_extract(attrs, '$.display') IS NOT 'runtime'"""

COLUMNS = ("id", "project", "agent", "source", "title", "preview", "created", "updated", "archived", "pinned", "unread",
           "status", "messages", "more", "size", "stamp", "rule")
#: What stands behind it is no change of the list.
_SIZE = COLUMNS.index("size")
_STAMP = COLUMNS.index("stamp")
_READ = ",".join(COLUMNS[:_STAMP])


class Conversation(NamedTuple):
    """A row of the list. Times are whole milliseconds."""

    id: str
    project: str | None
    agent: str | None
    source: str | None
    title: str | None
    preview: str
    created: int | None         # nothing: a draft, which no list shows
    updated: int | None
    archived: bool
    pinned: bool
    unread: bool
    status: str                 # running while a node of it is not over
    messages: int               # on the branch it is on
    more: dict[str, Any]        # the fields of ``SHOWN`` it has, and ``origin``: the agent it was brought in from
    size: int                   # bytes of its record


class Source(NamedTuple):
    """A conversation of another agent, as ``<agent>:<id>``."""

    key: str
    conversation: str | None    # what follows it, or followed it until the owner deleted that
    fate: str                   # followed, deleted or left_out
    facts: Any


class Compared(NamedTuple):
    looked: int
    changed: list[str]              # rows that differed or were missing
    gone: list[str]                 # rows whose conversation is not there
    unreadable: dict[str, str]      # folder → why; its row stays as it was


class Changed(NamedTuple):
    rows: list[Conversation]
    gone: list[str]
    stamp: int                      # ask from here the next time


class _Facts(NamedTuple):
    """What one read of a record gives the catalog."""

    id: str
    row: tuple[Any, ...] | None     # nothing: the owner removed the conversation
    stamp: int
    executions: list[str]           # those changed since the row was made
    sources: dict[str, Any]
    removed_text: bool              # since the row was made


def _id_of(folder: str, db: sqlite3.Connection) -> str:
    return reading.item(db, "field", "id") or id_of(os.path.basename(folder))


def _stamp_of(db: sqlite3.Connection) -> int:
    return db.execute("SELECT max(coalesce((SELECT max(changed) FROM node), 0), "
                      "coalesce((SELECT max(changed) FROM item), 0))").fetchone()[0]


def _facts_of(record: Record, db: sqlite3.Connection, since: int) -> _Facts:
    fields = {key: reading.json_cell(value) for key, value in db.execute(
        f"SELECT key, value FROM item WHERE space='field' AND key IN ({','.join('?' * len(_FIELDS))})", _FIELDS)}
    id = _id_of(record.folder, db)
    stamp = _stamp_of(db)
    sources = reading.items(db, SOURCES)
    named = db.execute(f"SELECT space, key FROM item INDEXED BY {'item_changed' if since else 'sqlite_autoindex_item_1'} "
                       "WHERE changed>? AND space IN (?, 'clean')", (since, EXECUTIONS)).fetchall()
    return _Facts(id, None if fields.get("removed") else row_of(record, db, id, fields, sources, stamp), stamp,
                  [key for space, key in named if space == EXECUTIONS], sources,
                  any(space == "clean" for space, _key in named))


def row_of(record: Record, db: sqlite3.Connection, id: str, fields: Mapping[str, Any], sources: Mapping[str, Any],
           stamp: int) -> tuple[Any, ...]:
    """The row of a conversation. Its cost grows only with the messages since a person last wrote."""
    head = (reading.item(db, "branch", fields.get("branch") or "main") or {}).get("head")
    messages = 0 if head is None else (db.execute("SELECT depth FROM node WHERE n=?", (head,)).fetchone() or (0,))[0]
    last = db.execute("SELECT created FROM node ORDER BY n DESC LIMIT 1").fetchone()
    unfinished = db.execute("SELECT EXISTS(SELECT 1 FROM node WHERE ended IS NULL)").fetchone()[0]
    pages, page = db.execute("SELECT * FROM pragma_page_count, pragma_page_size").fetchone()
    more = {name: fields[name] for name in SHOWN if fields.get(name) is not None}
    if sources:
        more["origin"] = next(iter(sources)).partition(":")[0]
    created = fields.get("created")
    return (id, fields.get("project"), fields.get("agent_id"), fields.get("source"), plain(fields.get("title")),
            _preview(record, db, head), created, fields.get("updated") or (last[0] if last else created),
            *(int(bool(fields.get(name))) for name in ("archived", "pinned", "unread")),
            "running" if unfinished else fields.get("status") or "idle", messages, dumps(more), pages * page, stamp, RULE)


def _preview(record: Record, db: sqlite3.Connection, head: int | None) -> str:
    """The line under the title: what a person asked last on the branch the conversation is on."""
    from openprogram.state.store.session.session_store.preview import message_preview

    for n, in db.execute(_ASKED, (head,)):
        node = reading.node_by_n(db, n)
        if node is not None and is_drawn(node):
            texts, _after = said(db, record.files, n)
            words = message_preview("".join(text for _idx, text in texts))
            if words:
                return plain(words) or ""
    return ""


class Catalog(Derived):
    """The list of the conversations in one folder. Get it from :func:`open_catalog`."""

    NAME = "catalog.sqlite"
    APPLICATION = 0x4F504341    # OPCA
    STEPS = (f"""
{STATE};
-- One row for each conversation. `listed` is 0 for a draft; a row that is gone keeps its id for a while.
CREATE TABLE conversation(
  id TEXT PRIMARY KEY, project TEXT, agent TEXT, source TEXT, title TEXT, preview TEXT, created INTEGER, updated INTEGER,
  archived INTEGER, pinned INTEGER, unread INTEGER, status TEXT, messages INTEGER, more TEXT, size INTEGER,
  stamp INTEGER, rule INTEGER, listed INTEGER NOT NULL, gone INTEGER NOT NULL DEFAULT 0, changed INTEGER NOT NULL
) WITHOUT ROWID;
CREATE INDEX conversation_time ON conversation(archived, updated DESC, id) WHERE listed=1;
CREATE INDEX conversation_project ON conversation(project, archived, updated DESC, id) WHERE listed=1;
CREATE INDEX conversation_running ON conversation(id) WHERE status='running';
CREATE INDEX conversation_changed ON conversation(changed);

-- Which process may be writing which conversation. The row is there before the first write.
CREATE TABLE open(conversation TEXT, process TEXT, since INTEGER NOT NULL, PRIMARY KEY(conversation, process)) WITHOUT ROWID;

CREATE TABLE execution(id TEXT PRIMARY KEY, conversation TEXT NOT NULL) WITHOUT ROWID;
CREATE INDEX execution_of ON execution(conversation);

-- Conversations of other agents: 'followed' by one of ours, 'deleted' with it, or 'left_out' after a look at them.
CREATE TABLE source(key TEXT PRIMARY KEY, conversation TEXT, fate TEXT NOT NULL, facts TEXT) WITHOUT ROWID;
CREATE INDEX source_of ON source(conversation);

-- What each project.json holds.
CREATE TABLE project(id TEXT PRIMARY KEY, facts TEXT NOT NULL) WITHOUT ROWID
""",)

    _busy_until = 0.0

    def _begin_write(self, connection: sqlite3.Connection) -> int:
        last = connection.execute("SELECT max(changed) FROM conversation").fetchone()[0]
        return max((last or 0) + 1, now())

    # -- the list --------------------------------------------------------------

    def conversations(self, *, project: str | None = None, agent: str | None = None, source: str | None = None,
                      archived: bool | None = False, limit: int | None = 100, offset: int = 0) -> list[Conversation]:
        """The conversations, newest activity first. ``archived=None`` gives those and the others."""
        where, values = _listed(project=project, agent=agent, source=source, archived=archived)
        return self.ask(lambda db: [_conversation(row) for row in db.execute(
            f"SELECT {_READ} FROM conversation WHERE {where} ORDER BY updated DESC, id LIMIT ? OFFSET ?",
            (*values, -1 if limit is None else limit, offset))])

    def count(self, *, project: str | None = None, archived: bool | None = False) -> int:
        """How many of them there are."""
        where, values = _listed(project=project, archived=archived)
        return self.ask(lambda db: db.execute(f"SELECT count(*) FROM conversation WHERE {where}", values).fetchone()[0])

    def conversation(self, id: str) -> Conversation | None:
        """One row, also of a draft."""
        def get(db: sqlite3.Connection) -> Conversation | None:
            row = db.execute(f"SELECT {_READ} FROM conversation WHERE id=? AND gone=0", (id,)).fetchone()
            return None if row is None else _conversation(row)
        return self.ask(get)

    def changes(self, stamp: int) -> Changed:
        """The rows any process changed after ``stamp``, as they are now, and those that are gone.

        A stamp older than 30 days, or of a file that was made again (``compared`` tells), needs the whole list.
        """
        rows = self.ask(lambda db: db.execute(
            f"SELECT {_READ}, gone, changed FROM conversation WHERE changed>? ORDER BY changed", (stamp,)).fetchall())
        return Changed([_conversation(row[:-2]) for row in rows if not row[-2]],
                       [row[0] for row in rows if row[-2]], rows[-1][-1] if rows else stamp)

    def stamps(self) -> dict[str, int]:
        """How far the catalog has read each conversation. The search index compares its own with them."""
        return self.ask(lambda db: dict(db.execute("SELECT id, stamp FROM conversation WHERE gone=0")))

    # -- keeping it ------------------------------------------------------------

    def update(self, record: Record) -> bool:
        """Bring the row of a conversation up to date after a write. Whether it changed.

        Everything it is made from has reached the disk when it is written.
        """
        try:
            facts = record.visit(lambda db: self._facts(record, db))
            record.flush(of_all=True)
        except (Deleted, FileNotFoundError):
            self.forget(id_in_mark(record.folder))
            return True

        def write(w: Transaction) -> bool:
            # One that was deleted since its facts were read does not come back: `delete` forgets it after this.
            return os.path.exists(record.path) and self._write_facts(w, facts)
        return self.note(write)

    def _facts(self, record: Record, db: sqlite3.Connection) -> _Facts:
        """What is new in a record since its row was made."""
        id = _id_of(record.folder, db)
        known = self.ask(lambda db: db.execute(
            "SELECT stamp FROM conversation WHERE id=? AND rule=?", (id, RULE)).fetchone())
        return _facts_of(record, db, known[0] or 0 if known else 0)

    def _write_facts(self, w: Transaction, facts: _Facts, *, compared: bool = False) -> bool:
        """Write what a read of a record gave, unless a later one was written meanwhile. Whether a list looks different."""
        there = w.sql(f"SELECT {','.join(COLUMNS)}, gone FROM conversation WHERE id=?", (facts.id,)).fetchone()
        if there is not None and not compared and (there[_STAMP] or 0) > facts.stamp:
            return False
        if facts.removed_text and there is not None:
            self.unclean(w)
        if there is not None and there[-1]:
            there = None
        for key in facts.executions:
            w.sql("INSERT INTO execution(id, conversation) VALUES(?,?) ON CONFLICT(id) DO UPDATE SET "
                  "conversation=excluded.conversation", (key, facts.id))
        if compared:
            self._drop_others(w, "execution", "id", facts.id, facts.executions)
        self._drop_others(w, "source", "key", facts.id, facts.sources)
        for key in facts.sources:
            w.sql("INSERT INTO source(key, conversation, fate) VALUES(?,?,'followed') ON CONFLICT(key) DO UPDATE SET "
                  "conversation=excluded.conversation, fate='followed', facts=NULL "
                  "WHERE conversation IS NOT excluded.conversation OR fate<>'followed'", (key, facts.id))
        if facts.row is None:
            return self._gone(w, facts.id, facts.stamp)
        if there is not None and there[:_SIZE] == facts.row[:_SIZE]:
            w.sql("UPDATE conversation SET size=?, stamp=?, rule=? WHERE id=?", (*facts.row[_SIZE:], facts.id))
            return False
        created = facts.row[COLUMNS.index("created")]
        names = (*COLUMNS, "listed", "gone", "changed")
        w.sql(f"INSERT INTO conversation({','.join(names)}) VALUES({','.join('?' * len(names))}) "
              f"ON CONFLICT(id) DO UPDATE SET {','.join(f'{name}=excluded.{name}' for name in names[1:])}",
              (*facts.row, int(created is not None), 0, w.stamp))
        return True

    @staticmethod
    def _drop_others(w: Transaction, table: str, key: str, id: str, keep: Iterable[str]) -> None:
        kept = set(keep)
        for name, in w.sql(f"SELECT {key} FROM {table} WHERE conversation=?", (id,)).fetchall():
            if name not in kept:
                w.sql(f"DELETE FROM {table} WHERE {key}=?", (name,))

    def _gone(self, w: Transaction, id: str, stamp: int | None = None) -> bool:
        columns = ",".join(f"{column}=NULL" for column in COLUMNS[1:_STAMP])
        gone = w.sql(f"UPDATE conversation SET {columns}, stamp=coalesce(?, stamp), listed=0, gone=1, changed=? "
                     "WHERE id=? AND gone=0", (stamp, w.stamp, id)).rowcount > 0
        if gone:
            self.unclean(w)     # what it was called may still stand somewhere
        return gone

    def forget(self, id: str, sources: Iterable[str] = ()) -> None:
        """Take out a conversation that was deleted for good. ``sources``: what it followed is not brought in again."""
        def write(w: Transaction) -> None:
            self._gone(w, id)
            w.sql("DELETE FROM open WHERE conversation=?", (id,))
            w.sql("DELETE FROM execution WHERE conversation=?", (id,))
            self._bury(w, id, sources)
        self.note(write)

    @staticmethod
    def _bury(w: Transaction, id: str, sources: Iterable[str]) -> None:
        w.sql("DELETE FROM source WHERE conversation=? AND fate='followed'", (id,))
        for key in sources:
            w.sql("INSERT INTO source(key, conversation, fate) VALUES(?,?,'deleted') ON CONFLICT(key) DO UPDATE SET "
                  "conversation=excluded.conversation, fate='deleted', facts=NULL WHERE fate<>'followed'", (key, id))

    # -- comparison ------------------------------------------------------------

    @property
    def compared(self) -> int | None:
        """When every conversation was last compared; nothing for a file that was just made, whose list is not complete."""
        return self.state("compared")

    def compare(self, only: Iterable[str] | None = None) -> Compared:
        """Compare every conversation with its row, or those with the ids ``only``, and correct the rows.

        For the bulk process: once a week, when :attr:`compared` is empty, and
        after a backup was restored. Inside the lock of each record, so that
        the row can take on a state that is older than the one it has.
        """
        there = self.ask(lambda db: {row[0]: row for row in db.execute(
            f"SELECT {','.join(COLUMNS)} FROM conversation WHERE gone=0")})
        names = self._folders() if only is None else [folder_name(id) for id in only]
        executions = self._keys("execution", "id")
        sources = self._keys("source", "key", "fate='followed'")
        found: set[str] = set()
        changed: list[str] = []
        unreadable: dict[str, str] = {}
        looked = 0
        for name in names:
            try:
                record = record_at(self.root / name)
            except FileNotFoundError:
                continue
            looked += 1

            def look(db: sqlite3.Connection, record: Record = record) -> tuple[str, bool]:
                facts = _facts_of(record, db, 0)
                same = (facts.row == there.get(facts.id) and set(facts.executions) == executions.get(facts.id, set())
                        and set(facts.sources) == sources.get(facts.id, set()))
                if same:
                    return facts.id, False
                record.flush(of_all=True)
                return facts.id, self.note(lambda w: self._write_facts(w, facts, compared=True))
            try:
                id, differed = visit(record, look, hold=True)
            except (Deleted, FileNotFoundError):
                continue
            except (Damaged, NeedsNewer, Busy) as error:
                unreadable[name] = type(error).__name__
                continue
            found.add(id)
            if differed:
                changed.append(id)
        asked = set(names)
        lost = [id for id in there if id not in found and (only is None or folder_name(id) in asked)
                and not (self.root / folder_name(id) / RECORD).exists()]
        for id in lost:
            self.forget(id)
        if only is None:
            self._compare_the_rest()
        return Compared(looked, changed, lost, unreadable)

    def _folders(self) -> list[str]:
        try:
            with os.scandir(self.root) as entries:
                return sorted(entry.name for entry in entries if entry.name[0] != "." and entry.is_dir())
        except FileNotFoundError:
            return []

    def _keys(self, table: str, key: str, where: str = "1") -> dict[str, set[str]]:
        found: dict[str, set[str]] = {}
        for id, name in self.ask(lambda db: db.execute(
                f"SELECT conversation, {key} FROM {table} WHERE {where}").fetchall()):
            found.setdefault(id, set()).add(name)
        return found

    def _compare_the_rest(self) -> None:
        deleted = {mark.get("id"): list(mark.get("sources") or ()) for path in (self.root / ".deleted").glob("*")
                   if (mark := read_json_or_none(path)) and mark.get("id")}
        projects = {path.parent.name: facts for path in (self.root.parent / "projects").glob("*/project.json")
                    if (facts := read_json_or_none(path)) is not None}

        def write(w: Transaction) -> None:
            for id, keys in deleted.items():
                self._bury(w, id, keys)
            w.sql("DELETE FROM project")
            for id, facts in projects.items():
                w.sql("INSERT INTO project(id, facts) VALUES(?,?)", (id, dumps(facts)))
            w.sql("DELETE FROM conversation WHERE gone=1 AND changed<?", (w.stamp - _GONE_FOR,))
            set_state(w, "compared", now())
        self.note(write)

    # -- what is in use --------------------------------------------------------

    def attach(self) -> None:
        """Keep ``open`` and the rows of the conversations this process writes, without being told of each write.

        A conversation is noted before its first write, and its row is brought
        up to date when it is closed at rest. ``update`` makes it current earlier.
        """
        watch(self.root, self)

    def begins(self, database: Database, connection: sqlite3.Connection) -> bool:
        """See :class:`Watcher`. A conversation is written also when this cannot be noted: the comparison finds it."""
        if time.monotonic() < self._busy_until:
            return False
        try:
            id = _id_of(database.folder, connection)
            self.note(lambda w: w.sql("INSERT OR IGNORE INTO open(conversation, process, since) VALUES(?,?,?)",
                                      (id, this_process(), w.stamp)), durable=True, wait=_PATIENCE)
            return True
        except (StoreError, OSError, sqlite3.Error) as error:
            if isinstance(error, Busy):
                self._busy_until = time.monotonic() + _ASK_AGAIN
            _log.warning("it is not noted that %s is in use", database.folder, exc_info=True)
            return False

    def ends(self, database: Database, connection: sqlite3.Connection) -> bool:
        """See :class:`Watcher`."""
        assert isinstance(database, Record)
        try:
            facts = self._facts(database, connection)

            def write(w: Transaction) -> None:
                self._write_facts(w, facts)
                w.sql("DELETE FROM open WHERE conversation=? AND process=?", (facts.id, this_process()))
            self.note(write, wait=_PATIENCE)
            return True
        except (StoreError, OSError, sqlite3.Error):
            _log.warning("it is not noted that %s is no longer in use", database.folder, exc_info=True)
            return False

    def left_open(self, is_running: Callable[[str], bool] | None = None) -> list[str]:
        """The conversations whose writer ended without a word: what a start has to look at, and nothing else.

        Also those with something unfinished that no running process has
        open: after a comparison they are how a lost row is found.
        """
        is_running = is_running or is_process
        rows, running = self.ask(lambda db: (
            db.execute("SELECT conversation, process FROM open").fetchall(),
            [id for id, in db.execute("SELECT id FROM conversation WHERE status='running'")]))
        alive = {process: is_running(process) for process in {process for _id, process in rows}}
        used = {id for id, process in rows if alive[process]}
        return sorted({*running, *(id for id, _process in rows)} - used)

    def settled(self, record: Record, is_running: Callable[[str], bool] | None = None) -> None:
        """What a dead writer left in this conversation is settled: its row is current and it is not named again."""
        is_running = is_running or is_process
        self.update(record)
        id = record.session_id

        def write(w: Transaction) -> None:
            for process, in w.sql("SELECT process FROM open WHERE conversation=?", (id,)).fetchall():
                if not is_running(process):
                    w.sql("DELETE FROM open WHERE conversation=? AND process=?", (id, process))
        self.note(write)

    # -- what leads to a conversation ------------------------------------------

    def conversation_of(self, execution: str) -> str | None:
        """The conversation an execution belongs to."""
        row = self.ask(lambda db: db.execute("SELECT conversation FROM execution WHERE id=?", (execution,)).fetchone())
        return None if row is None else row[0]

    def source(self, key: str) -> Source | None:
        """What became of a conversation of another agent."""
        row = self.ask(lambda db: db.execute(
            "SELECT key, conversation, fate, facts FROM source WHERE key=?", (key,)).fetchone())
        return None if row is None else _source(row)

    def sources(self, agent: str) -> dict[str, Source]:
        """Every known conversation of one agent."""
        first = agent + ":"
        return {row[0]: _source(row) for row in self.ask(lambda db: db.execute(
            "SELECT key, conversation, fate, facts FROM source WHERE key>=? AND key<?",
            (first, agent + ";")).fetchall())}     # `;` follows `:`

    def leave_out(self, key: str, facts: Any) -> None:
        """Note that a source was looked at and is not brought in, with what tells that it changed since.

        Only the catalog knows this. When it is lost, the source is read again.
        """
        self.note(lambda w: w.sql(
            "INSERT INTO source(key, fate, facts) VALUES(?,'left_out',?) "
            "ON CONFLICT(key) DO UPDATE SET facts=excluded.facts WHERE fate='left_out'", (key, dumps(facts))))

    def projects(self) -> dict[str, Any]:
        """What each ``project.json`` holds, by the name of its folder."""
        return self.ask(lambda db: {id: loads(facts) for id, facts in db.execute(
            "SELECT id, facts FROM project ORDER BY id")})

    def note_project(self, id: str, facts: Any) -> None:
        """Take over a ``project.json`` that was just written; ``None`` when its project is gone."""
        self.note(lambda w: w.sql("DELETE FROM project WHERE id=?", (id,)) if facts is None else w.sql(
            "INSERT INTO project(id, facts) VALUES(?,?) ON CONFLICT(id) DO UPDATE SET facts=excluded.facts",
            (id, dumps(facts))))


def _listed(**asked: Any) -> tuple[str, list[Any]]:
    """The condition for the rows of a list, on the columns that are asked for."""
    asked = {column: value for column, value in asked.items() if value is not None}
    return " AND ".join(["listed=1", *(f"{column}=?" for column in asked)]), list(asked.values())


def _conversation(row: tuple[Any, ...]) -> Conversation:
    return Conversation(*row[:8], *map(bool, row[8:11]), *row[11:13], loads(row[13]), row[14])


def _source(row: tuple[Any, ...]) -> Source:
    return Source(*row[:3], None if row[3] is None else loads(row[3]))


_this: tuple[int, str] | None = None


def this_process() -> str:
    """This process, named so that another one can tell whether it still runs."""
    global _this
    pid = os.getpid()
    if _this is None or _this[0] != pid:
        _this = pid, f"{pid} {process_start_token(pid) or ''}"
    return _this[1]


def is_process(process: str) -> bool:
    """Whether the process of a row in ``open`` still runs. One that cannot be asked counts as running."""
    pid, _, started = process.partition(" ")
    return process_started_as(int(pid), started) is not False


def open_catalog(root: str | os.PathLike[str] | None = None) -> Catalog:
    """The catalog beside the folder ``root`` of the conversations, one object for this process. It needs no closing."""
    return Catalog.at(root)


__all__ = ["Catalog", "Changed", "Compared", "Conversation", "EXECUTIONS", "SHOWN", "SOURCES", "Source", "is_process",
           "open_catalog", "row_of", "this_process"]
