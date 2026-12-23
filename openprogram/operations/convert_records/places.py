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

import json
import os
import time
from collections.abc import Collection, Iterator
from pathlib import Path
from typing import Any

from openprogram.host._platform.filesystem import deep_directory, read_json_or_none, remove_tree, write_json_atomic
from openprogram.state.store.record.record import folder_name
from openprogram.state.store.session.external_import.model import PROVIDER_TO_AGENT

from .old_log import log_files

PROJECTS = "projects"
CONVERSATIONS = "conversations"
_CHATS = "chats"
_RECOVERY = ".file-recovery"
_DELETED_MESSAGES = ".deleted-nodes"
_KEPT_FOR = 24 * 3600
#: Where a conversation could stand inside the folder of its project.
_IN_PROJECT = (".openprogram", "sessions")


def old_conversations(state: Path) -> dict[str, Path]:
    """Every conversation of the old form, by id, the one written last first."""
    projects = state / PROJECTS
    found: dict[str, Path] = {}
    written: dict[str, float] = {}
    recorded = read_json_or_none(projects / ".chats-locations.json")
    recorded = recorded if isinstance(recorded, dict) else {}
    for project in _folders(projects):
        for folder in _folders(project / _CHATS):
            # A move that was killed can leave a conversation in two projects: the recorded place is the one in use.
            in_use = Path(str(recorded.get(folder.name) or "")).parts[-3:] == folder.parts[-3:]
            if (in_use or folder.name not in found) and (logs := log_files(folder)):
                found[folder.name], written[folder.name] = folder, _written(logs)
    for id, location in recorded.items():
        # A path outside this state directory that is no project's own folder is from before it was copied or moved.
        folder = Path(str(location)).expanduser()
        if id not in found and folder.parts[-3:-1] == _IN_PROJECT and (logs := log_files(deep_directory(folder))):
            found[id], written[id] = deep_directory(folder), _written(logs)
    return dict(sorted(found.items(), key=lambda pair: written[pair[0]], reverse=True))


def _folders(folder: Path) -> list[Path]:
    try:
        with os.scandir(folder) as entries:
            return sorted(Path(entry.path) for entry in entries if entry.name[0] != "." and entry.is_dir())
    except OSError:
        return []


def _written(logs: list[Path]) -> float:
    return max(path.stat().st_mtime for path in logs)


def recovery_of(folder: Path) -> list[Path]:
    """The folders with what a turn's files were before it."""
    return [path for path in (folder / "file_backups", folder.parent / _RECOVERY / folder.name) if path.is_dir()]


def listed(state: Path, waiting: dict[str, Path]) -> list[dict[str, Any]]:
    """What a list shows of conversations that wait, from what the old list knew."""
    index = read_json_or_none(state / PROJECTS / ".chats-index.json")
    index = index if isinstance(index, dict) else {}
    return [{"id": id, "project_id": folder.parent.parent.name if folder.parent.name == _CHATS else None,
             **{key: value for key, value in (index.get(id) or {}).items() if value is not None and key != "id"}}
            for id, folder in waiting.items()]


# -- what was brought in, and what was deleted ----------------------------------


def sources(state: Path) -> dict[str, dict[str, Any]]:
    """The conversations of other agents by ``<agent>:<id>``, as the last program knew them."""
    folder = state / "imports"
    ledger = read_json_or_none(folder / "external_sessions.json") or read_json_or_none(folder / "external_sessions.backup.json")
    found = ledger.get("sources") if isinstance(ledger, dict) else None
    found = {key: entry for key, entry in found.items() if isinstance(entry, dict)} if isinstance(found, dict) else {}
    for change in _lines(folder / "external_sessions.journal.jsonl"):
        key, entry = change.get("key"), change.get("entry")
        if isinstance(key, str) and isinstance(entry, dict):
            found[key] = entry
        elif isinstance(key, str):
            found.pop(key, None)
    return found


def _lines(path: Path) -> Iterator[dict[str, Any]]:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, ValueError):
        return
    for line in text.splitlines():
        try:
            value = json.loads(line)
        except ValueError:
            continue    # cut off by a kill
        if isinstance(value, dict):
            yield value


def of_conversation(known: dict[str, dict[str, Any]], id: str) -> dict[str, dict[str, Any]]:
    """The items of the space ``source``: what a conversation follows, and how far it has read there."""
    return {key: _how_far(entry) for key, entry in known.items() if entry.get("session_id") == id}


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


def carry_deletions(state: Path, known: dict[str, dict[str, Any]], there: Collection[str] = ()) -> int:
    """Mark in the new form what the owner deleted in the old one, so that nothing brings it back; how many marks are new.

    A deletion wrote its own mark first. One of ``there`` that only the list of imports calls deleted is still in use.
    """
    marks = state / CONVERSATIONS / ".deleted"
    gone = {path.name: path for path in (state / PROJECTS / ".deleted").glob("*") if path.is_file()}
    gone.update({entry["session_id"]: Path() for entry in known.values()
                 if entry.get("deleted") and entry.get("session_id") and entry["session_id"] not in {*gone, *there}})
    made = 0
    for id, path in gone.items():
        mark = marks / folder_name(id)
        if mark.exists() or (state / CONVERSATIONS / mark.name).exists():
            continue
        deleted = (read_json_or_none(path) or {}) if path.name else {}
        when = deleted.get("deleted_at") if isinstance(deleted, dict) else None
        marks.mkdir(parents=True, exist_ok=True)
        write_json_atomic(mark, {
            "id": id, "deleted": round((when if isinstance(when, (int, float)) else time.time()) * 1000),
            "sources": of_conversation(known, id), "forked_from": None, "forks": []}, durable=True)
        made += 1
    return made


def finish_deletion(state: Path, folder: Path) -> None:
    """Remove the old folder of a conversation the owner deleted: the deletion was killed, or came before the conversion."""
    if folder.is_relative_to(state):
        for path in (folder.parent / _RECOVERY / folder.name, folder):
            remove_tree(path, ignore_errors=True)       # what is left is tried again at the next step


def forget_deleted_messages(state: Path) -> int:
    """Remove messages the owner deleted more than 24 hours ago: the old form kept them that long for an undo."""
    before = time.time() - _KEPT_FOR
    removed = 0
    for conversation in _folders(state / PROJECTS / _DELETED_MESSAGES):
        for operation in _folders(conversation):
            if operation.stat().st_mtime < before:
                remove_tree(operation)
                removed += 1
    return removed


__all__ = ["CONVERSATIONS", "PROJECTS", "carry_deletions", "finish_deletion", "forget_deleted_messages", "listed", "of_conversation",
           "old_conversations", "recovery_of", "sources", "threads_of"]
