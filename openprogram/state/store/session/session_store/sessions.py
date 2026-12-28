"""SessionStore sessions operations."""
from __future__ import annotations

import sqlite3

from openprogram.host._platform import changes
from openprogram.state.facts import execution as execution_facts
from openprogram.state.facts import old_conversations
from openprogram.state.store import recordings
from openprogram.state.store.catalog import removal
from openprogram.state.store.record import old_form, reading
from openprogram.state.store.record.database import Deleted, StoreError
from openprogram.state.store.record.record import Record, open_record
from openprogram.state.store.record.removal import has_no_room

from . import shared
from .index import ROWS_TOPIC, row_of
from .node_deletion import numbers_of
from .storage import is_session_id

_RECORDING_ID_CHARS = frozenset("0123456789abcdef")


def _has_recordings_on_disk() -> bool:
    """Whether any recorded-demonstration folder exists on disk."""
    try:
        with shared.os.scandir(recordings.folder()) as entries:
            return any(
                len(entry.name) == 12
                and _RECORDING_ID_CHARS.issuperset(entry.name)
                and entry.is_dir(follow_symlinks=False)
                for entry in entries
            )
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return True


class SessionsOperations:
    def create_session(
        self,
        session_id: str,
        agent_id: str,
        *,
        title: str = "",
        source: shared.Optional[str] = None,
        channel: shared.Optional[str] = None,
        peer_display: shared.Optional[str] = None,
        peer_id: shared.Optional[str] = None,
        **other_fields: shared.Any,
    ) -> None:
        if not is_session_id(session_id):
            raise ValueError(f"invalid session_id: {session_id!r}")
        if shared.is_deleted(self.root_path, session_id) or self.is_created(session_id):
            return
        project_id = other_fields.pop("project_id", None)
        project_path = other_fields.pop("project_path", None)
        # The per-session ``work_dir`` (set by the user via the picker
        # at the top of the chat, stored on the conversation meta) IS
        # the project directory. If the caller didn't pass an explicit
        # ``project_path`` or non-default ``project_id``, treat ``work_dir``
        # as the project to bind.
        # NB: we ``get`` (not ``pop``) work_dir — it stays on the meta
        # so ``resolve_work_dir`` keeps reading it for agent file ops.
        if not project_path and not (project_id and project_id != "default"):
            _wd = other_fields.get("work_dir")
            if isinstance(_wd, str) and _wd.strip():
                project_path = _wd.strip()

        # An explicitly supplied root is a standalone embedding boundary;
        # with no project hint it must not consult process-wide state.
        if self._explicit_root and not project_path and not project_id:
            project_id = None
        else:
            try:
                from openprogram.state.store.project import project_store as _projects
                if project_id == _projects.DEFAULT_PROJECT_ID and not project_path:
                    proj = _projects.get_default_project()
                elif project_id and project_id != _projects.DEFAULT_PROJECT_ID:
                    proj = _projects.get_project(project_id)
                    if proj is None:
                        raise ValueError(f"unknown project: {project_id}")
                elif project_path:
                    proj = _projects.resolve_project(project_path)
                else:
                    proj = _projects.get_default_project()
                # Isolated callers may intentionally disable the registry's
                # default project. Explicit bound project resolution failures
                # still propagate below and never fall back silently.
                if proj is None and not project_path and not project_id:
                    project_id = shared._projects_default_id_safe()
                else:
                    project_id = proj.id
                if proj is not None and not proj.is_default:
                    from openprogram.state.store.project.location import bound_execution_state
                    if bound_execution_state(proj) is not None:
                        return      # its folder is not there; nothing could run in it
            except Exception as e:  # noqa: BLE001 — a conversation belongs to the project it names
                shared._log.error("project resolution failed for %s: %s", session_id, e)
                raise

        pair = self._open(session_id, create_if_missing=True)
        if pair is None:
            return
        session_log, idx = pair
        extra: dict[str, shared.Any] = {}
        if channel:
            extra["channel"] = channel
        if peer_display:
            extra["peer_display"] = peer_display
        if peer_id:
            extra["peer_id"] = peer_id
        for k, v in other_fields.items():
            if v is not None:
                extra[k] = v
        now = shared.time.time()
        # Caller-supplied created_at/updated_at (e.g. channel replay)
        # take precedence over the default ``now``; explicitly pop
        # them from ``extra`` so the **extra spread doesn't collide
        # with the named kwargs.
        created_at = extra.pop("created_at", now)
        updated_at = extra.pop("updated_at", now)

        if project_id:
            extra["project_id"] = project_id

        from ..branch_config import sync_active_config

        def _apply(meta: dict):
            if meta.get("id"):
                return False, None      # another process made it meanwhile
            meta.update(
                agent_id=agent_id,
                title=title,
                source=source or "",
                created_at=created_at,
                updated_at=updated_at,
                **extra,
            )
            sync_active_config(meta, session_id)
            return True, None

        self._update_meta(session_log, idx, _apply)


    def assign_project(self, session_id: str, project_id: str) -> None:
        """Make ``project_id`` the one project of a conversation that has no turn yet.

        The conversation names it; no file of a project changes.
        """
        from openprogram.state.store.project import project_store as _projects

        project = self._project(project_id)
        with self._conversation_write_lock(session_id, timeout=15.0):
            if shared.is_deleted(self.root_path, session_id):
                raise ValueError(f"session deleted: {session_id}")
            if self.has_nodes(session_id):
                named = (self._session_fields(session_id) or {}).get("project_id")
                if (named or _projects.DEFAULT_PROJECT_ID) != project.id:
                    raise ValueError("project is frozen after the first turn; use move_session")
            self.update_session(session_id, project_id=project_id)


    def move_session(self, session_id: str, project_id: str) -> dict[str, shared.Any]:
        """Move a conversation, turns and all, into another project.

        This changes the one field with which the conversation names its
        project, and with it its row in the catalog. No file moves. Whoever
        asks for the move notes it in the transcript (``project.relocate_node``),
        where the memory finds the projects it left. Returns the old and new
        project ids and whether anything moved.
        """
        from openprogram.state.store.project import project_store as _projects

        project = self._project(project_id)
        with self._conversation_write_lock(session_id, timeout=15.0):
            fields = self._session_fields(session_id)
            if fields is None:
                raise ValueError(f"no such session: {session_id}")
            current = _projects.get_project(fields.get("project_id") or "") or _projects.get_default_project()
            if current is not None and current.id == project.id:
                return {"from_project_id": current.id, "project_id": project.id, "moved": False}
            self.update_session(session_id, project_id=project.id)
        return {"from_project_id": current.id if current else None, "project_id": project.id, "moved": True}


    @staticmethod
    def _project(project_id: str) -> shared.Any:
        from openprogram.state.store.project import project_store as _projects

        project = (_projects.get_default_project() if project_id == _projects.DEFAULT_PROJECT_ID
                   else _projects.get_project(project_id))
        if project is None:
            raise ValueError(f"unknown project: {project_id}")
        return project


    def is_created(self, session_id: str) -> bool:
        """True once ``create_session`` has written this conversation.

        A record can exist before that: settings picked while the chat was
        still a draft are stored ahead of it, without the time it was made.
        One that already has a message counts as created even without that.
        """
        pair = self._open(session_id)
        return pair is not None and (bool(pair[1].read_meta().get("id")) or pair[1].has_nodes())


    def has_nodes(self, session_id: str) -> bool:
        """Whether the session holds a message of any kind."""
        pair = self._open(session_id)
        return pair is not None and pair[1].has_nodes()


    def ensure_branch_config(self, session_id: str) -> shared.Optional[dict[str, shared.Any]]:
        """Materialize legacy settings once before a client binds a branch write."""
        pair = self._open(session_id)
        if pair is None:
            return None
        session_log, idx = pair
        from ..branch_config import sync_active_config
        with self._head_file_lock(session_log):
            meta = session_log.read_meta()
            active = meta.get("active_branch_id")
            if not active or "config" not in (meta.get("branch_refs") or {}).get(active, {}):
                sync_active_config(meta, session_id)
                self._store_meta(session_log, idx, meta)
        return self.get_session(session_id)


    def update_session(self, session_id: str, **fields: shared.Any) -> None:
        from ..branch_config import (
            BRANCH_CONFIG_FIELDS, BRANCH_UNSET, advance_branch, check_branch, leads_back, sync_active_config,
        )
        expected_branch = fields.pop("expected_branch_id", BRANCH_UNSET)
        # A turn recording its reply as the head when it ends: only a head
        # that the reply continues moves. When the branch has already carried
        # on past it, or somebody checked out another branch, that stands.
        forward_only = bool(fields.pop("head_forward_only", False))
        # The messages an automatic title was made from: it is purged with them.
        made_from = fields.pop("made_from", None)
        clean = {k: v for k, v in fields.items() if v is not None}
        if "status" in clean:
            # The process that runs a turn is the one that writes its status.
            runs = clean["status"] == "running"
            with self._index_lock:
                turned = runs != (session_id in self._running_here)
                (self._running_here.add if runs else self._running_here.discard)(session_id)
            if turned:
                changes.signal(ROWS_TOPIC, session_id)

        pair = self._open(session_id, create_if_missing=True)
        if pair is None:
            return
        session_log, idx = pair
        with self._head_file_lock(session_log):
            meta = session_log.read_meta()
            check_branch(meta, expected_branch)
            if "head_id" in clean:
                target = clean.pop("head_id")
                self._refuse_summary(idx, target)
                tip = meta.get("head_id")
                if not (forward_only and tip and not leads_back(idx.nodes_by_id, target, tip)):
                    advance_branch(meta, session_id, target, idx.nodes_by_id)
            meta.update(clean)
            if "title" in clean:
                numbers = numbers_of(session_log, made_from)
                if numbers is None:
                    return      # one of them was deleted while the title was being made
                meta["title_from"] = numbers or None
            if any(key in clean for key in BRANCH_CONFIG_FIELDS):
                sync_active_config(meta, session_id)
            self._store_meta(session_log, idx, meta)


    @staticmethod
    def _refuse_summary(idx, head_id: shared.Optional[str]) -> None:
        """A summary is a stand-in, never a conversational tip: with the head on it
        the active branch is the summary alone and the whole session is hidden
        (context/compaction.md §5)."""
        node = idx.nodes_by_id.get(head_id) if head_id else None
        if node is not None and (node.metadata or {}).get("covers_ids"):
            raise ValueError(f"{head_id!r} is a compaction summary: a stand-in cannot be the active branch tip")


    def update_branch_config(
        self,
        session_id: str,
        branch_id: shared.Optional[str],
        values: dict[str, shared.Any],
        **guards: shared.Any,
    ) -> dict[str, shared.Any] | None:
        """Write one branch's settings under the session meta lock.

        ``branch_id`` names the branch whatever is selected; ``None`` is the
        selected one. A ``None`` value puts that setting back to inherit.
        Raises ``BranchConfigConflict`` (``branch_gone``) for a branch with
        no record, or (``branch_changed``) when an ``expected_branch_id``
        guard no longer names the selected branch. Returns the branch's
        settings after the write.
        """
        # A draft's first setting (a model pick) creates its repo, as
        # ``update_session`` does.
        pair = self._open(session_id, create_if_missing=True)
        if pair is None:
            return None
        session_log, idx = pair
        from ..branch_config import BRANCH_UNSET, check_branch, config_for_branch, write_branch_config
        with self._head_file_lock(session_log):
            meta = session_log.read_meta()
            check_branch(meta, guards.get("expected_branch_id", BRANCH_UNSET))
            selected = write_branch_config(meta, session_id, branch_id, values)
            self._store_meta(session_log, idx, meta)
        return config_for_branch(meta, meta.get("active_branch_id") if selected else branch_id)


    def compare_and_set_session_dict(
        self,
        session_id: str,
        field: str,
        *,
        version: int,
        value: dict[str, shared.Any],
    ) -> bool:
        """Atomically replace one versioned session dictionary."""
        return self.update_session_dict(
            session_id, field,
            lambda current: value if int(current.get("version") or 0) == int(version) else None,
        ) is not None


    def update_session_dict(
        self,
        session_id: str,
        field: str,
        update: shared.Callable[[dict[str, shared.Any]], dict[str, shared.Any] | None],
        **guards: shared.Any,
    ) -> dict[str, shared.Any] | None:
        """Read and transform a dictionary under the session's write lock.

        The callback must not perform I/O or re-enter the store. Returning
        None rejects the update without changing durable or cached state.
        """
        pair = self._open(session_id, create_if_missing=True)
        if pair is None:
            return None
        session_log, idx = pair
        with self._head_file_lock(session_log):
            meta = session_log.read_meta()
            from ..branch_config import (
                BRANCH_CONFIG_FIELDS, BRANCH_UNSET, check_branch, config_for_branch,
                sync_active_config, write_branch_config,
            )
            check_branch(meta, guards.get("expected_branch_id", BRANCH_UNSET))
            # ``branch_id`` names the branch a branch setting belongs to,
            # whatever is selected; omitted is the selected one.
            branch_id = guards.get("branch_id")
            named = (field in BRANCH_CONFIG_FIELDS and branch_id
                     and branch_id != meta.get("active_branch_id"))
            current = (config_for_branch(meta, branch_id) if named else meta).get(field)
            value = update(current if isinstance(current, dict) else {})
            if value is None:
                return None
            if named:
                write_branch_config(meta, session_id, branch_id, {field: dict(value)})
            else:
                meta[field] = dict(value)
                if field in BRANCH_CONFIG_FIELDS:
                    sync_active_config(meta, session_id)
            self._store_meta(session_log, idx, meta)
        return value


    def clear_session_field(
        self,
        session_id: str,
        field: str,
        *,
        when: shared.Callable[[dict[str, shared.Any]], bool],
    ) -> bool:
        """Remove one session field if ``when(meta)`` holds under the session's write lock.

        ``update_session`` cannot do this: it drops ``None`` values rather than
        writing them. The callback must not perform I/O or re-enter the store.
        """
        pair = self._open(session_id)
        if pair is None:
            return False
        from ..branch_config import BRANCH_CONFIG_FIELDS, sync_active_config

        def _apply(meta: dict):
            if field not in meta or not when(meta):
                return False, False
            del meta[field]
            if field in BRANCH_CONFIG_FIELDS:
                sync_active_config(meta, session_id)
            return True, True

        return self._update_meta(*pair, _apply)


    def read_disk_meta(self, session_id: str) -> shared.Optional[dict[str, shared.Any]]:
        """The session fields as they are now, or ``None`` when there is no session."""
        return self._session_fields(session_id)


    @staticmethod
    def _meta_to_session(
        session_id: str,
        meta: dict[str, shared.Any],
        *,
        head_id: shared.Optional[str] = None,
    ) -> dict[str, shared.Any]:
        # Synthesize a row-shaped dict so _row_to_session can format it
        # like the old SQLite path.
        extra = {k: v for k, v in meta.items() if k not in {
            "id", "title", "agent_id", "source", "model",
            "created_at", "updated_at", "head_id", "last_node_id",
        }}
        row = {
            "id": meta.get("id") or session_id,
            "title": meta.get("title", ""),
            "agent_id": meta.get("agent_id", ""),
            "source": meta.get("source"),
            "model": meta.get("model"),
            "created_at": meta.get("created_at", 0),
            "updated_at": meta.get("updated_at", 0),
            "last_node_id": head_id,
            "extra": extra,
        }
        return shared._row_to_session(row)

    def get_session_meta(self, session_id: str) -> shared.Optional[dict[str, shared.Any]]:
        """The session's fields with HEAD as it is stored. Reads no message."""
        meta = self._session_fields(session_id)
        return None if meta is None else self._meta_to_session(session_id, meta, head_id=meta.get("head_id"))

    def get_session(self, session_id: str) -> shared.Optional[dict[str, shared.Any]]:
        """The session's fields, or None for no session. Reads one message at
        most: the one HEAD names, since a HEAD on a call is its reply."""
        pair = self._open(session_id)
        if pair is None:
            if is_session_id(session_id) and not self.read_only and (self.listed_session(session_id) or {}).get("old_form"):
                self.catalog.note_old()     # its old folder went since: the list has it no more
            return None
        return self._meta_to_session(session_id, dict(pair[1].meta), head_id=pair[1].head_id)


    def _record_to_delete(self, session_id: str) -> shared.Optional[Record]:
        """The record of a conversation, also when a full disk does not let it be read; None when there is none."""
        try:
            pair = self._open(session_id)
        except (sqlite3.Error, StoreError, OSError) as error:
            if not has_no_room(error, self.conversations_path):
                raise
            pair = None
        if pair is not None:
            return pair[0].record
        if shared.is_deleted(self.root_path, session_id) or shared.os.path.islink(self._session_dir(session_id)):
            return None
        try:
            # Not read above, or a deletion ended after it was noted in the record and before anything else.
            return open_record(session_id, root=self.conversations_path)
        except (FileNotFoundError, Deleted):
            return None


    def delete_session(self, session_id: str) -> None:
        """Remove a conversation for good, with what the catalog and the search index made of it."""
        if not is_session_id(session_id):
            return
        if self._explicit_root:
            self._delete_session(session_id)
        else:
            from openprogram.state import disk_reserve

            disk_reserve.use()
            self._delete_session(session_id)
            disk_reserve.keep()
        changes.signal(ROWS_TOPIC, session_id)      # whoever deletes one that no list had is told too


    def showing_recording(self, id: str) -> list[str] | None:
        """The conversations with a message that shows this recorded demonstration; None when the search for messages
        written before records noted that did not come to its end, or when only one that is not converted yet may show it."""
        noted = self.catalog.showing_recording(id)
        found = self.get_search_index().find_conversations(recordings.shown_as(id))
        shown = sorted({*noted, *(hit.conversation for hit in found.hits)})
        if not shown and old_form.any_left(self.conversations_path):
            return None
        return shown if found.complete or noted else None


    def _shown_recordings(self, record: Record, session_id: str) -> set[str]:
        """The recorded demonstrations that messages of this conversation show, as far as that can be read."""
        ids: set[str] = set()
        if not _has_recordings_on_disk():
            return ids
        try:
            ids.update(key.partition("/")[0] for key in record.visit(lambda db: list(reading.items(db, recordings.SPACE))))
            for hit in self.get_search_index().find(recordings.ANY_SHOWN, conversation=session_id, limit=None).hits:
                if hit.role == "user":
                    ids.update(recordings.named_in(hit.text))
        except (sqlite3.Error, StoreError, OSError):
            shared._log.warning("not all recordings of %s are known; those stay", record.folder, exc_info=True)
        return ids


    def _delete_recordings(self, ids: set[str], session_id: str) -> None:
        """Delete these demonstrations, except those another conversation shows. ``session_id`` is deleted by then."""
        if ids and old_form.any_left(self.conversations_path):
            shared._log.info("the recordings of %s stay: a conversation that is not converted yet may show them", session_id)
            return
        for id in ids:
            try:
                shown = self.showing_recording(id)
                if shown is not None and not {*shown} - {session_id} and not recordings.delete(id):
                    shared._log.warning("the recording %s was not deleted completely", id)
            except (sqlite3.Error, StoreError, OSError):
                shared._log.warning("the recording %s was not deleted", id, exc_info=True)


    def _delete_session(self, session_id: str) -> None:
        root = self.root_path if self._explicit_root else None
        was_old = old_form.is_old(self.conversations_path, session_id)
        if was_old:
            old_conversations.remove(self.conversations_path, session_id)   # nobody waits for its record any more
        with self._conversation_write_lock(session_id):
            folder = self._session_dir(session_id)
            record = self._record_to_delete(session_id)
            if record is not None:
                shown = set() if self._explicit_root else self._shown_recordings(record, session_id)
                removal.delete(record)
                self._delete_recordings(shown, session_id)
                self._mark_search_deleted(session_id)       # for the case that the index was locked
            elif not was_old and shared.is_deleted(self.root_path, session_id):
                # What a request already under way stored in the folder after the deletion.
                shared.remove_tree(folder, ignore_errors=True)
                if self.catalog.conversation(session_id) is not None:
                    removal.forget(self.conversations_path, session_id)     # its deletion had no room to say so
                return
            execution_facts.forget_session_runs(session_id)
            if not self._explicit_root:
                from openprogram.state.secrets import hidden
                hidden.forget_session(session_id)
                # The shadow repositories live beside the default store only.
                try:
                    from openprogram.state.store.shadow_git.store import release_session
                    release_session(session_id)
                except Exception:  # noqa: BLE001 — the start-up sweep takes it
                    shared._log.warning("file history of %s not released", session_id, exc_info=True)
            with self._index_lock:
                self._running_here.discard(session_id)
                self._own_rows[session_id] = None
            # Still under the conversation's lock: the lock files go last, after
            # the delete mark that turns away whoever takes the lock next.
            shared.remove_session_lock_files(session_id, root)


    def list_sessions(
        self,
        *,
        agent_id: shared.Optional[str] = None,
        limit: int | None = 100,
        offset: int = 0,
        source: shared.Optional[str] = None,
        include_archived: bool = False,
        with_record: bool = False,
        **filters: shared.Any,
    ) -> list[dict[str, shared.Any]]:
        """The rows of the catalog, newest activity first. None requests all matching rows.

        Archived sessions are hidden by default — archiving exists so a
        list stops growing without end, which only works if the default
        list honours it. Maintenance passes that must visit every
        session (memory scan, run-state repair, commit lookup) pass
        ``include_archived=True``; an explicit ``archived=`` filter
        selects one side on its own.

        A conversation of the old form is listed like the others, and is
        converted by whoever opens it. A pass that opens each one asks for
        those ``with_record`` and meets the others once they are converted.
        """
        self._look_for_other_writers()
        asked = {key: value for key, value in filters.items() if value is not None}
        archived = asked.pop("archived", None if include_archived else False)
        if not asked:
            return self._rows(agent_id=agent_id, source=source, archived=archived, with_record=with_record,
                              limit=None if limit is None else max(0, limit), offset=max(0, offset))
        rows = [row for row in self._rows(agent_id=agent_id, source=source, archived=archived, with_record=with_record)
                if all(row.get(key) == value for key, value in asked.items())]
        return rows[offset:] if limit is None else rows[offset:offset + limit]


    def listed_session(self, session_id: str) -> shared.Optional[dict[str, shared.Any]]:
        """One session's row, as ``list_sessions`` has it. Its messages are not
        read, however many it has."""
        found = self.catalog.conversation(session_id)
        if found is None or found.created is None:
            return None
        with self._index_lock:
            running = session_id in self._running_here
        return row_of(found, running)


    def private_sessions(self) -> list[dict[str, shared.Any]]:
        """The rows of the private conversations (session field ``private``), which ``list_sessions`` leaves out."""
        with self._index_lock:
            running = set(self._running_here)
        return [row_of(found, found.id in running) for found in self.catalog.private()]


    def is_there(self, session_id: str) -> bool:
        """Whether there is such a conversation, also one of the old form, which stays as it is."""
        return old_form.is_old(self.conversations_path, session_id) or self._open(session_id) is not None


    def set_archived(self, session_id: str, archived: bool) -> bool:
        """Flip a session's archive flag. Returns False if unknown.

        Pure metadata: no node is touched and ``updated_at`` stays put
        (index-consistency.html — only appending a message is activity),
        so archiving is fully reversible and never reorders the list.
        """
        if self._open(session_id) is None:
            return False
        self.update_session(session_id, archived=bool(archived))
        return True


    def count_sessions(
        self,
        *,
        agent_id: shared.Optional[str] = None,
        source: shared.Optional[str] = None,
        include_archived: bool = False,
    ) -> int:
        archived = None if include_archived else False
        if agent_id is None and source is None:
            return self.catalog.count(archived=archived)
        return len(self._rows(agent_id=agent_id, source=source, archived=archived))
