"""Per-session in-memory DAG index.

Loaded from a session's log at startup / first access; rebuilt
on demand if dropped. Holds:

  * ``nodes_by_id`` — id → Call lookup. O(1) any read by id.
  * ``nodes_by_seq`` — ordered list. ``get_messages()`` returns this.
  * ``children_by_predecessor`` — predecessor → [child_id]. For "find
    conv children of this user/assistant turn". Stable insertion
    order matches seq order so retry sibling ordering is preserved.
  * ``children_by_caller`` — caller_id → [callee_id]. For "find tool
    sub-calls of this assistant".
  * ``head_id`` — current head pointer.
  * ``meta`` — session-level dict (title, agent_id, created_at, ...).
  * ``next_seq`` — monotonic counter, hands out the next seq for
    ``append``.

The log is the truth; this object is a query cache. ``rebuild``
repopulates it from the log's fold.
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field, fields
from typing import Optional

from openprogram.state.store.session.files.session_log import (
    FoldedSession, apply_record, changed_nodes, node_sort_key, settle, with_stream_changes,
)
from openprogram.state.store.session.files.node_index import UNREAD, UnreadDict
from openprogram.state.store.session.nodes import ROLE_CODE, STORED_FIELDS, Call, is_spawn_branch_root, stored_call

#: How many changes of a streaming reply are kept apart before they are worked
#: into its trace, so a long reply nobody reads holds no long list of them.
STREAM_CHANGES_KEPT = 256


_CALL_FIELDS = tuple(item.name for item in fields(Call))


_CALL_FIELD_SET = frozenset(_CALL_FIELDS)
_WHEN_NONE = (("name", str), ("caller", str), ("role", str), ("created_at", time.time), ("metadata", dict))
_NO_VALUE = {"name": "", "input": None, "output": None, "caller": "", "predecessor": None, "role": "", "seq": -1}


def _node_of(payload: dict) -> Call:
    """The node a payload describes. Fields ``Call`` does not have are dropped;
    a value the payload has not read stays unread."""
    if not isinstance(payload, UnreadDict):
        return Call(**{name: payload[name] for name in _CALL_FIELDS if payload.get(name) is not None})
    values = payload.take_node_fields()
    if values is not None:  # Nearly every node of a cold open.
        return stored_call(values, payload.source)
    values = {**_NO_VALUE, **{name: value for name, value in payload.raw_fields().items() if name in _CALL_FIELD_SET}}
    for name in STORED_FIELDS:
        if values.get(name) is UNREAD:
            del values[name]
        elif name == "reads" and values.get(name) is None:
            values[name] = []
    for name, value in _WHEN_NONE:
        if values.get(name) is None:
            values[name] = value()
    return stored_call(values, payload.source)


def _continues_chat(node: Call) -> bool:
    """Whether the next message of the main line could follow this node."""
    metadata = node.metadata or {}
    return (node.role != ROLE_CODE and metadata.get("display") not in ("root", "runtime")
            and not str(node.name or "").startswith("context/") and not is_spawn_branch_root(metadata))


@dataclass
class SessionMemoryIndex:
    """Query index for one session. All operations are in-memory. The
    SessionLog (this index's sibling) handles disk persistence.
    """
    nodes_by_id: dict[str, Call] = field(default_factory=dict)
    nodes_by_seq: list[Call] = field(default_factory=list)
    children_by_predecessor: dict[str, list[str]] = field(default_factory=dict)
    children_by_caller: dict[str, list[str]] = field(default_factory=dict)
    head_id: Optional[str] = None
    meta: dict = field(default_factory=dict)
    next_seq: int = 0
    # What a transcript view compares: ``token`` changes when the index is
    # rebuilt, ``shape_version`` when a stored node changes in a way the view
    # keeps instead of reading fresh: an existing node is reparented, or a
    # compaction summary's metadata is patched (its rows are drawn from it).
    token: object = field(default_factory=object)
    shape_version: int = 0
    # Lines of the log could not be read, so nodes may be missing.
    has_gaps: bool = False
    # Every seq currently held by a node. Guards against handing out a
    # seq an abandoned node already owns (see ``append``); a set instead
    # of scanning nodes_by_seq keeps append O(1) on long sessions.
    _taken_seqs: set[int] = field(default_factory=set)
    # What each streaming reply added since its ``metadata.extra`` was last
    # worked out (``stream_changed``), and the ``token`` it was added under.
    _streamed: dict[str, list[dict]] = field(default_factory=dict)
    _streamed_under: object = None
    _beside_calls: Optional[tuple[list[Call], tuple[int, int], list[Call]]] = None
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _persist_lock: threading.Lock = field(default_factory=threading.Lock)

    # Mutations

    def append(self, node: Call, *, predecessor: Optional[str], caller: Optional[str]) -> int:
        """Insert a fresh node. Assigns seq if unset. Returns assigned seq.

        ``predecessor`` / ``caller`` are passed explicitly because the
        Call dataclass doesn't track the conv edge separately — it
        carries ``caller`` but the conv edge is a metadata-level
        concept (see DagSessionDB._msg_to_node mapping). Keep them as
        explicit args so the writer is the single source of truth.
        """
        with self._lock:
            if node.seq < 0:
                # Skip any seq already taken. A turn abandoned mid-stream
                # (crash / lost worker) leaves its llm node on disk holding
                # a seq while the counter can come back lower after a
                # rebuild, and the next user message would then collide
                # with it — two nodes at the same seq, one history filename
                # each, ordering undefined. Advancing past occupied seqs
                # costs nothing and makes a collision unrepresentable.
                while self.next_seq in self._taken_seqs:
                    self.next_seq += 1
                node.seq = self.next_seq
                self.next_seq += 1
            else:
                # Caller pre-assigned (e.g. rebuilding from disk).
                # Push counter past it so future appends don't collide.
                if node.seq >= self.next_seq:
                    self.next_seq = node.seq + 1
            self.nodes_by_id[node.id] = node
            self.nodes_by_seq.append(node)
            self._taken_seqs.add(node.seq)
            if predecessor:
                self.children_by_predecessor.setdefault(predecessor, []).append(node.id)
            if caller:
                self.children_by_caller.setdefault(caller, []).append(node.id)
            return node.seq

    def take_meta(self, meta: dict) -> None:
        """Hold the session's fields as they were just read from or written to the log."""
        with self._lock:
            self.meta = meta
            self.head_id = self._conversation_head(meta.get("head_id") or meta.get("last_node_id"))

    def metadata_patched(self, node: Call) -> None:
        """Count a metadata patch to a compaction summary as a change of shape."""
        if isinstance(node.metadata, dict) and node.metadata.get("covers_ids") is not None:
            with self._lock:
                self.shape_version += 1

    def stream_changed(self, node_id: str, change: dict) -> None:
        """Keep what a streaming reply added to its trace, in the form the log records.

        Its ``metadata.extra`` is one JSON text of the whole reply. Written
        again for every piece of text, a reply cost the square of its length;
        it is written when somebody reads the conversation (``settle_streams``).
        """
        if self._streamed_under is not self.token:
            # Rebuilt since: the log it was read from had those changes.
            self._streamed, self._streamed_under = {}, self.token
        changes = self._streamed.setdefault(node_id, [])
        changes.append(change)
        if len(changes) >= STREAM_CHANGES_KEPT:
            self.settle_streams()

    def settle_streams(self) -> None:
        """Work what was kept apart into each reply's ``metadata.extra``.
        Needs the conversation's lock, as every change of the index does."""
        while self._streamed and self._streamed_under is self.token:
            node_id, changes = self._streamed.popitem()
            node = self.nodes_by_id.get(node_id)
            if node is not None:
                metadata = node.metadata if isinstance(node.metadata, dict) else {}
                node.metadata = {**metadata, "extra": with_stream_changes(metadata.get("extra"), changes)}

    def apply_records(self, records: list[dict], get_predecessor, get_caller) -> Optional[list[Call]]:
        """Work lines another process wrote into the index, as folding the whole log would.

        They come in time order and are newer than what their messages hold
        (``SessionLog.read_added``). Returns the new messages. None, and
        nothing is changed, when they change more than an index can take
        after the fact: a message moves, or a new one belongs between two
        others. ``rebuild`` then does it.
        """
        if self.has_gaps:
            return None  # What follows a message whose line was lost is worked out from all of them.
        self.settle_streams()
        state = FoldedSession()
        for record in records:
            for node_id in changed_nodes(record.get("type"), record.get("data") or {}):
                known = self.nodes_by_id.get(node_id)
                if known is not None and node_id not in state.nodes:
                    state.nodes[node_id] = known.to_dict()
        before = dict(state.nodes)
        for record in records:
            if record.get("type") != "meta.patch":
                apply_record(state, record)
        settle(state)
        added = sorted((payload for node_id, payload in state.nodes.items() if node_id not in before),
                       key=node_sort_key)
        if added and self.nodes_by_seq and (
                node_sort_key(added[0]) <= node_sort_key(self.nodes_by_seq[-1].to_dict())):
            return None
        changed: dict[str, Call] = {}
        for node_id, payload in state.nodes.items():
            old = before.get(node_id)
            if old is payload:
                continue
            if old is not None and any(read(old) != read(payload) for read in (
                    get_predecessor, get_caller, node_sort_key)):
                return None
            try:
                changed[node_id] = Call(**{name: payload[name] for name in _CALL_FIELDS
                                           if payload.get(name) is not None})
            except TypeError:
                return None
        for node_id in before.keys() & changed.keys():
            node, new = self.nodes_by_id[node_id], changed[node_id]
            described = node.metadata != new.metadata
            for name in _CALL_FIELDS:
                setattr(node, name, getattr(new, name))
            if described:
                self.metadata_patched(node)
        fresh = [changed[payload["id"]] for payload in added]
        for node, payload in zip(fresh, added):
            self.append(node, predecessor=get_predecessor(payload), caller=get_caller(payload))
        return fresh

    def reindex_edges(
        self,
        node_id: str,
        *,
        old_predecessor: Optional[str],
        old_caller: Optional[str],
    ) -> None:
        """Synchronize forward indexes after an existing node is reparented."""
        with self._lock:
            node = self.nodes_by_id.get(node_id)
            if node is None:
                return

            def _move(index, old: Optional[str], new: Optional[str]) -> None:
                if old == new:
                    return
                self.shape_version += 1
                if old:
                    siblings = index.get(old, [])
                    if node_id in siblings:
                        siblings.remove(node_id)
                    if not siblings:
                        index.pop(old, None)
                if new:
                    children = index.setdefault(new, [])
                    if node_id not in children:
                        children.append(node_id)

            _move(
                self.children_by_predecessor,
                old_predecessor,
                node.predecessor or None,
            )
            _move(self.children_by_caller, old_caller, node.caller or None)

    # Queries

    def get(self, node_id: str) -> Optional[Call]:
        return self.nodes_by_id.get(node_id)

    def get_branch(self, head_id: Optional[str], get_edge) -> list[Call]:
        """Walk back from ``head_id`` via the conv edge, return root→head.

        ``get_edge(call) -> Optional[str]`` resolves the parent for a
        given Call. The store passes a closure that reads the right
        edge (``_node_conv_predecessor``), so this class stays
        ignorant of which field holds it and works on raw payload
        dicts as well as ``Call`` objects.
        """
        chain: list[Call] = []
        cur: Optional[str] = head_id or self.head_id
        seen: set[str] = set()
        while cur is not None and cur in self.nodes_by_id and cur not in seen:
            seen.add(cur)
            node = self.nodes_by_id[cur]
            chain.append(node)
            cur = get_edge(node)
        chain.reverse()
        return chain

    def all_nodes(self) -> list[Call]:
        """Every node, sorted by seq. O(N), N = nodes in session."""
        return list(self.nodes_by_seq)

    def beside_calls(self) -> list[Call]:
        """Every node but the calls a node made, sorted by seq: a tenth of a long
        conversation. Kept until a node is added, removed, moved or read again."""
        with self._lock:
            # Removing nodes and rebuilding make a new list. Its length alone would
            # not tell a node that was removed from the one added after it.
            nodes, state, held = self.nodes_by_seq, (len(self.nodes_by_seq), self.shape_version), self._beside_calls
            if held is None or held[0] is not nodes or held[1] != state:
                held = self._beside_calls = (nodes, state, [
                    node for node in nodes
                    if node.role != ROLE_CODE or (node.caller or "ROOT") == "ROOT"])
            return held[2]

    def descendants(self, root_id: str, *, follow_caller: bool = False) -> list[Call]:
        """BFS from ``root_id`` via ``children_by_predecessor`` (and
        optionally ``children_by_caller``). Used by
        ``DagSessionDB.get_descendants`` and ``delete_branch_tail``.
        """
        out: list[Call] = []
        stack = [root_id]
        seen: set[str] = set()
        while stack:
            cur = stack.pop(0)
            if cur in seen:
                continue
            seen.add(cur)
            for cid in self.children_by_predecessor.get(cur, []):
                if cid in self.nodes_by_id:
                    out.append(self.nodes_by_id[cid])
                    stack.append(cid)
            if follow_caller:
                for cid in self.children_by_caller.get(cur, []):
                    if cid in self.nodes_by_id:
                        out.append(self.nodes_by_id[cid])
                        stack.append(cid)
        return out

    # Rebuild

    def rebuild(
        self,
        payloads: list[dict],
        meta: dict,
        get_predecessor,
        get_caller,
        *,
        skipped_lines: int = 0,
    ) -> None:
        """Repopulate from node payloads in seq order.

        ``get_predecessor(node) -> Optional[str]`` and
        ``get_caller(node) -> Optional[str]`` give a node's edge ids.
        They live outside this class because the field layout (``predecessor`` vs
        ``caller``) belongs to the message-dict adapter, not the
        index.

        With ``skipped_lines`` (damaged log lines) a node's predecessor can
        be lost. Such a node continues from the nearest earlier node of the
        main line and carries ``metadata.unreadable_before``: a branch walk
        would otherwise end there and drop all that came before it.
        """
        fresh = SessionMemoryIndex(has_gaps=skipped_lines > 0)
        present = {payload.get("id") for payload in payloads} if fresh.has_gaps else set()
        main_line: Optional[str] = None
        off_main_line: set[str] = set()  # sub-calls and agent branches
        by_id, in_order, taken = fresh.nodes_by_id, fresh.nodes_by_seq, fresh._taken_seqs
        by_predecessor, by_caller = fresh.children_by_predecessor, fresh.children_by_caller
        for payload in payloads:
            try:
                node = _node_of(payload)
            except TypeError:
                continue
            predecessor, caller = get_predecessor(node), get_caller(node)
            if fresh.has_gaps:
                if predecessor and predecessor != "ROOT" and predecessor not in present and main_line:
                    predecessor = node.predecessor = main_line
                    node.metadata = {**(node.metadata or {}), "unreadable_before": True}
                if ((caller or "ROOT") != "ROOT" or predecessor in off_main_line
                        or is_spawn_branch_root(node.metadata)):
                    off_main_line.add(node.id)
                elif _continues_chat(node):
                    main_line = node.id
            # ``append`` without its lock and its search for a free seq: nobody
            # else has this index yet, and each node of a long conversation
            # comes through here.
            if node.seq < 0:
                fresh.append(node, predecessor=predecessor, caller=caller)
                continue
            by_id[node.id] = node
            in_order.append(node)
            if predecessor:
                by_predecessor.setdefault(predecessor, []).append(node.id)
            if caller:
                by_caller.setdefault(caller, []).append(node.id)
            taken.add(node.seq)
            if node.seq >= fresh.next_seq:
                fresh.next_seq = node.seq + 1
        fresh.take_meta(dict(meta or {}))
        # A lock-free reader sees the old index or the new one, never a
        # part-filled one.
        with self._lock:
            self.nodes_by_id = fresh.nodes_by_id
            self.nodes_by_seq = fresh.nodes_by_seq
            self.children_by_predecessor = fresh.children_by_predecessor
            self.children_by_caller = fresh.children_by_caller
            self.meta = fresh.meta
            self.head_id = fresh.head_id
            self.next_seq = fresh.next_seq
            self._taken_seqs = fresh._taken_seqs
            self.has_gaps = fresh.has_gaps
            self.token = object()

    def _conversation_head(self, head_id: Optional[str]) -> Optional[str]:
        """HEAD as the conversation knows it.

        A call hangs off its reply by ``caller`` with no predecessor, and
        appends never move HEAD onto one — but sessions written before
        that guard can carry such a HEAD. Walking the conv edge from it
        finds a one-node branch: the next request would carry no history
        and the chat would load empty. So a stored HEAD on a call resolves
        to the reply that made it.

        A HEAD whose own line was damaged resolves to the newest node of the
        conversation; the chat would load empty otherwise.
        """
        cur = head_id
        if self.has_gaps and cur and cur not in self.nodes_by_id:
            return next((node.id for node in reversed(self.nodes_by_seq)
                         if (node.caller or "ROOT") == "ROOT" and _continues_chat(node)), cur)
        for _ in range(10000):
            node = self.nodes_by_id.get(cur) if cur else None
            if (node is None or node.role != ROLE_CODE or node.predecessor
                    or not node.caller or node.caller not in self.nodes_by_id):
                return cur
            cur = node.caller
        return cur
