"""``search.sqlite``: which words stand in which message, for a search over all conversations.

It holds no text. The index names candidates, and the record decides: each
candidate is read there and compared with what was asked, which also gives
the text around the place. So a result is never older than the record, and
what was withdrawn, merged or purged is not found.

``said`` holds what people and models wrote, with the places of the words.
``ran`` holds the inputs and results of the calls, over nine tenths of the
text, without places. A piece from the middle of a word is found in both
through the list of all words.
"""
from __future__ import annotations

import heapq
import logging
import os
import sqlite3
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import replace
from functools import partial
from itertools import islice
from typing import Any, NamedTuple

from openprogram.state.store.record import reading
from openprogram.state.store.record.database import WAIT, Busy, Damaged, Deleted, NeedsNewer, Transaction
from openprogram.state.store.record.nodes import Node
from openprogram.state.store.record.record import RECORD, Record, folder_name, id_of, record_at, visit

from .derived import STATE, Derived, id_in_mark, set_state
from .texts import LONGEST, Lines, bodies, is_drawn, said, said_whole, sides
from .words import MOST_WORDS, All, Either, Lookup, Query, Tree, expression, parse, pieces, words_ran, words_said

_log = logging.getLogger(__name__)

#: How long one search reads records that turn out not to match, in seconds.
LONGEST_SEARCH = 3.0
# One page of an update: it is read inside one visit, and written in one transaction.
_NODES = 500
_CHARACTERS = 4_000_000
#: Maximum bind parameters per IN (...) chunk (comfortably below SQLite's limit).
_SQLITE_CHUNK = 400
#: A search looks at so many candidates in one visit, because a record at rest is locked meanwhile.
_VISIT = 50
#: The cursor stands behind every node with its stamp.
_ALL = 1 << 62
#: Pages one step of `clean` merges, about 0.1 s.
_MERGED = 500
# Every message, for a query whose words tell nothing.
_SAID = "SELECT created, conversation, node FROM piece WHERE called=0"
_CONTENTLESS = sqlite3.sqlite_version_info >= (3, 43)
# The text a hit comes with: so many characters before and after the place.
_BEFORE, _AFTER = 300, 700
#: A single conversation with at most this many pieces is read directly instead of scanning a large vocab.
_SINGLE_CONVERSATION_PIECES = 250
#: An index with more than this many total pieces avoids global vocab scans for one small conversation.
_LARGE_INDEX_PIECES = 5_000


class Hit(NamedTuple):
    """A message or a call that matches."""

    conversation: str
    id: str
    role: str               # user, llm or code
    name: str | None
    created: int
    text: str               # around the place
    start: int              # the place in ``text``
    end: int


class Found(NamedTuple):
    hits: list[Hit]
    #: Whether everything was looked at: it was not cancelled, did not take too long, and asked for no piece that
    #: more words of calls hold than are looked up.
    complete: bool


class _Known(NamedTuple):
    """How far a conversation is indexed."""

    number: int
    stamp: int              # everything up to the node `after` of this stamp
    after: int
    last: int               # the newest node then, which tells a record that went back
    last_id: str | None


class _Page(NamedTuple):
    """What a visit found to be written."""

    id: str
    anew: bool                              # the record is not the one that was indexed: its rows go first
    pieces: list[tuple[int, int, int, bool, str]]    # node, part, created, whether it ran, words
    gone: list[tuple[int, bool]]            # nodes whose bodies go, and whether their texts go too
    purged: bool                            # `gone` holds what the owner removed
    cursor: tuple[int, int, int, str | None]
    done: bool


class _Row(NamedTuple):
    """A candidate."""

    created: int
    conversation: int
    node: int
    called: int             # 1 for a call


class _Conversation(NamedTuple):
    """A single conversation resolved in the index."""

    number: int
    id: str
    pieces: int             # capped at `_SINGLE_CONVERSATION_PIECES + 1`


class _Limit:
    """When a search ends without having looked at everything."""

    def __init__(self, cancelled: Callable[[], bool] | None) -> None:
        self._end = time.monotonic() + LONGEST_SEARCH
        self._cancelled = cancelled
        self.reached = False
        self.partial = False    # something was not looked at, although there was time

    def __call__(self) -> bool:
        self.reached = self.reached or time.monotonic() > self._end or self.cancelled()
        return self.reached

    def cancelled(self) -> bool:
        return self._cancelled is not None and self._cancelled()


