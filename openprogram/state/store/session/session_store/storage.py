"""SessionStore storage operations."""
from __future__ import annotations
from . import shared


def is_session_id(session_id: shared.Any) -> bool:
    """Whether this names a session's folder and nothing outside the store."""
    return (
        isinstance(session_id, str)
        and bool(session_id)
        and session_id != "."
        and ".." not in session_id
        and not any(mark in session_id for mark in ("/", "\\", "\x00"))
        and shared.names_a_folder(session_id)
    )


class StorageOperations:
    @shared.contextmanager
    def reading_cached_index(self):
        """Reads in this block skip the foreign-write check, so they cost no rebuild."""
        token = shared._READING_CACHED_INDEX.set(True)
        try:
            yield
        finally:
            shared._READING_CACHED_INDEX.reset(token)


    def _session_lock(self, session_id: str):
        """This process's lock for the conversation (see ``session_lock``).

        The same lock the conversation's flock takes first, so a thread
        holding the flock always holds this one too, and the two are
        always taken in one order.
        """
        return shared.conversation_lock(
            session_id, self.root_path if self._explicit_root else None,
        )


    @shared.contextmanager
    def _rewind_recovery_scope(self, session_id: str):
        active = shared._REWIND_RECOVERY_SESSIONS.get()
        key = (self, session_id)
        token = shared._REWIND_RECOVERY_SESSIONS.set(active | {key})
        try:
            yield
        finally:
            shared._REWIND_RECOVERY_SESSIONS.reset(token)


    def _recover_session_rewinds_before_exposure(self, session_id: str) -> None:
        """Replay this session's pending rewind journal before returning it.

        The per-session lock held by ``_open`` serializes this with
        writers; the recovery scope suppresses only the recursive opens
        needed by its existing HEAD/CAS callbacks.
        """
        if (self, session_id) in shared._REWIND_RECOVERY_SESSIONS.get():
            return
        if self.read_only:
            from openprogram.state.store.snapshot.checkpoint import CheckpointStore

            if CheckpointStore(self._session_dir(session_id)).has_unfinished_rewind():
                raise shared.UnfinishedRewindError(
                    f"a rewind of session {session_id} did not finish, and a read-only store cannot finish it")
            return
        from .. import rewind_recovery

        rewind_recovery.recover_session_rewinds(session_id, store=self)


    def _session_dir(self, session_id: str) -> shared.Path:
        """Current readable or create placement for ``session_id``.

        A turn asks for it many times a step and for every piece of a
        streamed reply, so the answer is kept with what decided it: the
        location index and the project registry as the files are now, and this
        store's own notes. That the conversation was not deleted and that its
        folder holds a log is looked at every time. Only an answer that is the
        first place looked in is kept: nothing can come to be found before it.
        """
        sources = self._placement_sources()
        placed: dict[str, tuple[tuple, shared.Path]] = self.__dict__.setdefault("_placed", {})
        with self._lock:
            held = placed.get(session_id)
            decided_by = (sources, self._locations.get(session_id), self._project_ids.get(session_id))
        if (held is not None and sources is not None and held[0] == decided_by
                and not shared.is_deleted(self.root_path, session_id)
                and shared.session_looks_present(held[1])):
            return held[1]
        found = self._find_session_dir(session_id)
        with self._lock:
            recorded = self._locations.get(session_id)
            project_id = self._project_ids.get(session_id)
        keep = sources is not None and found == self._first_place(session_id, recorded, project_id)
        with self._lock:
            placed.pop(session_id, None)
            if keep:
                if len(placed) >= shared.PLACED_LIMIT:
                    placed.clear()
                placed[session_id] = ((sources, recorded, project_id), found)
        return found


    def _placement_sources(self) -> shared.Optional[tuple]:
        """The files that decide where conversations live, as they are now; None when that cannot be told."""
        if hasattr(self, "_drain_remote_invalidations"):
            self._drain_remote_invalidations()
        from openprogram.host._platform.filesystem import filesystem_path
        try:
            info = shared.os.stat(filesystem_path(self._locations_path()))
            locations = (info.st_ino, info.st_mtime_ns, info.st_size)
        except FileNotFoundError:
            locations = None
        except OSError:
            return None
        if self._explicit_root:
            return (locations,)
        from openprogram.state.store.project import project_store
        registry = project_store.published_identity()
        return None if registry is None else (locations, registry)


    def _first_place(
        self, session_id: str, recorded: shared.Optional[str], project_id: shared.Optional[str],
    ) -> shared.Optional[shared.Path]:
        """The place ``_find_session_dir`` looks in before any other; None when it cannot be told."""
        if recorded:
            return shared.Path(recorded)
        if not self._explicit_root:
            from openprogram.state.store.project import project_store
            try:
                project = project_store.project_for_session(session_id)
            except Exception:  # noqa: BLE001 - the answer is not kept then
                return None
            project_id = None if project is None or project.is_default else project.id
        return shared.target_dir_for_project(
            self.root_path, session_id, project_id=project_id, is_default=not project_id)


    def _find_session_dir(self, session_id: str) -> shared.Path:
        """Look for the placement in the location index, the project's folder and the older layouts.

        Prefers application-owned nested/default layouts. Stale workdir
        caches are not rewritten into a replacement folder. Deleted
        sessions are not resurrected.
        """
        locations = self._load_locations()
        with self._lock:
            for key, value in locations.items():
                self._locations[key] = value
            loc_map = dict(self._locations)
        if self._explicit_root:
            recorded = loc_map.get(session_id)
            project_id = self._project_ids.get(session_id)
            recorded_path = shared.Path(recorded) if recorded else None
            # A durable recorded path wins while it is still readable. If it
            # is stale, search application-owned nested storage before
            # returning the stale migration candidate.
            existing_locations = (
                {session_id: str(recorded_path)}
                if recorded_path is not None and recorded_path.is_dir()
                else {}
            )
            existing = shared.resolve_existing_dir(
                self.root_path, session_id, locations=existing_locations,
                project_id=project_id, is_default=not bool(project_id),
            )
            if existing is not None:
                return existing
            if project_id:
                return shared.nested_session_dir(self.root_path, project_id, session_id)
            # A fresh store can rebuild placement from the nested directory
            # even if locations.json and the summary index are unavailable.
            if self.root_path.is_dir():
                for project_dir in self.root_path.iterdir():
                    if project_dir.name.startswith(".") or not project_dir.is_dir():
                        continue
                    candidate = shared.nested_session_dir(
                        self.root_path, project_dir.name, session_id)
                    if candidate.is_dir() and shared.session_looks_present(candidate):
                        self._project_ids[session_id] = project_dir.name
                        return candidate
            if recorded:
                return shared.Path(recorded)
            return shared.default_session_dir(self.root_path, session_id)
        proj = None
        lookup_failed = False
        try:
            from openprogram.state.store.project import project_store as _projects
            proj = _projects.project_for_session(session_id)
        except Exception:
            lookup_failed = True
            if session_id not in loc_map:
                raise shared.SessionPlacementError(
                    f"could not resolve project placement for session {session_id}"
                ) from None
            shared._log.warning(
                "project lookup failed for %s; using durable location mapping",
                session_id,
                exc_info=True,
            )
        existing = shared.resolve_existing_dir(
            self.root_path, session_id,
            locations=loc_map,
            project_id=None if proj is None else proj.id,
            is_default=True if proj is None else bool(proj.is_default),
            project_path=None if proj is None else proj.path,
        )
        if existing is not None:
            return existing
        recorded = loc_map.get(session_id)
        if recorded:
            return shared.Path(recorded)
        if lookup_failed:
            raise shared.SessionPlacementError(
                f"could not resolve project placement for session {session_id}"
            )
        return shared.target_dir_for_project(
            self.root_path, session_id,
            project_id=None if proj is None else proj.id,
            is_default=True if proj is None else bool(proj.is_default),
        )


    def _open(self, session_id: str, *, create_if_missing: bool = False,
              settled: bool = True) -> shared.Optional[tuple[shared.SessionLog, shared.SessionMemoryIndex]]:
        """Return (log, idx). Loads from disk on first access. None if
        session doesn't exist and ``create_if_missing`` is False.

        ``settled=False`` is for a caller that does not read a streaming
        reply's ``metadata.extra`` (``SessionMemoryIndex.settle_streams``)."""
        if not is_session_id(session_id):
            return None
        if create_if_missing and self.read_only:
            raise shared.ReadOnlyStoreError(f"session {session_id} was opened for writing")
        if create_if_missing and shared.is_deleted(self.root_path, session_id):
            return None
        with self._session_lock(session_id):
            # Recheck the durable tombstone after acquiring the same
            # per-session lock used by delete_session. This closes the race
            # where a stale writer passed the early check while deletion was
            # publishing its intent.
            if create_if_missing and shared.is_deleted(self.root_path, session_id):
                return None
            verified_log: shared.SessionLog | None = None
            stamp: shared.Optional[tuple] = None  # what the log files weigh, once looked at
            sdir = self._session_dir(session_id)
            if create_if_missing and not sdir.exists() and (
                    not self._explicit_root or session_id in self._project_ids):
                try:
                    from openprogram.state.store.project import project_store as _projects
                    from openprogram.state.store.project.location import bound_execution_state
                    project = (_projects.get_project(self._project_ids[session_id])
                               if self._explicit_root
                               else _projects.project_for_session(session_id))
                    if project is not None and not getattr(project, "is_default", False):
                        if bound_execution_state(project) is not None:
                            return None
                except Exception:
                    shared._log.error("project location validation failed for %s",
                               session_id, exc_info=True)
                    return None
            with self._lock:
                cached = self._sessions.get(session_id)
                if cached and cached[0].path != sdir:
                    # Another process relocated the session since it was opened.
                    self._sessions.pop(session_id)
                    cached = None
                if cached:
                    self._sessions.move_to_end(session_id)
                    self._used_at[session_id] = shared.time.monotonic()
            if not create_if_missing:
                verified_log = cached[0] if cached else shared.SessionLog(sdir)
                if shared.os.path.islink(sdir):
                    return None
                stamp = verified_log.stat_fingerprint()
                if not verified_log.exists(stamp):
                    return None
            if cached:
                session_log, idx = cached
                # Agent method runs execute in a fork()'d subprocess
                # that appends history and moves HEAD on disk directly —
                # this process's cached index can't see that, so a
                # mid-run load_session answered from stale memory (the
                # transcript kept showing the previous run until turn
                # end). Two stat calls detect the foreign write; rebuild
                # from disk when it happened. The log counts its own writes
                # as loaded, so they never trigger a rebuild.
                if (not shared._READING_CACHED_INDEX.get()
                        and self._absorb_foreign_writes(session_log, idx, stamp)):
                    shared.report_foreign_change(session_id)
                # A cached session may be the callback target of an active
                # CheckpointStore transaction (its get_head/CAS callbacks
                # re-enter SessionStore while the intent lock is held).  The
                # first public open after a process/session cache miss is the
                # restart boundary that needs lazy replay; explicit rewind
                # entry points also recover before planning or applying.
                # A read-only store looks at every open: the process that
                # writes can leave a rewind unfinished at any time.
                if self.read_only:
                    self._recover_session_rewinds_before_exposure(session_id)
                if settled:
                    idx.settle_streams()
                return cached
            if not sdir.exists() and not create_if_missing:
                return None
            session_log = verified_log or shared.SessionLog(sdir)
            session_log.find_path = lambda: self._session_dir(session_id)
            idx = shared.SessionMemoryIndex()
            if session_log.exists():
                fingerprint = session_log.stat_fingerprint()
                nodes = session_log.list_history()
                meta = session_log.read_meta()
                idx.rebuild(
                    nodes,
                    meta,
                    shared._node_conv_predecessor,
                    shared._node_caller,
                    skipped_lines=session_log.skipped_lines,
                )
                self._note_read(session_log, meta)
                session_log.mark_synced(fingerprint, from_fold=True)
                if session_log.from_old_checkpoint():
                    self._mark_search_dirty(session_id)  # ``index_refresh`` makes the node index.
                session_log.release_fold_cache()
            with self._lock:
                # New key lands at the MRU (end) of the OrderedDict.
                self._sessions[session_id] = (session_log, idx)
                self._opened_by[session_id] = shared.opening_call()
                self._used_at[session_id] = shared.time.monotonic()
                # Evict least-recently-used entries beyond the cap. The
                # just-inserted session is at the MRU end, so popitem(last=
                # False) (oldest) never evicts it as long as cap >= 1. An
                # evicted index rebuilds losslessly from the log on next access;
                # an in-flight turn keeps its own (log, idx) reference and is
                # unaffected by being dropped from this dict.
                while len(self._sessions) > self._cache_cap:
                    dropped, _ = self._sessions.popitem(last=False)
                    self._opened_by.pop(dropped, None)
                    self._used_at.pop(dropped, None)
            try:
                self._recover_session_rewinds_before_exposure(session_id)
            except BaseException:
                # Do not publish a session whose recovery did not finish.  A
                # later public open must retry recovery instead of returning
                # the partially exposed cached index.
                with self._lock:
                    if self._sessions.get(session_id) == (session_log, idx):
                        self._sessions.pop(session_id, None)
                raise
            return session_log, idx


    def _absorb_foreign_writes(self, session_log: shared.SessionLog, idx: shared.SessionMemoryIndex,
                               stamp: shared.Optional[tuple] = None) -> bool:
        """Bring the cached index up to date with writes from other processes; True when it changed.

        Only the lines they appended are read, whatever the conversation
        weighs. The whole log is read again when those lines cannot be added
        to the index (``SessionLog.read_added``, ``apply_records``).
        ``stamp``: the log's ``stat_fingerprint``, when the caller has just taken it.
        """
        with idx._persist_lock:
            if stamp is None:
                stamp = session_log.stat_fingerprint()
            if not session_log.exists(stamp) or not session_log.stale(stamp):
                return False
            changed = self._absorb_added(session_log, idx, stamp)
            if changed is not None:
                return changed
            # Rebuild IN PLACE (reset + repopulate the SAME index
            # object): callers across a multi-step operation hold
            # (log, idx) from an earlier _open, and swapping the
            # cached object would leave them with an orphan.
            # A foreign atomic write can finish during this load.
            # Keep the pre-read stamp so the next read detects it.
            fingerprint = session_log.stat_fingerprint()
            disk_meta = session_log.read_meta()
            disk_nodes = session_log.list_history()
            idx.rebuild(
                disk_nodes,
                disk_meta,
                shared._node_conv_predecessor,
                shared._node_caller,
                skipped_lines=session_log.skipped_lines,
            )
            self._note_read(session_log, disk_meta)
            session_log.mark_synced(fingerprint, from_fold=True)
            session_log.release_fold_cache()
            self._mark_search_dirty(session_log.path.name)
            return True


    def _absorb_added(self, session_log: shared.SessionLog, idx: shared.SessionMemoryIndex,
                      stamp: tuple) -> shared.Optional[bool]:
        """Add what others appended to the index: whether that changed it, or None when it cannot be done."""
        records = session_log.read_added()
        if records is None:
            return None
        if records:
            self._as_read.pop(session_log, None)
            complete = False
            try:
                added = idx.apply_records(records, shared._node_conv_predecessor, shared._node_caller)
                if added is None:
                    return None
                if added or any(record["type"] == "meta.patch" for record in records):
                    # A head set before its message was there resolves only now.
                    idx.take_meta(session_log.read_meta())
                complete = True
            finally:
                if not complete:
                    session_log.forget_indexed()
            self._mark_search_dirty(session_log.path.name)
        session_log.mark_synced(stamp)
        return bool(records)


    def _note_read(self, session_log: shared.SessionLog, meta: dict) -> None:
        """Remember how far the logs were read for the index just built from them.

        The conversation's facts are stored with these positions (``facts``).
        They describe the index only while nothing changes it, so every write
        forgets them (``_head_file_lock``). Fields read at another moment than
        the messages describe no one state of the files.
        """
        folded = session_log._folded
        if folded is None or folded[1].meta != meta:
            self._as_read.pop(session_log, None)
            return
        self._as_read[session_log] = (session_log.path, dict(session_log._fold_progress.positions))


    def read_index(self, session_id: str, reader):
        """Answer ``reader(index)`` from the cached index, or None for no session.

        The reader gets the live index: it must treat it as read-only and
        tolerate a concurrent write, because no lock is held while it runs.
        """
        pair = self._open(session_id)
        return reader(pair[1]) if pair else None


    def _conversation_write_lock(self, session_id: str, *, timeout: shared.Optional[float] = None):
        """The conversation's write lock: its process lock, then its flock."""
        return shared.session_interprocess_lock(
            session_id, timeout=timeout,
            root=self.root_path if self._explicit_root else None,
        )


    @shared.contextmanager
    def _head_file_lock(self, session_log: shared.SessionLog):
        """Serialize durable writers by session id, then re-read placement."""
        session_id = session_log.path.name
        if self.read_only:
            raise shared.ReadOnlyStoreError(f"session {session_id} was to be written")
        with self._conversation_write_lock(session_id):
            self._as_read.pop(session_log, None)
            if shared.is_deleted(self.root_path, session_id):
                raise RuntimeError(f"session deleted: {session_id}")
            current = self._session_dir(session_id)
            if current != session_log.path:
                session_log.path = current
            try:
                yield
            finally:
                # A read made before the change, under this lock.
                self._as_read.pop(session_log, None)


    @shared.contextmanager
    def _opened_for_write(self, session_id: str, *, settled: bool = True):
        """The conversation as it is inside its write lock: (log, idx), or None for no session.

        Opened once, after the lock was got: what another process wrote
        meanwhile is in the index, and the folder is where it is now.
        """
        with self._lock:
            held = session_id in self._sessions
        if not held and self._open(session_id, settled=settled) is None:
            yield None  # No lock file is made for a session nobody created.
            return
        if self.read_only:
            raise shared.ReadOnlyStoreError(f"session {session_id} was to be written")
        with self._conversation_write_lock(session_id):
            pair = self._open(session_id, settled=settled)
            if pair is None:
                yield None
                return
            if shared.is_deleted(self.root_path, session_id):
                raise RuntimeError(f"session deleted: {session_id}")
            self._as_read.pop(pair[0], None)
            try:
                yield pair
            finally:
                # A read made before the change, under this lock.
                self._as_read.pop(pair[0], None)


    def _store_meta(self, session_log: shared.SessionLog, idx: shared.SessionMemoryIndex, meta: dict,
                    **row: shared.Any) -> None:
        """Write the session's fields and give the cached index the same.

        ``meta`` is what the caller read from the log inside the session
        write lock it still holds, with its own change made on it. The
        cached copy is never written: it may have missed a write, and would
        put the old value of every field back. The registry row is made from
        the same fields (``row``: ``_project_row``).
        """
        self._note_other_change(session_log)
        with idx._persist_lock:
            session_log.write_meta(meta)
            idx.take_meta(meta)
        self._project_row(session_log, meta, **row)


    def _update_meta(self, session_log: shared.SessionLog, idx: shared.SessionMemoryIndex, mutate,
                     **row: shared.Any) -> shared.Any:
        """Read-modify-write the session's fields under the write lock.

        ``mutate(meta)`` changes the fields it owns and returns
        ``(write, value)``; nothing is written when ``write`` is false.
        """
        with self._head_file_lock(session_log):
            meta = session_log.read_meta()
            write, value = mutate(meta)
            if write:
                self._store_meta(session_log, idx, meta, **row)
            return value


    def _stored_log(self, session_id: str) -> shared.Optional[shared.SessionLog]:
        """The session's log as it lies on disk, or None when there is none.

        For what needs only the session's folder or its fields: the messages
        are not read and nothing is kept in memory.
        """
        if not is_session_id(session_id):
            return None
        session_dir = self._session_dir(session_id)
        if session_dir.is_symlink():
            return None
        session_log = shared.SessionLog(session_dir)
        return session_log if session_log.exists() else None


    def _stored_log_once_moved(self, session_id: str) -> shared.Optional[shared.SessionLog]:
        """``_stored_log``, but a folder that is being moved is waited for.

        A move renames the folder and records its new place under the
        conversation's lock; between the two the session looks missing.
        """
        session_log = self._stored_log(session_id)
        if session_log is None and is_session_id(session_id):
            with self._session_lock(session_id):
                session_log = self._stored_log(session_id)
        return session_log


    def _unopened_fields(self, session_id: str) -> shared.Optional[tuple[shared.SessionLog, dict]]:
        """The session's log and its fields, read without its messages.

        None sends the caller to ``_open``: the conversation is in memory;
        its last rewind did not finish, and opening replays the journal
        before anything is shown; or no session was found, which
        ``_open`` says under the conversation's lock, because a folder being
        moved looks missing for a moment.
        """
        if not is_session_id(session_id):
            return None
        with self._lock:
            if session_id in self._sessions:
                return None
        session_dir = self._session_dir(session_id)
        if session_dir.is_symlink():
            return None
        session_log = shared.SessionLog(session_dir)
        fields = session_log.read_meta()
        # Checked after the read: a folder moved meanwhile gave only a part.
        if not fields or not shared.os.path.isdir(session_dir):
            return None
        from openprogram.state.store.snapshot.checkpoint import CheckpointStore
        if CheckpointStore(session_log.path).has_unfinished_rewind():
            return None
        return session_log, fields


    def _session_fields(self, session_id: str) -> shared.Optional[dict]:
        """The session's fields for a reader that needs no messages; None for no session."""
        found = self._unopened_fields(session_id)
        if found is not None:
            return found[1]
        pair = self._open(session_id)
        return None if pair is None else dict(pair[1].meta)


    def session_workdir(self, session_id: str) -> shared.Optional[shared.Path]:
        """Path of the per-session scratch workdir, materialized on first
        write. None if the session doesn't exist yet."""
        if not is_session_id(session_id):
            return None
        # Under the lock: a move between the lookup and the folder's creation
        # would leave an empty second session at the old place.
        with self._session_lock(session_id):
            session_log = self._stored_log(session_id)
            if session_log is None:
                return None
            if not self.read_only:
                session_log._ensure_init()
            return session_log.workdir_path
