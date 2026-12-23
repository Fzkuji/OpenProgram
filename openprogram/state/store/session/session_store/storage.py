"""SessionStore: where a conversation is, and opening it to read or to write."""
from __future__ import annotations

from openprogram.state.store.record import old_form
from openprogram.state.store.record.database import Deleted, StoreError
from openprogram.state.store.record.record import folder_name, id_of, open_record, record_at
from openprogram.state.store.snapshot.checkpoint.operations import FileOperations
from openprogram.state.store.snapshot.checkpoint import CheckpointStore

from . import shared
from ..change_notices import check_may_write
from ..conversation import Conversation, being_written
from ..files.placement import conversations_of
from ..files.session_lock import session_lock_available
from ..reading.one_look import LOOKED


def is_session_id(session_id: shared.Any) -> bool:
    """Whether this names a session's folder and nothing outside the store."""
    return (
        isinstance(session_id, str)
        and bool(session_id)
        and session_id != "."
        and ".." not in session_id
        and not any(mark in session_id for mark in ("/", "\\", "\x00"))
    )


class StorageOperations:
    @property
    def conversations_path(self) -> shared.Path:
        """The folder of the records; the catalog and the search index are beside it."""
        return conversations_of(self.root_path)


    def _session_dir(self, session_id: str) -> shared.Path:
        """The folder of a conversation, whether it is there or not."""
        return self.conversations_path / folder_name(session_id)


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


    def _open(self, session_id: str, *, create_if_missing: bool = False) -> shared.Optional[tuple[Conversation, Conversation]]:
        """The conversation as ``(to write, to read)``, one object; None when there is none.

        It is opened for this call and reads what it is asked for: nothing of
        it stays in memory. Inside a write of this thread it is the
        conversation of that write.
        """
        if not is_session_id(session_id):
            return None
        if create_if_missing and self.read_only:
            raise shared.ReadOnlyStoreError(f"session {session_id} was opened for writing")
        folder = self._session_dir(session_id)
        writing = being_written(shared.os.path.join(folder, "record.sqlite"))
        if writing is not None:
            return writing, writing
        held = LOOKED.held
        if held is not None:
            if create_if_missing:
                held.pop((self, session_id), None)      # it is about to be written through another object
            elif (known := held.get((self, session_id))) is not None:
                return known, known
        if shared.os.path.islink(folder):
            return None     # what it leads to belongs to somebody else
        try:
            if create_if_missing:
                check_may_write(session_id)     # before there is a file
                if not (folder / "record.sqlite").exists() and old_form.is_old(self.conversations_path, session_id):
                    raise old_form.StillOld(f"conversation {session_id} is not converted yet")
                self._attach()
            record = open_record(session_id, create=create_if_missing, root=self.conversations_path)
        except (FileNotFoundError, Deleted):
            return None
        conversation = Conversation(record, session_id, read_only=self.read_only, written=self._note_written)
        try:
            if conversation.notice_foreign():
                with self._index_lock:
                    self._foreign_rows.add(session_id)
            self._recover_rewind(conversation, folder)
        except (FileNotFoundError, Deleted):
            return None     # its owner removed it meanwhile
        if held is not None and not create_if_missing:
            held[self, session_id] = conversation
        return conversation, conversation


    def _recover_rewind(self, conversation: Conversation, folder: shared.Path) -> None:
        """Take back a rewind a process left half way, before anyone reads the conversation.

        Costs one look at the record. One under way is left to who began it: that one holds the conversation.
        """
        session_id = conversation.session_id
        if conversation.settled or (self, session_id) in shared._REWIND_RECOVERY_SESSIONS.get() \
                or not FileOperations(conversation).left():
            return
        journal = CheckpointStore(folder)
        if self.read_only:
            if journal.has_unfinished_rewind():
                raise shared.UnfinishedRewindError(
                    f"a rewind of session {session_id} did not finish, and a read-only store cannot finish it")
            return
        if journal.rewind_under_way() or not session_lock_available(
                session_id, root=self.root_path if self._explicit_root else None):
            return
        from .. import rewind_recovery

        rewind_recovery.recover_session_rewinds(session_id, store=self)


    def _document(self, directory: shared.Path, name: str) -> shared.Optional[str]:
        pair = self._open(self._id_in(directory))
        return None if pair is None else pair[0].document(name)


    @staticmethod
    def _id_in(directory: shared.Path) -> str:
        name = shared.Path(directory).name
        return record_at(directory).session_id if "%%" in name else id_of(name)


    def read_index(self, session_id: str, reader):
        """``reader(conversation)``, or None for no session. The reader changes nothing."""
        pair = self._open(session_id)
        return reader(pair[1]) if pair else None


    def _conversation_write_lock(self, session_id: str, *, timeout: shared.Optional[float] = None):
        """The conversation's write lock: its process lock, then its flock."""
        return shared.session_interprocess_lock(
            session_id, timeout=timeout,
            root=self.root_path if self._explicit_root else None,
        )


    @shared.contextmanager
    def _head_file_lock(self, session_log: Conversation, *, durable: bool = True):
        """One write of the conversation: its lock, then one transaction of its record.

        Everything inside is written together or not at all, and reads inside
        see it. A second one inside is part of the first.
        """
        session_id = session_log.session_id
        if self.read_only:
            raise shared.ReadOnlyStoreError(f"session {session_id} was to be written")
        self._attach()
        with self._conversation_write_lock(session_id):
            if shared.is_deleted(self.root_path, session_id):
                raise RuntimeError(f"session deleted: {session_id}")
            with session_log.writing(durable=durable):
                yield


    @shared.contextmanager
    def _opened_for_write(self, session_id: str, *, durable: bool = True):
        """The conversation inside one write of it, or None for no session."""
        pair = self._open(session_id)
        if pair is None:
            yield None  # No lock file is made for a session nobody created.
            return
        with self._head_file_lock(pair[0], durable=durable):
            yield pair


    def _store_meta(self, session_log: Conversation, idx: Conversation, meta: dict, *, lists: bool = False,
                    **_row: shared.Any) -> None:
        """Write the session's fields, which the caller read inside the write it is in.

        ``lists``: a write that puts a conversation in the list, its creation
        and its messages. One whose settings were chosen before its first
        message is a draft until then.
        """
        del idx
        if lists and meta.get("created_at") is None:
            meta["created_at"] = meta.get("updated_at") or shared.time.time()
        session_log.write_meta(meta)


    def _update_meta(self, session_log: Conversation, idx: Conversation, mutate,
                     **row: shared.Any) -> shared.Any:
        """Read-modify-write the session's fields in one transaction.

        ``mutate(meta)`` changes the fields it owns and returns
        ``(write, value)``; nothing is written when ``write`` is false.
        """
        with self._head_file_lock(session_log):
            meta = session_log.read_meta()
            write, value = mutate(meta)
            if write:
                self._store_meta(session_log, idx, meta, **row)
            return value


    def _session_fields(self, session_id: str) -> shared.Optional[dict]:
        """The session's fields for a reader that needs no messages; None for no session."""
        pair = self._open(session_id)
        return None if pair is None else pair[1].read_meta()


    def session_workdir(self, session_id: str) -> shared.Optional[shared.Path]:
        """Path of the per-session scratch workdir, made when it is asked for.
        None if the session doesn't exist yet."""
        if not is_session_id(session_id) or not shared.session_looks_present(self._session_dir(session_id)):
            return None
        workdir = self._session_dir(session_id) / "work"
        if not self.read_only:
            workdir.mkdir(exist_ok=True)
        return workdir


    def invalidate_cache(self, session_id: str) -> None:
        """Look now for what another process wrote, and tell who follows this conversation."""
        self._open(session_id)


__all__ = ["StorageOperations", "StoreError", "is_session_id"]
