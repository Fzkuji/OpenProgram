"""Receiving a conversation: its files in parts, then the conversation and its project in one step.

Everything of a move lies in ``own-computers/arriving/<move>/`` until it is
finished. Parts are written where the last one ended, so a broken transfer
goes on. Finishing answers the same when it is asked again, because the
answer can get lost on its way.

The process can end in the middle of finishing. ``making.json`` says how far
it was, and until the last step the conversation is in no list. The next
Worker goes on with it (:func:`go_on`), or whoever asks to finish it again.
"""
from __future__ import annotations

import hashlib
import logging
import os
import threading
import time
import uuid
from collections.abc import Mapping
from contextlib import suppress
from pathlib import Path
from typing import Any, Optional

from openprogram.host._platform.disk_space import has_room, space_of
from openprogram.host._platform.filesystem import read_json_or_none, remove_tree
from openprogram.host.machines import here

from . import answers, conversation, kept, project_files
from .departures import CannotGo, FORGOTTEN_SECONDS

_log = logging.getLogger(__name__)
_OFFER, _RESULT = "offer.json", "result.json"
#: How far a finish is, until its result is written: the conversation, the worktree it began, the project that is in
#: place, and which process does it.
_MAKING = "making.json"
_PROCESS = uuid.uuid4().hex
_FILES = {conversation.FILE, project_files.BUNDLE, project_files.IGNORED_FILE}
_finishing = threading.Lock()


def look(offered: Mapping[str, Any]) -> dict[str, Any]:
    """Where a conversation described by ``departures.describe`` would go here, and what it would lack."""
    facts = offered.get("project") or {}
    space = space_of(kept.folder("arriving"))
    return {
        "computer": here.own_name(), "system": here.own_system(), "lacking": conversation.lacking(offered.get("uses") or {}),
        "places": project_files.places(facts, offered.get("original"))
        if facts.get("kind") in ("git", "plain") and not facts.get("too_large") else None,
        "free": space.free if space else None,
    }


def _folder(move_id: str) -> Path:
    if not kept.is_id(move_id):
        raise LookupError(move_id)
    return kept.folder("arriving") / move_id


def begin(offer: Mapping[str, Any], choice: Optional[Mapping[str, Any]], computer: str) -> dict[str, int]:
    """Take on a move. ``choice`` is where its project goes. Returns what is here of each file already."""
    kept.forget_old("arriving", FORGOTTEN_SECONDS, _forget_begun)
    folder = _folder(str(offer.get("id")))
    files = offer.get("files")
    if not isinstance(files, dict) or not set(files) <= _FILES or conversation.FILE not in files:
        raise CannotGo("invalid", "The other computer offered something this version cannot read.")
    if (folder / _RESULT).exists():
        # It is here, and only the answer that said so was lost: nothing is sent again, whatever was added since.
        return {name: int(file["size"]) for name, file in files.items()}
    total = sum(int(file["size"]) for file in files.values())
    if not has_room(folder.parent, 2 * total + 200 * 1024 ** 2):
        raise CannotGo("no_room", f"The disk of {here.own_name() or 'the other computer'} has no room for it.")
    before = read_json_or_none(folder / _OFFER)
    if folder.exists() and (not isinstance(before, dict) or before["offer"].get("files") != files):
        with _finishing:
            if _finish_placed(folder) is not None:
                return {name: int(file["size"]) for name, file in files.items()}
            _forget_begun(folder)
            remove_tree(folder)
    folder.mkdir(exist_ok=True)
    kept.write_json(folder / _OFFER, {"offer": dict(offer), "choice": dict(choice) if choice else None, "computer": computer})
    return have(str(offer["id"]))


def _stated(move_id: str) -> dict[str, Any]:
    found = read_json_or_none(_folder(move_id) / _OFFER)
    if not isinstance(found, dict):
        raise LookupError(move_id)
    return found


def have(move_id: str) -> dict[str, int]:
    """How much of each file is here."""
    files = _stated(move_id)["offer"]["files"]
    return {name: path.stat().st_size if (path := _folder(move_id) / name).is_file() else 0 for name in files}


def write_part(move_id: str, name: str, at: int, data: bytes) -> int:
    """Add a part; one that does not begin where the file ends changes nothing. Returns the size that is here."""
    files = _stated(move_id)["offer"]["files"]
    if name not in files:
        raise LookupError(name)
    path = _folder(move_id) / name
    size = path.stat().st_size if path.is_file() else 0
    if at != size or size + len(data) > int(files[name]["size"]):
        return size
    with open(path, "ab") as handle:
        handle.write(data)
    return size + len(data)


def drop(move_id: str) -> Optional[dict[str, Any]]:
    """Put a move away. One that is here already stays, and its result is the answer."""
    folder = _folder(move_id)
    with _finishing:
        done = read_json_or_none(folder / _RESULT)
        if isinstance(done, dict):
            return done
        if folder.exists():
            if (done := _finish_placed(folder)) is not None:
                return done
            _forget_begun(folder)
            remove_tree(folder)
    return None


