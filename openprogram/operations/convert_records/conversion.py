"""Bring the conversations of a state directory into the new form, one at a time, and leave the old ones complete.

::

    <state>/conversations/.converting/<name>/      one that is being made, thrown away after a kill
    <state>/conversations/.converting/list.json    what waits, what was refused and why
    <state>/conversations/<name>/                  a finished one
    <state>/conversations-before/<name>/           its old folder, unchanged

The order makes a kill harmless at every place. The new folder takes its name
only after it was compared, closed and brought to the disk, and holds the note
(operation ``conversion``) of the logs it was made from. The old folder moves
last. So where both are found, the note says that the conversation was compared
and only the end is missing, and a folder without it is not touched.
"""
from __future__ import annotations

import errno
import logging
import os
import shutil
import sqlite3
import time
from collections import Counter
from collections.abc import Callable, Collection, Iterable
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any, Iterator, NamedTuple

from openprogram.host._platform import locking
from openprogram.host._platform.filesystem import (
    copy_tree, deep_directory, is_directory_link, plain_path, read_json_or_none, remove_tree, retry_sharing_violation,
    sync_directory, walk, write_json_atomic)
from openprogram.state.store.catalog import open_catalog
from openprogram.state.store.record import old_form
from openprogram.state.store.record.database import Damaged, Deleted, NeedsNewer, StoreError
from openprogram.state.store.record.record import RECORD, Record, folder_name, is_deleted
from openprogram.state.store.record.removal import FORMER

from . import comparison, old_log, places, projects, writing
from .old_files import OldFiles
from .old_view import OldView
from .settle import settle

_log = logging.getLogger(__name__)

WORK, _LIST = old_form.WORK, old_form.LIST
_NOTE = "conversion"
_FULL = (errno.ENOSPC, errno.EDQUOT)
#: What says nothing of the conversation: the disk, another process, memory. It is tried again.
_PASSING = (OSError, MemoryError, sqlite3.Error, StoreError)
#: Seconds until then: the first time, doubled each time after it, and at most.
_AGAIN, _AGAIN_AT_MOST = 300, 24 * 3600
#: What of an old folder is in the record, or can be made again. Everything else in it goes along as it is.
_TAKEN = frozenset({old_log.MAIN_LOG, old_log.AGENT_LOGS, old_log.FUNCTION_LOGS, "checkpoint", "context", "media", "large_nodes",
                    "tool_results", "file_backups", "workdir"})
#: Raised when the converter does something it refused before: what was refused is then tried again.
RULE = 1


class Refused(Exception):
    """The conversation stays as it was. ``differences`` counts what the new form would say otherwise."""

    def __init__(self, reason: str, differences: dict[str, int] | None = None) -> None:
        super().__init__(reason)
        self.reason, self.differences = reason, differences or {}


class Converted(NamedTuple):
    id: str
    state: str                          # converted, refused, deleted, busy: an older program writes it now, or failed: later again
    reason: str = ""
    differences: dict[str, int] = {}
    unusual: dict[str, int] = {}        # what the old form said twice or not at all, and how that was settled


class Step(NamedTuple):
    results: list[Converted]
    more: bool                          # whether something waits that this step did not come to


# -- all of them ----------------------------------------------------------------


