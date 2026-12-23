"""SessionStore index operations."""
from __future__ import annotations

import hashlib

from openprogram.host._platform import changes, json_codec
from openprogram.host._platform.filesystem import filesystem_path

from . import facts as facts_module, preview as preview_module, shared
from .facts import read_facts
from .preview import message_preview
from ..files.placement import delete_intent_dir
from ..files.session_log import MAIN_LOG, _lines_backwards, decode_line, read_appended

#: Signalled with the ids of the conversations whose registry row another
#: process changed, once this store has taken the change in.
ROWS_TOPIC = "session_rows"
#: Set once a client of this process has its conversation list: the first
#: sweep of the registry waits for it.
first_list_served = shared.threading.Event()


# A journal row in any other stage means the session may be mid-move.
_MIGRATION_SETTLED = frozenset({"done", "deleted"})

# Without a session log, any of these is still data worth keeping in place.
_SESSION_DATA = ("agents", "events.jsonl")

# The sessions the startup cleanup found with a valid session log, so it judges
# each session once: a log is never removed from a session that has one.
_CLEANUP_RECORD = "startup-cleanup.json"
# Raised when the cleanup's rule changes, so every session is judged again.
_CLEANUP_VERSION = 2

# When the registry was first compared with the logs, in the store root. Only
# a conversation created later may be added from its log: the profile may hold
# older ones the list has never shown.
_RECONCILED_FILE = ".chats-reconciled.json"
# Which state of each log the registry's rows were made from, in the store root:
# without it the first sweep of every process read the metadata of every
# conversation again to find that nothing had changed.
_ROW_LOGS_FILE = ".chats-read.json"
# A sweep that had to read this many conversations writes that file again.
_ROW_LOGS_AFTER = 16
# How often ``list_sessions`` looks whether another process wrote the registry.
_FILE_CHECK_SECONDS = 1.0
# How far from the end of a log the last question is looked for, for the
# preview of a conversation without a row.
_PREVIEW_READ_BYTES = 1024 * 1024


def origin_of(imported_from: shared.Any) -> shared.Optional[str]:
    """The outside agent an ``imported_from`` record names, if any."""
    return (imported_from.get("agent") or None) if isinstance(imported_from, dict) else None


def _listed(row: shared.Any) -> bool:
    """Whether the list shows this row. One without a time is a draft's, or
    names a conversation the list has never shown."""
    return isinstance(row, dict) and not (row.get("created_at") is None and row.get("updated_at") is None)