def _begun(folder: Path) -> dict[str, Any]:
    found = read_json_or_none(folder / _MAKING)
    return found if isinstance(found, dict) and not (folder / _RESULT).exists() else {}


def _is_complete(begun: Mapping[str, Any]) -> bool:
    """Whether the conversation has everything, so that only the result was not written."""
    session_id = begun.get("session_id")
    return bool(session_id) and isinstance(conversation.field(str(session_id), conversation.FROM), dict)


def _forget_begun(folder: Path) -> None:
    """Remove what a finish that ended with the process had begun."""
    begun = _begun(folder)
    if not begun or _is_complete(begun):
        return
    conversation.remove(str(begun["session_id"]))
    if begun.get("worktree") and not begun.get("project"):
        project_files.forget_worktree(begun["worktree"])


def _finish_placed(folder: Path) -> Optional[dict[str, Any]]:
    """The files of the project were in place when the process ended, and are not taken away again: only the rest of
    that move can be done. None when it was not so far, or it cannot be done."""
    begun = _begun(folder)
    if not begun.get("project") and not _is_complete(begun):
        return None
    try:
        result = _finish(folder.name)
    except Exception:  # noqa: BLE001 - the move begins anew, or is given up
        _log.warning("the move %s could not be completed", folder.name, exc_info=True)
        return None
    _tell(result)
    return result


def go_on() -> None:
    """Complete what a process that ended had begun to make here; once, so that nothing it fails at is tried at each
    start. After that it waits for the person, who can try again on the computer that works."""
    from openprogram.host._platform.processes import process_alive

    kept.forget_old("arriving", FORGOTTEN_SECONDS, _forget_begun)
    for folder in sorted(kept.folder("arriving").iterdir()):
        with _finishing:    # the other computer may ask for it at the same moment
            begun = _begun(folder) if kept.is_id(folder.name) else {}
            process = begun.get("process")
            if (not begun or begun.get("went_on") or begun.get("failed") or begun.get("run") == _PROCESS
                    or isinstance(process, int) and process != os.getpid() and process_alive(process)):
                continue
            kept.write_json(folder / _MAKING, {**begun, "went_on": True})
            try:
                result = _finish(folder.name)
            except Exception:  # noqa: BLE001 - said to the person who tries again
                _log.warning("the move %s could not be completed", folder.name, exc_info=True)
                continue
        _tell(result)
        from . import moves
        moves.arrived_here(folder.name, result)


def finish(move_id: str) -> dict[str, Any]:
    """Make the conversation, and put its project in place. All of it, or nothing."""
    folder = _folder(move_id)
    with _finishing:
        done = read_json_or_none(folder / _RESULT)
        if isinstance(done, dict):
            return done
        result = _finish(move_id)
    _tell(result)
    return result


def _tell(result: Mapping[str, Any]) -> None:
    answers.conversations_changed([result["session_id"]], removed=[result["replaced"]] if result["replaced"] else [])


def _finish(move_id: str) -> dict[str, Any]:
    folder = _folder(move_id)
    stated = _stated(move_id)
    offer, choice = stated["offer"], stated["choice"]
    for name, file in offer["files"].items():
        if _digest(folder / name) != file["sha256"]:
            (folder / name).unlink(missing_ok=True)
            raise CannotGo("damaged", "A file arrived damaged. Try again.")
    result = _make(move_id, folder, offer, choice, stated.get("computer") or "")
    kept.write_json(folder / _RESULT, result)
    for name in offer["files"]:
        (folder / name).unlink(missing_ok=True)
    return result


def _digest(path: Path) -> str:
    try:
        with open(path, "rb") as handle:
            return hashlib.file_digest(handle, "sha256").hexdigest()
    except OSError:
        return ""


