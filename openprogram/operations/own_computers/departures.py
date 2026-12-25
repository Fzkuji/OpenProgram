"""Handing a conversation over: this computer has it, and the other one, or this one for it, carries it there.

``prepare`` writes what goes into ``own-computers/leaving/<move>/``;
``read_part`` gives it out; ``left`` marks the conversation here once it is
there. A conversation is archived, never deleted: Bring back, or going on
here after all, is always possible.
"""
from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Iterable
from pathlib import Path
from typing import Any, Optional

from openprogram.host._platform.disk_space import has_room
from openprogram.host._platform.filesystem import read_json_or_none, remove_tree
from openprogram.host.machines import here

from . import answers, conversation, kept, project_files

#: Bytes one request carries.
PART = 8 * 1024 * 1024
#: What was packed and never fetched is removed after this long.
FORGOTTEN_SECONDS = 7 * 86400.0
_OFFER = "offer.json"
TOO_LARGE = ("The files of the project that are in no commit are larger than 4 GB, or too many. Move the conversation "
             "alone, or let Git ignore what need not go along.")


class CannotGo(Exception):
    """The conversation cannot be moved now; ``code`` for the clients, the message for people."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code, self.message = code, message


def _place(session_id: str) -> tuple[Any, Optional[str], Optional[str]]:
    """The project, the folder its turns run in, and why the folder's files cannot go."""
    from openprogram.state.store.project import project_store
    from openprogram.state.worktree.store import find_active_for_session

    project = project_store.project_for_session(session_id)
    if project is None or project.is_default:
        return None, None, None
    if not project_store.folder_is_here(project):
        return project, None, "elsewhere"
    worktree = find_active_for_session(session_id)
    folder = worktree.worktree_path if worktree is not None else project.path
    return project, folder, None


def refusal(session_id: str) -> Optional[CannotGo]:
    from openprogram.runtime.conversation.run_control import is_turn_running

    found = conversation.fields(session_id)
    if found.get("private"):
        return CannotGo("private", "A private conversation is not stored, so it cannot be moved.")
    if is_turn_running(session_id):
        return CannotGo("running", "It is working. Stop it or wait until it has answered, then move it.")
    if found.get("channel"):
        return CannotGo("channel", f"It answers messages from {found['channel']}, which arrive at this computer.")
    if not conversation.store().has_nodes(session_id):
        return CannotGo("empty", "It has no messages yet. Start a new conversation on the other computer.")
    return None


def _running_beside(session_id: str) -> int:
    """Commands and sub-agents that still run for the conversation; they stay."""
    from openprogram.runtime.jobs.store import list_jobs
    from openprogram.runtime.jobs.types import TERMINAL_STATUSES
    return sum(job.status not in TERMINAL_STATUSES for job in list_jobs(session_id))


def _scheduled(session_id: str) -> int:
    """Scheduled tasks and reminders set in the conversation that are still to come; they stay, and none runs in an
    archived conversation."""
    from openprogram.runtime.scheduler import service
    return sum(task.get("enabled", True) is not False and (task.get("execution") or {}).get("session_id") == session_id
               and service.once_result(task) is None for task in service.list_tasks())


def describe(session_id: str) -> dict[str, Any]:
    """What a conversation would take along, and what of it stays. Raises ``NoSuchConversation``."""
    found = conversation.fields(session_id)
    refused = refusal(session_id)
    project, folder, why = _place(session_id)
    facts = project_files.describe(folder) if folder else {"kind": why or "none"}
    if project is not None:
        facts.update(project=project.name, project_id=project.id, folder=folder or project.path, trusted=_trusted(folder) if folder else None)
    came_from = found.get(conversation.FROM)
    return {
        "session_id": session_id, "title": found.get("title") or "", "computer": here.own_name(), "system": here.own_system(),
        "size": conversation.size_of(session_id), "uses": conversation.uses(session_id), "project": facts,
        "original": (came_from or {}).get("project") if isinstance(came_from, dict) else None,
        "background": _running_beside(session_id), "scheduled": _scheduled(session_id), "workdirs": len(found.get("workdirs") or ()),
        "refused": {"code": refused.code, "message": refused.message} if refused else None,
    }


def _trusted(folder: str) -> Any:
    """What the person agreed to of the folder's own files, so that the same files need no second answer there:
    ``always`` for all of them, also later ones, ``files`` for the ones that are there."""
    from openprogram.state.store.project import folder_trust

    try:
        if folder_trust.trusted_by_person(folder):
            return "always"
        review = folder_trust.review(folder)
        return "files" if review.agreed and not review.pending and not review.declined else None
    except (OSError, ValueError):
        return None


