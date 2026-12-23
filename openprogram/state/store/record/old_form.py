"""Which conversations are still in the form before this one (``operations/convert_records`` converts them).

::

    listed(root)            # what a list shows of them, from what the former program's list knew
    bring(root, id)         # convert this one now: whoever reads or writes it needs its record

Until one is converted nobody makes another with its id, and no conversation of
another app is brought in: it may be one of those that wait.

Nothing here reads a conversation. Where they are is seen from the names of
folders, and what a list showed of them stands in one small file.

What could not be looked at is never taken for gone: a folder that cannot be
listed, or a project on a drive that is not there now, says nothing of the
conversations in it. Whoever asks for one of them gets the error, and
:func:`look` names them apart.
"""
from __future__ import annotations

import errno
import json
import os
import stat
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any, NamedTuple

from openprogram.host._platform.filesystem import deep_directory, filesystem_path, read_json_or_none, retry_sharing_violation
from openprogram.state.facts import old_conversations

from .database import StoreError
from .record import RECORD, folder_name, is_deleted

#: Where the conversion works, and the list it keeps there of those it refused or could not convert yet.
WORK, LIST = ".converting", "list.json"
#: The logs a conversation consisted of.
MAIN_LOG, AGENT_LOGS = "main.jsonl", "agents"
#: The folders of the former form, inside the state directory.
PROJECTS, CHATS = "projects", "chats"
#: Where the list of the former program is, and which places it had recorded.
_INDEX, _PLACES, _DELETED = ".chats-index.json", ".chats-locations.json", ".deleted"
#: Beside the conversations of a project: what the files of their turns were before, by conversation.
RECOVERY = ".file-recovery"
#: Messages the owner deleted, kept for a day.
DELETED_MESSAGES = ".deleted-nodes"
#: Where a conversation could stand inside the folder of its project.
_IN_PROJECT = (".openprogram", "sessions")
#: Raised when the conversion does something it refused before: what was refused is then tried again.
RULE = 1
#: Why one is not converted whose project is on a drive that is not there now, or was moved.
AWAY = "the folder of its project is not there"
#: One that could never be read holds back imports from other apps until it failed this often. What passes by itself has by then.
_HOLDS_BACK = 3
#: That nothing is at a path. Every other error leaves that open.
_NOT_THERE = {errno.ENOENT, errno.ENOTDIR, errno.ENAMETOOLONG, errno.ELOOP}
#: The same of Windows: a drive that is not ready, a name no file can have, a link that leads nowhere.
_NOT_THERE_ON_WINDOWS = {21, 123, 1921}


class StillOld(StoreError):
    """The conversation is there, and is not converted yet. ``reason`` when it was refused."""

    def __init__(self, session_id: str, reason: str = "") -> None:
        super().__init__(f"conversation {session_id} is not converted yet{': ' + reason if reason else ''}")
        self.session_id, self.reason = session_id, reason


# -- looking --------------------------------------------------------------------


def _is_missing(error: OSError) -> bool:
    return error.errno in _NOT_THERE or getattr(error, "winerror", None) in _NOT_THERE_ON_WINDOWS


def there(path: str | os.PathLike[str]) -> os.stat_result | None:
    """What is at this path, ``None`` when nothing is. When that cannot be seen it raises ``OSError``."""
    try:
        return os.stat(filesystem_path(path))
    except ValueError:
        return None         # no path can be written like this
    except OSError as error:
        if _is_missing(error):
            return None
        raise


def _is_folder(path: Path) -> bool:
    found = there(path)
    return found is not None and stat.S_ISDIR(found.st_mode)


def names_in(folder: Path) -> list[str]:
    """The names in a folder, none when it is not there. When they cannot be listed it raises ``OSError``."""
    try:
        return sorted(os.listdir(filesystem_path(folder)))
    except OSError as error:
        if _is_missing(error):
            return []
        raise


def folders(folder: Path) -> list[Path]:
    """The folders in a folder, as :func:`names_in`."""
    try:
        with os.scandir(filesystem_path(folder)) as entries:
            return sorted(folder / entry.name for entry in entries if entry.name[0] != "." and entry.is_dir())
    except OSError as error:
        if _is_missing(error):
            return []
        raise


def read_json(path: Path) -> Any:
    """The JSON value in a file of the former program, ``None`` when there is no such file or it holds something else.

    When it cannot be read it raises ``OSError``: it would count as empty otherwise.
    """
    def read() -> bytes:
        with open(filesystem_path(path), "rb") as file:
            return file.read()
    try:
        return json.loads(retry_sharing_violation(read))
    except ValueError:
        return None
    except OSError as error:
        if _is_missing(error):
            return None
        raise


