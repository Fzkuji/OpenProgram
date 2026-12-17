"""Node-level write handle onto one session's DAG.

The dispatcher binds a ``SessionNodeWriter`` into the ``_store``
ContextVar for the duration of a turn, so deep code (the call scopes, the
model-call records, the execution projections) writes DAG nodes without
threading ``(store, session_id)`` through every layer:

  * ``append(node)``               persist a fresh Call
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

import uuid
from typing import Any, TYPE_CHECKING

from openprogram.state.store.session.nodes import Call
from openprogram.state.store.session.session_store.preview import message_preview

if TYPE_CHECKING:
    from .session_store import SessionStore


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
        import time as _time
        pair = self.store._open(self.session_id, create_if_missing=create_if_missing)
        if pair is None:
            return
        session_log, idx = pair
        meta = node.metadata or {}
        # The conv edge lives ONLY on the top-level field.
        predecessor = node.predecessor or ""
        caller = node.caller or meta.get("caller") or ""
        # The index entry, its history line and the head move are made
        # under the conversation's write lock. Another thread of this
        # process reading the conversation rebuilds the index from disk
        # under the same lock when another process wrote; between an index
        # append and its history line, that rebuild would drop the node
        # from this process's index while its line still reached disk.
        with self.store._head_file_lock(session_log):
            if node.id in idx.nodes_by_id:
                return
            from .session_store import _check_append_invariant
            _check_append_invariant(self.session_id, idx, node, predecessor, caller)
            orig_seq = node.seq
            if node.seq < 0:
                with idx._lock:
                    candidate = idx.next_seq
                    while candidate in idx._taken_seqs:
                        candidate += 1
                    node.seq = candidate
            try:
                self.store.spill_large_node(self.session_id, node)
                session_log.write_history(node.seq, node.role, node.id, node.to_dict())
            except BaseException:
                node.seq = orig_seq
                raise
            seq = idx.append(node, predecessor=predecessor, caller=caller)
            activity_at = _time.time()
            # A background append must not write its stale page selection
            # back over a concurrent checkout. Merge only this append's
            # metadata while holding the same durable lock used by
            # branch/settings changes.
            durable = session_log.read_meta()
            if not caller and self.advance_head and not meta.get("structural"):
                from .branch_config import advance_branch
                advance_branch(durable, self.session_id, node.id, idx.nodes_by_id)
            elif not caller and not meta.get("structural"):
                from .branch_config import carry_branch
                carry_branch(durable, predecessor, node.id)
            durable["updated_at"] = activity_at
            with idx._persist_lock:
                with idx._lock:
                    idx.meta = durable
                    idx.head_id = durable.get("head_id")
                session_log.write_meta(durable)
        # Registry too — same as SessionStore.append_message: updated_at
        # is the sidebar's recency-sort key. The webui dispatcher appends
        # through THIS shim, so skipping the registry here left every web
        # chat row without a timestamp and the sidebar order collapsed to
        # insertion order after a refresh (new sessions sank to the bottom).
        fields: dict = {"updated_at": activity_at}
        if node.role == "user" and node.output:
            fields["preview"] = message_preview(str(node.output))
        self.store._update_index_entry(self.session_id, **fields)
        self.store._schedule_index_flush()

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
