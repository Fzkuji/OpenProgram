"""Node-level write handle onto one session's DAG.

The dispatcher binds a ``SessionNodeWriter`` into the ``_store``
ContextVar for the duration of a turn, so deep code (the call scopes, the
model-call records, the execution projections) writes DAG nodes without
threading ``(store, session_id)`` through every layer:

  * ``append(node)``               persist a fresh Call
  * ``append_many(nodes)``         persist many at once (an import)
  * ``update(node_id, **fields)``  fill in a placeholder in place
  * ``merge(node_id, change)``     the same, computed from the node as it
                                   is inside the write lock
  * ``load()``                     the session's DAG as a graph

``NodeStore`` (``node_store.py``) names everything ``Agent`` and
``Context`` may ask of it. ``SessionStore`` itself deals in whole sessions
and message dicts; this is the by-node seam onto the same log. It also
carries the HEAD single-writer rule: ``advance_head=False`` lets a spawned
same-session turn write its nodes without stealing the session head.
"""
from __future__ import annotations

import itertools
import time
import uuid
from types import SimpleNamespace
from typing import Any, Iterator, Sequence, TYPE_CHECKING

from openprogram.state.store.session.files.session_log import _json_dumps_bytes
from openprogram.state.store.session.nodes import Call
from openprogram.state.store.session.session_store.preview import message_preview

if TYPE_CHECKING:
    from .session_store import SessionStore

#: The most ``append_many`` writes under one hold of the conversation's lock. A
#: node larger than the size is a batch of its own.
BATCH_NODES = 200
BATCH_BYTES = 512 * 1024
#: How long it leaves the lock free between two batches, in seconds.
BATCH_PAUSE = 0.001


def _edges(node: Call) -> tuple[str, str]:
    """The node's conversation edge and its call edge; the first is only the top-level field."""
    return node.predecessor or "", node.caller or (node.metadata or {}).get("caller") or ""


def _line_size(node: Call) -> int:
    try:
        # What a line adds around these is a few hundred bytes.
        return len(_json_dumps_bytes([node.name, node.input, node.output, node.metadata]))
    except (TypeError, ValueError):
        # A node can hold a value no line can. Alone in its batch, that node
        # fails and the ones before it are written.
        return BATCH_BYTES + 1


def _batches(nodes: Sequence[Call]) -> Iterator[list[Call]]:
    batch: list[Call] = []
    held = 0
    for node in nodes:
        size = _line_size(node) if len(nodes) > 1 else 0
        if batch and (len(batch) >= BATCH_NODES or held + size > BATCH_BYTES):
            yield batch
            batch, held = [], 0
        batch.append(node)
        held += size
    if batch:
        yield batch


