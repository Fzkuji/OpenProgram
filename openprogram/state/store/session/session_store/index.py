"""SessionStore: the list of conversations, which ``catalog.sqlite`` holds.

The catalog makes each row from the record of its conversation and from nothing
else. This store brings a row up to date after each of its own writes; another
process does the same for its writes, so a list is current for all of them.

A conversation that is not converted yet has a row too, with ``old_form`` in it
(``catalog.OLD_FORM``). Whoever opens it gets its record made first.

docs/reference/design/runtime/session/conversation-catalog.html
"""
from __future__ import annotations

from openprogram.host._platform import changes
from openprogram.state.store.catalog import catalog as catalogs
from openprogram.state.store.record import removal
from openprogram.state.store.record.database import StoreError
from openprogram.state.store.record.record import open_record

from . import shared
from ..conversation import Conversation

#: Signalled after each write and deletion of this store: the change log of the catalog names what changed. With ids
#: for conversations to tell whatever the log says, and for those whose row this store saw another process change.
ROWS_TOPIC = "session_rows"
#: Set once a client of this process has its conversation list: work over all
#: conversations waits for it.
first_list_served = shared.threading.Event()


def row_of(conversation: catalogs.Conversation, running: bool) -> dict[str, shared.Any]:
    """A row of the catalog as the clients know it. ``running`` is a live value
    of the process that runs the turn: a node that is not over may be left by one that died."""
    row: dict[str, shared.Any] = {
        "id": conversation.id, "pinned": conversation.pinned, "archived": conversation.archived,
        "unread": conversation.unread, "title": conversation.title or "", "agent_id": conversation.agent or "",
        "source": conversation.source or "", "origin": conversation.more.get("origin"), "project_id": conversation.project,
        **{key: value for key, value in conversation.more.items() if key != "origin"},
        "created_at": (conversation.created or 0) / 1000, "updated_at": (conversation.updated or 0) / 1000,
        "status": "running" if running else "idle" if conversation.status == "running" else conversation.status,
    }
    if conversation.preview:
        row["preview"] = conversation.preview
    return row


class IndexOperations:
    @property
    def catalog(self) -> catalogs.Catalog:
        """The list of this store's conversations, complete."""
        found = catalogs.open_catalog(self.conversations_path)
        if not self._catalog_whole:
            with self._catalog_lock:
                if not self._catalog_whole:
                    if found.compared is None:
                        found.compare()     # the file was just made
                    self._catalog_whole = True
        return found


    def _attach(self) -> None:
        """From the first write on, the catalog says which conversations this process may be writing."""
        if not self._attached:
            self._attached = True
            catalogs.open_catalog(self.conversations_path).attach()


    def _note_written(self, conversation: Conversation) -> None:
        """Bring the row of a conversation up to date after a write of this process."""
        session_id = conversation.session_id
        try:
            catalog = catalogs.open_catalog(self.conversations_path)
            if self._rows_seen is None:
                self._look_from_here(catalog)
            catalog.update(conversation.record)
            row = catalog.conversation(session_id)
            with self._index_lock:
                self._own_rows[session_id] = row
                if conversation.foreign:
                    self._foreign_rows.add(session_id)
        except (StoreError, OSError):
            # The write is done. The row follows when the record is closed, or with the next comparison.
            shared._log.warning("the row of %s is not up to date", session_id, exc_info=True)
        self._mark_search_dirty(session_id)
        changes.signal(ROWS_TOPIC)


    def _look_from_here(self, catalog: catalogs.Catalog) -> None:
        """What others change after this process first showed or wrote a row is told, not what stood before."""
        stamp = catalog.latest()
        with self._index_lock:
            if self._rows_seen is None:
                self._rows_seen = stamp


    def _look_for_other_writers(self) -> None:
        """Signal the rows another process changed since the last look."""
        with self._index_lock:
            since = self._rows_seen
        if since is None:
            self._look_from_here(self.catalog)
            return
        changed = self.catalog.changes(since)
        with self._index_lock:
            self._rows_seen = max(self._rows_seen or 0, changed.stamp)
            own, foreign = self._own_rows, self._foreign_rows
            self._own_rows, self._foreign_rows = {}, set()
        others = {row.id for row in changed.rows if own.get(row.id) != row or row.id in foreign}
        others |= {id for id in changed.gone if id not in own}
        if others:
            for session_id in others:
                self._mark_search_dirty(session_id)
            changes.signal(ROWS_TOPIC, *sorted(others))


    def _rows(self, *, agent_id: shared.Optional[str] = None, source: shared.Optional[str] = None,
              archived: shared.Optional[bool] = None, limit: shared.Optional[int] = None,
              offset: int = 0, with_record: bool = False) -> list[dict[str, shared.Any]]:
        with self._index_lock:
            running = set(self._running_here)
        return [row_of(found, found.id in running) for found in self.catalog.conversations(
            agent=agent_id, source=source, archived=archived, limit=limit, offset=offset, with_record=with_record)]


    def reconcile_index(self) -> set[str]:
        """Look at the conversations whose writer ended without a word, and finish what a deletion
        left. The ids whose row changed. Costs nothing for the others, however many there are."""
        catalog = self.catalog
        if self.read_only:
            return set()
        removal.finish_deletions(self.conversations_path)
        if not self._leftovers_swept:
            self._leftovers_swept = True
            self._sweep_leftovers()
        changed: set[str] = set()
        for session_id in catalog.left_open(in_use=True):
            with self._index_lock:
                if session_id in self._running_here:
                    continue
            before = catalog.conversation(session_id)
            try:
                catalog.settled(open_record(session_id, root=self.conversations_path))
            except (StoreError, FileNotFoundError):
                shared._log.warning("the row of %s was not looked at", session_id, exc_info=True)
                continue
            if catalog.conversation(session_id) != before:
                changed.add(session_id)
        self._look_for_other_writers()
        return changed


    def _sweep_leftovers(self) -> None:
        """What conversations that are gone left beside the records, once for each start: the lock
        files of ids this store does not have, and the file history a stopped deletion kept."""
        shared.sweep_lock_files(shared.stale_lock_files(self.root_path, self.catalog.owners()))
        if self._explicit_root:
            return      # the shadow repositories lie beside the default store only
        try:
            from openprogram.state.store.shadow_git.store import sweep_released
            sweep_released(lambda owner: shared.is_deleted(self.root_path, owner))
        except Exception:  # noqa: BLE001 - it is looked at again with the next start
            shared._log.warning("file history of deleted conversations was not released", exc_info=True)



__all__ = ["IndexOperations", "ROWS_TOPIC", "first_list_served", "row_of"]
