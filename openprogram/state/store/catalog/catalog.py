"""``catalog.sqlite``: the list of conversations, and what leads to one of them.

Each row is made from a record by :func:`row_of` and by nothing else, so a
rebuild gives the same rows. It is written after what it says has reached the
disk, and an older state of a record never replaces a newer one. Only
:meth:`Catalog.compare` may do that, inside the lock of the record: after a
power failure or with a restored backup the record is older than its row.

A conversation of the form before this one has no record yet. Its row is made
from what the former program's list said (:meth:`Catalog.note_old`), so that
every list shows it, and is replaced by the real one when it is converted.
"""
from __future__ import annotations

import logging
import os
import sqlite3
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from typing import Any, NamedTuple

from openprogram.host._platform.filesystem import read_json_or_none
from openprogram.host._platform.processes import process_start_token, process_started_as
from openprogram.state.store import recordings
from openprogram.state.store.record import old_form, reading
from openprogram.state.store.record.database import (
    Busy, Damaged, Database, Deleted, NeedsNewer, StoreError, Transaction)
from openprogram.state.store.record.documents import DOCUMENT, NAMED, is_open
from openprogram.state.store.record.packing import dumps, loads, plain
from openprogram.state.store.record.run_rows import EXECUTIONS, UNFINISHED, answered, is_unfinished
from openprogram.state.store.record.record import RECORD, Record, folder_name, id_of, is_deleted, record_at, visit, watch
from openprogram.state.store.record.write import now

from .derived import STATE, Derived, id_in_mark, set_state
from .texts import is_drawn, said

_log = logging.getLogger(__name__)

#: Raised when :func:`row_of` gives another row for the same record, or ``NAMED`` names other documents: every row is
#: then made again.
RULE = 8
#: Instead of it in the row of a conversation that has no record yet: any row made from a record replaces it.
_OLD = 0
#: The fields of a conversation a list shows or filters by, besides those with a column of their own.
SHOWN = ("channel", "account_id", "peer_display", "peer_id", "group", "sort_at", "sort_since", "unread_at", "agent_trial",
         "harness", "provider_override", "model_override", "work_dir", "external_archive_sync", "private", "private_of",
         "arriving")
#: What the row of a conversation without a record says besides: ``waiting`` or ``refused``, and why.
OLD_FORM, OLD_FORM_REASON = "old_form", "old_form_reason"
_FIELDS = ("title", "project", "agent_id", "source", "created", "updated", "archived", "pinned", "unread", "status",
           "removed", "branch", "imported_from", *SHOWN)
_FIELD_SET = frozenset(("id", *_FIELDS))
#: The followed sources, as a space of a record.
SOURCES = "source"
#: A conversation waits so many seconds for the catalog as it begins or ends to be written. When a process that was
#: stopped holds the lock, the others go on, and begin to ask again after a while.
_PATIENCE, _ASK_AGAIN = 1.0, 10.0
#: Begins the facts of the file that name a conversation :meth:`Catalog.to_check`.
_CHECK = "check/"
#: A row the lists of the clients show: one with neither title nor message is in none.
_SHOWN_ROW = "listed=1 AND (trim(title, ' \t\r\n')<>'' OR trim(preview, ' \t\r\n')<>'')"
#: A row that is gone is still named to who asks for changes, this long.
_GONE_FOR = 30 * 86_400_000

# The messages and replies up the chain, newest first. A goal that runs for days has thousands that no person wrote.
# Which those are is in their attributes; large ones are compressed, so `_lines` reads them and not SQLite.
_SPOKEN = """WITH RECURSIVE chain(n, predecessor, role, hidden, attrs) AS (
  SELECT n, predecessor, role, hidden, attrs FROM node WHERE n=? UNION ALL
  SELECT node.n, node.predecessor, node.role, node.hidden, node.attrs FROM chain JOIN node ON node.n=chain.predecessor)
SELECT n, role, attrs FROM chain WHERE role IN ('user', 'llm') AND hidden IS NULL"""