def _tables() -> str:
    options = "content='', contentless_delete=1, " if _CONTENTLESS else ""
    return f"""
{STATE};
-- How far each conversation is indexed: up to node `after` of `stamp`, when its newest node was `last`.
CREATE TABLE conversation(
  number INTEGER PRIMARY KEY, id TEXT NOT NULL UNIQUE, stamp INTEGER NOT NULL, after INTEGER NOT NULL,
  last INTEGER NOT NULL, last_id TEXT);

-- What a row of `said`, or with `called` of `ran`, is. `part` is the idx of a text, or -1 - sides for the bodies of a node.
CREATE TABLE piece(
  id INTEGER PRIMARY KEY, conversation INTEGER NOT NULL, node INTEGER NOT NULL, part INTEGER NOT NULL,
  created INTEGER NOT NULL, called INTEGER NOT NULL);
CREATE UNIQUE INDEX piece_place ON piece(conversation, node, part);

CREATE VIRTUAL TABLE said USING fts5(words, {options}tokenize='ascii');
CREATE VIRTUAL TABLE ran USING fts5(words, {options}detail=none, tokenize='ascii');
CREATE VIRTUAL TABLE said_words USING fts5vocab(said, 'row');
CREATE VIRTUAL TABLE ran_words USING fts5vocab(ran, 'row')
"""