# -- where they are -------------------------------------------------------------


class Look(NamedTuple):
    found: dict[str, Path]          # each conversation of the old form by id, also what is left of one that has a record or was deleted
    away: dict[str, Path]           # recorded in the folder of a project that is not there now
    unseen: dict[Path, OSError]     # what could not be looked at: there may be more


def look(state: Path) -> Look:
    """Where every conversation of the old form is."""
    all = Look({}, {}, {})
    for _ in _look(state, all):
        pass
    return all


def _look(state: Path, all: Look) -> Iterator[tuple[str, Path]]:
    """Fill ``all`` and name each conversation as it is found."""
    def inside(folder: Path) -> list[Path]:
        try:
            return folders(folder)
        except OSError as error:
            all.unseen[folder] = error
            return []
    try:
        recorded = _recorded(state)
    except OSError as error:
        all.unseen[state / PROJECTS / _PLACES], recorded = error, {}
    for project in inside(state / PROJECTS):
        for folder in inside(project / CHATS):
            # A move that was killed can leave a conversation in two projects: the recorded place is the one in use.
            in_use = Path(str(recorded.get(folder.name) or "")).parts[-3:] == folder.parts[-3:]
            if (in_use or folder.name not in all.found) and _has_logs(folder):
                all.found[folder.name] = folder
                yield folder.name, folder
    for id in recorded:
        if id not in all.found and (folder := _in_project(recorded, id)) is not None:
            if _has_logs(folder):
                all.found[id] = folder
                yield id, folder
            elif _is_away(folder):
                all.away[id] = folder


def place_of(state: Path, id: str) -> Path | None:
    """The place :func:`look` gives this one. It costs a look at each project, not at each conversation.

    When something cannot be looked at it raises ``OSError``.
    """
    if not id or id[0] == "." or os.path.basename(id) != id:
        return None
    recorded = _recorded(state)
    found = [folder for project in folders(state / PROJECTS)
             if _is_folder(folder := project / CHATS / id) and _has_logs(folder)]
    in_use = Path(str(recorded.get(id) or "")).parts[-3:]
    if found:
        return next((folder for folder in found if folder.parts[-3:] == in_use), found[0])
    folder = _in_project(recorded, id)
    return folder if folder is not None and _has_logs(folder) else None


def is_away(state: Path, id: str) -> bool:
    """Whether it stands in the folder of a project that is not there now."""
    folder = _in_project(_recorded(state), id)
    return folder is not None and _is_away(folder)


#: The places as they were read last, and which file that was: every conversation somebody opens is looked for there.
_places_read: tuple[tuple[Any, ...], dict[str, Any]] | None = None


def _recorded(state: Path) -> dict[str, Any]:
    global _places_read
    path = state / PROJECTS / _PLACES
    info = there(path)
    if info is None:
        return {}
    file, known = (str(path), info.st_ino, info.st_size, info.st_mtime_ns), _places_read
    if known is not None and known[0] == file:
        return known[1]
    recorded = read_json(path)
    recorded = recorded if isinstance(recorded, dict) else {}
    _places_read = file, recorded
    return recorded


def _in_project(recorded: dict[str, Any], id: str) -> Path | None:
    # A path outside this state directory that is no project's own folder is from before it was copied or moved.
    folder = Path(str(recorded.get(id) or "")).expanduser()
    return deep_directory(folder) if folder.parts[-3:-1] == _IN_PROJECT else None


def _is_away(folder: Path) -> bool:
    return there(folder.parents[len(_IN_PROJECT)]) is None


def log_files(folder: Path) -> list[Path]:
    """The logs of a conversation. When they cannot be listed it raises ``OSError``: it would be converted without them."""
    agents = folder / AGENT_LOGS
    return [path for path in (folder / MAIN_LOG, *(agents / name for name in names_in(agents) if name.endswith(".jsonl")))
            if there(path) is not None]


def logs_of(folder: Path) -> list[list[Any]]:
    """The logs of a conversation and their sizes: they only grow."""
    return [[path.relative_to(folder).as_posix(), os.stat(filesystem_path(path)).st_size] for path in log_files(folder)]


def _has_logs(folder: Path) -> bool:
    try:
        return bool(log_files(folder))
    except OSError:
        return True         # something is there: whoever converts it says why it cannot be read


def written(folder: Path) -> float:
    """When it was last written to; 0 when that cannot be seen."""
    try:
        return max((path.stat().st_mtime for path in log_files(folder)), default=0.0)
    except OSError:
        return 0.0