#: Of the newest replies, this many are looked at for words.
_REPLIES_READ = 4

COLUMNS = ("id", "project", "agent", "source", "title", "preview", "created", "updated", "archived", "pinned", "unread",
           "status", "messages", "more", "size", "stamp", "rule")
#: What stands behind it is no change of the list.
_SIZE = COLUMNS.index("size")
_STAMP = COLUMNS.index("stamp")
_MORE = COLUMNS.index("more")
_READ = ",".join(COLUMNS[:_STAMP])


class Conversation(NamedTuple):
    """A row of the list. Times are whole milliseconds."""

    id: str
    project: str | None
    agent: str | None
    source: str | None
    title: str | None
    preview: str
    created: int | None         # nothing: a draft without a message, which no list shows
    updated: int | None
    archived: bool
    pinned: bool
    unread: bool
    status: str                 # running while a node of it is not over
    messages: int               # on the branch it is on
    more: dict[str, Any]        # ``SHOWN`` fields it has, ``origin``, ``imported_cwd``, ``branch_names``, and ``last``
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
    unfinished: dict[tuple[str, str], bool]     # the rows of runs changed since then: whether something is not over
    documents: dict[str, bool | None]   # those changed since then: whether something in it is left to do, None for no such one
    sources: dict[str, Any]
    removed_text: bool              # since the row was made


def _id_of(folder: str, db: sqlite3.Connection) -> str:
    return reading.item(db, "field", "id") or id_of(os.path.basename(folder))


def stamp_of(db: sqlite3.Connection) -> int:
    return db.execute("SELECT max(coalesce((SELECT max(changed) FROM node), 0), "
                      "coalesce((SELECT max(changed) FROM item), 0))").fetchone()[0]


def _facts_of(record: Record, db: sqlite3.Connection, since: int) -> _Facts:
    fields: dict[str, Any] = {}
    branches: dict[str, Any] = {}
    sources: dict[str, Any] = {}
    for space, key, value in db.execute(
        "SELECT space, key, value FROM item WHERE space IN ('branch', 'field', ?) AND value IS NOT NULL",
        (SOURCES,),
    ):
        if space == "field":
            if key in _FIELD_SET:
                fields[key] = reading.json_cell(value)
        elif space == "branch":
            branches[key] = reading.json_cell(value)
        else:
            sources[key] = reading.json_cell(value)
    id = fields.get("id") or id_of(os.path.basename(record.folder))
    stamp = stamp_of(db)
    named = db.execute(f"SELECT space, key, value FROM item INDEXED BY {'item_changed' if since else 'sqlite_autoindex_item_1'} "
                       f"WHERE changed>? AND space IN ('clean',?,?,{','.join('?' * len(UNFINISHED))})",
                       (since, DOCUMENT, recordings.SPACE, *UNFINISHED)).fetchall()
    rows = [(space, key, reading.json_cell(cell)) for space, key, cell in named if space in UNFINISHED]
    unfinished = {(space, key): is_unfinished(space, value) for space, key, value in rows}
    unfinished |= {(space, request): False for space, _key, value in rows if (request := answered(space, value)) is not None}
    documents = {key: None if (text := reading.json_cell(cell)) is None else is_open(key, text)
                 for space, key, cell in named if space == DOCUMENT and key in NAMED}
    documents |= recordings.documents_of(db, (key for space, key, _cell in named if space == recordings.SPACE))
    return _Facts(id, None if fields.get("removed") else row_of(record, db, id, fields, sources, stamp, branches=branches), stamp,
                  [key for space, key, cell in named if space == EXECUTIONS and cell is not None], unfinished, documents, sources,
                  any(space == "clean" for space, _key, _cell in named))