class Search(Derived):
    """The search index of the conversations in one folder. Get it from :func:`open_search`."""

    NAME = "search.sqlite"
    APPLICATION = 0x4F505345    # OPSE
    PAGE = 4096                 # FTS5 writes blocks of 4,050 bytes
    LONGEST_JOURNAL = 4000 * (PAGE + 24)
    STEPS = (_tables(),)

    # -- keeping it ------------------------------------------------------------

    def update(self, record: Record, *, wait: float = WAIT) -> bool:
        """Index what changed in a conversation since the last time, and nothing else. Whether anything did.

        Text that is still arriving is indexed when its part is finished, and
        a call when it is over.
        """
        changed = False
        while True:
            try:
                known, page = record.visit(lambda db: self._page(record, db))
                record.flush(of_all=True)
            except (Deleted, FileNotFoundError):
                self.forget(id_in_mark(record.folder), wait=wait)
                return True
            if page is None:
                return changed
            written = self.note(partial(self._write_page, record=record, known=known, page=page), wait=wait)
            changed = changed or bool(page.pieces or page.gone or page.anew)
            if written and page.done:
                return changed

    def _known(self, db: sqlite3.Connection, id: str) -> _Known | None:
        row = db.execute("SELECT number, stamp, after, last, last_id FROM conversation WHERE id=?", (id,)).fetchone()
        return None if row is None else _Known(*row)

    def _page(self, record: Record, db: sqlite3.Connection) -> tuple[_Known | None, _Page | None]:
        """The next nodes that changed, with their words. Nothing when none did."""
        id = reading.item(db, "field", "id") or id_of(os.path.basename(record.folder))
        known = self.ask(lambda index: self._known(index, id))
        stamp, = db.execute("SELECT max(coalesce((SELECT max(changed) FROM node), 0), "
                            "coalesce((SELECT max(changed) FROM item), 0))").fetchone()
        last, last_id = db.execute("SELECT n, id FROM node ORDER BY n DESC LIMIT 1").fetchone() or (0, None)
        anew = known is not None and (known.stamp > stamp or known.last > 0 and db.execute(
            "SELECT id FROM node WHERE n=?", (known.last,)).fetchone() != (known.last_id,))
        if known is not None and not anew and (known.stamp, known.after) == (stamp, _ALL):
            return known, None
        if reading.item(db, "field", "arriving"):
            return known, None      # it is looked at once it is complete
        if reading.item(db, "field", "private"):
            # No word of a private conversation is indexed; the cursor alone says it was looked at.
            return known, _Page(id, False, [], [], False, (stamp, _ALL, last, last_id), True)
        at = (0, 0) if known is None or anew else (known.stamp, known.after)
        nodes = [reading.node_of(row) for row in db.execute(
            f"SELECT {reading.NODE} FROM node WHERE changed>=?1 AND (changed>?1 OR n>?2) ORDER BY changed, n LIMIT ?3",
            (*at, _NODES))]
        have = {} if known is None or anew else self._pieces_of(known.number, [node.n for node in nodes])
        lines = Lines(db)
        found: list[tuple[int, int, int, bool, str]] = []
        gone: list[tuple[int, bool]] = []
        purged = False
        characters = 0
        for looked, node in enumerate(nodes, 1):
            parts = have.get(node.n, set())
            if node.status == "purged":
                if parts:
                    gone.append((node.n, True))
                    purged = True
            elif is_drawn(node) and not lines.is_automatic(node.n):
                if parts and node.attrs.get("corrected", -1) >= at[0]:
                    # `correct()` may have replaced any of it, and there may have been a reason to remove it.
                    gone.append((node.n, True))
                    purged, parts = True, set()
                for part, ran, text in _new_texts(record, db, node, parts, gone):
                    characters += len(text)
                    found.append((node.n, part, node.created, ran, (words_ran if ran else words_said)(text)))
            if characters > _CHARACTERS:
                nodes = nodes[:looked]
                break
        done = len(nodes) < _NODES and characters <= _CHARACTERS
        cursor = (stamp, _ALL) if done else (nodes[-1].changed, nodes[-1].n)
        return known, _Page(id, anew, found, gone, purged, (*cursor, last, last_id), done)

    def _pieces_of(self, number: int, nodes: list[int]) -> dict[int, set[int]]:
        """What is indexed of these nodes: the bodies, and the last part of the text."""
        if not nodes:
            return {}

        def get(db: sqlite3.Connection) -> dict[int, set[int]]:
            have: dict[int, set[int]] = {}
            for offset in range(0, len(nodes), _SQLITE_CHUNK):
                chunk = nodes[offset:offset + _SQLITE_CHUNK]
                marks = ",".join("?" * len(chunk))
                for node, part in db.execute(
                    f"SELECT node, part FROM piece WHERE conversation=? AND node IN ({marks}) AND part<0",
                    (number, *chunk),
                ):
                    have.setdefault(node, set()).add(part)
                for node, part in db.execute(
                    f"SELECT node, max(part) FROM piece WHERE conversation=? AND node IN ({marks}) AND part>=0 "
                    "GROUP BY node",
                    (number, *chunk),
                ):
                    if part is not None:
                        have.setdefault(node, set()).add(part)
            return have
        return self.ask(get)

    def _write_page(self, w: Transaction, record: Record, known: _Known | None, page: _Page) -> bool:
        """Write a page, unless another process was faster or the conversation has been deleted since."""
        if self._known(w._db, page.id) != known or not os.path.exists(record.path):
            return not os.path.exists(record.path)
        if known is None:
            number = w.sql("INSERT INTO conversation(id, stamp, after, last) VALUES(?,0,0,0)", (page.id,)).lastrowid
        else:
            number = known.number
            if page.anew:
                self._remove(w, "conversation=?", (number,))
        assert number is not None
        for node, whole in page.gone:
            self._remove(w, "conversation=? AND node=? AND (part<0 OR ?)", (number, node, whole))
        if page.purged or page.anew:
            # The rows of a record that went back may hold what has been purged since; nobody can tell any more.
            self.unclean(w)
        for node, part, created, ran, words in page.pieces:
            row = w.sql("INSERT INTO piece(conversation, node, part, created, called) VALUES(?,?,?,?,?)",
                        (number, node, part, created, int(ran))).lastrowid
            w.sql(f"INSERT INTO {'ran' if ran else 'said'}(rowid, words) VALUES(?,?)", (row, words))
        w.sql("UPDATE conversation SET stamp=?, after=?, last=?, last_id=? WHERE number=?", (*page.cursor, number))
        return True

    @staticmethod
    def _remove(w: Transaction, where: str, values: tuple[Any, ...]) -> None:
        rows = w.sql(f"SELECT id, called FROM piece WHERE {where}", values).fetchall()
        if not rows:
            return
        said_ids = [id for id, ran in rows if not ran]
        ran_ids = [id for id, ran in rows if ran]
        all_ids = [id for id, _ in rows]
        for table, ids in (("said", said_ids), ("ran", ran_ids)):
            for offset in range(0, len(ids), _SQLITE_CHUNK):
                chunk = ids[offset:offset + _SQLITE_CHUNK]
                marks = ",".join("?" * len(chunk))
                w.sql(f"DELETE FROM {table} WHERE rowid IN ({marks})", tuple(chunk))
        for offset in range(0, len(all_ids), _SQLITE_CHUNK):
            chunk = all_ids[offset:offset + _SQLITE_CHUNK]
            marks = ",".join("?" * len(chunk))
            w.sql(f"DELETE FROM piece WHERE id IN ({marks})", tuple(chunk))

    def forget(self, id: str, *, wait: float = WAIT) -> None:
        """Take out a conversation: it was deleted, or its record was replaced by a backup and is indexed anew."""
        def write(w: Transaction) -> None:
            known = self._known(w._db, id)
            if known is not None:
                self._remove(w, "conversation=?", (known.number,))
                self.unclean(w)
                w.sql("DELETE FROM conversation WHERE number=?", (known.number,))
        self.note(write, wait=wait)

    def due(self, stamps: Mapping[str, int]) -> list[str]:
        """The conversations to update or forget, by what ``Catalog.stamps()`` says of each."""
        have = self.ask(lambda db: {id: stamp if after == _ALL else -1 for id, stamp, after in db.execute(
            "SELECT id, stamp, after FROM conversation")})
        return [id for id in {**stamps, **have} if stamps.get(id) != have.get(id)]

    def unindexed(self, ids: Iterable[str]) -> list[str]:
        """Those of these conversations a search does not find everything in yet."""
        whole = self.ask(lambda db: {id for id, in db.execute("SELECT id FROM conversation WHERE after=?", (_ALL,))})
        return [id for id in ids if id not in whole]

    def unclean(self, w: Transaction) -> None:
        super().unclean(w)
        set_state(w, "expelled", None)

    def _expel(self, w: Transaction) -> bool:
        """A deleted row of FTS5 is only marked: its words go when the blocks of the index are merged into one."""
        done = {"said": 1, "ran": 2}
        table = "ran" if _value(w, "expelled") == 1 else "said"
        before = w._db.total_changes
        w.sql(f"INSERT INTO {table}({table}, rank) VALUES('merge', ?)", (-_MERGED,))
        if w._db.total_changes - before >= 2:
            return False
        set_state(w, "expelled", done[table] if table == "said" else None)
        return table == "ran"

    # -- searching -------------------------------------------------------------

    def find(self, query: str, *, conversation: str | None = None, accept: Callable[[str], bool] | None = None,
             limit: int | None = 50, offset: int = 0, cancelled: Callable[[], bool] | None = None) -> Found:
        """The messages and calls that hold ``query``, newest first.

        It is a text, or a regular expression when it is one; the case does
        not matter. Of a text, words and beginnings of words come first; only
        when there are none, pieces from the middle of words count. A pattern
        matches in any place. ``accept`` chooses
        conversations by id. ``cancelled`` is asked meanwhile.
        """
        return self._find(query, conversation, accept, limit, offset, cancelled, self._judged)

    def find_conversations(self, query: str, *, accept: Callable[[str], bool] | None = None, limit: int | None = None,
                           offset: int = 0, cancelled: Callable[[], bool] | None = None) -> Found:
        """One hit for each conversation that holds ``query``, newest first.

        It is the newest thing a person or a model said there, and a call only when nothing else matches.
        """
        return self._find(query, None, accept, limit, offset, cancelled, self._judged_by_conversation)

    def _find(self, query: str, conversation: str | None, accept: Callable[[str], bool] | None, limit: int | None,
              offset: int, cancelled: Callable[[], bool] | None, judged: "_Judge") -> Found:
        asked = parse(query)
        if not query.strip() or limit is not None and limit <= 0:
            return Found([], True)
        over = _Limit(cancelled)
        hits: list[Hit] = []
        try:
            scoped = self._conversation_info(conversation, over) if conversation is not None else None
            if conversation is not None and (scoped is None or scoped.pieces == 0):
                return Found([], not over())
            for candidates in (self._with_words, self._with_pieces):
                if candidates == self._with_words and asked.phrase is None:
                    continue
                answer = candidates(asked, scoped, over)
                # Without a word to look for, such as in `!!`, the texts are read.
                rows, names = answer or self._all_said(scoped, over)
                matching = judged(asked, rows, names, accept, over)
                skipped = sum(1 for _hit in islice(matching, offset))
                hits = list(islice(matching, limit))
                if skipped or hits or over.reached:
                    break
                if candidates == self._with_words and _pass_one_exhaustive(asked):
                    break
                asked = replace(asked, phrase=None)
        except _Cancelled:
            over.reached = True
        return Found(hits, not (over.reached or over.partial))

    def _conversation_info(self, conversation: str, over: _Limit) -> _Conversation | None:
        rows = self._ask("SELECT number FROM conversation WHERE id=?", (conversation,), over)
        if not rows:
            return None
        number = rows[0][0]
        counted = self._ask("SELECT count(*) FROM (SELECT 1 FROM piece WHERE conversation=? LIMIT ?)",
                            (number, _SINGLE_CONVERSATION_PIECES + 1), over)
        return _Conversation(number, conversation, counted[0][0] if counted else 0)

    def _is_large_index(self, over: _Limit) -> bool:
        counted = self._ask("SELECT count(*) FROM (SELECT 1 FROM piece LIMIT ?)", (_LARGE_INDEX_PIECES + 1,), over)
        return bool(counted and counted[0][0] > _LARGE_INDEX_PIECES)

    def _conversation_pieces(self, conversation: _Conversation, over: _Limit) -> "_Answer":
        rows = self._ask(
            "SELECT DISTINCT created, conversation, node, called FROM piece WHERE conversation=? "
            "ORDER BY created DESC, conversation, node DESC",
            (conversation.number,),
            over,
        )
        return [_Row(*row) for row in rows], {conversation.number: conversation.id}

    def _with_words(self, query: Query, conversation: _Conversation | None, over: _Limit) -> "_Answer | None":
        """Candidates with the words of the query, the last one perhaps longer."""
        return self._candidates(query, conversation, over, {})

    def _with_pieces(self, query: Query, conversation: _Conversation | None, over: _Limit) -> "_Answer | None":
        """Candidates with words that hold the words of the query, or end or begin with them."""
        asked_by_table = {table: sorted(pieces(query, cut=table == "ran")) for table in ("said", "ran")}
        if (conversation is not None
                and conversation.pieces <= _SINGLE_CONVERSATION_PIECES
                and any(asked_by_table.values())
                and self._is_large_index(over)):
            return self._conversation_pieces(conversation, over)
        lookups: dict[str, dict[str, list[str]]] = {}
        for table, asked in asked_by_table.items():
            if not asked:
                lookups[table] = {}
                continue
            holding: dict[str, list[str]] = {piece: [] for piece in asked}
            for group in (asked[at:at + 100] for at in range(0, len(asked), 100)):
                columns = ",".join(f"instr(term, ?{at})" for at in range(1, len(group) + 1))
                statement = (f"SELECT term, {columns} FROM {table}_words WHERE "  # noqa: S608
                             f"{columns.replace(',instr', ' OR instr')}")

                def collect(cursor: sqlite3.Cursor, *, _group: list[str] = group,
                            _holding: dict[str, list[str]] = holding) -> None:
                    active = [(index, _holding[piece]) for index, piece in enumerate(_group, 1)]
                    for row in cursor:
                        term = row[0]
                        saturated = False
                        for index, terms in active:
                            if row[index]:
                                terms.append(term)
                                if len(terms) > MOST_WORDS:
                                    saturated = True
                        if saturated:
                            active = [(index, terms) for index, terms in active if len(terms) <= MOST_WORDS]
                            if not active:
                                break

                self._ask(statement, group, over, collect)
            lookups[table] = holding
        return self._candidates(query, conversation, over, lookups)

    def _candidates(self, query: Query, conversation: _Conversation | None, over: _Limit,
                    lookups: dict[str, dict[str, list[str]]]) -> "_Answer | None":
        values: list[Any] = []
        messages, calls = (_select(query, query.tree, table, lookups[table].__getitem__ if lookups else None, values)
                           for table in ("said", "ran"))
        if calls is None and lookups:
            # Too many words hold each piece. The calls are too much to read, so there a word has to begin with it.
            calls = _select(query, query.tree, "ran", None, values)
            over.partial = calls is not None
        if messages is None and calls is None:
            return None
        selects = [f"SELECT created, conversation, node, 0 AS called FROM ({messages or _SAID})"]
        if calls is not None:
            selects.append(f"SELECT created, conversation, node, 1 AS called FROM ({calls})")
        return self._answer(" UNION ".join(selects), values, conversation, over)

    def _all_said(self, conversation: _Conversation | None, over: _Limit) -> "_Answer":
        """Everything that was said, newest first; it is read until the time is over."""
        return self._answer(f"SELECT DISTINCT created, conversation, node, 0 AS called FROM ({_SAID})", [], conversation, over)

    def _answer(self, select: str, values: list[Any], conversation: _Conversation | None, over: _Limit) -> "_Answer":
        where = ""
        if conversation is not None:
            where, values = "WHERE conversation=?", [*values, conversation.number]
        rows = self._ask(f"SELECT created, conversation, node, called FROM ({select}) {where} "
                         "ORDER BY created DESC, conversation, node DESC", values, over)
        names = ({conversation.number: conversation.id} if conversation is not None
                 else dict(self._ask("SELECT number, id FROM conversation", (), over)))
        return [_Row(*row) for row in rows], names

    def _ask(self, statement: str, values: Iterable[Any], over: _Limit,
             take: Callable[[sqlite3.Cursor], Any] | None = None) -> Any:
        """One question to the index, which ends when the search is cancelled."""
        def get(db: sqlite3.Connection) -> Any:
            db.set_progress_handler(over.cancelled, 20_000)
            cursor: sqlite3.Cursor | None = None
            try:
                cursor = db.execute(statement, list(values))
                return cursor.fetchall() if take is None else take(cursor)
            except sqlite3.OperationalError as error:
                if error.sqlite_errorcode == sqlite3.SQLITE_INTERRUPT:
                    raise _Cancelled from None
                raise
            finally:
                if cursor is not None:
                    cursor.close()
                db.set_progress_handler(None, 0)
        return self.ask(get)

    # -- what the record says --------------------------------------------------

    def _judged(self, query: Query, rows: list[_Row], names: dict[int, str], accept: Callable[[str], bool] | None,
                over: _Limit) -> Iterator[Hit]:
        """The candidates that match, in their order. They are read in growing groups, each conversation once in one."""
        wanted = _wanted(rows, names, accept)
        size = 16
        while group := list(islice(wanted, size)):
            by_conversation: dict[int, list[int]] = {}
            for row in group:
                by_conversation.setdefault(row.conversation, []).append(row.node)
            found: dict[tuple[int, int], Hit] = {}
            for number, nodes in by_conversation.items():
                for at in range(0, len(nodes), _VISIT):
                    if not over():
                        for n, hit in self._read(names[number], nodes[at:at + _VISIT], query, over).items():
                            found[number, n] = hit
            yield from (found[key] for row in group if (key := (row.conversation, row.node)) in found)
            if over.reached:
                return
            size = min(size * 2, 256)

    def _judged_by_conversation(self, query: Query, rows: list[_Row], names: dict[int, str],
                                accept: Callable[[str], bool] | None, over: _Limit) -> Iterator[Hit]:
        """The hit that stands for each conversation, in the order of these hits."""
        waiting: dict[int, tuple[list[int], list[int]]] = {}
        # A conversation waits at the time of its newest candidate, and once its hit is known, at the time of that.
        order: list[tuple[int, int, Hit | None]] = []
        for row in _wanted(rows, names, accept):
            if row.conversation not in waiting:
                waiting[row.conversation] = [], []
                order.append((-row.created, row.conversation, None))
            waiting[row.conversation][row.called].append(row.node)
        heapq.heapify(order)
        while order:
            _time, number, hit = heapq.heappop(order)
            if hit is not None:
                yield hit
                continue
            said_there, ran_there = waiting.pop(number)
            nodes = said_there + ran_there
            for at in range(0, len(nodes), _VISIT):
                if over():
                    return
                found = self._read(names[number], nodes[at:at + _VISIT], query, over, first=True)
                if found:
                    hit = next(iter(found.values()))
                    heapq.heappush(order, (-hit.created, number, hit))
                    break

    def _read(self, id: str, nodes: list[int], query: Query, over: _Limit, *, first: bool = False) -> dict[int, Hit]:
        """Which of these nodes match, by what their record says now."""
        def look(db: sqlite3.Connection) -> dict[int, Hit]:
            found: dict[int, Hit] = {}
            if reading.item(db, "field", "removed"):
                return found
            lines = Lines(db)
            for n in nodes:
                node = reading.node_by_n(db, n)
                if node is not None and lines.shows(node):
                    texts = said_whole(db, record.files, n)
                    if node.role == "code":
                        texts = bodies(db, record.files, n, as_json=True)
                        if query.phrase is not None:
                            # The words are all there, but a match inside another word is not what is asked for yet.
                            texts = (text for text in texts if query.phrase.search(text))
                    hit = next((_hit(id, node, text, place) for text in texts
                                if (place := query.matches.search(text))), None)
                    if hit is not None:
                        found[n] = hit
                        if first:
                            break
                if over():
                    break
            return found
        try:
            record = record_at(self.root / folder_name(id))
            return visit(record, look)
        except (Deleted, FileNotFoundError):
            return {}
        except (Busy, Damaged, NeedsNewer) as error:
            _log.warning("%s is not searched: %r", id, error)
            return {}


