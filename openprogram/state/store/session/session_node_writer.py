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

import time
import uuid
from typing import Any, Iterator, Sequence, TYPE_CHECKING

from openprogram.state.store.record.packing import dumps
from openprogram.state.store.session.nodes import Call, Graph
from openprogram.state.store.session.stored_graph import StoredGraph

from .branch_config import advance_branch, carry_branch
from .session_store.shared import PredecessorMissingError, _check_append_invariant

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


def _size_of(node: Call) -> int:
    return len(dumps([node.input, node.output, node.metadata]))


def _batches(nodes: Sequence[Call]) -> Iterator[list[Call]]:
    batch: list[Call] = []
    held = 0
    for node in nodes:
        size = _size_of(node) if len(nodes) > 1 else 0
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
        """Persist a Call as it is (no lossy chat-msg round trip), give it its
        seq, and move the head for conversation nodes. Idempotent on id.
        With create_if_missing=False, a removed session is never initialized.
        """
        self.append_many([node], create_if_missing=create_if_missing)

    def append_many(self, nodes: Sequence[Call], *, create_if_missing: bool = True) -> list[Call]:
        """Persist many Calls; the conversation is what ``append`` of each in turn makes.
        Returns those whose id it had already: they were left as they are there.

        Written in batches (``BATCH_NODES``, ``BATCH_BYTES``), each in one
        transaction with the session's fields. The conversation's lock is free
        between two batches, so its other writers get their turn.
        """
        known: list[Call] = []
        for number, batch in enumerate(_batches(nodes)):
            if number:
                # Whoever waits for the lock takes it before this thread asks again.
                time.sleep(BATCH_PAUSE)
            pair = self.store._open(self.session_id, create_if_missing=create_if_missing)
            if pair is None:
                break
            known += self._append_batch(*pair, batch)
        return known

    def _append_batch(self, session_log, idx, batch: list[Call]) -> list[Call]:
        refused: PredecessorMissingError | None = None
        known: list[Call] = []
        with self.store._head_file_lock(session_log):
            fresh: list[Call] = []
            for node in batch:
                if node.id in idx.nodes_by_id:
                    known.append(node)
                    continue
                try:
                    _check_append_invariant(self.session_id, idx, node, *_edges(node))
                except PredecessorMissingError as error:
                    refused = error  # The nodes before it are written, as one by one.
                    break
                self.store.spill_large_node(self.session_id, node)
                session_log.add(node)
                fresh.append(node)
            if any(_edges(node)[1] in ("", "ROOT") for node in fresh):
                # A call belongs to the message that made it, whose end says when the conversation changed.
                durable = session_log.read_meta()
                for node in fresh:
                    predecessor, caller = _edges(node)
                    if not caller and not (node.metadata or {}).get("structural"):
                        if self.advance_head:
                            advance_branch(durable, self.session_id, node.id, idx)
                        else:
                            carry_branch(durable, predecessor, node.id)
                durable["updated_at"] = time.time()
                self.store._store_meta(session_log, idx, durable, lists=True)
        if refused is not None:
            raise refused
        return known

    def load(self, *, frozen: bool = True) -> Graph:
        """The conversation's nodes as a graph, each read when it is asked for
        (``stored_graph.StoredGraph``). Nothing changes them afterwards;
        ``frozen`` is accepted for callers of the time when they were shared.
        """
        del frozen
        pair = self.store._open(self.session_id)
        return StoredGraph(pair[1]) if pair else Graph()

    def update(self, node_id: str, **fields: Any) -> None:
        """In-place update of an existing node.

        Used by ``Agent method`` exit (fill in output + metadata after
        the function returns), by the model-call record and by error
        recovery.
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