class SessionNodeWriter:
    """Per-node write handle onto one session, backed by ``SessionStore``."""

    def __init__(self, store: "SessionStore", session_id: str,
                 *, advance_head: bool = True):
        self.store = store
        self.session_id = session_id
        # HEAD single-writer: a spawned sub-agent turn writes through a
        # writer with advance_head=False, so its conversation nodes never
        # steal the session head.
        self.advance_head = advance_head

    def append(self, node: Call, *, create_if_missing: bool = True) -> None:
        """Persist a Call directly into the per-session index + history.

        Writes the Call as-is (no lossy chat-msg round trip), assigns
        a seq, and bumps head for conversation nodes. Idempotent on id.
        With create_if_missing=False, a removed session is never initialized.
        Replaying an existing ID completes any interrupted history write.
        """
        self.append_many([node], create_if_missing=create_if_missing)

    def append_many(self, nodes: Sequence[Call], *, create_if_missing: bool = True) -> list[Call]:
        """Persist many Calls; the conversation is what ``append`` of each in turn makes.
        Returns those whose id it had already: they were left as they are there.

        Written in batches (``BATCH_NODES``, ``BATCH_BYTES``), each with one
        write and one fsync of the log, one write of the session's fields and
        one registry row. The conversation's lock is free between two
        batches, so its readers and other writers get their turn.
        """
        known: list[Call] = []
        try:
            for number, batch in enumerate(_batches(nodes)):
                if number:
                    # Whoever waits for the lock takes it before this thread asks again.
                    time.sleep(BATCH_PAUSE)
                pair = self.store._open(self.session_id, create_if_missing=create_if_missing)
                if pair is None:
                    break
                known += self._append_batch(*pair, batch)
        finally:
            # Once for all batches: every mark has the conversation read again.
            self.store._mark_search_dirty(self.session_id)
        return known

    def _append_batch(self, session_log, idx, batch: list[Call]) -> list[Call]:
        from .branch_config import advance_branch, carry_branch
        from .files.session_log import report_foreign_change
        from .session_store.shared import PredecessorMissingError, _check_append_invariant

        # The index entries, their history lines and the head move are made
        # under the conversation's write lock. Another thread of this
        # process reading the conversation rebuilds the index from disk
        # under the same lock when another process wrote; between an index
        # append and its history line, that rebuild would drop the node
        # from this process's index while its line still reached disk.
        with self.store._head_file_lock(session_log):
            # Another process may have written while this one waited: its
            # nodes take their seq first.
            if self.store._absorb_foreign_writes(session_log, idx):
                report_foreign_change(self.session_id)
            fresh: list[Call] = []
            known: list[Call] = []
            unassigned: list[Call] = []
            ids: set[str] = set()
            refused: PredecessorMissingError | None = None
            next_seq = idx.next_seq
            try:
                for node in batch:
                    if node.id in idx.nodes_by_id or node.id in ids:
                        known.append(node)
                        continue
                    before = SimpleNamespace(nodes_by_seq=itertools.chain(idx.nodes_by_seq, fresh))
                    try:
                        _check_append_invariant(self.session_id, before, node, *_edges(node))
                    except PredecessorMissingError as error:
                        refused = error  # The nodes before it are written, as one by one.
                        break
                    if node.seq < 0:
                        while next_seq in idx._taken_seqs:
                            next_seq += 1
                        unassigned.append(node)
                        node.seq = next_seq
                    next_seq = max(next_seq, node.seq + 1)
                    self.store.spill_large_node(self.session_id, node)
                    fresh.append(node)
                    ids.add(node.id)
                session_log.append_records([("node.put", {"payload": node.to_dict()}) for node in fresh])
            except BaseException:
                for node in unassigned:
                    node.seq = -1
                raise
            if fresh:
                for node in fresh:
                    predecessor, caller = _edges(node)
                    idx.append(node, predecessor=predecessor, caller=caller)
                # A background append must not write its stale page selection
                # back over a concurrent checkout. Merge only this append's
                # metadata while holding the same durable lock used by
                # branch/settings changes.
                durable = session_log.read_meta()
                question = None
                for node in fresh:
                    predecessor, caller = _edges(node)
                    if not caller and not (node.metadata or {}).get("structural"):
                        if self.advance_head:
                            advance_branch(durable, self.session_id, node.id, idx.nodes_by_id)
                        else:
                            carry_branch(durable, predecessor, node.id)
                    if node.role == "user" and node.output:
                        question = node.output
                durable["updated_at"] = time.time()
                # The registry row too, as SessionStore.append_message does: the
                # sidebar sorts by updated_at, and web turns append through here.
                self.store._store_meta(session_log, idx, durable, lists=True, preview=(
                    None if question is None else message_preview(str(question))))
            if refused is not None:
                raise refused
        return known

    def load(self, *, frozen: bool = True):
        """Return a ``Graph`` populated with all nodes for this session.

        ``frozen=False`` puts the store's own nodes in the graph instead of
        a copy of each: for a caller that only reads them, once, and does
        not need them to stay as they were (copying a long conversation's
        takes 30 ms).

        Legacy ``GraphStore.load()`` semantics: ``Graph.nodes`` is a
        dict ``id → Call`` and ``Graph._next_seq`` is one past the
        highest seq present. Test code reads ``g.nodes`` to assert
        node fields.
        """
        import copy
        from openprogram.state.store.session.nodes import Graph
        g = Graph()
        pair = self.store._open(self.session_id)
        if not pair:
            return g
        _session_log, idx = pair
        with idx._lock:
            nodes_snapshot = list(idx.nodes_by_seq)
            retracted = frozenset(idx.meta.get("rewind_hidden_nodes") or ())
            if frozen:
                nodes_snapshot = [copy.deepcopy(node) for node in nodes_snapshot]
        for held in nodes_snapshot:
            g.nodes[held.id] = held
            if held.seq >= g._next_seq:
                g._next_seq = held.seq + 1
        g.retracted = retracted
        return g

    def update(self, node_id: str, **fields: Any) -> None:
        """In-place update of an existing node.

        Used by ``Agent method`` exit (fill in output + metadata after
        the function returns), by the model-call record and by error
        recovery. The change lands on the in-memory index and is appended
        to the session's log.
        """
        self.store.update_node(self.session_id, node_id, **fields)

    def merge(self, node_id: str, change) -> bool:
        """Update a node from itself as it is now, under the conversation's
        write lock: ``change(node)`` returns the fields to write, or None.
        For a node two writers each fill part of (``SessionStore.merge_node``)."""
        return self.store.merge_node(self.session_id, node_id, change)

    def has_node(self, node_id: str) -> bool:
        """Whether the session holds this node."""
        return self.store.message_exists(self.session_id, node_id)

    def head_id(self) -> str | None:
        """The session's head: the node the next top-level node follows."""
        pair = self.store._open(self.session_id)
        return None if pair is None else pair[1].head_id

    def same_session(self, other: object) -> bool:
        """Whether ``other`` reads and writes this same session."""
        return other is self or (
            getattr(other, "store", None) is self.store
            and getattr(other, "session_id", None) == self.session_id
        )

    def open_child(self, agent_id: str, *, caller: str) -> SessionNodeWriter:
        """Create the session of an Agent started by node ``caller``; return its writer."""
        child_id = uuid.uuid4().hex
        self.store.create_session(
            child_id, agent_id, source="agent",
            parent_session_id=self.session_id, parent_call_id=caller,
        )
        return SessionNodeWriter(self.store, child_id)


def load_unfrozen(writer: Any):
    """Load a SessionGraph without deep-copying when ``writer.load`` accepts ``frozen=False``.

    Falls back to ``writer.load()`` for test doubles that stub ``load()`` without parameters.
    """
    try:
        return writer.load(frozen=False)
    except TypeError as exc:
        if "frozen" not in str(exc):
            raise
        return writer.load()
