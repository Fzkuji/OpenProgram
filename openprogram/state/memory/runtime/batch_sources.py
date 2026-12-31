"""Receipts and live source checks for one incremental memory write."""

from __future__ import annotations

from typing import Any

from .. import policy, project_layer, store
from ..chat_references import citable
from ..management.config import load_memory_config
from ..management.transaction import TransactionError
from ..waiting_turns import (
    IMPORTED_SOURCE,
    WRITTEN_NODE_MARKER,
    WRITTEN_SOURCE_VERSION,
    WRITTEN_WORKSPACES_MARKER,
    current_marker,
    current_workspace_marks,
    source_version,
)
from .state import ChatTurn


def marked_ids(messages: list[dict], workspace_id: str) -> set[str]:
    elsewhere = project_layer.written_elsewhere()
    return {
        str(row["id"]) for row in messages
        if row.get("id") and (
            row.get(WRITTEN_NODE_MARKER) in elsewhere
            or current_marker(row) == workspace_id
        )
    }


def partially_marked_workspaces(
    messages: list[dict], batch: list[ChatTurn] | tuple[ChatTurn, ...],
) -> set[str]:
    """Workspace IDs already recorded on every turn in ``batch`` via partial dual-layer marks."""
    if not batch:
        return set()
    by_id = {str(row.get("id")): row for row in messages if row.get("id")}
    sets: list[frozenset[str]] = []
    for record in batch:
        row = by_id.get(record.message_id)
        if row is None:
            return set()
        sets.append(current_workspace_marks(row))
    return set.intersection(*(set(s) for s in sets)) if sets else set()


def pending_turns(records: list[ChatTurn], messages: list[dict], workspace_id: str) -> list[ChatTurn]:
    """Every unmarked or revised source record on the branch, in chronological order.

    Modern per-node receipts carry ``WRITTEN_SOURCE_VERSION`` on every node of
    a committed batch, so any earlier unmarked node is included instead of
    being stranded. Legacy watermark receipts (carrying only
    ``WRITTEN_NODE_MARKER`` without ``WRITTEN_SOURCE_VERSION``) still cover
    their unmarked ancestors for backwards compatibility.
    """
    from .online import unwritten_turns

    current = marked_ids(messages, workspace_id)
    by_id = {str(row["id"]): row for row in messages if row.get("id")}
    # Check whether the newest marked record is a legacy watermark (no version hash).
    legacy_cut = -1
    for idx in range(len(records) - 1, -1, -1):
        mid = records[idx].message_id
        if mid in current:
            row = by_id.get(mid) or {}
            if WRITTEN_SOURCE_VERSION not in row:
                legacy_cut = idx
            break
    if legacy_cut >= 0:
        revised_earlier = {
            str(row["id"]) for row in messages
            if row.get("id") and row.get(WRITTEN_NODE_MARKER) == workspace_id
            and str(row["id"]) not in current
        }
        earlier = [
            record for record in records[:legacy_cut]
            if record.message_id in revised_earlier
        ]
        suffix = unwritten_turns(records[legacy_cut + 1:], current)
        return earlier + suffix
    return unwritten_turns(records, current)


def _changed() -> TransactionError:
    return TransactionError(
        "CONCURRENT_UPDATE", "memory permissions, source or destination changed during the write",
        retryable=True,
    )