def convert_some(state: str | os.PathLike[str], *, first: Iterable[str] = (), seconds: float | None = None,
                 starting: Callable[[Path | None], bool] | None = None) -> Step:
    """Convert what waits, the newest first and before those the ids ``first``, for about so many seconds.

    With 0 seconds it is one conversation. The time counts from the first one: to find what waits takes longer than a
    step where there are thousands. ``starting`` is asked before the logs of each are read: False when a
    program that read them ended by it.
    """
    state = deep_directory(state)       # what an old conversation holds passes Windows' 260 characters
    done: list[Converted] = []
    with _alone(state):
        known = places.sources(state)
        projects.convert_projects(state)
        project_of = projects.named(state)
        found = places.old_conversations(state)
        places.carry_deletions(state, known, found)
        _finish_moves(state)
        for id in [id for id in found if is_deleted(state / places.CONVERSATIONS, id)]:
            places.finish_deletion(state, found.pop(id))
        noted = old_form.noted(state / places.CONVERSATIONS)
        refused = {id: why for id, why in noted["refused"].items() if id in found and why.get("rule") == RULE
                   and why.get("logs") == logs_of(found[id])}
        # Of those with a record, one inside the state directory still has to be put away.
        waiting = {id: folder for id, folder in found.items()
                   if id not in refused and (folder.is_relative_to(state) or not _is_done(state, id, folder))}
        failed = {id: why for id, why in noted["failed"].items() if id in waiting}
        if not noted["begun"]:
            for key, entry in known.items():
                if not entry.get("session_id"):
                    open_catalog(state / places.CONVERSATIONS).leave_out(key, entry)
        opened = [id for id in first if id in waiting]
        order = list(dict.fromkeys((*opened, *(id for id in waiting if failed.get(id, {}).get("again", 0) <= time.time()))))
        # What only has to be put away is in use as a record already.
        in_use = {id for id in waiting if (state / places.CONVERSATIONS / folder_name(id) / RECORD).exists()}
        about = places.listed(state, found)
        _write_list(state, about, waiting.keys() - in_use, refused, failed)
        left = set(order)
        end = None if seconds is None else time.monotonic() + seconds
        for id in order:
            if done and end is not None and time.monotonic() >= end:
                break
            result = _one(state, id, waiting.pop(id), places.of_conversation(known, id), starting, project_of.get(id))
            left.discard(id)
            done.append(result)
            if result.state == "refused":
                refused[id] = {"rule": RULE, "logs": logs_of(found[id]), "reason": result.reason, "differences": result.differences}
            elif result.state in ("busy", "failed"):
                waiting[id] = found[id]
            if result.state == "failed":
                times = failed.get(id, {}).get("times", 0) + 1
                failed[id] = {"times": times, "again": time.time() + min(_AGAIN * 2 ** (times - 1), _AGAIN_AT_MOST), "reason": result.reason}
            else:
                failed.pop(id, None)
            _write_list(state, about, waiting.keys() - in_use, refused, failed)
        places.forget_deleted_messages(state)
    return Step(done, bool(left))


def _one(state: Path, id: str, folder: Path, followed: dict[str, Any],
         starting: Callable[[Path | None], bool] | None, project: str | None) -> Converted:
    try:
        if starting is not None and not starting(max(old_log.log_files(folder), key=lambda path: path.stat().st_size)):
            raise Refused("reading it ended the program")
        return convert(state, id, folder, followed, project)
    except Refused as refusal:
        _log.warning("conversation %s stays in its old form: %s %s", id, refusal.reason, refusal.differences or "")
        return Converted(id, "refused", refusal.reason, refusal.differences)
    except _PASSING as error:
        if _is_full(error):
            raise       # the others would end the same way
        _log.warning("conversation %s was not converted; it is tried again", id, exc_info=True)
        return Converted(id, "failed", type(error).__name__)
    except Exception as error:      # one conversation with something nobody foresaw does not keep the others waiting
        _log.exception("conversation %s was not converted", id)
        return Converted(id, "refused", type(error).__name__)
    finally:
        if starting is not None:
            starting(None)


def _is_full(error: BaseException) -> bool:
    seen: BaseException | None = error
    met: set[int] = set()
    while seen is not None and id(seen) not in met:     # the store may have named it otherwise
        if getattr(seen, "errno", None) in _FULL or getattr(seen, "sqlite_errorcode", 0) & 0xFF == sqlite3.SQLITE_FULL:
            return True
        met.add(id(seen))
        seen = seen.__cause__ or seen.__context__
    return False