def _has_record(root: Path, id: str) -> bool:
    return there(root / folder_name(id) / RECORD) is not None


def _is_only_old(root: Path, id: str) -> bool:
    """Whether an old folder is all there is of a conversation: no record was made of it, and nobody deleted it."""
    return not (_has_record(root, id) or is_deleted(root, id) and not is_presumed(root, folder_name(id))
                or there(root.parent / PROJECTS / _DELETED / id) is not None)


# -- deleted ones ---------------------------------------------------------------


def is_presumed(root: Path, name: str) -> bool:
    """Whether the only thing that calls the conversation with this folder name deleted is the list of imports.

    The former program marked a conversation before it deleted it. One that only this list names is gone, as long as
    it is not found somewhere: then it is in use, and its mark was wrong.
    """
    mark = read_json(root / ".deleted" / name)
    return isinstance(mark, dict) and bool(mark.get("presumed"))


# -- which ones wait ------------------------------------------------------------


def noted(root: str | os.PathLike[str]) -> dict[str, Any]:
    """What the conversion could not convert, and why; ``begun`` is False before its first step."""
    found = read_json_or_none(Path(root) / WORK / LIST)
    return {"begun": isinstance(found, dict),
            **{name: (found.get(name) if isinstance(found, dict) else None) or {} for name in ("refused", "failed")}}


def still_refused(why: dict[str, Any], folder: Path) -> bool:
    """Whether what the conversion said of this one holds: neither its logs nor the rules have changed since."""
    try:
        return why.get("rule") == RULE and why.get("logs") == logs_of(folder)
    except OSError:
        return True     # its logs cannot be seen now, so nothing says that they changed


def held_back(told: dict[str, Any], id: str, folder: Path) -> bool:
    """Whether the background leaves this one alone: it was refused, or failed a short while ago."""
    refused, failed = told["refused"].get(id), told["failed"].get(id) or {}
    return refused is not None and still_refused(refused, folder) or failed.get("again", 0) > time.time()


def any_waits(root: str | os.PathLike[str]) -> bool:
    """Whether a conversation of another app may belong to one that waits. Nothing is brought in until then.

    One that was refused or failed counts only when it could not be read so far: of the others it is noted what they
    follow (``old_imports.follower_of``).
    """
    root = Path(root)
    told, all = noted(root), Look({}, {}, {})

    def may_follow_it(id: str) -> bool:
        failed = told["failed"].get(id)
        return id not in told["refused"] if failed is None else "sources" not in failed and failed.get("times", 0) < _HOLDS_BACK
    return any(may_follow_it(id) and _is_only_old(root, id) for id, _folder in _look(root.parent, all)) or bool(all.unseen)


def due(root: str | os.PathLike[str]) -> float | None:
    """When the conversion has something to try again, 0 for now; ``None`` when nothing waits for it."""
    root = Path(root)
    told, seen = noted(root), look(root.parent)
    times = [(told["failed"].get(id) or {}).get("again", 0.0) for id, folder in seen.found.items() if _is_only_old(root, id)
             and ((why := told["refused"].get(id)) is None or not still_refused(why, folder))]
    return min(times, default=0.0 if seen.unseen else None)


def needs_a_pass(root: str | os.PathLike[str]) -> bool:
    """Whether the conversion has something to do: a conversation to convert or an old folder to put away, the old
    list of projects, or what was deleted or brought in then."""
    root = Path(root)
    state, told = root.parent, noted(root)
    try:
        if not told["begun"] and any(there(state / name) is not None for name in (f"{PROJECTS}/{_DELETED}", "imports")):
            return True
        if isinstance(read_json(project_lists(state)[0]), dict) or folders(state / PROJECTS / DELETED_MESSAGES):
            return True
    except OSError:
        return True
    seen = look(state)
    return bool(seen.unseen) or any(_has_work(root, told, id, folder) for id, folder in seen.found.items())


def _has_work(root: Path, told: dict[str, Any], id: str, folder: Path) -> bool:
    if held_back(told, id, folder):
        return False
    if _is_only_old(root, id):
        return True
    # What is left of one that has a record stays in the folder of a project, and is put away anywhere else.
    # What is left of a deleted one goes with the upkeep (`removal.finish_deletions`), once its mark is in the new form.
    return folder.is_relative_to(root.parent) and not is_deleted(root, id)