def _row_digest(row: dict) -> str:
    """The row as its file gives it back."""
    body = shared.json.dumps(row, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(body.encode("utf-8", "surrogatepass")).hexdigest()[:32]


def _row_code() -> str:
    """The code that makes a row: another version makes every row again.
    ``service`` names the fields a row has, ``session_log`` reads them. By
    content: every update writes these files anew, most without a change."""
    from . import service
    from ..files import session_log

    digest = hashlib.sha256()
    for module in (__file__, facts_module.__file__, preview_module.__file__, service.__file__, session_log.__file__):
        digest.update(shared.Path(module).read_bytes())
    return digest.hexdigest()[:32]


def _main_log_time(folder: str) -> int:
    return shared.os.stat(filesystem_path(shared.os.path.join(folder, MAIN_LOG))).st_mtime_ns


def _plain(value: shared.Any) -> shared.Any:
    """A metadata value as the registry file gives it back, shared with nobody."""
    if value is None or isinstance(value, (str, int, float)):
        return value
    return shared.json.loads(shared.json.dumps(value, ensure_ascii=False, default=str))


def _recorded(row: dict) -> dict:
    """What a row holds of the metadata. The previous version writes some absent fields as null."""
    return {key: value for key, value in row.items() if key != "preview" and value is not None}


def _holds_message(log: shared.SessionLog) -> bool:
    """Whether a message was ever written to the log, without folding it."""
    return any(record.get("type") == "node.put"
               for path in (log.main_path, *log._agent_files())
               for record in read_appended(path, containing=b'"node.put"')[0])


def _was_created(log: shared.SessionLog, meta: dict) -> bool:
    """Whether these are the fields of a conversation, not of a draft: a draft
    holds only settings picked before the first message."""
    return bool(meta) and (bool(meta.get("id")) or _listed(meta) or _holds_message(log))


def _last_question(log: shared.SessionLog) -> str:
    """The preview line of the last user message, without folding the log: from the
    conversation's stored facts, or looked for near the end of the log."""
    facts = read_facts(str(log.path))
    if facts is not None:
        return facts["preview"]
    found, found_at = "", 0
    for path in (log.main_path, *log._agent_files()):
        read = 0
        try:
            for line in _lines_backwards(path):
                read += len(line)
                if read > _PREVIEW_READ_BYTES:
                    break
                if b'"node.put"' not in line or b'"user"' not in line:
                    continue
                record = decode_line(line) or {}
                payload = (record.get("data") or {}).get("payload") or {}
                if record.get("type") == "node.put" and payload.get("role") == "user" and payload.get("output"):
                    if record.get("ts", 0) > found_at:
                        found, found_at = message_preview(str(payload["output"])), record.get("ts", 0)
                    break
        except OSError:
            continue
    return found


def _holds_session_data(sdir: shared.Path) -> bool:
    return any(shared.os.path.lexists(sdir / name) for name in _SESSION_DATA)


class IndexOperations:
    def _locations_path(self) -> shared.Path:
        return self.root_path / shared.LOCATIONS_FILE


    def _load_locations(self) -> dict[str, str]:
        """The location index as the file holds it now.

        Every lookup of a session's folder asks for it, so the parsed index
        is kept against the file's inode, mtime and size: an unchanged file
        is not read or resolved again, and a rewrite (always a rename onto
        the path) is a new inode.
        """
        if hasattr(self, "_drain_remote_invalidations"):
            self._drain_remote_invalidations()
        p = self._locations_path()
        from openprogram.host._platform.filesystem import filesystem_path
        try:
            info = shared.os.stat(filesystem_path(p))
        except OSError:
            return {}
        key = (info.st_ino, info.st_mtime_ns, info.st_size)
        cached = getattr(self, "_locations_read", None)
        if cached is not None and cached[0] == key:
            return dict(cached[1])
        try:
            data = shared.json.loads(shared.read_text_with_retry(p))
            if not isinstance(data, dict):
                return {}
            from ..files.placement import rooted_location
            locations = {str(k): str(rooted_location(self.root_path, v)) for k, v in data.items()}
        except (OSError, shared.json.JSONDecodeError):
            return {}
        self._locations_read = (key, locations)
        return dict(locations)


    def _save_locations(self, locations: dict[str, str]) -> None:
        shared.atomic_write_text(
            self._locations_path(),
            shared.json.dumps(locations, indent=2, ensure_ascii=False),
        )


    def _record_location(self, session_id: str, repo_dir: shared.Path) -> None:
        """Persist that ``session_id``'s repo lives at ``repo_dir`` (an
        absolute path outside the home root). Idempotent."""
        with self._session_lock(session_id), shared.registry_file_lock(self.root_path, "locations"):
            snapshot = self._load_locations()
            snapshot[session_id] = str(repo_dir)
            self._save_locations(snapshot)
            with self._lock:
                self._locations.update(snapshot)
        reg = getattr(self, "_pg_registry_store", None)
        if reg is not None:
            try:
                now_ts = shared.time.time()
                with reg.transaction():
                    reg.execute(
                        """
                        INSERT INTO session_registry (session_id, entry_json, location_path, updated_at)
                        VALUES (?, ?, ?, ?)
                        ON CONFLICT (session_id) DO UPDATE SET
                            location_path = excluded.location_path,
                            updated_at = excluded.updated_at
                        """,
                        (session_id, "{}", str(repo_dir), now_ts),
                    )
            except Exception as exc:
                shared._log.debug("session_registry location mirror skipped: %s", exc)
        if hasattr(self, "_publish_remote_invalidation"):
            self._publish_remote_invalidation(session_id, kind="locations")


    def relocate_project_sessions(
        self, session_ids, new_project_path, project_id=None, old_path=None,
    ) -> int:
        """Keep conversation placement under application storage.

        Nested home-owned sessions do not move. Unmigrated workdir
        copies are recorded in the migration journal and the location
        index is updated only after that durable repair, never as a
        best-effort rewrite.
        """
        from ..files.placement import legacy_project_session_dir
        from ..files.migration import load_journal, update_journal_row

        base = shared.Path(new_project_path).expanduser()
        moved = 0
        root = self.root_path
        journal = load_journal(root)
        for sid in session_ids or []:
            with self._session_lock(sid):
                with shared.session_interprocess_lock(
                    sid, timeout=15.0,
                    root=self.root_path if self._explicit_root else None,
                ):
                    with self._lock:
                        self._sessions.pop(sid, None)
                    if project_id:
                        nested = shared.nested_session_dir(root, project_id, sid)
                        if shared.session_looks_present(nested):
                            self._record_location(sid, nested)
                            moved += 1
                            continue
                    new_legacy = legacy_project_session_dir(base, sid)
                    if shared.session_looks_present(new_legacy):
                        row = dict((journal.get("sessions") or {}).get(sid) or {})
                        row.update({
                            "session_id": sid,
                            "project_id": project_id or "",
                            "source": str(new_legacy),
                            "stage": "location-repair",
                            "old_path": old_path or "",
                        })
                        journal.setdefault("sessions", {})[sid] = row
                        update_journal_row(root, sid, row)
                        self._record_location(sid, new_legacy)
                        moved += 1
            moved += 0
        return moved


    def _forget_location(self, session_id: str) -> None:
        """删会话时移除位置映射（配对 _record_location）。"""
        removed = False
        with self._session_lock(session_id), shared.registry_file_lock(self.root_path, "locations"):
            snapshot = self._load_locations()
            if session_id in snapshot:
                snapshot.pop(session_id)
                self._save_locations(snapshot)
                removed = True
            with self._lock:
                self._locations.pop(session_id, None)
        reg = getattr(self, "_pg_registry_store", None)
        if reg is not None and (removed or shared.is_deleted(self.root_path, session_id)):
            try:
                with reg.transaction():
                    if shared.is_deleted(self.root_path, session_id):
                        reg.execute(
                            "DELETE FROM session_registry WHERE session_id = ?",
                            (session_id,),
                        )
                    else:
                        reg.execute(
                            "UPDATE session_registry SET location_path = NULL, updated_at = ? WHERE session_id = ?",
                            (shared.time.time(), session_id),
                        )
            except Exception as exc:
                shared._log.debug("session_registry location forget skipped: %s", exc)


    def _index_path(self) -> shared.Path:
        return self.root_path / shared.INDEX_FILE


    def _index_stat(self) -> tuple | None:
        """What tells one content of the registry file from another; every write is a rename."""
        from openprogram.host._platform.filesystem import filesystem_path
        try:
            info = shared.os.stat(filesystem_path(self._index_path()))
        except OSError:
            return None
        return (info.st_ino, info.st_mtime_ns, info.st_size)


    def _read_index_file(self) -> dict[str, shared.Any] | None:
        """Every row as the file holds it; None when it is missing or damaged."""
        try:
            data = json_codec.loads(shared.read_text_with_retry(self._index_path()))
        except FileNotFoundError:
            return None
        except ValueError:
            shared._log.warning("the conversation registry is damaged; it is written again from the logs")
            return None
        return data if isinstance(data, dict) else None


    def _deleted_ids(self) -> set[str]:
        try:
            return set(shared.os.listdir(delete_intent_dir(self.root_path)))
        except OSError:
            return set()


    def _load_index(self) -> None:
        stamp = self._index_stat()
        try:
            data = self._read_index_file()
        except OSError:
            shared._log.warning("the conversation registry could not be read", exc_info=True)
            data = None
        if data is None:
            self._rebuild_index()
        else:
            deleted = self._deleted_ids()
            dropped: list[str] = []
            for sid, entry in list(data.items()):
                if not isinstance(entry, dict) or sid in deleted or (
                    not _listed(entry) and not self.is_created(str(sid))
                ):
                    data.pop(sid, None)
                    dropped.append(str(sid))
                    continue
                if isinstance(entry.get("preview"), str):
                    entry["preview"] = message_preview(entry["preview"])
            with self._index_lock:
                self._index = data
                self._row_logs.clear()
                self._index_stamp = stamp
                self._pruned_ids.update(dropped)
            if dropped:
                self._save_index()
            self._fill_in_origins()
        self._leftover_sweep = None
        if self.read_only:
            return
        self._startup_cleanup()
        self._sweep_deleted_leftovers()


    def _session_logs(self) -> shared.Any:
        """Every conversation folder that was not deleted, as ``(id, log)``. The recorded
        location decides where a folder stands in two places."""
        deleted = self._deleted_ids()
        with self._lock:
            locations = dict(self._locations)
        for sid, folder in shared.iter_session_dirs(self.root_path):
            if sid in deleted:
                continue
            recorded = locations.pop(sid, None)
            if recorded is not None and recorded != str(folder):
                try:
                    folder = self._session_dir(sid)
                except shared.SessionPlacementError:
                    shared._log.debug("placement of %s not resolved", sid, exc_info=True)
            yield sid, shared.SessionLog(folder)
        for sid, recorded in locations.items():
            if sid not in deleted and shared.session_looks_present(shared.Path(recorded)):
                yield sid, shared.SessionLog(recorded)


    def _rebuild_index(self) -> None:
        """Make every row again from the conversations' metadata. No conversation is folded."""
        began = shared.time.time()
        rows: dict[str, dict] = {}
        logs: dict[str, tuple] = {}
        for sid, log in self._session_logs():
            try:
                read_at = (str(log.path), log.stat_fingerprint())
                meta = log.read_meta()
                if not _was_created(log, meta):
                    continue
                row = self._row_of(sid, meta, {})
                if not row.get("created_at"):
                    written: list[float] = []
                    for path in (log.main_path, *log._agent_files()):
                        try:
                            written.append(path.stat().st_mtime)
                        except OSError:
                            continue
                    if written:
                        row["created_at"] = min(written)
                preview = _last_question(log)
            except (OSError, ValueError):
                shared._log.warning("conversation %s left out of the registry", sid, exc_info=True)
                continue
            if preview:
                row["preview"] = preview
            rows[sid], logs[sid] = row, read_at
        with self._index_lock:
            self._index = rows
            self._row_logs = logs
            self._index_changed = set(rows)
            self._index_previews = set(rows)
            self._pruned_ids.clear()
        self._save_index()
        # The list now shows everything there is, so whatever is created from
        # here on and lost its row belongs in it.
        if self._first_reconciled_at() is None:
            self._write_first_reconciled(began, 0)


    def _fill_in_origins(self) -> None:
        """Entries written before the registry kept ``origin`` read it once
        from their conversation's meta; every entry has it from then on."""
        missing = [sid for sid, entry in self._index.items() if isinstance(entry, dict) and "origin" not in entry]
        for sid in missing:
            try:
                meta = self.read_disk_meta(sid) or {}
            except (OSError, ValueError):
                continue
            with self._index_lock:
                if sid in self._index:
                    self._index[sid] = {**self._index[sid], "origin": origin_of(meta.get("imported_from"))}
                    self._index_changed.add(sid)
        if missing:
            self._save_index()


    def _shown(self, session_id: str, row: dict[str, shared.Any]) -> dict[str, shared.Any]:
        """A copy of a row for a reader. ``running`` is a live value of the
        process that runs the turn: read from a log or the file it may be left
        over from a process that died, so only this process's own runs keep it."""
        row = row.copy()
        if row.get("status") == "running" and session_id not in self._running_here:
            row["status"] = "idle"
        return row


    def _sweep_deleted_leftovers(self) -> None:
        """Remove what deleted conversations left outside their folders.

        A delete removes its lock files and releases its file history
        itself. This pass takes what a delete could not (a lock file another
        process had open, a delete that stopped half way) and the lock
        files made since by anything that locked an id with no
        conversation. Delete marks stay: they are what keeps a deleted id
        from coming back.

        Opening the store only reads the two lock folders' names. The
        removals run on a thread of their own (``_leftover_sweep``): the
        store may be opened on a server's event loop, and nothing waits
        for them. They touch no conversation: an idle lock file holds
        nothing, and a file history goes only when every conversation
        listed in it carries a delete mark of this store.
        """
        self._leftover_sweep = None
        try:
            with self._index_lock:
                known = set(self._index)
            stale = shared.stale_lock_files(self.root_path, known)
        except Exception:
            shared._log.warning("leftovers of deleted conversations not listed", exc_info=True)
            return
        # The shadow repositories live beside the default store only.
        histories = None
        if not self._explicit_root:
            from openprogram.state.store.shadow_git import store as shadow_git
            histories = shadow_git._shadow_root()
            if not histories.is_dir():
                histories = None
        if not stale and histories is None:
            return
        root = self.root_path

        def sweep() -> None:
            try:
                shared.sweep_lock_files(stale)
                if histories is not None:
                    shadow_git.sweep_released(lambda sid: shared.is_deleted(root, sid), histories)
            except Exception:
                shared._log.warning("leftovers of deleted conversations not swept", exc_info=True)

        self._leftover_sweep = shared.threading.Thread(
            target=sweep, name="openprogram-leftover-sweep", daemon=True)
        self._leftover_sweep.start()


    def _startup_cleanup(self) -> None:
        """Retire stale summary rows and log-less shells, losing nothing.

        Every session ``create_session`` writes has a log from its first
        meta write, so a directory without one is damaged or foreign, not
        an abandoned draft. Such a directory is kept in place when it
        holds any session data and otherwise moved to ``.quarantine``; this
        pass never deletes files. Anything it cannot judge with certainty
        (unknown age, unreadable migration journal, unresolved placement,
        a busy session lock, a filesystem error) is retained.

        A session found with its main log is recorded
        (``startup-cleanup.json``) and not looked at by a later start: the
        pass costs one look per session, not one per session per start.
        """
        now = shared.time.time()
        try:
            from ..files.migration import load_journal
            journal_rows = load_journal(self.root_path, strict=True).get("sessions") or {}
        except Exception:
            shared._log.warning("migration journal unreadable; startup cleanup skipped",
                                exc_info=True)
            return
        present: set[str] | None = None
        dropped: list[str] = []
        logged = self._read_cleanup_record()
        found_logged: set[str] = set()
        for sid, entry in list(self._index.items()):
            if sid in logged:
                found_logged.add(sid)
                continue
            if entry.get("archived") or shared.is_deleted(self.root_path, sid):
                continue
            created = entry.get("created_at")
            if (not isinstance(created, (int, float)) or isinstance(created, bool)
                    or now - created <= self._EMPTY_SHELL_AGE):
                continue
            row = journal_rows.get(sid)
            if row and row.get("stage") not in _MIGRATION_SETTLED:
                continue
            try:
                sdir = self._session_dir(sid)
                if shared.SessionLog(sdir).exists():
                    found_logged.add(sid)
                    continue
                if not shared.os.path.lexists(sdir):
                    # A non-default placement that is absent is unreachable
                    # (moved project, offline volume), not gone.
                    if sdir != shared.default_session_dir(self.root_path, sid):
                        continue
                    if present is None:
                        present = {
                            s for s, p in shared.iter_session_dirs(self.root_path)
                            if shared.SessionLog(p).exists()
                        }
                    if sid not in present:
                        dropped.append(sid)
                    continue
                if _holds_session_data(sdir):
                    shared._log.warning("session %s has no session log at %s; retained", sid, sdir)
                    continue
                if self._quarantine_shell(sid, sdir, now):
                    dropped.append(sid)
            except Exception:
                shared._log.warning("startup cleanup left %s untouched", sid, exc_info=True)
        if found_logged != logged:
            self._write_cleanup_record(found_logged)
        if not dropped:
            return
        # Only the summary row goes. Project bindings and the location map
        # stay: they are harmless for a missing session and needed if a
        # quarantined directory is restored.
        self._drop_rows(dropped)
        self._save_index()


    def _read_cleanup_record(self) -> set[str]:
        """The sessions an earlier startup cleanup found with their main log."""
        try:
            data = shared.json.loads(shared.read_text_with_retry(self.root_path / _CLEANUP_RECORD))
        except (OSError, ValueError):
            return set()
        if not isinstance(data, dict) or data.get("version") != _CLEANUP_VERSION:
            return set()
        logged = data.get("logged")
        return {sid for sid in logged if isinstance(sid, str)} if isinstance(logged, list) else set()


    def _write_cleanup_record(self, logged: set[str]) -> None:
        try:
            shared.atomic_write_text(self.root_path / _CLEANUP_RECORD, shared.json.dumps(
                {"version": _CLEANUP_VERSION, "logged": sorted(logged)}))
        except OSError:
            shared._log.debug("startup cleanup record not written", exc_info=True)


    def _quarantine_shell(self, session_id: str, sdir: shared.Path, now: float) -> bool:
        """Move a log-less shell under ``.quarantine``. True when moved.

        Directories outside the store root (legacy working-folder copies)
        are never moved.
        """
        try:
            if not sdir.resolve().is_relative_to(self.root_path.resolve()):
                return False
        except OSError:
            return False
        dest = shared.quarantine_dir(self.root_path) / f"{session_id}-{int(now)}"
        try:
            with shared.session_interprocess_lock(
                session_id, blocking=False,
                root=self.root_path if self._explicit_root else None,
            ):
                if shared.SessionLog(sdir).exists() or _holds_session_data(sdir):
                    return False
                dest.mkdir(parents=True)
                try:
                    shared.move_session_folder(sdir, dest / "session")
                except OSError:
                    dest.rmdir()
                    raise
                shared.atomic_write_text(dest / "reason.json", shared.json.dumps({
                    "session_id": session_id,
                    "source": str(sdir),
                    "reason": "no session data",
                    "quarantined_at": now,
                }, indent=2, ensure_ascii=False))
        except (BlockingIOError, OSError) as e:
            shared._log.warning("shell %s not quarantined: %s", sdir, e)
            return False
        shared._log.info("quarantined log-less shell %s -> %s", sdir, dest)
        return True


    def _row_of(self, session_id: str, meta: dict, kept: dict) -> dict:
        """The registry row of a conversation with these fields. ``kept`` is the
        row it replaces: ``preview`` is not metadata and stays, and so does a
        time the log never recorded."""
        row: dict[str, shared.Any] = {
            "id": session_id, "pinned": False, "archived": False, "unread": False,
            "origin": origin_of(meta.get("imported_from")),
        }
        for key in self._INDEX_FIELDS:
            if key in meta and key not in ("id", "imported_from"):
                row[key] = _plain(meta[key])
        row["status"] = row.get("status") or "idle"
        for key in ("created_at", "updated_at"):
            if row.get(key) is None and kept.get(key) is not None:
                row[key] = kept[key]
        if kept.get("preview") is not None:
            row["preview"] = kept["preview"]
        return row


    def _project_row(
        self, session_log: shared.SessionLog, meta: dict, *, lists: bool = False,
        preview: shared.Optional[str] = None, save_later: bool = True,
    ) -> None:
        """Derive the registry row from the fields just written, under the same write lock.

        ``lists`` is for the writes that put a conversation in the list: its
        creation and its messages. Any other write leaves one that has no row
        without one. ``save_later`` is false when the caller writes the file
        itself once it has let the conversation's lock go.
        """
        session_id = session_log.path.name
        read_at = (str(session_log.path), session_log.stat_fingerprint())
        with self._index_lock:
            kept = self._index.get(session_id)
            if not lists and not _listed(kept):
                return
            row = self._row_of(session_id, meta, kept or {})
            if preview is not None:
                row["preview"] = preview
                self._index_previews.add(session_id)
            self._row_logs[session_id] = read_at
            if row == kept and session_id not in self._index_changed:
                return
            self._pruned_ids.discard(session_id)
            self._index[session_id] = row
            self._index_changed.add(session_id)
        if save_later:
            self._schedule_index_flush()


    def _note_other_change(self, session_log: shared.SessionLog) -> None:
        """Remember what another process changed in the row, before this one writes.

        The row made from the fields written next takes that change in, so no
        difference is left for a later comparison to announce. The file holds
        the other process's row: this one is written even when the next write
        puts the fields back to what memory has.
        """
        session_id = session_log.path.name
        kept = self._index.get(session_id)
        if not _listed(kept) or (
                self._row_logs.get(session_id) == (str(session_log.path), session_log.stat_fingerprint())):
            return
        if _recorded(self._row_of(session_id, session_log.read_meta(), kept)) != _recorded(kept):
            with self._index_lock:
                if session_id in self._index:
                    self._unannounced.add(session_id)
                    self._index_changed.add(session_id)


    def _take_unannounced(self) -> set[str]:
        with self._index_lock:
            taken, self._unannounced = self._unannounced, set()
        return taken


    def _drop_rows(self, session_ids: shared.Any) -> None:
        with self._index_lock:
            for session_id in session_ids:
                self._pruned_ids.add(session_id)
                self._index.pop(session_id, None)
                self._index_changed.discard(session_id)
                self._index_previews.discard(session_id)
                self._running_here.discard(session_id)
                self._row_logs.pop(session_id, None)


    @property
    def _index_dirty(self) -> bool:
        """Whether a row this process changed is not in the file yet."""
        return bool(self._index_changed or self._pruned_ids)


    def _newest_row(self, session_id: str, row: dict, log: shared.Optional[shared.SessionLog]) -> dict:
        """``row``, or the row of the metadata as it is now when the log grew since.

        A save asks under the registry file's lock: whoever wrote the log last
        then also writes the row last, however long a deferred flush waited.
        """
        if log is None:
            return row
        try:
            read_at = (str(log.path), log.stat_fingerprint())
            if self._row_logs.get(session_id) == read_at:
                return row
            meta = log.read_meta()
        except (OSError, ValueError):
            return row
        if not meta:
            return row
        newest = self._row_of(session_id, meta, row)
        with self._index_lock:
            if self._index.get(session_id) is row:
                self._row_logs[session_id] = read_at
                if newest == row:
                    return row
                self._index[session_id] = newest
                self._unannounced.add(session_id)
        return newest


    def _log_of(self, session_id: str) -> shared.Optional[shared.SessionLog]:
        """The conversation's log, or None while its folder cannot be determined."""
        known = self._row_logs.get(session_id)
        if known is not None and shared.os.path.isdir(known[0]):
            return shared.SessionLog(known[0])
        try:
            return shared.SessionLog(self._session_dir(session_id))
        except shared.SessionPlacementError:
            return None


    def _save_index(self, *, repair: bool = False) -> None:
        """Apply the rows this process changed, and its deletions, to the registry file.

        Every other row stays as the file has it. A file that is missing or
        damaged is written whole; ``repair`` looks for damage although no row changed.
        A read-only store keeps its rows to itself.
        """
        if self.read_only:
            return
        with self._index_write_lock:
            p = self._index_path()
            with self._index_lock:
                changed = {sid: self._index[sid] for sid in self._index_changed if sid in self._index}
                previews = self._index_previews & changed.keys()
                pruned = set(self._pruned_ids)
            if not changed and not pruned and not repair and shared.os.path.exists(p):
                return
            deleted: set[str] = set()
            newest: dict[str, dict] = {}
            written: dict[str, dict] = {}
            try:
                # Before the file's lock: finding a folder may read other registries.
                logs = {sid: self._log_of(sid) for sid in changed}
                p.parent.mkdir(parents=True, exist_ok=True)
                with shared.registry_file_lock(self.root_path, "chats-index"):
                    stamp = self._index_stat()
                    rows = self._read_index_file()
                    differs = rows is None
                    if rows is None:
                        with self._index_lock:
                            rows = {sid: dict(row) for sid, row in self._index.items()}
                    for sid in pruned:
                        differs = rows.pop(sid, None) is not None or differs
                    for sid, row in changed.items():
                        if shared.is_deleted(self.root_path, sid):
                            deleted.add(sid)
                            differs = rows.pop(sid, None) is not None or differs
                            continue
                        row = newest[sid] = self._newest_row(sid, row, logs[sid])
                        found = rows.get(sid)
                        if sid not in previews and isinstance(found, dict) and found.get("preview") is not None:
                            # Another process may have written a newer one: only
                            # what appends a question changes the preview.
                            row = {**row, "preview": found["preview"]}
                        written[sid] = row
                        if found != row:
                            rows[sid], differs = row, True
                    if differs:
                        shared.atomic_write_text(
                            p, json_codec.dumps_text(rows))
                    # Rows another process wrote or deleted in between are still to be read.
                    seen = stamp is not None and stamp == self._index_stamp
                    self._index_stamp = self._index_stat() if seen else None
            except OSError as e:
                shared._log.warning("the conversation registry was not saved (%s); the next write tries again", e)
                return
            if deleted:  # By another process, while the change waited for this save.
                self._drop_rows(deleted)
            with self._index_lock:
                self._unannounced |= deleted
                for sid, row in changed.items():
                    if self._index.get(sid) in (None, row) or self._index[sid] is newest.get(sid):
                        self._index_changed.discard(sid)
                        self._index_previews.discard(sid)
                self._pruned_ids -= pruned | deleted
            self._mirror_index_rows(written, pruned | deleted)


    def _mirror_index_rows(self, written: dict[str, dict], pruned: set[str]) -> None:
        """Write the same rows to the shared PostgreSQL registry and tell the other nodes."""
        if not written and not pruned:
            return
        reg = getattr(self, "_pg_registry_store", None)
        if reg is not None:
            try:
                now_ts = shared.time.time()
                with reg.transaction():
                    for sid in pruned - written.keys():
                        reg.execute("DELETE FROM session_registry WHERE session_id = ?", (str(sid),))
                    for sid, entry in written.items():
                        reg.execute(
                            """
                            INSERT INTO session_registry (session_id, entry_json, location_path, updated_at)
                            VALUES (?, ?, ?, ?)
                            ON CONFLICT (session_id) DO UPDATE SET
                                entry_json = excluded.entry_json,
                                updated_at = excluded.updated_at
                            """,
                            (
                                str(sid),
                                shared.json.dumps(entry, ensure_ascii=False, default=str),
                                self._locations.get(str(sid)),
                                now_ts,
                            ),
                        )
            except Exception as exc:
                shared._log.debug("session_registry index mirror skipped: %s", exc)
        if hasattr(self, "_publish_remote_invalidation"):
            self._publish_remote_invalidation(kind="index")


    # What other processes changed


    def _look_for_file_changes(self) -> None:
        """Start reading the registry file again when another process wrote it.

        A list asks for this: one ``stat`` at most every ``_FILE_CHECK_SECONDS``.
        The rows are read on a thread, and the next list has them.
        """
        now = shared.time.monotonic()
        if now < self._index_check_due or not self._index_background_enabled:
            return
        self._index_check_due = now + _FILE_CHECK_SECONDS
        if self._index_stat() == self._index_stamp:
            return
        with self._index_lock:
            if self._index_reader is not None and self._index_reader.is_alive():
                return
            reader = shared.threading.Thread(
                target=self._take_in_file, name="openprogram-registry-read", daemon=True)
            try:
                reader.start()
            except RuntimeError:
                return  # No thread to be had: the next list tries again.
            self._index_reader = reader


    def _take_in_file(self) -> None:
        try:
            self._announce(self._take_in_file_rows())
        except Exception:
            shared._log.warning("the registry rows of another process were not read", exc_info=True)


    def _take_in_file_rows(self) -> set[str]:
        """Bring the rows that differ between the file and memory in line with
        their logs. Returns the ids the list shows differently."""
        if not self.root_path.is_dir():
            return set()
        stamp = self._index_stat()
        rows = self._read_index_file()
        if rows is None:
            self._save_index(repair=True)  # This store still has every row.
            return self._take_unannounced()
        with self._index_lock:
            held = dict(self._index)
            changed = {sid: self._index[sid] for sid in self._index_changed if sid in self._index}
            pending = self._index_changed | self._pruned_ids
        deleted = self._deleted_ids()
        shown: set[str] = set()
        for sid, filed in rows.items():
            kept = held.get(sid)
            if sid in deleted or not isinstance(filed, dict):
                continue
            if sid in pending:
                if sid in changed:  # Not in the file yet; its log may hold more by now.
                    self._newest_row(sid, changed[sid], self._log_of(sid))
                continue
            if kept is not None and filed.get("preview") == kept.get("preview") and (
                    _recorded(filed) == _recorded(kept)):
                continue
            log = self._log_of(sid)
            if log is not None and (_listed(filed) or _listed(kept)):
                if self._take_in_row(sid, log, kept, filed):
                    shown.add(sid)
        dropped = [sid for sid in rows if sid in deleted]
        for sid, kept in held.items():
            if sid not in deleted and (sid in rows or sid in pending):
                continue
            log = None if sid in deleted else self._log_of(sid)
            if sid in deleted or (log is not None and not log.exists()):
                dropped.append(sid)
                shown.add(sid)
            elif _listed(kept):
                # The file lost the row of a conversation that is still there.
                with self._index_lock:
                    if sid in self._index:
                        self._index_changed.add(sid)
        if dropped:
            self._drop_rows(dropped)
        self._index_stamp = stamp
        if self._index_dirty:
            self._schedule_index_flush()
        return shown | self._take_unannounced()


    def _take_in_row(
        self, session_id: str, log: shared.SessionLog, kept: shared.Optional[dict],
        filed: shared.Optional[dict] = None,
    ) -> bool:
        """Replace one row with what its log says now. Returns whether the list shows it differently.

        ``kept`` is the row as it was before the log was read: when this
        process changed it meanwhile, its own row is newer and stays.
        """
        try:
            read_at = (str(log.path), log.stat_fingerprint())
            meta = log.read_meta()
        except (OSError, ValueError):
            return False
        base = {**(kept or {}), **(filed or {})}
        if meta:
            row = self._row_of(session_id, meta, base)
        elif filed is not None:
            row = dict(filed)  # Its folder cannot be read from here.
        else:
            return False
        if filed is None and _listed(kept) and row != kept:
            # Of two folders with this id, the store reads the one it resolves to.
            current = self._session_dir(session_id)
            if current != log.path:
                return self._take_in_row(session_id, shared.SessionLog(current), kept, kept)
        if filed is None and not _listed(kept) and not row.get("preview"):
            question = _last_question(log)
            if question:
                row["preview"] = question
        with self._index_lock:
            if self._index.get(session_id) is not kept or session_id in self._index_changed:
                return False
            if kept is None and shared.is_deleted(self.root_path, session_id):
                return False
            if meta:
                self._row_logs[session_id] = read_at
            if row != kept:
                self._index[session_id] = row
            if row != kept if filed is None else _recorded(row) != _recorded(filed):
                self._index_changed.add(session_id)
                if filed is None and not _listed(kept):
                    self._index_previews.add(session_id)
            if not _listed(kept):
                return True
            before, after = self._shown(session_id, kept), self._shown(session_id, row)
            return any(before.get(key) != after.get(key) for key in before.keys() | after.keys())


    def _announce(self, session_ids: set[str]) -> None:
        for session_id in session_ids:
            self._mark_search_dirty(session_id)  # Its messages may have changed with the row.
        if session_ids:
            changes.signal(ROWS_TOPIC, *sorted(session_ids))


    def _first_reconciled_at(self) -> float | None:
        try:
            data = shared.json.loads(shared.read_text_with_retry(self.root_path / _RECONCILED_FILE))
            return float(data["reconciled_at"])
        except (OSError, ValueError, TypeError, KeyError):
            return None


    def _write_first_reconciled(self, at: float, unlisted: int) -> None:
        if self.read_only:
            return
        try:
            shared.atomic_write_text(self.root_path / _RECONCILED_FILE, shared.json.dumps(
                {"reconciled_at": at, "unlisted": unlisted}))
        except OSError:
            shared._log.warning("the time of the first registry sweep was not written", exc_info=True)


    def reconcile_index(self) -> set[str]:
        """Compare every registry row with its conversation's metadata and correct what differs.

        Metadata is read only where the log's size changed since the row was
        made from it. A conversation without a row is added when it was created
        after the first sweep of this store; an older one is counted and stays
        out of the list, and a draft or a deleted one is never added. Returns
        the ids the list shows differently.
        """
        began = shared.time.time()
        first = self._first_reconciled_at()
        self._recall_row_logs()
        shown = self._take_in_file_rows() if self._index_stat() != self._index_stamp else set()
        with self._index_lock:
            held = dict(self._index)
            read = dict(self._row_logs)
        unlisted: set[str] = set()
        read_again = 0
        for sid, log in self._session_logs():
            try:
                read_at = (str(log.path), log.stat_fingerprint())
                kept = held.get(sid)
                if read.get(sid) == read_at:
                    if sid in self._unlisted and not _listed(kept):
                        unlisted.add(sid)
                    continue
                read_again += 1
                if not _listed(kept):
                    meta = log.read_meta()
                    created = _was_created(log, meta)
                    created_at = meta.get("created_at")
                    if not created or first is None or not isinstance(created_at, (int, float)) or created_at <= first:
                        if created:
                            unlisted.add(sid)
                        with self._index_lock:
                            if self._index.get(sid) is kept:
                                self._row_logs[sid] = read_at
                        continue
                if self._take_in_row(sid, log, kept):
                    shown.add(sid)
            except Exception:
                shared._log.warning("the registry row of %s was not checked", sid, exc_info=True)
        if len(unlisted) != len(self._unlisted):
            shared._log.info("%d conversations have a log and no registry row; they stay out of the list",
                             len(unlisted))
        self._unlisted = unlisted
        if first is None:
            self._write_first_reconciled(began, len(unlisted))
        if self._index_dirty:
            self._save_index()
        if read_again >= _ROW_LOGS_AFTER:
            self._keep_row_logs()
        shown |= self._take_unannounced()
        self._announce(shown)
        return shown


    def _recall_row_logs(self) -> None:
        """Once per process: which rows were made from their log as it is now.

        A row counts only while it is the one that was made then and its main
        log has the size and time it had; the sweep reads every other one.
        """
        if self._row_logs_recalled:
            return
        self._row_logs_recalled = True
        try:
            data = shared.json.loads(shared.read_text_with_retry(self.root_path / _ROW_LOGS_FILE))
            if data["code"] != _row_code():
                return
            kept = data["rows"].items()
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            return
        with self._index_lock:
            held = dict(self._index)
        for sid, entry in kept:
            row = held.get(sid)
            try:
                path, sizes, written, digest = entry
                read_at = (path, tuple(sizes))
                if not _listed(row) or digest != _row_digest(row) or written != _main_log_time(path):
                    continue
            except (OSError, ValueError, TypeError):
                continue
            with self._index_lock:
                if self._index.get(sid) is row:
                    self._row_logs.setdefault(sid, read_at)


    def _keep_row_logs(self) -> None:
        if self.read_only:
            return
        with self._index_lock:
            made = [(sid, *read_at, self._index.get(sid)) for sid, read_at in self._row_logs.items()]
        rows = {}
        for sid, path, sizes, row in made:
            if _listed(row):
                try:
                    rows[sid] = [path, list(sizes), _main_log_time(path), _row_digest(row)]
                except OSError:
                    continue
        try:
            shared.atomic_write_text(self.root_path / _ROW_LOGS_FILE,
                                     shared.json.dumps({"code": _row_code(), "rows": rows}))
        except OSError:
            shared._log.debug("what the registry's rows were made from was not written", exc_info=True)


    def _schedule_index_flush(self) -> None:
        if self.read_only:
            return
        with self._index_lock:
            if self._index_background_enabled:
                if self._index_timer is not None:
                    return
                self._index_flush_threads = {
                    thread for thread in self._index_flush_threads if thread.is_alive()
                }
                self._index_timer = shared.threading.Timer(5.0, self._do_deferred_flush)
                self._index_timer.daemon = True
                self._index_flush_threads.add(self._index_timer)
                try:
                    self._index_timer.start()
                except RuntimeError as exc:
                    # Thread exhaustion must not strand dirty state or leave
                    # an unstarted handle that close() cannot join.
                    self._index_flush_threads.discard(self._index_timer)
                    self._index_timer = None
                    shared._log.warning("index timer unavailable; flushing synchronously: %s", exc)
                else:
                    return
        # close() stops background work. Legacy callers can still reuse the
        # filesystem store, but subsequent registry writes are synchronous.
        self._save_index()


    def _do_deferred_flush(self) -> None:
        with self._index_lock:
            if self._index_timer is shared.threading.current_thread():
                self._index_timer = None
            dirty = self._index_dirty
        if dirty:
            self._save_index()


    def _flush_index(self) -> None:
        with self._index_lock:
            threads = tuple(self._index_flush_threads)
            for thread in threads:
                thread.cancel()
            self._index_timer = None
        # Timer.cancel() only prevents callbacks that have not started. Keep
        # handles for in-flight callbacks and join outside both index locks.
        for thread in threads:
            if thread is not shared.threading.current_thread():
                thread.join()
        with self._index_lock:
            self._index_flush_threads.difference_update(
                thread for thread in threads if not thread.is_alive()
            )
            dirty = self._index_dirty
        if dirty:
            self._save_index()


    def _update_index_entry(self, session_id: str, **fields: shared.Any) -> None:
        """Change named fields of one row, for a change that is not in the log."""
        with self._index_lock:
            self._pruned_ids.discard(session_id)
            row = dict(self._index.get(session_id) or {
                "id": session_id, "status": "idle", "pinned": False,
                "archived": False, "unread": False, "origin": None})
            for key, value in fields.items():
                if key == "imported_from":
                    row["origin"] = origin_of(value)
                elif key in self._INDEX_FIELDS or key == "preview":
                    row[key] = value
            if "preview" in fields:
                self._index_previews.add(session_id)
            self._index[session_id] = row
            self._index_changed.add(session_id)
