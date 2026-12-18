"""One conversation's executions, kept as they change.

A conversation holds the runs admitted in it, every execution under them, and
the Jobs its turns called in other conversations with everything under those;
never the other conversation as a whole. Each open window asks for this again
on every event, so the answer is kept: ``RunTables`` says which rows changed
since it was last brought up to date, and only those are looked at. What a run
belongs to never changes, so a status change touches one entry, and a newly
admitted run is placed by look-ups.

Two things make it work the members out again from the start: a member was
removed, or so much changed that the tables no longer know what
(``RunTables.changed_since``).

What is kept lives on the tables it was worked out from (``RunTables.kept``),
so a reading of the logs made for one task (``ExecutionStore.fresh_view``)
takes it along when it goes.
"""
from __future__ import annotations

import json
from bisect import bisect_left, insort
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from typing import Any

from .model import TERMINAL_EXECUTION_STATUSES, ExecutionRecord

_TABLES = ("executions", "execution_inputs", "execution_agent_turn_inputs")
_ENDED = frozenset(status.value for status in TERMINAL_EXECUTION_STATUSES)
#: Conversations kept per store.
_KEPT = 256


def _caller_session(payload_json: str) -> str | None:
    """The session a stored Agent payload names as its Job's caller, if readable."""
    try:
        value = json.loads(payload_json)
    except (ValueError, RecursionError):
        return None
    for key in ("job_context", "caller", "session_id"):
        value = value.get(key) if isinstance(value, dict) else None
    return value if isinstance(value, str) else None


def is_own_run(row: Mapping[str, Any]) -> bool:
    """Not a sub-agent's. Retry and Create branch start from a saved point of
    their parent, and each is a run of its own."""
    return not row["execution_id"].startswith("j_") and (
        row["parent_execution_id"] is None or row["source_checkpoint_id"] is not None)


class _Callers:
    """Which executions name a session as their Job's caller.

    An untrusted hint that only selects candidates: each one's whole input is
    checked before it counts. A stored payload never changes, so each is read once.
    """

    def __init__(self) -> None:
        self._count: int | None = None
        self._named: dict[str, str | None] = {}
        self._by_session: dict[str, set[str]] = {}

    def of(self, session_id: str) -> Iterable[str]:
        return self._by_session.get(session_id, ())

    def named_by(self, execution_id: str) -> str | None:
        return self._named.get(execution_id)

    def follow(self, tables: Any) -> None:
        stored = tables.stored["execution_agent_turn_inputs"]
        count = tables.changes["execution_agent_turn_inputs"]
        if count == self._count:
            return
        changed = (None if self._count is None
                   else tables.changed_since("execution_agent_turn_inputs", self._count))
        self._count = count
        for (execution_id,) in stored.keys() | {(key,) for key in self._named} if changed is None else changed:
            row = stored.get((execution_id,))
            if row is None:
                session_id = self._named.pop(execution_id, None)
                self._by_session.get(session_id or "", set()).discard(execution_id)
            elif execution_id not in self._named:
                session_id = self._named[execution_id] = _caller_session(row["payload_json"])
                if session_id is not None:
                    self._by_session.setdefault(session_id, set()).add(execution_id)


