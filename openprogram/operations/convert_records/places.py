"""Where the old conversations are, and what stood beside them: the deleted ones, and what was brought in from other agents.

::

    <state>/projects/<project>/chats/<id>/                 a conversation
    <state>/projects/<project>/chats/.file-recovery/<id>/  the files its turns changed, as they were before
    <state>/projects/.chats-locations.json                 conversations in a project's own folder
    <state>/projects/.chats-index.json                     what a list showed
    <state>/projects/.deleted/<id>                         a deleted conversation
    <state>/projects/.deleted-nodes/<id>/<operation>/      deleted messages, for 24 hours
    <state>/imports/external_sessions.json                 which conversation follows which one of another agent
"""
from __future__ import annotations

import sqlite3
import time
from collections.abc import Collection
from pathlib import Path
from typing import Any

from openprogram.host._platform.filesystem import remove_tree, sync_directory, write_json_atomic
from openprogram.state.store.record import old_ids
from openprogram.state.store.record.database import StoreError
from openprogram.state.store.record.old_form import (
    DELETED_MESSAGES, PROJECTS, RECOVERY, Look, folders, is_presumed, look, names_in, read_json, there, written)
from openprogram.state.store.record.old_imports import sources
from openprogram.state.store.record.record import folder_name
from openprogram.state.store.session.external_import.model import PROVIDER_TO_AGENT

CONVERSATIONS = "conversations"
_KEPT_FOR = 24 * 3600


def old_conversations(state: Path) -> Look:
    """Every conversation of the old form, by id, the one written last first."""
    seen = look(state)
    return seen._replace(found=dict(sorted(seen.found.items(), key=lambda pair: written(pair[1]), reverse=True)))


def recovery_of(folder: Path) -> list[Path]:
    """The folders with what a turn's files were before it."""
    return [path for path in (folder / "file_backups", folder.parent / RECOVERY / folder.name) if there(path) is not None]


# -- what was brought in, and what was deleted ----------------------------------


def by_conversation(known: dict[str, dict[str, Any]]) -> dict[str, dict[str, dict[str, Any]]]:
    """The items of the space ``source`` of each conversation: what it follows, and how far it has read there."""
    found: dict[str, dict[str, dict[str, Any]]] = {}
    for key, entry in known.items():
        if entry.get("session_id"):
            found.setdefault(entry["session_id"], {})[key] = _how_far(entry)
    return found


#: What the entry of a source keeps (``external_import.followed``). The rest told what had been read; a source
#: that went on is compared turn by turn once.
_KEPT = ("path", "turns", "last_node_id", "last_message_at", "imported_at", "file_stamp", "open", "engine")


def _how_far(entry: dict[str, Any]) -> dict[str, Any]:
    kept = {name: entry[name] for name in _KEPT if entry.get(name) is not None}
    signature = entry.get("file_signature")
    if isinstance(signature, list) and len(signature) == 5:
        path, inode, size, written, changed = signature
        kept["file_stamp"] = [[path, written, size, changed, inode]]
    return kept


def threads_of(fields: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """The sessions of other agents its turns ran in, as items of the same space."""
    held = fields.get("harness_threads")
    return {f"{agent}:{record['thread_id']}": {"engine": True}
            for provider, records in (held.items() if isinstance(held, dict) else ())
            if (agent := PROVIDER_TO_AGENT.get(provider)) and isinstance(records, dict)
            for record in records.values() if isinstance(record, dict) and record.get("thread_id")}


def carry_deletions(state: Path, known: dict[str, dict[str, Any]], seen: Look) -> dict[str, list[str]]:
    """Mark in the new form what the owner deleted in the old one, so that nothing brings it back. The new marks: what each
    conversation followed.

    A deletion wrote its own mark first. One that only the list of imports calls deleted is gone when it is nowhere to be
    found, and that is known only when everything could be looked at. When it is found after all, it is in use, and its mark
    goes again: nothing is ever removed because of such a mark. One whose id another conversation has is marked under the id
    it would have come in under.
    """
    root = state / CONVERSATIONS
    marks = root / ".deleted"
    for id in seen.found:
        if is_presumed(root, folder_name(id)):
            (marks / folder_name(id)).unlink()
    followed = by_conversation(known)
    gone = {name: path for name in names_in(state / PROJECTS / ".deleted") if (path := state / PROJECTS / ".deleted" / name).is_file()}
    if not seen.unseen:
        gone.update({entry["session_id"]: None for entry in known.values() if entry.get("deleted") and entry.get("session_id")
                     and entry["session_id"] not in {*gone, *seen.found, *seen.away}})
    made = {}
    for id, path in gone.items():
        if path is None and (there(marks / folder_name(id)) is not None or there(root / folder_name(id)) is not None):
            continue
        own = id if path is None else _to_mark(root, id)
        if own is None:
            continue
        deleted = read_json(path) if path else None
        when = deleted.get("deleted_at") if isinstance(deleted, dict) else None
        _mark(state, own, followed.get(id, {}), when=when if isinstance(when, (int, float)) else None, **({} if path else {"presumed": True}))
        made[own] = list(followed.get(id, {}))
    return made


def _to_mark(root: Path, id: str) -> str | None:
    """Under which id a conversation the former program deleted is still to be marked: the one it would come in under.
    ``None`` when it is marked, when it was converted before it was deleted, or while that cannot be read."""
    own = id
    while True:
        name = folder_name(own)
        if there(root / ".deleted" / name) is not None and not is_presumed(root, name):
            if own != id or not old_ids.was_another(root, name):
                return None
        elif there(root / name) is None:
            return own
        else:
            try:
                if not old_ids.has_record(root, own) or old_ids.note_of(root, own) is not None:
                    return None
            except (OSError, StoreError, sqlite3.Error):
                return None
        own = old_ids.next_id(own)


def mark_deleted(state: Path, id: str, sources: dict[str, Any], forks: Collection[str]) -> None:
    """The mark of a conversation the owner deletes before it was converted. It goes with its old folder."""
    _mark(state, id, sources, forks)
    sync_directory(state / CONVERSATIONS / ".deleted")


def _mark(state: Path, id: str, sources: dict[str, Any], forks: Collection[str] = (), *, when: float | None = None, **more: Any) -> None:
    write_json_atomic(state / CONVERSATIONS / ".deleted" / folder_name(id), {
        "id": id, "deleted": round((time.time() if when is None else when) * 1000), "sources": sources, "forked_from": None,
        "forks": sorted(forks), **more}, durable=True)


def finish_deletion(state: Path, folder: Path) -> None:
    """Remove the old folder of a conversation the owner deleted: the deletion was killed, or came before the conversion."""
    if folder.is_relative_to(state):
        for path in (folder.parent / RECOVERY / folder.name, folder):
            remove_tree(path, ignore_errors=True)       # what is left goes with the upkeep (`removal.finish_deletions`)


def forget_deleted_messages(state: Path) -> int:
    """Remove messages the owner deleted more than 24 hours ago: the old form kept them that long for an undo."""
    before = time.time() - _KEPT_FOR
    removed = 0
    for conversation in folders(state / PROJECTS / DELETED_MESSAGES):
        for operation in folders(conversation):
            if operation.stat().st_mtime < before:
                remove_tree(operation)
                removed += 1
    return removed


__all__ = ["CONVERSATIONS", "PROJECTS", "by_conversation", "carry_deletions", "finish_deletion", "forget_deleted_messages",
           "mark_deleted", "old_conversations", "recovery_of", "sources", "threads_of"]