def waiting(state: str | os.PathLike[str]) -> list[dict[str, Any]]:
    """What a list shows of the conversations that are not converted yet: ``state`` is ``waiting`` or ``refused``.

    It reads one small file and no conversation, so the Worker may ask at any time.
    """
    noted = old_form.noted(Path(state) / places.CONVERSATIONS)
    return [{**about, "state": "refused" if about.get("id") in noted["refused"] else "waiting",
             **({"reason": why.get("reason")} if (why := {**noted["failed"], **noted["refused"]}.get(about["id"])) else {})}
            for about in noted["conversations"]]


def any_left(state: str | os.PathLike[str]) -> bool:
    """Whether a conversation may still need what an old one names outside its folder. Also true while old folders
    stand and no list tells of them: before the first step, or when the list cannot be read."""
    return bool(waiting(state)) or old_form.any_waits(Path(state) / places.CONVERSATIONS)


def _write_list(state: Path, found: list[dict[str, Any]], waits: Collection[str], refused: dict[str, Any], failed: dict[str, Any]) -> None:
    write_json_atomic(state / places.CONVERSATIONS / WORK / _LIST,
                      {"conversations": [about for about in found if about["id"] in waits or about["id"] in refused],
                       "refused": refused, "failed": failed}, indent=None)     # written after each: thousands of rows


@contextmanager
def _alone(state: Path) -> Iterator[None]:
    """One process converts. What an earlier one was killed over is thrown away."""
    work = state / places.CONVERSATIONS / WORK
    with locking.advisory_lock(work / "lock"):
        for left in work.iterdir():
            if left.is_dir():
                remove_tree(left, ignore_errors=True)       # one with an open file is dealt with when its turn comes
        yield


# -- one ------------------------------------------------------------------------


def convert(state: Path, id: str, folder: Path, followed: dict[str, Any] | None = None, project: str | None = None) -> Converted:
    """Convert one conversation. :class:`Refused` when its new form would not say the same.

    ``project`` is the one the old list of projects gives it (``projects.named``).
    """
    root = state / places.CONVERSATIONS
    target = root / folder_name(id)
    if is_deleted(root, id):
        return Converted(id, "deleted")
    with _nobody_writes(state, id) as free:
        if not free:
            return Converted(id, "busy", "an older program has it open")
        if _is_done(state, id, folder):
            return Converted(id, "converted", _end(state, id, folder))
        if (target / RECORD).exists():
            raise Refused("there is another conversation with this id")
        logs = logs_of(folder)
        work = root / WORK / target.name
        try:
            unusual = make(work, id, folder, followed or {}, project, target)
            if logs_of(folder) != logs:
                return Converted(id, "busy", "it was written meanwhile")
            _take_place(work, target, {"from": plain_path(folder), "logs": logs})
        except BaseException:
            remove_tree(work, ignore_errors=True)
            raise
        return Converted(id, "converted", _end(state, id, folder), unusual=dict(unusual))


def _end(state: Path, id: str, folder: Path) -> str:
    """What follows once the record is in its place. The old folder goes last: while it is there, this is done again.

    The conversation is in use from now on, so what fails here is only named: another program has a file open, or the
    owner deleted the conversation at once.
    """
    try:
        _follow_up(state, id, folder)
    except _PASSING as error:
        _log.warning("the old folder of conversation %s is not put away yet", id, exc_info=True)
        return type(error).__name__
    return ""


def _follow_up(state: Path, id: str, folder: Path) -> None:
    root = state / places.CONVERSATIONS
    record = Record(root / folder_name(id))
    try:
        _relate(root, record)
        open_catalog(root).update(record)       # the search index follows by itself: it finds what is due
    finally:
        record.rest()
    _put_away(state, id, folder)