class ConversationRuns:
    """The members of one conversation, what each hangs under and which are open.

    ``conversation_runs`` gives one, and ``reading`` is where it is read: the
    tables stand still there and the members are what they hold. The
    records it hands out are immutable.
    """

    def __init__(self, store: Any, session_id: str, callers: _Callers):
        self._record = store._record
        self._job_input = store.get_job_agent_input
        self._tables = store.tables
        self._lock = store.tables.lock
        self.session_id = session_id
        self._callers = callers
        #: Changes when the members are worked out again from the start: a
        #: Job placed from what was read before then is placed again.
        self._generation = 0
        self._start_over()

    @contextmanager
    def reading(self) -> Iterator["ConversationRuns"]:
        """Hold the tables still and take in what changed since the members
        were last brought up to date, so that what is read here is what the
        tables hold: a conversation dropped from memory or deleted in between
        is gone, not half there. A Job called since is placed by the next
        ``conversation_runs``."""
        with self._lock:
            self._take_changes()
            yield self

    def _start_over(self) -> None:
        self._generation += 1
        self._counts: dict[str, int] | None = None
        self._parents: dict[str, str | None] = {}
        self._children: dict[str, set[str]] = {}
        self._records: dict[str, ExecutionRecord] = {}
        self._open: set[str] = set()
        self._sessions: set[str] = set()
        self._order: list[tuple[float, str]] = []
        self._sub_agents: set[str] = set()
        self._no_message: list[tuple[float, str]] = []
        # Called Jobs: the ones still to look at, the turns each was called
        # from, and the messages each search for that turn read.
        self._called: set[str] = set()
        self._to_place: set[str] = set()
        self._owners: dict[str, frozenset[str]] = {}
        self._owned: dict[str, set[str]] = {}
        self._searched: dict[tuple[str, str], set[str]] = {}
        self._in_graph: dict[str, tuple[str, tuple]] = {}
        self._moved()

    # Reading

    def __contains__(self, execution_id: object) -> bool:
        return execution_id in self._parents

    def __len__(self) -> int:
        return len(self._parents)

    def record(self, execution_id: str) -> ExecutionRecord:
        found = self._records.get(execution_id)
        if found is None:
            found = self._records[execution_id] = self._record(self._tables.stored["executions"][(execution_id,)])
        return found

    def parent_of(self, execution_id: str) -> str | None:
        return self._parents.get(execution_id)

    def root_of(self, execution_id: str) -> str:
        seen = {execution_id}
        while (parent := self._parents.get(execution_id)) is not None and parent not in seen:
            seen.add(parent)
            execution_id = parent
        return execution_id

    def under(self, execution_id: str) -> list[str]:
        """Every member below one, parents before children."""
        found, at = {execution_id: None}, [execution_id]
        while at:
            at = [child for key in at for child in sorted(self._children.get(key, ())) if child not in found]
            found.update(dict.fromkeys(at))
        return list(found)[1:]

    def still_open(self) -> list[str]:
        """The members that have not ended, newest first."""
        return sorted(self._open, key=self._newest_first)

    def newest(self) -> Iterator[str]:
        """Every member, newest first."""
        return (execution_id for _at, execution_id in self._order)

    def number_of(self, execution_id: str) -> int:
        """A member's place among them all, 1 for the oldest, by when each was
        admitted (of two admitted at once, the larger id counts as older),
        the order the execution inspector lists them in. A member that joins after
        newer ones (a Job placed once its turn is found) moves those up by
        one; the place only names an execution that has no name of its own
        ("Assistant task 12"), as its position in the whole list did."""
        return len(self._order) - bisect_left(self._order, self._newest_first(execution_id))

    def sessions(self) -> set[str]:
        """Every session a member runs in."""
        return set(self._sessions)

    def sub_agents(self) -> set[str]:
        """The members that are sub-agents' executions (a Job's id)."""
        return set(self._sub_agents)

    def without_message(self) -> list[tuple[float, str]]:
        """The conversation's own runs that no message asked for or answers:
        when each began and its id, newest first."""
        return [(-at, execution_id) for at, execution_id in self._no_message]

    def whole(self) -> tuple[tuple[ExecutionRecord, ...], dict[str, str | None]]:
        """Every member's record, newest first, and what each hangs under."""
        if self._whole is None:
            self._whole = tuple(self.record(key) for key in self.newest()), self._parents.copy()
        return self._whole

    def _newest_first(self, execution_id: str) -> tuple[float, str]:
        return -float(self._tables.stored["executions"][(execution_id,)]["created_at"] or 0.0), execution_id

    # Following the tables

    def follow(self) -> None:
        """Take in what changed and place the Jobs called since. Called without
        the lock held: finding the turn a Job was called from reads that
        conversation's messages, with the tables free to change meanwhile, so
        each time the lock is taken again what changed is taken in first, and
        what was found is placed only if the members were not worked out
        again from the start in between."""
        with self._lock:
            self._take_changes()
            searched = dict(self._in_graph)
        # A Job whose turn was not found is looked for again once its caller's conversation has grown.
        again = {key for key, (session_id, state) in searched.items() if _graph_state(session_id) != state}
        while True:
            with self._lock:
                self._take_changes()
                generation = self._generation
                callers = {key: self._caller_of(key) for key in self._to_place | again}
                self._to_place.clear()
            if not callers:
                return
            again = set()
            found = [(key, _graph_state(caller["session_id"]), *self._turns_above(caller))
                     for key, caller in callers.items() if caller is not None]
            with self._lock:
                self._take_changes()
                # Starting over put every called Job back to be placed.
                if self._generation == generation:
                    for key, graph_state, owners, read in found:
                        self._place(key, graph_state, owners, read)

    def _take_changes(self) -> None:
        self._callers.follow(self._tables)
        counts = {table: self._tables.changes[table] for table in _TABLES}
        if self._counts == counts:
            return
        changed = None if self._counts is None else {
            table: self._tables.changed_since(table, self._counts[table]) for table in _TABLES}
        if changed is not None and (None in changed.values() or self._lost(changed)):
            changed = None
        if changed is None:
            self._start_over()
            self._enter(self.session_id)
            self._include(key for (key,) in self._tables.keys_with("executions", "session_id", self.session_id))
            self._counts = counts
            return
        self._counts = counts
        self._whole = None
        stored = self._tables.stored["executions"]
        for (key,) in changed["executions"]:
            if key in self._parents:
                self._records.pop(key, None)
                self._note_status(key, stored[(key,)])
            elif (row := stored.get((key,))) is not None and (
                    row["session_id"] == self.session_id or row["parent_execution_id"] in self._parents):
                self._include((key,))
        for (key,) in changed["execution_agent_turn_inputs"]:
            if self._callers.named_by(key) in self._sessions:
                self._consider(key)
        for (key,) in changed["execution_inputs"]:
            if key in self._parents:
                self._note_message(key)

    def _lost(self, changed: dict[str, set[tuple]]) -> bool:
        """Whether what was worked out no longer holds: a member is gone, or a
        message a Job's search read now belongs to another turn."""
        stored = self._tables.stored
        if any(key in self._parents and (key,) not in stored["executions"] for (key,) in changed["executions"]):
            return True
        for (key,) in changed["execution_inputs"]:
            row = stored["execution_inputs"].get((key,))
            if row is not None and any((row["session_id"], row[column]) in self._searched
                                       and key not in self._turns_at(row["session_id"], row[column], known=True)
                                       for column in ("user_message_id", "assistant_message_id")):
                return True
        return False

    def _include(self, keys: Iterable[str]) -> None:
        stored = self._tables.stored["executions"]
        waiting = list(keys)
        while waiting:
            key = waiting.pop()
            row = stored.get((key,))
            if key in self._parents or row is None:
                continue
            self._parents[key] = None
            insort(self._order, self._newest_first(key))
            if key.startswith("j_"):
                self._sub_agents.add(key)
            self._note_status(key, row)
            self._note_message(key)
            self._hang(key)
            for (child,) in self._tables.keys_with("executions", "parent_execution_id", key):
                self._hang(child) if child in self._parents else waiting.append(child)
            for job in self._owned.get(key, ()):
                if job in self._parents:
                    self._hang(job)
                elif len(self._owners[job]) == 1:
                    waiting.append(job)
            self._enter(row["session_id"])
            self._moved()

    def _enter(self, session_id: str) -> None:
        if session_id not in self._sessions:
            self._sessions.add(session_id)
            for job in self._callers.of(session_id):
                self._consider(job)

    def _moved(self) -> None:
        #: Changes whenever a member is admitted or removed, or hangs elsewhere.
        self.version: object = object()
        self._whole: tuple[tuple[ExecutionRecord, ...], dict[str, str | None]] | None = None

    def _hang(self, key: str) -> None:
        """Set what a member hangs under: the execution it was admitted with, or
        the one turn its Job was called from."""
        parent = self._tables.stored["executions"][(key,)]["parent_execution_id"]
        if parent not in self._parents or parent == key:
            callers = [owner for owner in self._owners.get(key, ()) if owner in self._parents]
            parent = callers[0] if len(callers) == 1 else None
        before = self._parents[key]
        if parent != before:
            if before is not None:
                self._children[before].discard(key)
            if parent is not None:
                self._children.setdefault(parent, set()).add(key)
            self._parents[key] = parent
            self._moved()

    def _note_status(self, key: str, row: dict) -> None:
        (self._open.discard if row["status"] in _ENDED else self._open.add)(key)

    def _note_message(self, key: str) -> None:
        row = self._tables.stored["executions"][(key,)]
        if row["session_id"] != self.session_id or not is_own_run(row):
            return
        anchor = self._tables.stored["execution_inputs"].get((key,))
        spoken = anchor is not None and (anchor["user_message_id"] or anchor["assistant_message_id"])
        entry = self._newest_first(key)
        at = bisect_left(self._no_message, entry)
        listed = at < len(self._no_message) and self._no_message[at] == entry
        if listed and spoken:
            del self._no_message[at]
        elif not listed and not spoken:
            self._no_message.insert(at, entry)

    # Called Jobs

    def _consider(self, key: str) -> None:
        """A Job that names one of these sessions as its caller, once."""
        if key in self._called or (row := self._tables.stored["executions"].get((key,))) is None:
            return
        self._called.add(key)
        if row["parent_execution_id"] not in self._parents:
            self._to_place.add(key)

    def _caller_of(self, key: str) -> dict | None:
        """Who called a Job, from its whole checked input; None when it is not one."""
        from .admission_input.job_input import JobAgentInputV1
        from .store import ExecutionConflict

        row = self._tables.stored["executions"].get((key,))
        try:
            payload = self._job_input(key) if row is not None else None
            job = JobAgentInputV1.parse(payload) if payload is not None else None
            if job is None or job.turn_request["session_id"] != row["session_id"]:
                return None
            caller = job.job_context["caller"]
            return dict(caller) if caller is not None and caller["session_id"] == self._callers.named_by(key) else None
        except (ExecutionConflict, ValueError, TypeError, KeyError):
            return None

    def _turns_at(self, session_id: str, message_id: str | None, *, known: bool = False) -> set[str]:
        """The executions a message belongs to: those it answers, else those it
        asked for. ``known`` gives the turns found by the Jobs that read it."""
        if known:
            return {owner for job in self._searched.get((session_id, message_id or ""), ())
                    for owner in self._owners.get(job, ())}
        stored = self._tables.stored["execution_inputs"]
        for column in ("assistant_message_id", "user_message_id"):
            found = {key for (key,) in self._tables.keys_with("execution_inputs", column, message_id)
                     if message_id and stored[(key,)]["session_id"] == session_id}
            if found:
                return found
        return set()

    def _turns_above(self, caller: dict) -> tuple[frozenset[str], set[tuple[str, str]]]:
        """The turns a call was made in, and the messages read to find them:
        up the caller's own messages to the first that belongs to a turn."""
        from openprogram.state.store.session.nodes import ROLE_LLM, ROLE_USER

        session_id = caller["session_id"]
        graph = _graph_of(session_id)
        found: set[str] = set()
        pending, seen = [caller["msg_id"], caller["node_id"]], set()
        while pending:
            node_id = pending.pop()
            if not node_id or node_id in seen:
                continue
            seen.add(node_id)
            with self._lock:
                owners = self._turns_at(session_id, node_id)
            node = graph.get(node_id) if graph is not None and not owners else None
            if node is not None and node.role not in {ROLE_USER, ROLE_LLM}:
                # A function's caller is its owning turn; predecessor is used
                # only when no explicit caller was saved. Never follow both.
                pending.append(node.caller or node.predecessor)
            found |= owners
        return frozenset(found), {(session_id, node_id) for node_id in seen}

    def _place(self, key: str, graph_state: tuple, owners: frozenset[str], read: Iterable[tuple[str, str]]) -> None:
        if (key,) not in self._tables.stored["executions"]:
            return
        owners -= {key}
        for owner in self._owners.get(key, ()):
            self._owned[owner].discard(key)
        self._owners[key] = owners
        for owner in owners:
            self._owned.setdefault(owner, set()).add(key)
        for message in read:
            self._searched.setdefault(message, set()).add(key)
        caller_session = self._callers.named_by(key) or ""
        if owners:
            self._in_graph.pop(key, None)
        else:
            self._in_graph[key] = (caller_session, graph_state)
        if key in self._parents:
            self._hang(key)
        elif caller_session == self.session_id or (len(owners) == 1 and owners & self._parents.keys()):
            self._include((key,))


def _graph_of(session_id: str) -> Any:
    from openprogram.runtime.context.session_database import default_db

    try:
        return default_db().read_index(session_id, lambda index: index)
    except (OSError, ValueError, KeyError):
        return None


def _graph_state(session_id: str) -> tuple:
    graph = _graph_of(session_id)
    return () if graph is None else (graph.token, graph.next_seq, graph.shape_version)


class _Held:
    """What is kept for one store's tables."""

    def __init__(self) -> None:
        self.callers = _Callers()
        self.runs: dict[str, ConversationRuns] = {}


def conversation_runs(store: Any, session_id: str) -> ConversationRuns:
    """The conversation's executions, brought up to date; read them in ``reading``."""
    tables = store.tables
    tables.ensure_session(session_id)
    with tables.lock:
        held = tables.kept.setdefault(__name__, _Held())
        runs = held.runs.pop(session_id, None) or ConversationRuns(store, session_id, held.callers)
        held.runs[session_id] = runs
        while len(held.runs) > _KEPT:
            held.runs.pop(next(iter(held.runs)))
    runs.follow()
    return runs