def row_of(record: Record, db: sqlite3.Connection, id: str, fields: Mapping[str, Any], sources: Mapping[str, Any],
           stamp: int, *, branches: Mapping[str, Any] | None = None) -> tuple[Any, ...]:
    """The row of a conversation. Its cost grows only with the messages since a person last wrote."""
    if branches is None:
        branches = reading.items(db, "branch")
    head = (branches.get(fields.get("branch") or "main") or {}).get("head")
    messages = 0 if head is None else (db.execute("SELECT depth FROM node WHERE n=?", (head,)).fetchone() or (0,))[0]
    last, unfinished, pages, page = db.execute(
        "SELECT (SELECT created FROM node ORDER BY n DESC LIMIT 1), EXISTS(SELECT 1 FROM node WHERE ended IS NULL), "
        "page_count, page_size FROM pragma_page_count, pragma_page_size").fetchone()
    more = {name: fields[name] for name in SHOWN if fields.get(name) is not None}
    came_from = next((key for key, how_far in sources.items() if not _runs_in(how_far)), None)
    brought = fields.get("imported_from")
    if came_from:
        more["origin"] = came_from.partition(":")[0]
    elif isinstance(brought, dict) and brought.get("agent"):
        more["origin"] = brought["agent"]       # an import that is not followed names no source
    if isinstance(brought, dict) and isinstance(cwd := brought.get("cwd"), str) and cwd.strip():
        more["imported_cwd"] = cwd
    if not fields.get("private"):
        branch_names = sorted({
            name.strip() for value in branches.values()
            if isinstance(value, Mapping) and value.get("status") != "aborted"
            and (value.get("head_id") or value.get("head") is not None)
            and isinstance(name := value.get("name"), str) and name.strip()
        })
        if branch_names:
            more["branch_names"] = branch_names
    asked, spoken = ("", None) if fields.get("private") else _lines(record, db, head)
    if spoken is not None:
        more["last"] = spoken
    if (created := fields.get("created")) is None:
        # Something that only wrote messages noted no beginning. Without one a conversation stands in no list.
        created = (db.execute("SELECT created FROM node ORDER BY n LIMIT 1").fetchone() or (None,))[0]
    return (id, fields.get("project"), fields.get("agent_id"), fields.get("source"), plain(fields.get("title")),
            asked, created, fields.get("updated") or (created if last is None else last),
            *(int(bool(fields.get(name))) for name in ("archived", "pinned", "unread")),
            "running" if unfinished else fields.get("status") or "idle", messages, dumps(more), pages * page, stamp, RULE)


def _row_of_old(id: str, about: Mapping[str, Any]) -> tuple[Any, ...]:
    """The columns of ``_READ`` for a conversation without a record, from the row the former program's list had.

    One that list did not have is a draft, or was left out of it: no list shows it, and it is found by its id.
    """
    def at(name: str) -> int | None:
        value = about.get(name)
        return round(value * 1000) if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0 else None
    created, updated, status = at("created_at"), at("updated_at"), about.get("status")
    more = {name: about[name] for name in (*SHOWN, "origin", "imported_cwd") if about.get(name) is not None}
    if "imported_cwd" not in more and isinstance(brought := about.get("imported_from"), dict):
        if isinstance(cwd := brought.get("cwd"), str) and cwd.strip():
            more["imported_cwd"] = cwd
    more[OLD_FORM] = about.get("old_form") or "waiting"
    if about.get("reason"):
        more[OLD_FORM_REASON] = about["reason"]
    return (id, about.get("project"), about.get("agent_id"), about.get("source"), plain(about.get("title")),
            plain(about.get("preview")) or "", created, updated or created,
            *(int(bool(about.get(name))) for name in ("archived", "pinned", "unread")),
            # What ran in it then is over: the conversion says so too (``settle.py``).
            "idle" if not isinstance(status, str) or status == "running" else status, 0, dumps(more), 0)


def _runs_in(how_far: Any) -> bool:
    """Whether a source is a session an engine of this program made for the conversation."""
    return isinstance(how_far, dict) and bool(how_far.get("engine"))