def any_left(root: str | os.PathLike[str]) -> bool:
    """Whether there is one without a record, also one that was refused, or one nobody can look at now."""
    root, all = Path(root), Look({}, {}, {})
    return any(_is_only_old(root, id) for id, _folder in _look(root.parent, all)) or bool(all.unseen) or any(
        _is_only_old(root, id) for id in all.away)


def is_old(root: str | os.PathLike[str], session_id: str) -> bool:
    """Whether this conversation is there in the old form only.

    When that cannot be seen it raises ``OSError``: nobody may make another one in its place.
    """
    root = Path(root)
    return _is_only_old(root, session_id) and (
        place_of(root.parent, session_id) is not None or is_away(root.parent, session_id))


def listed(root: str | os.PathLike[str], seen: Look | None = None) -> dict[str, dict[str, Any]]:
    """What a list shows of each conversation there is in the old form only, as the former program's list had it.

    ``old_form`` is ``waiting`` or ``refused``, with ``reason`` where one is known. One that list did not have shows
    nothing: it is a draft, or was left out. When there is no such list, or the conversation was refused, it is shown by its
    id and the time of its logs. ``seen`` is a :func:`look` the caller has.
    """
    root = Path(root)
    seen = seen or look(root.parent)
    found = {id: folder for id, folder in {**seen.away, **seen.found}.items() if _is_only_old(root, id)}
    if not found:
        return {}
    told, project_of = noted(root), named(root.parent)
    index = read_json(root.parent / PROJECTS / _INDEX)
    rows = {}
    for id, folder in found.items():
        about = index.get(id) if isinstance(index, dict) else None
        about = {key: value for key, value in (about if isinstance(about, dict) else {}).items() if value is not None}
        if not about.get("created_at") and (not isinstance(index, dict) or id in told["refused"]):
            # The time of one that is away is not known: it is older than the list of the places.
            info = there(folder) or there(root.parent / PROJECTS / _PLACES)
            at = written(folder) or (info.st_mtime if info is not None else 0)
            about = {"created_at": at, "updated_at": at, **about,
                     **({} if about.get("title") or about.get("preview") else {"title": id})}
        why = told["refused"].get(id) or told["failed"].get(id) or {}
        reason = AWAY if id in seen.away else why.get("reason")
        rows[id] = {**about,
                    "project": project_of.get(id) or (folder.parent.parent.name if folder.parent.name == CHATS else None),
                    "old_form": "refused" if id in told["refused"] else "waiting", **({"reason": reason} if reason else {})}
    return rows


def named(state: str | os.PathLike[str]) -> dict[str, str]:
    """The project the old list of projects gives each conversation. It is what counted, not the field of the conversation."""
    of: dict[str, str] = {}
    for path in project_lists(Path(state)):
        for id, facts in (found if isinstance(found := read_json(path), dict) else {}).items():
            for session_id in (facts.get("session_ids") if id and isinstance(facts, dict) else None) or ():
                of.setdefault(session_id, id)
    return of


def project_lists(state: Path) -> tuple[Path, Path]:
    """The old list of projects, before and after ``convert_projects`` put it away."""
    from .removal import FORMER

    return state / PROJECTS / "projects.json", state / FORMER / "projects.json"


# -- one that is wanted now -----------------------------------------------------


def bring(root: str | os.PathLike[str], session_id: str) -> bool:
    """Convert this conversation if it is there in the old form only; whether there is a record of it now.

    ``False`` when there is no such conversation. :class:`StillOld` when it
    stays in its old form, and ``OSError`` when nobody can see whether it is
    there: nobody is told that it is not there.
    """
    root = Path(root)
    if not is_old(root, session_id):
        return _has_record(root, session_id)
    if place_of(root.parent, session_id) is None:
        raise StillOld(session_id, AWAY)
    if old_conversations.convert(root, session_id):
        return True
    if not is_old(root, session_id):    # it was deleted, or somebody else converted it
        return _has_record(root, session_id)
    told = noted(root)
    raise StillOld(session_id, ((told["refused"].get(session_id) or told["failed"].get(session_id) or {}).get("reason") or ""))


__all__ = ["AGENT_LOGS", "AWAY", "CHATS", "DELETED_MESSAGES", "LIST", "Look", "MAIN_LOG", "PROJECTS", "RECOVERY", "RULE", "WORK", "StillOld",
           "any_left", "any_waits", "bring", "due", "folders", "held_back", "is_away", "is_old", "is_presumed", "listed", "log_files",
           "logs_of", "look", "named", "names_in", "needs_a_pass", "noted", "place_of", "project_lists", "read_json", "still_refused",
           "there", "written"]