def make(work: Path, id: str, folder: Path, followed: dict[str, Any], project: str | None = None,
         target: Path | None = None) -> Counter[str]:
    """Write the conversation in ``folder`` as a record in ``work`` and compare them. Nothing in ``folder`` is changed.

    ``target`` is where the caller moves ``work`` to.
    """
    if work.exists():
        remove_tree(work)       # one that cannot go would be written into: this conversation is tried again later
    view = OldView(old_log.read(folder), id)
    settle(view)
    files = OldFiles(folder)
    record = Record(work, session_id=id, create=True)
    followed = {**places.threads_of(view.meta), **followed}
    try:
        plan = writing.write(view, record, files)
        with record.write(durable=False) as w:
            for key, entry in followed.items():
                w.put("source", key, entry)
        record.rest()       # what is compared is what the file holds
        found = comparison.differences(view, record)
        if record.items("source") != followed:
            found["source"] += 1
        if found:
            raise Refused("its new form would differ", dict(found))
        if project is not None:
            with record.write(durable=False) as w:
                w.put("field", "project", project)
            record.rest()
        if view.old.damaged:
            plan.seen["damaged line"] += view.old.damaged
        if files.missing:
            plan.seen["file that is not there"] += files.missing
    finally:
        record.close()
    _copy_beside(folder, work, target or work)
    return plan.seen


def _copy_beside(folder: Path, work: Path, target: Path) -> None:
    """The working folder, what files were before a turn changed them, and whatever else is kept beside a conversation."""
    if (folder / "workdir").is_dir():
        _copy_folder(folder / "workdir", work / "work", target / "work")
    for path in sorted(folder.iterdir()):
        if path.name in _TAKEN or path.suffix == ".lock" or path.name[0] == "." or is_directory_link(path):
            continue
        if path.is_dir():
            _copy_folder(path, work / path.name, target / path.name)
        else:
            _copy(path, work / path.name)
    for source in map(deep_directory, places.recovery_of(folder)):
        for directory, _folders, names in walk(source):
            into = deep_directory(work / "file-undo") / os.path.relpath(directory, source)
            into.mkdir(parents=True, exist_ok=True)
            for name in names:
                if not name.endswith(".lock"):
                    _link(Path(directory, name), into / name)
            sync_directory(into)


def _link(source: Path, target: Path) -> None:
    """A second name for content that is never written again, and a copy of what may be."""
    if source.suffix not in (".json", ".jsonl"):
        try:
            os.link(source, target, follow_symlinks=False)
            return
        except OSError:
            pass    # no links on this file system
    _copy(source, target)


def _copy_folder(source: Path, target: Path, moved_to: Path) -> None:
    """A copy with its links. A junction of Windows that leads into ``source`` leads into the copy, once it is at ``moved_to``."""
    source, target = deep_directory(source), deep_directory(target)     # a working folder passes Windows' 260 characters
    if os.name != "nt" or target.exists():
        shutil.copytree(source, target, symlinks=True, dirs_exist_ok=True, copy_function=_copy)
        return
    copy_tree(source, target, moved_to=moved_to)
    for directory, _folders, names in walk(target):
        for name in names:
            _flush(Path(directory, name))


def _copy(source: Any, target: Any) -> None:
    """A copy that is with the drive before the old folder moves: the flush of the record that follows covers its cache."""
    shutil.copy2(source, target, follow_symlinks=False)
    _flush(target)


def _flush(target: Any) -> None:
    if os.path.islink(target):
        return
    try:
        with open(target, "rb" if os.name == "posix" else "r+b") as copy:
            os.fsync(copy.fileno())
    except PermissionError:
        pass    # Windows flushes only what may be written


def _take_place(work: Path, target: Path, note: dict[str, Any]) -> None:
    record = Record(work)
    with record.write() as w:
        w.operation(_NOTE, "conversion", **note)
    record.files.flush()
    if not record.rest():
        raise Refused("its new form is in use")
    record.close()
    sync_directory(work)
    if os.name == "nt":
        with suppress(OSError):
            os.rmdir(target)        # an empty folder, which a rename replaces on every other system
    try:
        retry_sharing_violation(lambda: os.rename(work, target))
    except OSError as error:
        if target.exists():
            raise Refused("there is another conversation with this id") from error
        raise
    sync_directory(target.parent)