_Answer = tuple[list[_Row], dict[int, str]]
_Judge = Callable[..., Iterator[Hit]]


class _Cancelled(Exception):
    """Nobody waits for the answer any more."""


def _new_texts(record: Record, db: sqlite3.Connection, node: Node, have: set[int], gone: list[tuple[int, bool]]
               ) -> Iterator[tuple[int, bool, str]]:
    """What a node says that is not indexed: the part, whether it is a call, and the text."""
    message = node.role != "code"
    if message:
        for idx, text in said(db, record.files, node.n, max(have, default=-1))[0]:
            yield idx, False, text[:LONGEST]
    if not node.open:
        there = sides(db, node.n, message=message)
        part = -1 - there
        if there and part not in have:
            if any(old < 0 for old in have):
                gone.append((node.n, False))      # another side came later
            yield part, not message, "\n".join(bodies(db, record.files, node.n, message=message))[:LONGEST]


def _hit(id: str, node: Node, text: str, place: Any) -> Hit:
    start, end = place.span()
    first = max(0, start - _BEFORE)
    around = text[first:max(end if end - start < _AFTER else 0, start + _AFTER)]
    return Hit(id, node.id, node.role, node.name, node.created, around, start - first, min(end - first, len(around)))


def _wanted(rows: list[_Row], names: dict[int, str], accept: Callable[[str], bool] | None) -> Iterator[_Row]:
    accepted: dict[int, bool] = {}
    for row in rows:
        number = row.conversation
        if number not in accepted:
            accepted[number] = number in names and (accept is None or accept(names[number]))
        if accepted[number]:
            yield row


