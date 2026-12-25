"""SessionStore service operations."""
from __future__ import annotations

import os

from openprogram.state.store.catalog.search import Search, open_search
from openprogram.state.store.record import Deleted

from ..conversation import Conversation
from ..nodes import Graph
from ..operations import RUNNING
from ..stored_graph import StoredGraph
from . import shared
from .index import IndexOperations
from .storage import StorageOperations
from .sessions import SessionsOperations
from .messages import MessagesOperations
from .branches import BranchesOperations
from .facts import FactsOperations
from .node_deletion import NodeDeletionOperations, note_deletion


class SessionStore(IndexOperations, StorageOperations, SessionsOperations, MessagesOperations, BranchesOperations, NodeDeletionOperations,
                   FactsOperations):
    """Conversations, each in a record of its own.

    One instance per process (use ``default_store()``). Methods are
    thread-safe, and nothing of a conversation stays in memory after a call.

    ``root_path`` is ``<state>/projects`` or, for a store of its own, any
    folder; ``conversations_path`` is where its records are. With
    ``read_only`` the store changes no conversation, only the catalog, the
    search index and the facts anyone may delete: another process owns the
    conversations. It waits for no writer, a call that would change
    something raises ``ReadOnlyStoreError``, and a conversation whose last
    rewind did not finish cannot be read (``UnfinishedRewindError``) until
    the owner has replayed it.
    """

    #: What a read-only store refuses: every method that changes a conversation.
    _WRITES = frozenset({
        "append_after_head", "append_message", "append_messages", "append_on_new_branch",
        "assign_project", "bump_branch_turns", "carry_branch_entry", "clear_session_field", "compare_and_set_head",
        "compare_and_set_session_dict", "create_session", "delete_branch_name", "delete_branch_tail", "delete_nodes",
        "delete_session", "drop_message", "ensure_branch_config", "mark_merged", "merge_node", "merge_node_metadata",
        "merge_node_metadata_batch", "move_session", "name_spawned_branch", "note_copy", "point_branch",
        "reserve_task_branch", "restore_deleted_nodes", "set_archived", "set_branch_meta",
        "set_branch_name", "set_head", "spawn_branch", "spill_large_node", "update_branch_config",
        "update_branch_fields", "update_node", "update_session", "update_session_dict", "update_stream_progress",
        "write_state_line", "write_turn", "change_state_line", "change_operations", "writing_run_rows",
    })


    def __init__(self, root_path: shared.Optional[shared.Path] = None, *, read_only: bool = False) -> None:
        self.read_only = read_only
        self.root_path = shared.Path(root_path).expanduser() if root_path else shared._default_root()
        self._explicit_root = root_path is not None
        if read_only:
            for name in self._WRITES:
                setattr(self, name, self._refusal(name))
        else:
            self.root_path.mkdir(parents=True, exist_ok=True)
        self._lock = shared.threading.Lock()
        #: One pass at a time works out facts in this process (``facts_for``).
        self._facts_refresh_lock = shared.threading.Lock()
        #: Whether the catalog was found or made whole, and whether it is told of this process's writes.
        self._catalog_whole = False
        self._catalog_lock = shared.threading.Lock()
        self._attached = False
        self._index_lock = shared.threading.Lock()
        #: The sessions whose turn this process runs: only their rows show ``running``.
        self._running_here: set[str] = set()
        self._leftovers_swept = False
        #: The rows as this process left them since it last looked for those of others, the conversations
        #: another process was seen to write, and how far it looked.
        self._own_rows: dict[str, shared.Any] = {}
        self._foreign_rows: set[str] = set()
        self._rows_seen: shared.Optional[int] = None
        self._search_dirty: set[str] = set()
        self._search_deleted: set[str] = set()
        self._search_state_lock = shared.threading.Lock()
        #: Set by every id added to the two sets: wakes what sends them to be indexed.
        self._search_changed = shared.threading.Event()

    @staticmethod
    def _refusal(name: str):
        def refuse(*_args, **_kwargs):
            raise shared.ReadOnlyStoreError(f"{name} changes a conversation; this store only reads them")
        return refuse

    def _mark_search_dirty(self, session_id: str) -> None:
        if not session_id:
            return
        with self._search_state_lock:
            self._search_deleted.discard(session_id)
            self._search_dirty.add(session_id)
        self._search_changed.set()

    def _mark_search_deleted(self, session_id: str) -> None:
        if not session_id:
            return
        with self._search_state_lock:
            self._search_dirty.discard(session_id)
            self._search_deleted.add(session_id)
        self._search_changed.set()

    def _drain_search_queues(self) -> tuple[list[str], list[str]]:
        """The changed and the deleted conversations since the last call."""
        with self._search_state_lock:
            dirty, deleted = list(self._search_dirty), list(self._search_deleted)
            self._search_dirty.clear()
            self._search_deleted.clear()
            return dirty, deleted

    def get_search_index(self) -> Search:
        """The search index beside the conversations of this store."""
        return open_search(self.conversations_path)


    def mark_merged(self, session_id: str, head_ids: list[str], *, reply_id: shared.Optional[str] = None,
                    merged_from: shared.Optional[list[dict]] = None) -> None:
        """Record that the branches ending at ``head_ids`` have been merged into
        another branch — the Branches panel hides them after this.

        The DAG nodes stay intact (a checkout still works) but the
        head no longer surfaces as a standalone branch tip. A merge of
        several branches into one reply (``reply_id``) also writes on that
        reply, in the same write, the ends it was made from (``merged_from``).
        """
        def _apply(meta: dict):
            cur = list(meta.get("merged_heads") or [])
            new = [h for h in dict.fromkeys((h or "").strip() for h in head_ids) if h and h not in cur]
            meta["merged_heads"] = cur + new
            return bool(new), None

        with self._opened_for_write(session_id) as pair:
            if pair is None:
                return
            if reply_id and merged_from:
                self._update_node(session_id, reply_id, {"metadata": {"merged_from": merged_from}})
            self._update_meta(*pair, _apply)
        self._mark_search_dirty(session_id)


    def merged_heads(self, session_id: str) -> set[str]:
        """Head ids a merge absorbed into another branch.

        ``list_branches`` hides these (their content is reachable from
        the surviving branch), and addressing uses the same set to keep
        a merged head resolving to ITSELF instead of snapping onto
        whichever live branch swallowed it.
        """
        fields = self._session_fields(session_id)
        if fields is None:
            return set()
        return set(fields.get("merged_heads") or [])


    def held_operations(self, session_id: str) -> dict[str, dict[str, shared.Any]]:
        """The foreground operations begun and not forgotten (``session.operations``), by id. Reads no message."""
        pair = self._open(session_id)
        return {} if pair is None else self._held(pair[0])


    def change_operations(self, session_id: str, change: shared.Callable[[shared.Any, dict], None]) -> None:
        """Let ``change(write, held)`` add or forget operations, in one write.

        They matter only while this machine runs: every process sees them, and no disk is waited for.
        """
        pair = self._open(session_id)
        if pair is None:
            return
        try:
            with pair[0].writing(durable=False) as w:
                change(w, self._held(pair[0]))
        except Deleted:
            pass    # nothing holds a conversation that is gone


    @staticmethod
    def _held(conversation: Conversation) -> dict[str, dict[str, shared.Any]]:
        try:
            return {key.removeprefix(RUNNING): {"op_id": key.removeprefix(RUNNING), "kind": op["kind"], **op["facts"]}
                    for key, op in conversation.items("op", RUNNING).items()}
        except (Deleted, FileNotFoundError):
            return {}


    def list_archived_branches(self, session_id: str) -> list[dict[str, shared.Any]]:
        """Every archived branch of the session, most recently touched
        first, in the same row shape as ``list_branches``.

        Archiving and merging are orthogonal: a merge absorbs a branch
        into another one and drops it from the live tip list, archiving
        records that the agent on it is finished. This view reads the
        ``archived`` flag straight off the branch entries, so a branch
        that was both merged and archived is still listed. The messages
        are read only when a branch is archived, to leave out a tip that
        is gone.
        """
        if not any(entry.get("archived") for entry in self.branch_entries(session_id).values()):
            return []
        pair = self._open(session_id)
        if pair is None:
            return []
        _session_log, idx = pair
        rows: list[dict[str, shared.Any]] = []
        # Snapshot: a concurrent turn can add a branch entry mid-scan.
        for head, entry in list((idx.meta.get("branches") or {}).items()):
            if not isinstance(entry, dict) or not entry.get("archived"):
                continue
            if head not in idx.nodes_by_id:
                continue
            rows.append({
                "head_msg_id": head,
                "name": entry.get("name"),
                "created_at": entry.get("created_at"),
                "updated_at": entry.get("updated_at"),
                "archived": True,
            })
        rows.sort(key=lambda r: r.get("updated_at") or 0, reverse=True)
        return rows


    def drop_message(self, session_id: str, node_id: str) -> bool:
        """Remove a single node by id — no descendant walk.

        Used to retire attach-pointer rows that have been consumed by
        a merge: the pointer is a side-channel reference, not part of
        the conv chain, so dropping it doesn't orphan anything.
        """
        if not node_id:
            return False
        with self._opened_for_write(session_id) as pair:
            if pair is None or node_id not in pair[1].nodes_by_id:
                return False
            session_log, idx = pair
            session_log.delete_nodes([node_id])
            with session_log.writing() as w:
                note_deletion(w, [node_id])
            meta = session_log.read_meta()
            branches = dict(meta.get("branches") or {})
            if branches.pop(node_id, None) is not None:
                meta["branches"] = branches
                self._store_meta(session_log, idx, meta)
        return True


    def get_branch_token_stats(
        self,
        session_id: str,
        head_msg_id: shared.Optional[str] = None,
        *,
        head_id: shared.Optional[str] = None,
        model: shared.Any = None,
    ) -> dict[str, shared.Any]:
        head = head_id or head_msg_id
        chain = self.get_branch(session_id, head) if head else self.get_messages(session_id)
        model_id = getattr(model, "id", None) or (model if isinstance(model, str) else None)

        input_total = output_total = cache_read_total = cache_write_total = 0
        messages_counted = 0
        last_input_tokens = 0
        last_model = None
        for m in chain:
            if m.get("role") != "assistant":
                continue
            if model_id is not None and m.get("token_model") != model_id:
                continue
            i = int(m.get("input_tokens") or 0)
            o = int(m.get("output_tokens") or 0)
            input_total += i
            output_total += o
            cache_read_total += int(m.get("cache_read_tokens") or 0)
            cache_write_total += int(m.get("cache_write_tokens") or 0)
            messages_counted += 1
            if i:
                last_input_tokens = i
            if m.get("token_model"):
                last_model = m["token_model"]
        current_tokens = last_input_tokens + output_total // max(messages_counted, 1)
        # input_tokens excludes the cached and the newly cached tokens, so
        # the prompt is all three.
        denom = input_total + cache_read_total + cache_write_total
        cache_hit_rate = (cache_read_total / denom) if denom else 0.0
        return {
            "input_tokens": input_total, "output_tokens": output_total,
            "cache_read_tokens": cache_read_total, "cache_write_tokens": cache_write_total,
            "cache_read_total": cache_read_total, "cache_hit_rate": cache_hit_rate,
            "messages_counted": messages_counted, "current_tokens": current_tokens,
            "context_window": 0, "pct_used": 0.0,
            "model": last_model or model_id,
        }


    def get_nodes(self, session_id: str) -> list[shared.Call]:
        """Raw Call objects for a session, sorted by seq.

        Lower-level than ``get_messages`` (which returns msg-dict shape)
        — used by code that builds a Graph view (e.g. exec-DAG tree).
        """
        pair = self._open(session_id)
        if pair is None:
            return []
        _session_log, idx = pair
        return idx.all_nodes()


    def graph(self, session_id: str) -> Graph:
        """The conversation's nodes as a graph that reads what it is asked for:
        one node, what a node called, the chain a request reads, the nodes at work."""
        pair = self._open(session_id)
        return Graph() if pair is None else StoredGraph(pair[1])


    def latest_user_text(self, session_id: str) -> shared.Optional[str]:
        pair = self._open(session_id)
        if pair is None:
            return None
        _session_log, idx = pair
        for node in idx.newest("n.role='user'"):
            return node.output
        return None


    def sessions_with_binding(self, channel: str, account_id: shared.Optional[str]) -> list[str]:
        out: list[str] = []
        # Registry rows carry channel / account_id as top-level fields.
        for sess in self.list_sessions(limit=10**9, include_archived=True):
            if sess.get("channel") != channel:
                continue
            if account_id is not None and sess.get("account_id") != account_id:
                continue
            out.append(sess["id"])
        return out


    def search_messages(
        self,
        query: str,
        *,
        session_id: shared.Optional[str] = None,
        agent_id: shared.Optional[str] = None,
        session_ids: shared.Any = None,
        include_archived: bool = True,
        limit: int = 50,
        offset: int = 0,
        cancelled: shared.Optional[shared.Callable[[], bool]] = None,
        refresh: bool = True,
    ) -> list[dict[str, shared.Any]]:
        """Messages that contain ``query``, newest first (``reading/search.py``). ``refresh``
        false searches the index as another process keeps it."""
        from ..reading.search import search_messages as _do_search
        return _do_search(
            self, query,
            session_id=session_id, agent_id=agent_id, session_ids=session_ids,
            include_archived=include_archived, limit=limit, offset=offset,
            cancelled=cancelled, refresh=refresh,
        )


    def unindexed_count(
        self,
        *,
        agent_id: shared.Optional[str] = None,
        session_ids: shared.Any = None,
        include_archived: bool = True,
    ) -> int:
        """How many of these conversations a search cannot find messages of yet."""
        from ..reading.search import unindexed_count as _count
        return _count(self, agent_id=agent_id, session_ids=session_ids, include_archived=include_archived)


    def search_sessions(
        self,
        query: str,
        *,
        agent_id: shared.Optional[str] = None,
        session_ids: shared.Any = None,
        include_archived: bool = True,
        cancelled: shared.Optional[shared.Callable[[], bool]] = None,
    ) -> list[dict[str, shared.Any]]:
        """The best matching message of every matching session (``reading/search.py``)."""
        from ..reading.search import search_sessions as _do_search
        return _do_search(
            self, query,
            agent_id=agent_id, session_ids=session_ids, include_archived=include_archived,
            cancelled=cancelled,
        )


    def get_descendants(self, session_id: str, msg_id: str) -> list[dict[str, shared.Any]]:
        pair = self._open(session_id)
        if pair is None:
            return []
        _session_log, idx = pair
        if msg_id not in idx.nodes_by_id:
            return []
        # Descendants follow caller only (sub-calls of this node, not
        # retry siblings). ``idx.descendants`` also crawls predecessor
        # edges, so the caller-only walk is inline.
        result: list[shared.Call] = []
        stack = list(idx.children_by_caller.get(msg_id, []))
        seen: set[str] = set()
        while stack:
            cur = stack.pop()
            if cur in seen:
                continue
            seen.add(cur)
            node = idx.nodes_by_id.get(cur)
            if node:
                result.append(node)
                stack.extend(idx.children_by_caller.get(cur, []))
        return [shared._node_to_msg(n, session_id) for n in result]


    def get_deepest_leaf(self, session_id: str, msg_id: shared.Optional[str] = None) -> shared.Optional[str]:
        pair = self._open(session_id)
        if pair is None:
            return None
        _session_log, idx = pair
        # Old semantics: longest message-tree chain via the predecessor field.
        hidden = idx.hidden
        children = idx.children_by_predecessor
        roots = [msg_id] if msg_id else [
            n.id for n in idx.all_nodes()
            if not shared._node_conv_predecessor(n)
        ]
        deepest_id: shared.Optional[str] = None
        deepest_depth = -1
        for root in roots:
            if root not in idx.nodes_by_id or root in hidden:
                continue
            stack: list[tuple[str, int]] = [(root, 0)]
            while stack:
                cur, depth = stack.pop()
                kids = [child_id for child_id in children.get(cur, [])
                        if child_id not in hidden and not (idx.nodes_by_id[child_id].metadata or {}).get("structural")]
                if not kids:
                    if depth > deepest_depth:
                        deepest_depth = depth
                        deepest_id = cur
                else:
                    for c in kids:
                        stack.append((c, depth + 1))
        return deepest_id

    def close(self) -> None:
        """For who made a store of its own. Files stay open for a moment after their use (``Record``), and
        Windows removes no folder that holds one, so there they are closed now."""
        if os.name == "nt":
            from openprogram.state.store.record.database import close_below
            close_below(self.root_path)