def logs_of(folder: Path) -> list[list[Any]]:
    """The logs of an old conversation and their sizes: they only grow."""
    return [[path.relative_to(folder).as_posix(), path.stat().st_size] for path in old_log.log_files(folder)]


def _is_done(state: Path, id: str, folder: Path) -> bool:
    """Whether the record that stands under this id was made from these logs, and was compared with them."""
    target = state / places.CONVERSATIONS / folder_name(id)
    if not (target / RECORD).exists():
        return False
    record = Record(target)
    try:
        note = record.operation(_NOTE)
    except (Damaged, Deleted, NeedsNewer):
        return False
    finally:
        record.close()
    return note is not None and note.facts.get("logs") == logs_of(folder)


def _put_away(state: Path, id: str, folder: Path) -> None:
    """Move the old folder out of the way. One inside a project's own folder stays: that folder is the owner's."""
    if not folder.is_relative_to(state):
        return
    before = state / FORMER / folder_name(id)
    if before.exists():
        raise Refused(f"there is an older one in {FORMER}")
    before.parent.mkdir(exist_ok=True)
    retry_sharing_violation(lambda: os.rename(folder, before))
    sync_directory(before.parent)
    sync_directory(folder.parent)
    _finish_moves(state, folder.parent)


def _finish_moves(state: Path, *chats: Path) -> None:
    """What the files of a turn were before it goes with the old folder, so that this one stays complete and is deleted whole."""
    for recovery in [path for folder in chats or (state / places.PROJECTS).glob("*/chats")
                     for path in (folder / ".file-recovery").glob("*")]:
        before = state / FORMER / folder_name(recovery.name)
        if before.is_dir() and not (before / ".file-recovery").exists() and not (recovery.parent.parent / recovery.name).exists():
            retry_sharing_violation(lambda recovery=recovery, before=before: os.rename(recovery, before / ".file-recovery"))


@contextmanager
def _nobody_writes(state: Path, id: str) -> Iterator[bool]:
    """Hold the lock the older program wrote under, when there is one."""
    path = state / places.PROJECTS / ".locks" / f"{id.replace('/', '_').replace(chr(92), '_').replace('..', '_')}.lock"
    try:
        handle = open(path, "r+b")
    except OSError:
        yield True
        return
    with handle:
        try:
            locking.flock(handle.fileno(), locking.LOCK_EX | locking.LOCK_NB)
        except OSError:
            yield False
            return
        try:
            yield True
        finally:
            locking.flock(handle.fileno(), locking.LOCK_UN)


def _relate(root: Path, record: Record) -> None:
    """A conversation that began as a copy and the one it was copied from name each other, whichever was converted first."""
    id = record.session_id
    origin = record.item("field", "forked_from")
    if origin is not None:
        _name_fork(root / folder_name(origin["conversation"]), id, origin.get("node"))
        waits = _forks(root)
        waits.setdefault(origin["conversation"], {})[id] = origin.get("node")
        write_json_atomic(root / WORK / "forks.json", waits)
    for copy, node in _forks(root).get(id, {}).items():
        _name_fork(Path(record.folder), copy, node)


def _forks(root: Path) -> dict[str, dict[str, Any]]:
    found = read_json_or_none(root / WORK / "forks.json")
    return found if isinstance(found, dict) else {}


def _name_fork(folder: Path, copy: str, node: Any) -> None:
    if not (folder / RECORD).exists():
        return
    record = Record(folder)
    try:
        if copy not in record.items("fork"):
            with record.write() as w:
                w.put("fork", copy, {"node": node, "created": w.stamp})
    except (Damaged, Deleted, NeedsNewer):
        _log.warning("%s could not be told of its copy", folder)
    finally:
        record.rest()


__all__ = ["Converted", "Refused", "Step", "WORK", "any_left", "convert", "convert_some", "logs_of", "make", "waiting"]