class BatchSources:
    """Only this session's selected rows, reread by ID before use and install."""

    def __init__(self, db: Any, session_id: str, workspace_id: str, messages: list[dict],
                 batch: list[ChatTurn]):
        self.db = db
        self.session_id = session_id
        self.workspace_id = workspace_id
        # Match the destination selected by write_target(), including a
        # project move between entering that scope and selecting the batch.
        self.destination = project_layer.active_root()
        self.marked = False
        rows = [messages[record.ordinal] for record in batch]
        self.versions = {str(row["id"]): source_version(row) for row in rows}
        self.imports = {str(row["id"]) for row in rows if row.get("source") == IMPORTED_SOURCE}
        if len(self.versions) != len(batch):
            raise TransactionError("SOURCE_NOT_ALLOWED", "duplicate source ID in a memory batch")
        # A caller may supply a standalone transcript with no stored
        # session. It can never mark a session created under that name.
        self.stored = any(row.get("session_id") for row in rows) or bool(db.get_session(session_id))

    def _current(self) -> set[str]:
        policy.check(write=True)
        if (project_layer.write_root(self.session_id) != self.destination
                or project_layer.active_root() != self.destination
                or store.workspace_id() != self.workspace_id):
            raise _changed()
        if not self.stored and self.db.get_session(self.session_id):
            raise _changed()
        return self._receipts()

    def _receipts(self) -> set[str]:
        from .. import is_enabled

        receipts = self._stored_receipts() if self.stored else set()
        # A detached writer may have no execution policy. Even then it
        # must obey live settings, including for an empty extraction.
        config = load_memory_config()
        if not is_enabled() or not config.writer_enabled or (
            not config.writer_imported_sessions and not self.imports.isdisjoint(self.versions)
        ):
            raise _changed()
        return receipts

    def _stored_receipts(self) -> set[str]:
        rows = self.db.get_messages_by_id(self.session_id, list(self.versions))
        if len(rows) != len(self.versions):
            raise _changed()
        for row in rows:
            if (row.get("session_id") != self.session_id or not citable(row)
                    or self.versions.get(row.get("id")) != source_version(row)):
                raise _changed()
        return marked_ids(rows, self.workspace_id)

    def select(self, batch: list[ChatTurn]) -> list[ChatTurn]:
        """Remove receipts written after the caller read its branch."""
        for key in self._current():
            del self.versions[key]
        return [record for record in batch if record.message_id in self.versions]

    def validate(self) -> None:
        if self._current() != (set(self.versions) if self.marked and self.stored else set()):
            raise _changed()

    def validate_secondary(self) -> None:
        """Validate source versions, policy, and enablement for a secondary dual-layer leg.

        Runs while ``project_layer.use_personal`` temporarily switches the active
        root away from ``self.destination``, so it checks everything except the
        primary destination pointer.
        """
        policy.check(write=True)
        if not self.stored and self.db.get_session(self.session_id):
            raise _changed()
        if self._receipts() != (set(self.versions) if self.marked and self.stored else set()):
            raise _changed()

    def already_marked_workspaces(
        self,
        batch: list[ChatTurn] | tuple[ChatTurn, ...],
        fallback_messages: list[dict] | None = None,
    ) -> set[str]:
        """Workspace IDs already completed on every turn in ``batch`` from live DB rows."""
        if not batch:
            return set()
        if self.stored:
            rows = self.db.get_messages_by_id(
                self.session_id, [record.message_id for record in batch],
            )
            return partially_marked_workspaces(rows, batch)
        return partially_marked_workspaces(fallback_messages or [], batch)

    def mark_partial_workspace(
        self, batch: tuple[ChatTurn, ...], completed_workspace_id: str,
    ) -> None:
        """Record that ``completed_workspace_id`` finished its leg of a dual-layer write.

        Leaves ``WRITTEN_NODE_MARKER`` unset so the remaining leg still runs if
        this batch retries after a transient failure.
        """
        if not self.stored or not completed_workspace_id:
            return
        try:
            with self.db._conversation_write_lock(self.session_id, timeout=0):
                if self._receipts():
                    raise _changed()
                existing_rows = {
                    str(row.get("id")): row
                    for row in self.db.get_messages_by_id(
                        self.session_id, [r.message_id for r in batch],
                    )
                }
                patches: dict[str, dict[str, Any]] = {}
                for record in batch:
                    row = existing_rows.get(record.message_id) or {}
                    marks = sorted(current_workspace_marks(row) | {completed_workspace_id})
                    patches[record.message_id] = {
                        WRITTEN_WORKSPACES_MARKER: marks,
                        WRITTEN_SOURCE_VERSION: self.versions[record.message_id],
                    }
                self.db.merge_node_metadata_batch(self.session_id, patches)
        except TimeoutError as exc:
            raise _changed() from exc
        except OSError as exc:
            raise TransactionError(
                "COMMIT_REJECTED", "could not persist partial memory workspace marks", retryable=True,
            ) from exc

    def mark(
        self,
        batch: tuple[ChatTurn, ...],
        *,
        completed_workspaces: tuple[str, ...] | None = None,
    ) -> None:
        if self.stored:
            patches = {}
            for record in batch:
                patch: dict[str, Any] = {
                    WRITTEN_NODE_MARKER: self.workspace_id,
                    WRITTEN_SOURCE_VERSION: self.versions[record.message_id],
                }
                if completed_workspaces:
                    patch[WRITTEN_WORKSPACES_MARKER] = sorted(
                        set(completed_workspaces) | {self.workspace_id}
                    )
                patches[record.message_id] = patch
            # A foreground edit can land between validation and the merge.
            # Recheck under the store's lock. Yield immediately to a busy
            # conversation and never hold its lock across workspace edits.
            try:
                with self.db._conversation_write_lock(self.session_id, timeout=0):
                    if self._receipts():
                        raise _changed()
                    self.db.merge_node_metadata_batch(self.session_id, patches)
            except TimeoutError as exc:
                raise _changed() from exc
            except OSError as exc:
                raise TransactionError(
                    "COMMIT_REJECTED", "could not persist memory source marks", retryable=True,
                ) from exc
        self.marked = True