def _pass_one_exhaustive(query: Query) -> bool:
    """Whether Pass 1 already checked every match Pass 2 could find."""
    if query.pattern or query.phrase is None or not isinstance(query.tree, str) or "\u0345" in query.tree:
        return False
    return not pieces(query, cut=False) and not pieces(query, cut=True)


def _select(query: Query, tree: Tree, table: str, lookup: Lookup | None, values: list[Any]
            ) -> str | None:
    """The messages whose words allow a match, over all pieces of a message; ``None`` when the words cannot tell."""
    if tree is None:
        return None
    if isinstance(tree, str):
        asked = expression(query, tree, pairs=table == "ran", lookup=lookup)
        return None if asked is None else _matching(table, asked, values)
    mark = len(values)
    selects = []
    for inner in tree.of:
        select = _select(query, inner, table, lookup, values)
        if select is not None:
            selects.append(f"SELECT * FROM ({select})")
        elif isinstance(tree, Either):
            del values[mark:]
            return None
    if not selects:
        return None
    return (" INTERSECT " if isinstance(tree, All) else " UNION ").join(selects)


def _matching(table: str, asked: str, values: list[Any]) -> str:
    if not asked:
        return "SELECT created, conversation, node FROM piece WHERE 0"
    values.append(asked)
    return (f"SELECT p.created, p.conversation, p.node FROM {table} CROSS JOIN piece p ON p.id={table}.rowid "
            f"WHERE {table} MATCH ?")


def _value(w: Transaction, key: str) -> Any:
    row = w.sql("SELECT value FROM state WHERE key=?", (key,)).fetchone()
    return None if row is None else row[0]


def open_search(root: str | os.PathLike[str] | None = None) -> Search:
    """The search index beside the folder ``root`` of the conversations, one object for this process."""
    return Search.at(root)


__all__ = ["Found", "Hit", "LONGEST_SEARCH", "Search", "open_search"]