# --- the files of a move ------------------------------------------------------------------------

def _folder(move_id: str) -> Path:
    if not kept.is_id(move_id):
        raise LookupError(move_id)
    return kept.folder("leaving") / move_id


def prepare(move_id: str, session_id: str, known: Iterable[str], *, with_project: bool,
            ignored: Iterable[str] = ()) -> dict[str, Any]:
    """Pack the conversation, and its project's files unless ``with_project`` is off; ``ignored`` names the files to
    take along although Git ignores them. Asked again, the same answer, unless something changed since."""
    folder = _folder(move_id)
    offer = read_json_or_none(folder / _OFFER)
    facts = describe(session_id)
    if facts["refused"]:
        raise CannotGo(**facts["refused"])
    if (isinstance(offer, dict) and offer.get("last") == conversation.last_number(session_id)
            and (not with_project or offer["project"].get("stamp") == facts["project"].get("stamp"))):
        return offer
    kept.forget_old("leaving", FORGOTTEN_SECONDS)
    with_project = with_project and facts["project"]["kind"] in ("git", "plain")
    if with_project and facts["project"].get("too_large"):
        raise project_files.NotPlaced("too_large", TOO_LARGE)
    # The files are in the package twice for a moment: as Git's objects, and in the bundle made of them.
    if not has_room(folder.parent, 2 * (int(facts["project"].get("bytes") or 0) if with_project else 0) + facts["size"] + 50 * 1024 ** 2):
        raise CannotGo("no_room", f"The disk of {here.own_name()} has no room to pack it.")
    if folder.exists():
        remove_tree(folder)
    folder.mkdir()
    try:
        last = conversation.last_number(session_id)
        conversation.pack(session_id, folder)
        packed = None
        if with_project:
            packed = project_files.pack(facts["project"]["folder"], facts["project"], known, folder)
            project_files.pack_ignored(facts["project"]["folder"], ignored, folder)
        offer = {**facts, "id": move_id, "last": last, "packed": packed,
                 "files": {path.name: _seal(path) for path in sorted(folder.iterdir()) if path.is_file()}}
        kept.write_json(folder / _OFFER, offer)
    except BaseException:
        remove_tree(folder)
        raise
    return offer


def _seal(path: Path) -> dict[str, Any]:
    with open(path, "rb") as handle:
        return {"size": path.stat().st_size, "sha256": hashlib.file_digest(handle, "sha256").hexdigest()}


def read_part(move_id: str, name: str, at: int) -> bytes:
    offer = read_json_or_none(_folder(move_id) / _OFFER)
    if not isinstance(offer, dict) or name not in offer["files"]:
        raise LookupError(name)
    with open(_folder(move_id) / name, "rb") as handle:
        handle.seek(at)
        return handle.read(PART)


def drop(move_id: str) -> None:
    folder = _folder(move_id)
    if folder.exists():
        remove_tree(folder)


def left(move_id: str, session_id: str, *, to: str, computer: str, machine_id: str = "", last_there: int = -1) -> dict[str, Any]:
    """The conversation is on the other computer, up to its message ``last_there``: mark it here and archive it.

    When somebody went on with it here meanwhile it stays as it is, and both exist.
    """
    marked = conversation.field(session_id, conversation.ON)
    if isinstance(marked, dict) and marked.get("move") == move_id:
        drop(move_id)
        return {"archived": True}
    last = conversation.last_number(session_id)
    from openprogram.runtime.conversation.run_control import is_turn_running
    if last_there != last or is_turn_running(session_id):
        drop(move_id)
        return {"archived": False}
    db = conversation.store()
    db.update_session(session_id, **{conversation.ON: {
        "move": move_id, "computer": computer, "machine_id": machine_id, "session_id": to, "at": time.time()}})
    db.set_archived(session_id, True)
    kept.note_left(to, session_id, last)
    drop(move_id)
    answers.conversations_changed([session_id])
    return {"archived": True}


def go_on_here(session_id: str) -> None:
    """Use the copy here after all: it is no longer archived nor marked. The one on the other computer stays."""
    db = conversation.store()
    db.clear_session_field(session_id, conversation.ON, when=lambda _fields: True)
    db.set_archived(session_id, False)
    for move in kept.moves():
        if move.get("session_id") == session_id and move.get("archived"):
            kept.save_move({**move, "archived": False, "used_again": True})
    answers.conversations_changed([session_id])


__all__ = ["CannotGo", "PART", "describe", "drop", "go_on_here", "left", "prepare", "read_part", "refusal"]
