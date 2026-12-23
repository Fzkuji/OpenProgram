"""SessionStore service operations."""
from __future__ import annotations

from collections import OrderedDict
from typing import TYPE_CHECKING
from weakref import WeakKeyDictionary

from . import shared
from .index import IndexOperations
from .storage import StorageOperations
from .sessions import SessionsOperations
from .messages import MessagesOperations
from .branches import BranchesOperations
from .facts import FactsOperations, commit_names
from .node_deletion import NodeDeletionOperations

if TYPE_CHECKING:
    from openprogram.state.store.session.files.session_log import SessionLog
    from openprogram.state.store.session.memory_index import SessionMemoryIndex


class SessionStore(IndexOperations, StorageOperations, SessionsOperations, MessagesOperations, BranchesOperations, NodeDeletionOperations,
                   FactsOperations):
    """Conversations kept in one append-only log per session.

    One instance per process (use ``default_store()``). Methods are
    thread-safe — per-session locks live on the index.

    ``root_path`` is the directory holding the sessions. With ``read_only``
    the store changes nothing there, except that a long read may leave the
    checkpoints and the search index anyone may delete: another process owns
    the conversations. Opening one takes no lock file, a call that would
    change something raises ``ReadOnlyStoreError``, and a conversation whose
    last rewind did not finish cannot be read (``UnfinishedRewindError``)
    until the owner has replayed it.
    """

    _INDEX_FIELDS = frozenset({
        "id", "agent_id", "title", "created_at", "updated_at",
        "source", "channel", "account_id", "peer_display", "peer_id",
        "pinned", "archived", "group", "status", "unread",
        "sort_at", "sort_since", "agent_trial",
        # The outside agent the selected branch runs in (``codex``) and its
        # model; the sidebar marks those conversations.
        "harness", "model_override",
        "external_archive_sync",
        # Kept as ``origin``: the outside agent a conversation was brought in
        # from (``codex``), which the sidebar marks; the rest is sync state.
        "imported_from",
    })

    _EMPTY_SHELL_AGE = 3600       # 1 hour

    #: What a read-only store refuses: every method that changes a conversation.
    _WRITES = frozenset({
        "append_after_head", "append_message", "append_messages", "append_run_rows", "append_turn_record",
        "assign_project", "bump_branch_turns", "carry_branch_entry", "clear_session_field", "compare_and_set_head",
        "compare_and_set_session_dict", "create_session", "delete_branch_name", "delete_branch_tail", "delete_nodes",
        "delete_session", "drop_message", "ensure_branch_config", "mark_merged", "merge_node", "merge_node_metadata",
        "merge_node_metadata_batch", "move_session", "name_spawned_branch", "point_branch",
        "relocate_project_sessions", "reserve_task_branch", "restore_deleted_nodes", "set_archived", "set_branch_meta",
        "set_branch_name", "set_head", "spawn_branch", "spill_large_node", "update_branch_config",
        "update_branch_fields", "update_node", "update_session", "update_session_dict", "update_stream_progress",
        "write_state_line",
    })


    def __init__(
        self,
        root_path: shared.Optional[shared.Path] = None,
        *,
        cache_cap: shared.Optional[int] = None,
        read_only: bool = False,
    ) -> None:
        self.read_only = read_only
        self.root_path = shared.Path(root_path).expanduser() if root_path else shared._default_root()
        self._explicit_root = root_path is not None
        self._project_ids: dict[str, str] = {}
        if read_only:
            for name in self._WRITES:
                setattr(self, name, self._refusal(name))
        else:
            self.root_path.mkdir(parents=True, exist_ok=True)
        # Cache: session_id → (SessionLog, SessionMemoryIndex). Lazy,
        # LRU-ordered (OrderedDict: insertion/access order = recency), and
        # size-capped at ``_cache_cap`` — see the _DEFAULT_CACHE_CAP note.
        self._sessions: "OrderedDict[str, tuple[SessionLog, SessionMemoryIndex]]" = shared.OrderedDict()
        self._cache_cap = cache_cap if cache_cap is not None else shared._resolve_cache_cap()
        #: Which call first read each cached session in, for the Worker's
        #: memory sample (``opening_call``).
        self._opened_by: dict[str, str] = {}
        #: How far the logs were read for each index nothing changed since
        #: (``_note_read``).
        self._as_read: "WeakKeyDictionary[SessionLog, tuple]" = WeakKeyDictionary()
        #: session_id → its recorded location when it was looked for, and the
        #: folder its facts were last read from.
        self._facts_folders: dict[str, tuple] = {}
        #: One pass at a time works out facts in this process (``facts_for``).
        self._facts_refresh_lock = shared.threading.Lock()
        #: session_id → (HEAD, whether it is a call without a predecessor),
        #: for the sessions answered from their fields (``get_session``).
        self._head_on_call: "OrderedDict[str, tuple[str, bool]]" = shared.OrderedDict()
        #: When each cached session was last asked for (``release_idle``).
        self._used_at: dict[str, float] = {}
        self._lock = shared.threading.Lock()
        # Filesystem work is serialized per conversation, not across the
        # store, through the process-wide conversation lock (_session_lock).
        self._locations_write_lock = shared.threading.Lock()
        # Location index: session_id → absolute repo path, for sessions
        # that live OUTSIDE the home root (i.e. inside a bound project's
        # ``<project>/.openprogram/sessions/<id>/``). Sessions absent
        # from this index resolve to the home root, exactly as before —
        # so existing installs see zero behaviour change.
        self._locations: dict[str, str] = self._load_locations()
        # Registry: session_id → summary row, derived from the session's
        # metadata by every write of it (``_project_row``). list_sessions
        # reads only this. A row is replaced, never changed in place, so the
        # object tells whether it changed.
        self._index: dict[str, dict[str, shared.Any]] = {}
        #: The rows this process changed and the ids it removed since it last
        #: wrote the file: only those are applied to it.
        self._index_changed: set[str] = set()
        self._pruned_ids: set[str] = set()
        #: The changed rows whose preview this process wrote.
        self._index_previews: set[str] = set()
        #: session_id → (folder, size of its log) its row was made from.
        self._row_logs: dict[str, tuple[str, tuple]] = {}
        self._row_logs_recalled = False
        #: The sessions whose turn this process runs: only their rows show ``running``.
        self._running_here: set[str] = set()
        #: The created sessions the last sweep found without a row.
        self._unlisted: set[str] = set()
        #: The sessions whose row took in a change of another process that was
        #: not signalled yet: the next look at the file or sweep does it.
        self._unannounced: set[str] = set()
        #: The registry file as this process last read or wrote it.
        self._index_stamp: shared.Optional[tuple] = None
        self._index_check_due = 0.0
        self._index_reader: shared.Optional[shared.threading.Thread] = None
        self._index_timer: shared.Optional[shared.threading.Timer] = None
        self._index_flush_threads: set[shared.threading.Timer] = set()
        self._index_background_enabled = True
        self._index_lock = shared.threading.Lock()
        self._index_write_lock = shared.threading.Lock()
        self._search_index = None
        self._search_dirty: set[str] = set()
        self._search_deleted: set[str] = set()
        self._search_state_lock = shared.threading.Lock()
        #: Set by every id added to the two sets: wakes what sends them to be indexed.
        self._search_changed = shared.threading.Event()
        self._merged_commits_cache: "OrderedDict[str, tuple[tuple[int, int, int], frozenset[str]]]" = shared.OrderedDict()
        self._instance_id = f"ss_{shared.os.getpid()}_{id(self)}"
        self._pubsub_sub = None
        self._pg_registry_store = None
        if not read_only:
            self._init_ha_coordination()
        self._load_index()
        if not read_only:
            shared.atexit.register(self._flush_index)
        shared.atexit.register(self._close_search_index)

    @staticmethod
    def _refusal(name: str):
        def refuse(*_args, **_kwargs):
            raise shared.ReadOnlyStoreError(f"{name} changes a conversation; this store only reads them")
        return refuse

    def _init_ha_coordination(self) -> None:
        try:
            from openprogram.state.relational import configured_relational_dialect, open_relational_store

            if configured_relational_dialect() == "postgres":
                reg = open_relational_store("session_registry", self.root_path / "session_registry.db", dialect="postgres")
                with reg.transaction():
                    reg.execute(
                        """
                        CREATE TABLE IF NOT EXISTS session_registry (
                            session_id TEXT PRIMARY KEY,
                            entry_json TEXT NOT NULL,
                            location_path TEXT,
                            updated_at REAL NOT NULL
                        )
                        """
                    )
                self._pg_registry_store = reg
        except Exception as exc:
            shared._log.debug("session_registry postgres init skipped: %s", exc)
        try:
            from openprogram.state.backend_adapter import (
                distributed_coordination_enabled,
                get_state_backend_adapter,
            )

            if distributed_coordination_enabled():
                self._pubsub_sub = get_state_backend_adapter().subscribe("session_store:invalidate")
        except Exception as exc:
            shared._log.debug("session_store pubsub subscribe skipped: %s", exc)

    def _publish_remote_invalidation(self, session_id: str | None = None, *, kind: str = "index") -> None:
        try:
            from openprogram.state.backend_adapter import (
                distributed_coordination_enabled,
                get_state_backend_adapter,
            )

            if not distributed_coordination_enabled():
                return
            payload = shared.json.dumps(
                {"origin": self._instance_id, "session_id": session_id, "kind": kind},
                separators=(",", ":"),
            ).encode("utf-8")
            get_state_backend_adapter().publish("session_store:invalidate", payload)
        except Exception as exc:
            shared._log.debug("session_store pubsub publish skipped: %s", exc)

    def _drain_remote_invalidations(self) -> int:
        sub = getattr(self, "_pubsub_sub", None)
        if sub is None:
            return 0
        applied = 0
        need_index_reload = False
        try:
            for _ in range(64):
                msg = sub.get_message(timeout_s=0.0)
                if msg is None:
                    break
                raw = msg.data if hasattr(msg, "data") else msg
                if not isinstance(raw, (bytes, bytearray)):
                    continue
                doc = shared.json.loads(bytes(raw).decode("utf-8"))
                if not isinstance(doc, dict) or doc.get("origin") == self._instance_id:
                    continue
                sid = doc.get("session_id")
                kind = str(doc.get("kind") or "index")
                if sid:
                    with self._lock:
                        self._sessions.pop(str(sid), None)
                if kind == "locations":
                    self._locations_read = None
                elif kind == "index":
                    need_index_reload = True
                applied += 1
        except Exception as exc:
            shared._log.debug("session_store pubsub drain skipped: %s", exc)
        if need_index_reload:
            reg = getattr(self, "_pg_registry_store", None)
            if reg is not None:
                try:
                    rows = reg.fetchall("SELECT session_id, entry_json, location_path FROM session_registry")
                    rebuilt: dict[str, dict[str, shared.Any]] = {}
                    rebuilt_locs: dict[str, str] = {}
                    for r in rows:
                        sid_k = str(r["session_id"] or "")
                        if not sid_k:
                            continue
                        raw_entry = r["entry_json"]
                        parsed = shared.json.loads(str(raw_entry)) if raw_entry else None
                        if isinstance(parsed, dict):
                            rebuilt[sid_k] = parsed
                        loc = r["location_path"]
                        if isinstance(loc, str) and loc:
                            rebuilt_locs[sid_k] = loc
                    self._replace_rows(rebuilt)
                    with self._lock:
                        self._locations.clear()
                        self._locations.update(rebuilt_locs)
                    return applied
                except Exception as exc:
                    shared._log.debug("session_store pg remote reload skipped: %s", exc)
            try:
                disk = shared.json.loads(shared.read_text_with_retry(self._index_path()))
                if isinstance(disk, dict):
                    rebuilt_disk = {str(k): dict(v) for k, v in disk.items() if isinstance(v, dict)}
                    self._replace_rows(rebuilt_disk)
            except Exception as exc:
                shared._log.debug("session_store remote index reload skipped: %s", exc)
        return applied

    def _replace_rows(self, rows: dict[str, dict[str, shared.Any]]) -> None:
        """Take another node's registry, except for the rows this process has yet to write."""
        with self._index_lock:
            own = {sid: self._index[sid] for sid in self._index_changed if sid in self._index}
            for sid in self._pruned_ids:
                rows.pop(sid, None)
            for sid in [sid for sid in self._row_logs if rows.get(sid) != self._index.get(sid)]:
                self._row_logs.pop(sid)
            self._index.clear()
            self._index.update(rows)
            self._index.update(own)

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

    def get_search_index(self):
        """Return the store's persistent SQLite FTS5 search index."""
        with self._search_state_lock:
            if self._search_index is None:
                from ..reading.search_index import SessionSearchIndex, _INDEX_FILENAME

                self._search_index = SessionSearchIndex(self.root_path / _INDEX_FILENAME)
            return self._search_index

    def _close_search_index(self) -> None:
        with self._search_state_lock:
            idx = self._search_index
            self._search_index = None
        if idx is not None:
            idx.close()


    def invalidate_cache(self, session_id: str) -> None:
        """Drop the conversation from memory: the next ``_open`` reads its whole log.

        What another process appended needs no call of this: every ``_open``
        adds it to the index (``_absorb_foreign_writes``).
        """
        with self._session_lock(session_id):
            with self._lock:
                self._sessions.pop(session_id, None)
        self._mark_search_dirty(session_id)
        shared.report_foreign_change(session_id)


    @shared.contextmanager
    def passing_through(self, session_id: str):
        """Read a session without leaving it in memory.

        A pass over every session (the restart reconciliation) reads each
        one whole; kept, they are every conversation the profile has, held
        for as long as the process lives. A session that was already in
        memory stays: something else is using it. One this pass read in is
        dropped afterwards and read again, from its checkpoint, by whoever
        asks next.
        """
        with self._lock:
            held = session_id in self._sessions
            if not held:
                # Room for this one, so reading it in drops no other.
                self._cache_cap += 1
        try:
            yield
        finally:
            if not held:
                with self._lock:
                    self._cache_cap -= 1
                    self._sessions.pop(session_id, None)
                    self._opened_by.pop(session_id, None)
                    self._used_at.pop(session_id, None)

    def in_memory(self) -> set[str]:
        """The sessions held in memory now."""
        with self._lock:
            return set(self._sessions)

    def release_idle(self, idle_seconds: float) -> int:
        """Drop the sessions nobody asked for in this long from memory.

        One conversation read whole is tens of megabytes, so the count limit
        alone let a Worker hold every conversation opened since it started.
        A dropped one is read from its files again when asked for.
        """
        cutoff = shared.time.monotonic() - idle_seconds
        with self._lock:
            idle = [session_id for session_id in self._sessions
                    if self._used_at.get(session_id, 0.0) <= cutoff]
            for session_id in idle:
                self._sessions.pop(session_id, None)
                self._opened_by.pop(session_id, None)
                self._used_at.pop(session_id, None)
        return len(idle)

    def mark_merged(self, session_id: str, head_ids: list[str]) -> None:
        """Record that these head ids have been merged into another
        branch — the Branches panel hides them after this.

        The DAG nodes stay intact (a checkout still works) but the
        head no longer surfaces as a standalone branch tip.
        """
        pair = self._open(session_id)
        if pair is None:
            return
        session_log, idx = pair

        def _apply(meta: dict):
            cur = list(meta.get("merged_heads") or [])
            changed = False
            for h in head_ids:
                h = (h or "").strip()
                if h and h not in cur:
                    cur.append(h)
                    changed = True
            meta["merged_heads"] = cur
            return changed, None

        self._update_meta(session_log, idx, _apply)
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
        return set(fields.get("merged_heads") or []) | self._merged_in_commits(session_id)


    def _merged_in_commits(self, session_id: str) -> frozenset[str]:
        """The heads a merge absorbed according to the context commits.

        Auto-detects merged peers by scanning recent ContextCommits for
        multi-parent commits (= merge commits). Their non-primary parents
        resolve to head_node_ids that got consumed by the merge. This
        catches the case where ``mark_merged`` was bypassed by an
        early-return in ``process_merge_turn`` so the panel still cleans up.
        """
        return self._read_merged_in_commits(session_id)[0]


    def _read_merged_in_commits(self, session_id: str) -> tuple[frozenset[str], bool]:
        """``_merged_in_commits``, and whether every commit could be read: a file
        that could not be opened this time may tell of a merge the next time."""
        # Their names and not the folder's time, which two commits can share.
        try:
            names = commit_names(self._session_dir(session_id))
        except OSError:
            return frozenset(), False
        if not names:
            return frozenset(), True
        with self._lock:
            cached = self._merged_commits_cache.get(session_id)
            if cached is not None and cached[0] == names:
                self._merged_commits_cache.move_to_end(session_id)
                return cached[1], True
        commit_merged: set[str] = set()
        unread: list[shared.Path] = []
        try:
            from openprogram.state.store.session.context_commit.store import (
                list_commits, load_commit,
            )
            for _c in list_commits(self, session_id, limit=50, unread=unread) or []:
                pids = list(_c.commit_parents or [])
                if len(pids) > 1:
                    for _pid in pids[1:]:
                        try:
                            _peer = load_commit(self, _pid, session_id=session_id, unread=unread)
                        except Exception as e:  # noqa: BLE001 — one bad peer must not
                            # drop the rest of the merge scan.
                            shared._log.debug("merge peer %s unreadable: %s", _pid, e)
                            _peer = None
                        if _peer is not None and _peer.head_node_id:
                            commit_merged.add(_peer.head_node_id)
        except Exception as e:  # noqa: BLE001 — commit subsystem is optional here
            shared._log.debug("merge-head scan skipped for %s: %s", session_id, e)
            if isinstance(e, OSError):
                return frozenset(commit_merged), False
        if unread:
            return frozenset(commit_merged), False
        with self._lock:
            self._merged_commits_cache[session_id] = (names, frozenset(commit_merged))
            self._merged_commits_cache.move_to_end(session_id)
            while len(self._merged_commits_cache) > 256:
                self._merged_commits_cache.popitem(last=False)
        return frozenset(commit_merged), True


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
        with self._session_lock(session_id):
            pair = self._open(session_id)
            if pair is None:
                return False
            session_log, idx = pair
            old_path = session_log.path
            with self._head_file_lock(session_log):
                if session_log.path != old_path:
                    fingerprint = session_log.stat_fingerprint()
                    idx.rebuild(
                        session_log.list_history(),
                        session_log.read_meta(),
                        shared._node_conv_predecessor,
                        shared._node_caller,
                        skipped_lines=session_log.skipped_lines,
                    )
                    session_log.mark_synced(fingerprint, from_fold=True)
                    session_log.release_fold_cache()
                self._absorb_foreign_writes(session_log, idx)
                with idx._persist_lock:
                    with idx._lock:
                        if node_id not in idx.nodes_by_id:
                            return False
                        _removed = idx.nodes_by_id.pop(node_id, None)
                        idx.nodes_by_seq = [n for n in idx.nodes_by_seq if n.id != node_id]
                        if _removed is not None:
                            idx._taken_seqs.discard(_removed.seq)
                        for parent, kids in list(idx.children_by_predecessor.items()):
                            if node_id in kids:
                                kids.remove(node_id)
                                if not kids:
                                    del idx.children_by_predecessor[parent]
                        for parent, kids in list(idx.children_by_caller.items()):
                            if node_id in kids:
                                kids.remove(node_id)
                                if not kids:
                                    del idx.children_by_caller[parent]
                    session_log.delete_nodes([node_id])
                    session_log.mark_synced(session_log.stat_fingerprint())
                meta = session_log.read_meta()
                branches = dict(meta.get("branches") or {})
                if branches.pop(node_id, None) is not None:
                    meta["branches"] = branches
                    self._store_meta(session_log, idx, meta)
        self._mark_search_dirty(session_id)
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


    def latest_user_text(self, session_id: str) -> shared.Optional[str]:
        pair = self._open(session_id)
        if pair is None:
            return None
        _session_log, idx = pair
        for n in reversed(idx.all_nodes()):
            if n.is_user():
                return n.output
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
        hidden = set(idx.meta.get("rewind_hidden_nodes") or [])
        retired = set(idx.meta.get("rewind_hidden_heads") or [])
        children = idx.children_by_predecessor
        roots = [msg_id] if msg_id else [
            n.id for n in idx.all_nodes()
            if not shared._node_conv_predecessor(n)
        ]
        deepest_id: shared.Optional[str] = None
        deepest_depth = -1
        for root in roots:
            if root not in idx.nodes_by_id or root in hidden or root in retired:
                continue
            stack: list[tuple[str, int]] = [(root, 0)]
            while stack:
                cur, depth = stack.pop()
                kids = [child_id for child_id in children.get(cur, [])
                        if child_id not in hidden and not (idx.nodes_by_id[child_id].metadata or {}).get("structural")]
                if not kids:
                    if depth > deepest_depth and cur not in retired:
                        deepest_depth = depth
                        deepest_id = cur
                else:
                    for c in kids:
                        stack.append((c, depth + 1))
        return deepest_id

    def close(self) -> None:
        """Drain registry writes and stop this store's background timers."""
        with self._index_lock:
            self._index_background_enabled = False
            reader = self._index_reader
        if reader is not None:
            reader.join()
        self._flush_index()
        sub = getattr(self, "_pubsub_sub", None)
        if sub is not None:
            self._pubsub_sub = None
            try:
                sub.close()
            except Exception as exc:
                shared._log.debug("session_store pubsub close skipped: %s", exc)
        reg = getattr(self, "_pg_registry_store", None)
        if reg is not None:
            self._pg_registry_store = None
            try:
                reg.close()
            except Exception as exc:
                shared._log.debug("session_registry close skipped: %s", exc)
        with self._index_lock:
            # A failed atomic write leaves changed rows behind. Retain the exit
            # retry in that case instead of forgetting unsaved registry data.
            if not self._index_dirty:
                shared.atexit.unregister(self._flush_index)