def _lines(record: Record, db: sqlite3.Connection, head: int | None) -> tuple[str, dict[str, str] | None]:
    """What a person asked last on the branch the conversation is on, which stands under the title, and the last
    message or finished reply there, whoever wrote it: ``{"role": "user" or "assistant", "text": …}``, with
    ``text_zh`` where a reader of Chinese has other words, as of a reply that failed."""
    from openprogram.state.messages.failure_text import words_of
    from openprogram.state.store.session.session_store.preview import message_preview, reply_preview

    last: dict[str, str] | None = None
    replies = 0
    for n, role, attrs in db.execute(_SPOKEN, (head,)):
        by_person = role == "user"
        if not by_person and (last is not None or replies == _REPLIES_READ):
            continue
        if (reading.json_cell(attrs) or {}).get("display") == "runtime":
            continue        # a goal asks thousands of these, and one statement walks them
        replies += not by_person
        node = reading.node_by_n(db, n)
        if node is None or not is_drawn(node) or not by_person and node.ended is None:
            continue
        texts = [text for _idx, text in said(db, record.files, n)[0]]
        if by_person:
            words = words_zh = plain(message_preview("".join(texts)))
        else:
            words, words_zh = (plain(reply_preview([line])) for line in words_of(
                {**node.attrs, "status": node.status}, reply_preview(texts)))
        if words and last is None:
            last = {"role": "user" if by_person else "assistant", "text": words,
                    **({"text_zh": words_zh} if words_zh != words else {})}
        if words and by_person:
            return words, last
    return "", last