def _make(move_id: str, folder: Path, offer: Mapping[str, Any], choice: Optional[Mapping[str, Any]], computer: str) -> dict[str, Any]:
    begun = _begun(folder)
    session_id = str(begun.get("session_id") or "")
    if _is_complete(begun):
        # Only the note that it is complete was not written any more.
        return _result(offer, session_id, begun.get("project"))
    if not session_id or not conversation.field(session_id, conversation.ARRIVING):
        # A process that ended in the middle of the conversation left nothing of it that can be used.
        conversation.remove(session_id)
        session_id = conversation.new_id()
    if begun.get("worktree") and not begun.get("project"):
        project_files.forget_worktree(begun["worktree"])
    at = {"session_id": session_id, "project": begun.get("project"), "completed": begun.get("completed"),
          "went_on": begun.get("went_on"), "process": os.getpid(), "run": _PROCESS}

    def note(**facts: Any) -> None:
        at.update(facts)
        kept.write_json(folder / _MAKING, at)
    note()
    try:
        if session_id != begun.get("session_id"):
            conversation.unpack(folder / conversation.FILE, session_id)
        conversation.fit(session_id, conversation.lacking(offer.get("uses") or {}))
        project = at["project"]     # placed by a finish that ended before the conversation was complete
        if choice and offer.get("packed"):
            # Last of what can fail: the files that are placed are not taken away again.
            bundle, ignored = folder / project_files.BUNDLE, folder / project_files.IGNORED_FILE
            again = project is not None
            if project is None:
                project = project_files.place(choice, offer["project"], offer["packed"], bundle if bundle.is_file() else None,
                                              name=move_id, session_id=session_id, computer=computer, scratch=folder, note=note)
            if not at["completed"]:
                project = project_files.complete(project, ignored if ignored.is_file() else None, session_id, again=again)
                _trust_again(offer["project"].get("trusted"), project, offer["packed"])
                note(project=project, completed=True)
        db = conversation.store()
        from openprogram.state.store.project.project_store import DEFAULT_PROJECT_ID
        origin = {"computer": computer, "session_id": offer["session_id"], "at": time.time()}
        if offer["project"].get("kind") == "plain" and offer.get("packed"):
            # A folder without Git says by its files alone whether it is still the one this came from.
            origin["project"] = {"project_id": offer["project"].get("project_id") or "", "tree": offer["packed"]["tree"]}
        conversation.tell_the_model(session_id, _told(offer, project, computer))
        db.update_session(session_id, project_id=project["project_id"] if project else DEFAULT_PROJECT_ID, unread=False,
                          **{conversation.FROM: origin, conversation.ARRIVING: False})
    except BaseException:
        if at["project"] is None:
            conversation.remove(session_id)
        with suppress(OSError):
            note(failed=True)
        raise
    return _result(offer, session_id, project)


def _result(offer: Mapping[str, Any], session_id: str, project: Optional[Mapping[str, Any]]) -> dict[str, Any]:
    """``last`` is the last message that is here, by the count of the computer it came from, and ``tree`` its files."""
    return {"session_id": session_id, "title": offer.get("title") or "", "project": project, "last": offer.get("last"),
            "tree": (offer.get("packed") or {}).get("tree"),
            "lacking": conversation.lacking(offer.get("uses") or {}), "replaced": _replace(offer["session_id"], session_id)}


def _replace(old_there: str, session_id: str) -> str:
    """The conversation came back: the archived one here that it went on from is in it word for word, and goes."""
    left = kept.left_as(old_there)
    before = str(left.get("session_id") or "")
    if not before or not isinstance(conversation.field(before, conversation.ON), dict):
        return ""
    try:
        if conversation.last_number(before) != left.get("last") or not conversation.holds_all_of(session_id, before):
            return ""
        conversation.remove(before)
    except Exception:  # noqa: BLE001 - it stays in the archive
        _log.warning("the former copy %s was not removed", before, exc_info=True)
        return ""
    return before


def _trust_again(answer: Any, project: Mapping[str, Any], packed: Mapping[str, Any]) -> None:
    """What the person agreed to on the other computer holds for the same files here.

    A project that was here keeps its own answer about its other files, and about later ones.
    """
    from openprogram.state.store.project import folder_trust

    folder = project["folder"]
    try:
        if answer == "always" and project["how"] == "new":
            folder_trust.decide(folder, "always")
        elif answer:
            top, names = project_files.brought(folder, packed)
            names.update((project.get("ignored") or {}).get("written") or ())
            review = folder_trust.review(folder)
            below = Path(review.folder)     # of a worktree, the folder of the main checkout
            main = Path(folder_trust.main_place(top.resolve()))
            same = {file.path: file.sha256 for file in review.pending
                    if (place := below / file.path).is_relative_to(main) and place.relative_to(main).as_posix() in names}
            if same:
                folder_trust.decide(folder, "files", same)
    except (OSError, ValueError):
        _log.debug("the answer about %s was not taken over", folder, exc_info=True)


def _told(offer: Mapping[str, Any], project: Optional[Mapping[str, Any]], computer: str) -> str:
    was = offer["project"].get("folder")
    lines = [f"This conversation was moved from the computer {computer or 'another one'} ({offer.get('system') or 'unknown system'}) "
             f"to this one, {here.own_name()} ({here.own_system()}). Paths, running commands, terminals and programs named above "
             "belong to the other computer."]
    if project:
        lines.append(f"The project folder is {project['folder']} here (there: {was}), with its commits and uncommitted changes."
                     + (f" It is a worktree on the branch {project['branch']}." if project["how"] == "worktree" else ""))
        came = project.get("ignored") or {}
        stayed = [name for name in offer["project"].get("ignored") or () if name not in (came.get("written") or ())]
        if stayed:
            lines.append("Files Git ignores were not moved: " + ", ".join(stayed) + ".")
        if came.get("kept"):
            lines.append("These were here already and are the ones of this computer: " + ", ".join(came["kept"]) + ".")
        if offer["project"].get("nested"):
            lines.append("Git repositories inside the folder were not moved: " + ", ".join(offer["project"]["nested"]) + ".")
    elif was:
        lines.append(f"Its project folder {was} was not moved.")
    return "\n".join(lines)


__all__ = ["begin", "drop", "finish", "go_on", "have", "look", "write_part"]
