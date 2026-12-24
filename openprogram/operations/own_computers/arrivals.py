"""Receiving a conversation: its files in parts, then the conversation and its project in one step.

Everything of a move lies in ``own-computers/arriving/<move>/`` until it is
finished. Parts are written where the last one ended, so a broken transfer
goes on. Finishing answers the same when it is asked again, because the
answer can get lost on its way.
"""
from __future__ import annotations

import hashlib
import logging
import threading
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Optional

from openprogram.host._platform.disk_space import has_room, space_of
from openprogram.host._platform.filesystem import read_json_or_none, remove_tree
from openprogram.host.machines import here

from . import answers, conversation, kept, project_files
from .departures import CannotGo, FORGOTTEN_SECONDS

_log = logging.getLogger(__name__)
_OFFER, _RESULT = "offer.json", "result.json"
#: The conversation a finish has begun to make, until its result is written.
_MAKING = "making.json"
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
    kept.forget_old("arriving", FORGOTTEN_SECONDS)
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
            _forget_begun(folder)
            remove_tree(folder)
    return None


def _forget_begun(folder: Path) -> None:
    """Remove the conversation of a finish that ended with the process, half made."""
    begun = read_json_or_none(folder / _MAKING)
    if isinstance(begun, dict):
        conversation.remove(str(begun["session_id"]))


def finish(move_id: str) -> dict[str, Any]:
    """Make the conversation, and put its project in place. All of it, or nothing."""
    folder = _folder(move_id)
    with _finishing:
        done = read_json_or_none(folder / _RESULT)
        if isinstance(done, dict):
            return done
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
    answers.conversations_changed([result["session_id"]], removed=[result["replaced"]] if result["replaced"] else [])
    return result


def _digest(path: Path) -> str:
    try:
        with open(path, "rb") as handle:
            return hashlib.file_digest(handle, "sha256").hexdigest()
    except OSError:
        return ""


def _make(move_id: str, folder: Path, offer: Mapping[str, Any], choice: Optional[Mapping[str, Any]], computer: str) -> dict[str, Any]:
    begun = read_json_or_none(folder / _MAKING)
    before = begun if isinstance(begun, dict) else {}
    if isinstance(conversation.field(str(before.get("session_id")), conversation.FROM), dict):
        # Only the note that it is complete was not written any more.
        return _result(offer, before["session_id"], before.get("project"))
    _forget_begun(folder)
    session_id = conversation.new_id()
    kept.write_json(folder / _MAKING, {**before, "session_id": session_id})
    conversation.unpack(folder / conversation.FILE, session_id)
    try:
        conversation.fit(session_id, conversation.lacking(offer.get("uses") or {}))
        project = before.get("project")     # placed by a finish that ended before the conversation was complete
        if project is None and choice and offer.get("packed"):
            # Last of what can fail: the files that are placed are not taken away again.
            bundle, ignored = folder / project_files.BUNDLE, folder / project_files.IGNORED_FILE
            project = project_files.place(choice, offer["project"], offer["packed"], bundle if bundle.is_file() else None,
                                          name=move_id, session_id=session_id, computer=computer,
                                          ignored=ignored if ignored.is_file() else None)
            kept.write_json(folder / _MAKING, {"session_id": session_id, "project": project})
            _trust_again(offer["project"].get("trusted"), project, offer["packed"])
        db = conversation.store()
        from openprogram.state.store.project.project_store import DEFAULT_PROJECT_ID
        origin = {"computer": computer, "session_id": offer["session_id"], "at": time.time()}
        if offer["project"].get("kind") == "plain" and offer.get("packed"):
            # A folder without Git says by its files alone whether it is still the one this came from.
            origin["project"] = {"project_id": offer["project"].get("project_id") or "", "tree": offer["packed"]["tree"]}
        conversation.tell_the_model(session_id, _told(offer, project, computer))
        db.update_session(session_id, project_id=project["project_id"] if project else DEFAULT_PROJECT_ID, unread=False,
                          **{conversation.FROM: origin})
    except BaseException:
        conversation.remove(session_id)
        raise
    return _result(offer, session_id, project)


def _result(offer: Mapping[str, Any], session_id: str, project: Optional[Mapping[str, Any]]) -> dict[str, Any]:
    """``last`` is the last message that is here, by the count of the computer it came from."""
    return {"session_id": session_id, "title": offer.get("title") or "", "project": project, "last": offer.get("last"),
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


__all__ = ["begin", "drop", "finish", "have", "look", "write_part"]