class Catalog(Derived):
    """The list of the conversations in one folder. Get it from :func:`open_catalog`."""

    NAME = "catalog.sqlite"
    APPLICATION = 0x4F504341    # OPCA
    STEPS = (f"""
{STATE};
-- One row for each conversation. `listed` is 0 for a draft, a private one and one that is not complete yet; a row that is gone keeps its id for a while.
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
""", """
-- The rows of runs that say something is not over, such as an execution, a Job's admission or an unanswered restart.
CREATE TABLE unfinished(conversation TEXT, space TEXT, key TEXT, PRIMARY KEY(conversation, space, key)) WITHOUT ROWID;

-- Which conversations have one of the documents `documents.py` names, and whether something in it is left to do.
-- The demonstrations a conversation shows are here too (`recordings.document`).
CREATE TABLE document(conversation TEXT, name TEXT, open INTEGER, PRIMARY KEY(conversation, name)) WITHOUT ROWID;
CREATE INDEX document_named ON document(name, open)
""")

    _busy_until = 0.0

    def _begin_write(self, connection: sqlite3.Connection) -> int:
        last = connection.execute("SELECT max(changed) FROM conversation").fetchone()[0]
        return max((last or 0) + 1, now())

    # -- the list --------------------------------------------------------------

    def conversations(self, *, project: str | None = None, agent: str | None = None, source: str | None = None,
                      archived: bool | None = False, limit: int | None = 100, offset: int = 0,
                      with_record: bool = False) -> list[Conversation]:
        """The conversations, newest activity first. ``archived=None`` gives those and the others.

        ``with_record`` leaves out those that are not converted yet, for who goes on to open each.
        """
        where, values = _listed(project=project, agent=agent, source=source, archived=archived)
        where += f" AND rule<>{_OLD}" if with_record else ""
        return self.ask(lambda db: [_conversation(row) for row in db.execute(
            f"SELECT {_READ} FROM conversation WHERE {where} ORDER BY updated DESC, id LIMIT ? OFFSET ?",
            (*values, -1 if limit is None else limit, offset))])

    def count(self, *, project: str | None = None, archived: bool | None = False) -> int:
        """How many of them there are."""
        where, values = _listed(project=project, archived=archived)
        return self.ask(lambda db: db.execute(f"SELECT count(*) FROM conversation WHERE {where}", values).fetchone()[0])

    def shown(self) -> set[str]:
        """The ids the lists of the clients show, the archived ones too."""
        return self.ask(lambda db: {id for id, in db.execute(f"SELECT id FROM conversation WHERE {_SHOWN_ROW}")})

    def shown_by_project(self) -> list[tuple[str | None, bool, int]]:
        """How many of :meth:`shown` name each project: ``(project, archived, how many)``."""
        return self.ask(lambda db: [(project, bool(archived), n) for project, archived, n in db.execute(
            f"SELECT project, archived, count(*) FROM conversation WHERE {_SHOWN_ROW} GROUP BY project, archived")])

    def owners(self) -> dict[str, str | None]:
        """The project each conversation names, a draft too, newest activity first."""
        return self.ask(lambda db: dict(db.execute("SELECT id, project FROM conversation WHERE gone=0 ORDER BY updated DESC, id")))

    def latest_by_project(self) -> dict[str | None, int]:
        """The newest conversation ``updated`` timestamp (epoch ms) per project id."""
        return self.ask(lambda db: {
            project: int(updated)
            for project, updated in db.execute(
                "SELECT project, MAX(updated) FROM conversation WHERE gone=0 AND updated IS NOT NULL GROUP BY project"
            )
            if updated is not None
        })

    def conversation(self, id: str) -> Conversation | None:
        """One row, also of a draft."""
        def get(db: sqlite3.Connection) -> Conversation | None:
            row = db.execute(f"SELECT {_READ} FROM conversation WHERE id=? AND gone=0", (id,)).fetchone()
            return None if row is None else _conversation(row)
        return self.ask(get)

    def private(self) -> list[Conversation]:
        """The private conversations, which no list names."""
        rows = self.ask(lambda db: db.execute(
            f"SELECT {_READ} FROM conversation WHERE listed=0 AND gone=0 AND created IS NOT NULL").fetchall())
        return [found for found in map(_conversation, rows) if found.more.get("private")]

    def latest(self) -> int:
        """The stamp of the last change of a row: :meth:`changes` of it names all that come after."""
        return self.ask(lambda db: db.execute("SELECT max(changed) FROM conversation").fetchone()[0]) or 0

    def changes(self, stamp: int) -> Changed:
        """The rows any process changed after ``stamp``, as they are now, and those that are gone.

        A stamp older than 30 days, or of a file that was made again (``compared`` tells), needs the whole list.
        """
        rows = self.ask(lambda db: db.execute(
            f"SELECT {_READ}, gone, changed FROM conversation WHERE changed>? ORDER BY changed", (stamp,)).fetchall())
        return Changed([_conversation(row[:-2]) for row in rows if not row[-2]],
                       [row[0] for row in rows if row[-2]], rows[-1][-1] if rows else stamp)

    def stamps(self, *, at_rest: bool = False) -> dict[str, int]:
        """How far the catalog has read each conversation. The search index compares its own with them.

        ``at_rest`` leaves out those a process has open to write: their records may be ahead of the catalog,
        by streamed text for instance, so what holds for the stamp here need not hold for them.
        One without a record is not among them: there is nothing to read.
        """
        rest = " AND id NOT IN (SELECT conversation FROM open)" if at_rest else ""
        return self.ask(lambda db: dict(db.execute(f"SELECT id, stamp FROM conversation WHERE gone=0 AND rule<>{_OLD}{rest}")))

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
        for (space, key), open in facts.unfinished.items():
            w.sql("INSERT OR IGNORE INTO unfinished(conversation, space, key) VALUES(?,?,?)" if open else
                  "DELETE FROM unfinished WHERE conversation=? AND space=? AND key=?", (facts.id, space, key))
        for name, open in facts.documents.items():
            w.sql("DELETE FROM document WHERE conversation=? AND name=?" if open is None else
                  "INSERT INTO document(conversation, name, open) VALUES(?,?,?) ON CONFLICT(conversation, name) "
                  "DO UPDATE SET open=excluded.open", (facts.id, name) if open is None else (facts.id, name, int(open)))
        if compared:
            self._drop_others(w, "execution", "id", facts.id, facts.executions)
            for space, key in w.sql("SELECT space, key FROM unfinished WHERE conversation=?", (facts.id,)).fetchall():
                if (space, key) not in facts.unfinished:
                    w.sql("DELETE FROM unfinished WHERE conversation=? AND space=? AND key=?", (facts.id, space, key))
            for name, in w.sql("SELECT name FROM document WHERE conversation=?", (facts.id,)).fetchall():
                if name not in facts.documents:
                    w.sql("DELETE FROM document WHERE conversation=? AND name=?", (facts.id, name))
        self._drop_others(w, "source", "key", facts.id, facts.sources)
        for key, how_far in facts.sources.items():
            # One that only runs in it (``engine``) does not take it from the conversation it was brought in as.
            w.sql("INSERT INTO source(key, conversation, fate, facts) VALUES(?,?,'followed',?) ON CONFLICT(key) DO UPDATE SET "
                  "conversation=excluded.conversation, fate='followed', facts=excluded.facts WHERE fate<>'followed' OR "
                  "CASE WHEN conversation IS excluded.conversation THEN facts IS NOT excluded.facts ELSE ? END",
                  (key, facts.id, dumps(how_far), int(not _runs_in(how_far))))
        if facts.row is None:
            return self._gone(w, facts.id, facts.stamp)
        if there is not None and there[:_SIZE] == facts.row[:_SIZE]:
            w.sql("UPDATE conversation SET size=?, stamp=?, rule=? WHERE id=?", (*facts.row[_SIZE:], facts.id))
            return False
        created = facts.row[COLUMNS.index("created")]
        names = (*COLUMNS, "listed", "gone", "changed")
        w.sql(f"INSERT INTO conversation({','.join(names)}) VALUES({','.join('?' * len(names))}) "
              f"ON CONFLICT(id) DO UPDATE SET {','.join(f'{name}=excluded.{name}' for name in names[1:])}",
              (*facts.row, int(created is not None and not _is_kept_out(facts.row)), 0, w.stamp))
        return True

    @staticmethod
    def _drop_others(w: Transaction, table: str, key: str, id: str, keep: Iterable[str]) -> None:
        kept = set(keep)
        for name, in w.sql(f"SELECT {key} FROM {table} WHERE conversation=?", (id,)).fetchall():
            if name not in kept:
                w.sql(f"DELETE FROM {table} WHERE {key}=?", (name,))

    def _gone(self, w: Transaction, id: str, stamp: int | None = None) -> bool:
        columns = ",".join(f"{column}=NULL" for column in COLUMNS[1:_STAMP])
        w.sql("DELETE FROM unfinished WHERE conversation=?", (id,))
        w.sql("DELETE FROM document WHERE conversation=?", (id,))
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

    # -- those without a record --------------------------------------------------

    def note_old(self, seen: old_form.Look | None = None, *, only: str | None = None) -> bool:
        """Bring the rows of the conversations that are there in the old form only up to date; whether one changed.

        It looks at the names of their folders and at the list of the former program, and at no conversation. ``seen``
        is a look the caller has, ``only`` the one conversation it is about. A row whose conversation was not found goes,
        unless something could not be looked at.
        """
        seen = seen or old_form.look(self.root.parent)
        found = old_form.listed(self.root, seen)
        there = self.ask(lambda db: {row[0]: row for row in db.execute(
            f"SELECT {_READ} FROM conversation WHERE gone=0 AND rule=?", (_OLD,)) if only in (None, row[0])})
        rows = {id: _row_of_old(id, about) for id, about in found.items()}
        if there == rows:
            return False

        def write(w: Transaction) -> bool:
            changed = False
            for id in there.keys() - rows.keys() if not seen.unseen else ():
                # Its record is there and its row follows, or its folder is gone.
                if not os.path.exists(self.root / folder_name(id) / RECORD):
                    changed |= w.sql("SELECT rule FROM conversation WHERE id=?", (id,)).fetchone() == (_OLD,) and self._gone(w, id)
            for id, row in rows.items():
                if there.get(id) != row:
                    changed |= self._write_old(w, row)
            return changed
        return self.note(write)

    def old(self) -> list[Conversation]:
        """The conversations without a record, the listed ones and the others."""
        return self.ask(lambda db: [_conversation(row) for row in db.execute(
            f"SELECT {_READ} FROM conversation WHERE gone=0 AND rule=? ORDER BY updated DESC, id", (_OLD,))])

    def _write_old(self, w: Transaction, row: tuple[Any, ...]) -> bool:
        """Write a row without a record, unless there is one meanwhile or its owner deleted it."""
        id = row[0]
        there = w.sql("SELECT rule FROM conversation WHERE id=? AND gone=0", (id,)).fetchone()
        if there not in (None, (_OLD,)) or os.path.exists(self.root / folder_name(id) / RECORD) or is_deleted(self.root, id):
            return False
        names = (*COLUMNS, "listed", "gone", "changed")
        w.sql(f"INSERT OR REPLACE INTO conversation({','.join(names)}) VALUES({','.join('?' * len(names))})",
              (*row, -1, _OLD, int(row[COLUMNS.index("created")] is not None), 0, w.stamp))
        return True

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
            f"SELECT {','.join(COLUMNS)} FROM conversation WHERE gone=0 AND rule<>{_OLD}")})
        names = self._folders() if only is None else [folder_name(id) for id in only]
        executions = self._keys("execution", "id")
        unfinished = self._keys("unfinished", "space||' '||key")
        documents = self._keys("document", "name||' '||open")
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
                        and {f"{space} {key}" for (space, key), open in facts.unfinished.items() if open}
                        == unfinished.get(facts.id, set())
                        and {f"{name} {int(open)}" for name, open in facts.documents.items() if open is not None}
                        == documents.get(facts.id, set())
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
            self.note_old()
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

    def left_open(self, is_running: Callable[[str], bool] | None = None, *, in_use: bool = False) -> list[str]:
        """The conversations whose writer ended without a word: what a start has to look at, and nothing else.

        Also those with something unfinished, a message or a run, that no
        running process has open: after a comparison they are how a lost row is found.
        ``in_use`` adds those that a process which still runs has open too:
        their rows may be behind, but what is unfinished in them may be its.
        """
        is_running = is_running or is_process
        rows, running = self.ask(lambda db: (
            db.execute("SELECT conversation, process FROM open").fetchall(),
            [id for id, in db.execute("SELECT id FROM conversation WHERE status='running' "
                                      "UNION SELECT conversation FROM unfinished")]))
        alive = {process: is_running(process) for process in {process for _id, process in rows}}
        used = {id for id, process in rows if alive[process]}
        if in_use:
            used -= {id for id, process in rows if not alive[process]}
        return sorted({*running, *(id for id, _process in rows)} - used)

    def with_runs(self) -> list[str]:
        """The conversations whose runs a start has to read: something of them is not over, or another process,
        which may still run, has the conversation open and may just have begun one."""
        return self.ask(lambda db: [id for id, in db.execute(
            "SELECT conversation FROM unfinished UNION SELECT conversation FROM open WHERE process<>? ORDER BY 1",
            (this_process(),))])

    def with_document(self, name: str, *, open: bool = False) -> list[str]:
        """The conversations that have this document; with ``open`` those where something in it is left to do.

        Also those another process has open: it may just have written one.
        """
        assert name in NAMED
        return self.ask(lambda db: [id for id, in db.execute(
            "SELECT conversation FROM document WHERE name=? AND open>=? UNION "
            "SELECT conversation FROM open WHERE process<>? ORDER BY 1", (name, int(open), this_process()))])

    def showing_recording(self, id: str) -> list[str]:
        """The conversations with a message that shows this demonstration."""
        return self.ask(lambda db: [conversation for conversation, in db.execute(
            "SELECT conversation FROM document WHERE name=? ORDER BY 1", (recordings.document(id),))])

    def older_rows(self) -> list[str]:
        """Ids of conversations whose row an older ``RULE`` made, excluding unconverted old-form rows."""
        return self.ask(lambda db: [id for id, in db.execute(
            "SELECT id FROM conversation WHERE gone=0 AND rule IS NOT ? AND rule IS NOT ? ORDER BY id", (RULE, _OLD))])

    def renew_older_rows(self) -> list[str]:
        """Compare the conversations whose row an older ``RULE`` made: it may say nothing of a document they have.

        Returns those that still have such a row, because their record is damaged, say, or another process holds it.
        One without a record is not among them: there is nothing to compare, and it gets its row with its record.
        """
        found = self.older_rows()
        if not found:
            return []
        self.compare(found)
        return self.older_rows()

    def settled(self, record: Record, is_running: Callable[[str], bool] | None = None) -> None:
        """What a dead writer left in this conversation is settled: its row is current and it is not named again.

        The bulk process still looks whether its file is whole: :meth:`to_check`.
        """
        is_running = is_running or is_process
        self.update(record)
        id = record.session_id

        def write(w: Transaction) -> None:
            for process, in w.sql("SELECT process FROM open WHERE conversation=?", (id,)).fetchall():
                if not is_running(process):
                    w.sql("DELETE FROM open WHERE conversation=? AND process=?", (id, process))
                    set_state(w, _CHECK + id, w.stamp)
        self.note(write)

    def to_check(self) -> list[str]:
        """The conversations whose writer ended without a word and whose file nobody has checked since."""
        return self.ask(lambda db: [key[len(_CHECK):] for key, in db.execute(
            "SELECT key FROM state WHERE key>=? AND key<? ORDER BY key", (_CHECK, _CHECK[:-1] + "0"))])

    def checked(self, id: str) -> None:
        """The file of this conversation is whole, or was repaired."""
        self.note(lambda w: set_state(w, _CHECK + id, None))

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

    def conversations_from(self, id: str) -> list[str]:
        """The conversations that follow, or followed, one of another agent with this id. Case does not count."""
        return list(dict.fromkeys(row[0] for row in self.ask(lambda db: db.execute(
            "SELECT conversation FROM source WHERE conversation IS NOT NULL AND lower(substr(key, instr(key, ':') + 1))=? "
            "ORDER BY key", (id.lower(),)).fetchall())))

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


def _is_kept_out(row: tuple[Any, ...]) -> bool:
    more = loads(row[COLUMNS.index("more")]) or {}
    return bool(more.get("private") or more.get("arriving"))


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


#: The folders whose conversations of the old form this process has noted.
_noted: set[str] = set()
_noting = threading.Lock()


def _after_fork() -> None:
    global _noting
    _noting = threading.Lock()      # another thread of the parent may have held it


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_after_fork)


def open_catalog(root: str | os.PathLike[str] | None = None) -> Catalog:
    """The catalog beside the folder ``root`` of the conversations, one object for this process. It needs no closing.

    The first time in a process it also has a row for each conversation that is not converted yet.
    """
    catalog = Catalog.at(root)
    key = str(catalog.root)
    if key not in _noted:
        with _noting:
            if key not in _noted:
                try:
                    catalog.note_old()
                    _noted.add(key)
                except (StoreError, OSError, sqlite3.Error):
                    _log.warning("the conversations of the old form are not listed yet", exc_info=True)
    return catalog


__all__ = ["Catalog", "Changed", "Compared", "Conversation", "EXECUTIONS", "OLD_FORM", "OLD_FORM_REASON", "SHOWN", "SOURCES", "Source", "is_process",
           "open_catalog", "row_of", "this_process"]
