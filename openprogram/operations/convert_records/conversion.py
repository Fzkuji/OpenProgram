"""Bring the conversations of a state directory into the new form and leave the old ones complete.

::

    <state>/conversations/.converting/<name>/      one that is being made, thrown away after a kill
    <state>/conversations/.converting/<name>.lock  held by the process that converts it
    <state>/conversations/.converting/list.json    what was refused or failed, and why
    <state>/conversations/.converting/ids.json     which ones came in under a new id
    <state>/conversations/<name>/                  a finished one
    <state>/conversations-before/<name>/           its old folder, unchanged

The order makes a kill harmless at every place. The new folder takes its name
only after it was compared, closed and brought to the disk, and holds the note
(operation ``conversion``) of the logs it was made from. The old folder moves
last. So where both are found, the note says that the conversation was compared
and only the end is missing, and a folder without it is not touched: another
conversation has that id, and the old one comes in under a new one, which
follows from its own (``record/old_ids.py``). Its record names it in the same
way, so it comes in once, however often this is killed. Then all that name it
are told the new id.

What cannot be read is never taken for empty: a log, a folder or a list whose
reading fails makes that conversation or that step fail, and it is tried again.
Only the files a person or a program put beside the messages do not decide over
them: the note names those that were left out.

Several processes convert at once, each conversation in one of them. Nothing of
one that is being made has to survive a power cut, so its writes wait for no
disk; all of it is brought there together before it takes its name.
"""
from __future__ import annotations

import errno
import logging
import os
import sqlite3
import time
from collections import Counter
from collections.abc import Callable, Iterable
from contextlib import contextmanager, nullcontext, suppress
from pathlib import Path
from typing import Any, Iterator, NamedTuple

from openprogram.host._platform import locking
from openprogram.host._platform.filesystem import (
    deep_directory, plain_path, read_json_or_none, remove_tree, retry_sharing_violation, sync_directory, walk,
    write_json_atomic)
from openprogram.state.store.catalog import open_catalog
from openprogram.state.store.project.former_list import convert_projects
from openprogram.state.store.record import old_form, old_ids, reading
from openprogram.state.store.record.database import Damaged, Deleted, NeedsNewer, StoreError, flush_file
from openprogram.state.store.record.record import RECORD, Record, folder_name, is_deleted, visit
from openprogram.state.store.record.old_form import held_back, logs_of, still_refused
from openprogram.state.store.record.removal import FORMER, discard_new, remove_former
from openprogram.state.store.session.files.session_lock import lock_file_current

from . import comparison, links, old_log, places, writing
from .beside import Beside
from .old_files import OldFiles
from .old_view import OldView, is_root
from .settle import settle

_log = logging.getLogger(__name__)

WORK, _LIST = old_form.WORK, old_form.LIST
_NOTE = old_ids.NOTE
_FULL = (errno.ENOSPC, errno.EDQUOT)
#: What says nothing of the conversation: the disk, another process, memory. It is tried again.
_PASSING = (OSError, MemoryError, sqlite3.Error, StoreError)
#: Seconds until then: the first time, doubled each time after it, and at most.
_AGAIN, _AGAIN_AT_MOST = 300, 24 * 3600
#: How long the conversion of one that somebody opened waits for whoever just looks at its lock.
_PATIENCE = 5.0
#: Bytes of logs above which the background converts one at a time: each is held in memory several times over.
_LARGE = 100_000_000
#: So many of the files that were left out are named in the note.
_NAMED = 100
#: Locks beside those of the conversations, whose names begin otherwise: for one of those logs, and for ``forks.json``.
_LARGE_LOCK, _FORKS_LOCK = _SHARED = (".large", ".forks")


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
    sources: list[str] | None = None    # of one that stays: which conversations of other agents it follows, where it could be read
    now: str = ""                       # the id it has now, where another conversation has its own


class Step(NamedTuple):
    results: list[Converted]
    more: bool                          # whether something waits that this step did not come to


# -- all of them ----------------------------------------------------------------


def convert_some(state: str | os.PathLike[str], *, first: Iterable[str] = (), seconds: float | None = None,
                 starting: Callable[[Path | None], bool] | None = None, rest: float = 0.0) -> Step:
    """Convert the ids ``first``, then what waits, the newest first, for about so many seconds.

    With 0 seconds it is only ``first``, or one conversation without it. The time counts from the first one: to find
    what waits takes longer than a step where there are thousands. ``starting`` is asked before the logs of each
    are read: False when a program that read them ended by it. ``rest`` is how long it pauses for each second of
    processor time; what it waited for the disk counts as pause. Other processes may do the same meanwhile.
    """
    state = deep_directory(state)       # what an old conversation holds passes Windows' 260 characters
    first = list(dict.fromkeys(first))
    done = [result for id in first if (result := _opened(state, id, starting)) is not None]
    if first and seconds == 0:
        return Step(done, old_form.any_waits(state / places.CONVERSATIONS))
    with _alone(state):
        waits = _prepare(state)
    end = None if seconds is None else time.monotonic() + seconds
    left = [id for id in waits.folders if id not in first]
    while left and not (done and end is not None and time.monotonic() >= end):
        id = left.pop(0)
        began, cpu = time.monotonic(), time.process_time()
        with _one_large(state, waits.folders[id]) as free, _claimed(state, folder_name(id)) if free else nullcontext(False) as claimed:
            result = _next(state, id, waits, starting) if claimed else None     # else another process does it
        if result is not None:
            done.append(result)
            if left and rest:
                cpu = time.process_time() - cpu
                time.sleep(max(0.0, cpu * rest - (time.monotonic() - began - cpu)))
    _tell_all(state)
    return Step(done, bool(left))


class _Waiting(NamedTuple):
    folders: dict[str, Path]            # the one written last first
    followed: dict[str, dict[str, Any]]
    project_of: dict[str, str]


def _prepare(state: Path) -> _Waiting:
    """Everything that is not about one conversation, and which ones wait. Once in a step: it looks at all of them."""
    root = state / places.CONVERSATIONS
    for name in {path.name if path.is_dir() else path.stem for path in (root / WORK).iterdir()
                 if path.is_dir() or path.suffix == ".lock" and path.stem not in _SHARED}:
        with _claimed(state, name) as claimed:
            if claimed and (root / WORK / name).is_dir():
                remove_tree(root / WORK / name, ignore_errors=True)    # whoever made it was killed; an open file is met in its turn
    known = places.sources(state)
    convert_projects(state)
    seen = places.old_conversations(state)
    found = seen.found
    for folder, error in seen.unseen.items():
        _log.warning("%s cannot be looked at: conversations in it wait, and nothing counts as deleted meanwhile (%s)", folder, error)
    for id, followed in places.carry_deletions(state, known, seen).items():
        open_catalog(root).forget(id, followed)
    _finish_moves(state)
    for id in [id for id in found if old_form.was_deleted(state, id)
               or is_deleted(root, id) and not old_ids.was_another(root, folder_name(id))]:
        places.finish_deletion(state, found.pop(id))
    noted = old_form.noted(root)
    if not noted["begun"]:
        for key, entry in known.items():
            if not entry.get("session_id"):
                open_catalog(root).leave_out(key, entry)
    # Of one that cannot be found now it stays noted, unless everything could be looked at.
    kept = {**seen.away, **(dict.fromkeys((*noted["refused"], *noted["failed"])) if seen.unseen else {}), **found}
    _write_noted(root, {id: why for id, why in noted["refused"].items() if id in kept and (id not in found or still_refused(why, found[id]))},
                 {id: why for id, why in noted["failed"].items() if id in kept})
    places.forget_deleted_messages(state)
    noted, named = old_form.noted(root), old_form.named(state)
    open_catalog(root).note_old(seen)
    return _Waiting({id: folder for id, folder in found.items() if not held_back(noted, id, folder)
                     # Of those with a record, one inside the state directory still has to be put away.
                     and (folder.is_relative_to(state) or old_form.waits(root, id, folder) is not False)},
                    places.by_conversation(known), named)


@contextmanager
def _one_large(state: Path, folder: Path) -> Iterator[bool]:
    """Hold the lock for large logs if this one is large. ``False`` while another process converts one: it comes to
    this one too, so nobody waits here with a conversation somebody may open."""
    try:
        large = sum(size for _name, size in logs_of(folder)) > _LARGE
    except OSError:
        large = False
    if not large:
        yield True
        return
    with open(state / places.CONVERSATIONS / WORK / f"{_LARGE_LOCK}.lock", "a+b") as handle:
        try:
            locking.flock(handle.fileno(), locking.LOCK_EX | locking.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            locking.flock(handle.fileno(), locking.LOCK_UN)


def _next(state: Path, id: str, waits: _Waiting, starting: Callable[[Path | None], bool] | None) -> Converted | None:
    """Convert one of those that waited, unless another process came to it since."""
    folder = waits.folders[id]
    if held_back(old_form.noted(state / places.CONVERSATIONS), id, folder):
        return None
    with suppress(OSError):     # the conversion says what is wrong with it
        if not old_log.log_files(folder):
            return None
    return _noted(state, folder, _one(state, id, folder, waits.followed.get(id, {}), starting, waits.project_of.get(id)))


def _opened(state: Path, id: str, starting: Callable[[Path | None], bool] | None) -> Converted | None:
    """Convert the conversation somebody waits for. It looks for this one alone. ``None``: there is nothing to do."""
    if old_form.place_of(state, id) is None:
        return None
    with _claimed(state, folder_name(id), wait=True):        # another process may be at it, and then it is done
        folder = old_form.place_of(state, id)
        if folder is None or not folder.is_relative_to(state) and old_form.waits(state / places.CONVERSATIONS, id, folder) is False:
            return None
        why = old_form.noted(state / places.CONVERSATIONS)["refused"].get(id)
        if why is not None and still_refused(why, folder):
            return None
        followed = places.by_conversation(places.sources(state)).get(id, {})
        return _noted(state, folder, _one(state, id, folder, followed, starting, old_form.named(state).get(id), patience=_PATIENCE))


def convert_here(root: str | os.PathLike[str], id: str) -> bool:
    """Convert one conversation in this process, for a program that opens it without a Worker; whether it has a record."""
    root = Path(root)
    convert_some(root.parent, first=[id], seconds=0)
    return (root / folder_name(id) / RECORD).exists()


def remove(root: str | os.PathLike[str], id: str) -> None:
    """Delete a conversation that is there in the old form only, as its owner asked."""
    state = deep_directory(Path(root).parent)
    with _claimed(state, folder_name(id), wait=True):        # one that is being converted is finished first
        if not old_form.is_old(root, id):
            return
        folder = old_form.place_of(state, id)       # `None`: it is in the folder of a project that is not there now
        followed = places.by_conversation(places.sources(state)).get(id, {})
        places.mark_deleted(state, id, followed, _forks(Path(root)).get(id, {}))
        open_catalog(root).forget(id, followed)
        if folder is not None:
            places.finish_deletion(state, folder)


def _one(state: Path, id: str, folder: Path, followed: dict[str, Any],
         starting: Callable[[Path | None], bool] | None, project: str | None, *, patience: float = 0.0) -> Converted:
    about = _About()
    try:
        if starting is not None and not starting(max(old_log.log_files(folder), key=lambda path: path.stat().st_size)):
            raise Refused("reading it ended the program")
        return convert(state, id, folder, followed, project, patience=patience, about=about)
    except Refused as refusal:
        _log.warning("conversation %s stays in its old form: %s %s", id, refusal.reason, refusal.differences or "")
        return Converted(id, "refused", refusal.reason, refusal.differences, sources=about.sources)
    except _PASSING as error:
        if _is_full(error):
            raise       # the others would end the same way
        _log.warning("conversation %s was not converted; it is tried again", id, exc_info=True)
        return Converted(id, "failed", _name_of(error), sources=about.sources)
    except Exception as error:      # one conversation with something nobody foresaw does not keep the others waiting
        _log.exception("conversation %s was not converted", id)
        return Converted(id, "refused", type(error).__name__, sources=about.sources)
    finally:
        if starting is not None:
            starting(None)


def _name_of(error: BaseException) -> str:
    """The error by its kind, and the file it is about."""
    path = getattr(error, "filename", None)
    return f"{type(error).__name__}: {os.path.basename(plain_path(path))}" if isinstance(path, str) and path else type(error).__name__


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
    """The conversations that are not converted yet, newest first: ``state`` is ``waiting`` or ``refused``."""
    rows = old_form.listed(Path(state) / places.CONVERSATIONS)
    return [{**{name: value for name, value in about.items() if name not in ("old_form", "project")},
             "id": id, "state": about["old_form"], "project_id": about["project"]}
            for id, about in sorted(rows.items(), key=lambda row: row[1].get("updated_at") or 0, reverse=True)]


# -- what is noted of them --------------------------------------------------------


def _noted(state: Path, folder: Path, result: Converted) -> Converted:
    """Note one that was refused or failed, and forget what was noted of another, in the list and in its row."""
    root, id = state / places.CONVERSATIONS, result.id
    stays = result.state in ("refused", "failed")
    if not stays and not any(id in old_form.noted(root)[name] for name in ("refused", "failed")):
        return result
    follows = {} if result.sources is None else {"sources": result.sources}
    with _alone(state):
        noted = old_form.noted(root)
        noted["refused"].pop(id, None)
        times = (noted["failed"].pop(id, None) or {}).get("times", 0) + 1
        if result.state == "refused":
            noted["refused"][id] = {"rule": old_form.RULE, "logs": _logs_or_none(folder), "reason": result.reason,
                                    "differences": result.differences, **follows}
        elif result.state == "failed":
            noted["failed"][id] = {"times": times, "again": time.time() + min(_AGAIN * 2 ** (times - 1), _AGAIN_AT_MOST),
                                   "reason": result.reason, **follows}
        _write_noted(root, noted["refused"], noted["failed"])
    if stays:
        try:
            open_catalog(root).note_old(old_form.Look({id: folder}, {}, {}, set()), only=id)
        except _PASSING:
            _log.warning("the list does not say yet why conversation %s was not converted", id, exc_info=True)
    return result


def _logs_or_none(folder: Path) -> list[list[Any]] | None:
    try:
        return logs_of(folder)
    except OSError:
        return None


def _write_noted(root: Path, refused: dict[str, Any], failed: dict[str, Any]) -> None:
    path, now = root / WORK / _LIST, {"refused": refused, "failed": failed}
    if read_json_or_none(path) != now:
        write_json_atomic(path, now)


# -- who does what ----------------------------------------------------------------


def _alone(state: Path) -> Any:
    """One process at a time, for the list and for what is not about one conversation. No conversation is converted in it."""
    return locking.advisory_lock(state / places.CONVERSATIONS / WORK / "lock")


@contextmanager
def _claimed(state: Path, name: str, *, wait: bool = False) -> Iterator[bool]:
    """Hold the lock of the conversation with this folder name: who has it converts it. ``False`` when another process does.

    The file goes when it is released, so whoever waited for it sees whether it still is the one at the path.
    """
    path = state / places.CONVERSATIONS / WORK / f"{name}.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    while True:
        with open(path, "a+b") as handle:
            try:
                locking.flock(handle.fileno(), locking.LOCK_EX | (0 if wait else locking.LOCK_NB))
            except BlockingIOError:
                yield False
                return
            if not lock_file_current(handle, path):
                continue
            try:
                yield True
            finally:
                try:
                    os.unlink(path)
                except OSError:
                    pass        # Windows removes no open file; it is empty and serves the next time
                locking.flock(handle.fileno(), locking.LOCK_UN)
            return


# -- one ------------------------------------------------------------------------


class _About:
    """What :func:`make` finds out beside the record."""

    def __init__(self) -> None:
        self.sources: list[str] | None = None   # what the conversation follows, once it was read
        self.left_out: list[str] = []           # files beside it that could not be copied


def convert(state: Path, id: str, folder: Path, followed: dict[str, Any] | None = None, project: str | None = None, *,
            patience: float = 0.0, about: _About | None = None) -> Converted:
    """Convert one conversation. :class:`Refused` when its new form would not say the same.

    ``project`` is the one the old list of projects gives it (``old_form.named``). ``patience`` is how long it waits for a program
    that holds the lock of the conversation.
    """
    root, about = state / places.CONVERSATIONS, about or _About()
    name = folder_name(id)
    if old_form.is_presumed(root, name):
        (root / ".deleted" / name).unlink()      # here it is
    with _nobody_writes(state, id, patience) as free:
        if not free:
            return Converted(id, "busy", "an older program has it open")
        if old_form.was_deleted(state, id):
            return Converted(id, "deleted")     # the next step finishes that
        logs = logs_of(folder)
        own = old_ids.came_in_as(root, id, logs, plain_path(folder))
        if own is not None and is_deleted(root, own):
            places.finish_deletion(state, folder)
            return Converted(id, "deleted", now=own)
        unusual: Counter[str] = Counter()
        work = root / WORK / name
        while own is None:
            new = _free_id(state, id, folder, logs)
            target = root / folder_name(new)
            try:
                unusual = make(work, new, folder, followed or {}, project, target, about, id)
                if logs_of(folder) != logs:
                    return Converted(id, "busy", "it was written meanwhile")
                if _take_place(work, target, folder.is_relative_to(state), {
                        "from": plain_path(folder), "logs": logs, **({"id": id} if new != id else {}),
                        **({"left_out": about.left_out[:_NAMED]} if about.left_out else {})}):
                    own = new
            except BaseException:
                remove_tree(work, ignore_errors=True)
                raise
        return Converted(id, "converted", _end(state, id, own, folder), unusual=dict(unusual), now=own)


def _free_id(state: Path, id: str, folder: Path, logs: list[list[Any]]) -> str:
    """The first id no other conversation has: its own, or one that follows from it."""
    root, new = state / places.CONVERSATIONS, id
    while True:
        if old_ids.has_record(root, new):
            note = old_ids.note_of(root, new)
            # Where its old folder was put away, this is another one at the same place.
            if note is not None and not (state / FORMER / folder_name(new)).exists() and _went_on(note.facts, folder, logs):
                raise Refused("an older program went on in it after it was converted")
            if note is not None and _is_left_over(root / folder_name(new), folder):
                raise Refused("it is what was left of a conversation that is converted")
            if _give_way(root / folder_name(new)):
                return new
        elif not is_deleted(root, new):
            return new
        new = old_ids.next_id(new)


def _went_on(note: dict[str, Any], folder: Path, logs: list[list[Any]]) -> bool:
    """Whether these are the logs a record was made from, and what was written to them since. A log only grows."""
    now = dict(map(tuple, logs))
    return note.get("from") == plain_path(folder) and all(now.get(name, -1) >= size for name, size in note.get("logs") or [[None, 0]])


def _is_left_over(target: Path, folder: Path) -> bool:
    """Whether this folder holds the conversation the record ``target`` was made from, or a part of it: a move to another
    project that was killed left it there. A record knows also the messages that were purged from it."""
    ids = [(str(node["id"]),) for node in old_log.read(folder).nodes if not is_root(node)]
    return not ids or visit(target, lambda db: any(db.execute("SELECT 1 FROM node WHERE id=?", id).fetchone() for id in ids))


def _give_way(target: Path) -> bool:
    """Take away a record that stands where an old conversation belongs and that nobody used; whether there is none any more.

    It holds no message, no run and no file. It was made when the old conversation could not be found.
    """
    record = Record(target)
    try:
        if any(names for path, _folders, names in walk(target) if Path(path) != target) or record.read(reading.is_used):
            return False
        discard_new(record, reading.is_used)
    except (Damaged, Deleted, NeedsNewer):
        return False
    finally:
        record.close()
    return not (target / RECORD).exists()


def _end(state: Path, id: str, own: str, folder: Path) -> str:
    """What follows once the record is in its place, under the id ``own``. The old folder goes last: while it is there, this is
    done again. One in the folder of a project stays, so its record says when this is over.

    The conversation is in use from now on, so what fails here is only named: another program has a file open, or the
    owner deleted the conversation at once.
    """
    try:
        _follow_up(state, id, own, folder)
    except _PASSING as error:
        _log.warning("the old folder of conversation %s is not put away yet", id, exc_info=True)
        return type(error).__name__
    return ""


def _follow_up(state: Path, id: str, own: str, folder: Path) -> None:
    root = state / places.CONVERSATIONS
    record = Record(root / folder_name(own))
    try:
        if own != id:
            _note_id(root, id, own)
        _relate(root, record)
        open_catalog(root).update(record)       # the search index follows by itself: it finds what is due
        if not folder.is_relative_to(state):
            with record.write() as w:
                w.settle(_NOTE, "done")
    finally:
        record.rest()
    _put_away(state, own, folder)


def make(work: Path, id: str, folder: Path, followed: dict[str, Any], project: str | None = None,
         target: Path | None = None, about: _About | None = None, was: str | None = None) -> Counter[str]:
    """Write the conversation in ``folder`` as a record in ``work`` and compare them. Nothing in ``folder`` is changed.

    ``target`` is where the caller moves ``work`` to. ``was`` is the id it had, when another conversation has that now.
    """
    about = about or _About()
    if work.exists():
        remove_tree(work)      # one that cannot go would be written into: this conversation is tried again later
    old = old_log.read(folder)
    if was is not None and was != id:
        links.rename_old(old, {was: id})
        followed = _left_to_it((target or work).parent, id, was, old.meta, followed)
    view = OldView(old, id)
    settle(view)
    files = OldFiles(folder)
    record = Record(work, session_id=id, create=True, scratch=True)
    followed = {**places.threads_of(view.meta), **followed}
    about.sources = sorted(followed)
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
    about.left_out = Beside(folder).copy(work, target or work)
    if about.left_out:
        plan.seen["file beside it that could not be read"] += len(about.left_out)
    return plan.seen


def _left_to_it(root: Path, id: str, was: str, meta: dict[str, Any], followed: dict[str, Any]) -> dict[str, Any]:
    """What it still follows of other agents when another conversation has its id: each source goes on in one conversation.

    ``meta`` loses the sessions of other agents its turns ran in that are another one's now: its next turn begins a new one.
    """
    catalog, others = open_catalog(root), {}
    if old_ids.has_record(root, was):
        others = visit(root / folder_name(was), lambda db: reading.items(db, "source"))

    def is_anothers(key: str) -> bool:
        source = catalog.source(key)
        return key in others or source is not None and source.fate == "followed" and source.conversation != id
    if isinstance(held := meta.get("harness_threads"), dict):
        meta["harness_threads"] = {provider: {
            branch: about for branch, about in records.items()
            if not any(map(is_anothers, places.threads_of({"harness_threads": {provider: {branch: about}}})))}
            for provider, records in held.items() if isinstance(records, dict)}
    return {key: entry for key, entry in followed.items() if not is_anothers(key)}


def _take_place(work: Path, target: Path, puts_away: bool, note: dict[str, Any]) -> bool:
    """Give the record its name; whether it has it, and no other conversation got that meanwhile."""
    record = Record(work, scratch=True)
    with record.write(durable=False) as w:
        w.operation(_NOTE, "conversion", state="done" if puts_away else "prepared", **note)
    if not record.rest():
        raise Refused("its new form is in use")
    record.close()
    if (work / "files").is_dir():
        sync_directory(work / "files")
    sync_directory(work)
    if os.name == "nt":
        with suppress(OSError):
            os.rmdir(target)        # an empty folder, which a rename replaces on every other system
    # The one flush of the drive. Every other file here was handed to the drive before, so it covers them too.
    with open(work / RECORD, "rb+") as whole:
        flush_file(whole.fileno())
    try:
        retry_sharing_violation(lambda: os.rename(work, target))
    except OSError:
        if target.exists():
            return False
        raise
    sync_directory(target.parent)
    return True


def _put_away(state: Path, own: str, folder: Path) -> None:
    """Move the old folder out of the way. One inside a project's own folder stays: that folder is the owner's."""
    if not folder.is_relative_to(state):
        return
    before = state / FORMER / folder_name(own)
    if before.exists():
        raise Refused(f"there is an older one in {FORMER}")
    before.parent.mkdir(exist_ok=True)
    retry_sharing_violation(lambda: os.rename(folder, before))
    sync_directory(before.parent)
    sync_directory(folder.parent)
    _finish_move(state, folder.parent / places.RECOVERY / folder.name, own)
    if is_deleted(state / places.CONVERSATIONS, own):
        remove_former(state, folder_name(own))      # deleted meanwhile, by somebody who found nothing here yet


def _finish_moves(state: Path) -> None:
    new = old_form.new_ids(state / places.CONVERSATIONS)
    for recovery in (state / places.PROJECTS).glob(f"*/chats/{places.RECOVERY}/*"):
        _finish_move(state, recovery, new[recovery.name]["id"] if recovery.name in new else recovery.name)


def _finish_move(state: Path, recovery: Path, own: str) -> None:
    """What the files of a turn were before it goes with the old folder, so that this one stays complete and is deleted whole."""
    before = state / FORMER / folder_name(own)
    if before.is_dir() and not (before / places.RECOVERY).exists() and not (recovery.parent.parent / recovery.name).exists():
        try:
            retry_sharing_violation(lambda: os.rename(recovery, before / places.RECOVERY))
        except FileNotFoundError:
            pass        # there is none, or another process moved it


@contextmanager
def _nobody_writes(state: Path, id: str, patience: float = 0.0) -> Iterator[bool]:
    """Hold the lock the older program wrote under, when there is one."""
    path = state / places.PROJECTS / ".locks" / f"{id.replace('/', '_').replace(chr(92), '_').replace('..', '_')}.lock"
    try:
        handle = open(path, "r+b")
    except OSError:
        yield True
        return
    with handle:
        end = time.monotonic() + patience
        while True:
            try:
                locking.flock(handle.fileno(), locking.LOCK_EX | locking.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= end:
                    yield False
                    return
                time.sleep(0.02)
        try:
            yield True
        finally:
            locking.flock(handle.fileno(), locking.LOCK_UN)


def _relate(root: Path, record: Record) -> None:
    """A conversation that began as a copy and the one it was copied from name each other, whichever was converted first.

    The copy notes itself before it looks for the other, and the other looks for notes once it is in its place: when
    both are converted at once, at least one of them finds the other. In the same way it looks for new ids after it took its
    place: one that is noted later is told to all that have theirs (:func:`_tell_all`).
    """
    id = record.session_id
    links.rename_in(record, _to_tell(root))
    origin = record.item("field", "forked_from")
    if origin is not None:
        with _forks_alone(root):
            waits = _forks(root)
            waits.setdefault(origin["conversation"], {})[id] = origin.get("node")
            _write_forks(root, waits)
        _name_fork(root / folder_name(origin["conversation"]), id, origin.get("node"))
        if (new := _to_tell(root).get(origin["conversation"])) is not None:
            links.rename_in(record, {origin["conversation"]: new})
            _move_forks(root, origin["conversation"], new)
    for copy, node in _forks(root).get(id, {}).items():
        _name_fork(Path(record.folder), copy, node)


def _forks_alone(root: Path) -> Any:
    return locking.advisory_lock(root / WORK / f"{_FORKS_LOCK}.lock")


def _forks(root: Path) -> dict[str, dict[str, Any]]:
    found = old_form.read_json(root / WORK / "forks.json")
    return found if isinstance(found, dict) else {}


def _write_forks(root: Path, forks: dict[str, dict[str, Any]]) -> None:
    # With the disk before the old folder of the copy moves: it is not converted again after that.
    write_json_atomic(root / WORK / "forks.json", forks, durable=True)
    sync_directory(root / WORK)


# -- new ids ----------------------------------------------------------------------


def _note_id(root: Path, id: str, own: str) -> None:
    """Note the new id of a conversation, before its old folder moves, and take over its copies."""
    with _forks_alone(root):
        ids = old_form.new_ids(root)
        if ids.get(id, {}).get("id") != own:
            # Where the other one was converted too, those that name it mean that one: it had the id first.
            ids[id] = {"id": own, "told": False, **({"apart": True} if _is_converted(root, id) else {})}
            write_json_atomic(root / WORK / old_ids.IDS, ids, durable=True)
            sync_directory(root / WORK)
    if id in _to_tell(root):
        _move_forks(root, id, own)


def _to_tell(root: Path) -> dict[str, str]:
    """Old id to new one, for what names one of these conversations."""
    return {id: about["id"] for id, about in old_form.new_ids(root).items() if not about.get("apart")}


def _is_converted(root: Path, id: str) -> bool:
    return old_ids.has_record(root, id) and old_ids.note_of(root, id) is not None


def _move_forks(root: Path, id: str, own: str) -> None:
    """The copies of an old conversation were noted under its old id, and maybe named by the one that has it now."""
    if copies := _forks(root).get(id):
        if (root / folder_name(id) / RECORD).exists():
            record = Record(root / folder_name(id))
            try:
                if wrong := copies.keys() & record.items("fork").keys():
                    with record.write() as w:
                        for copy in wrong:
                            w.put("fork", copy, None)
                    open_catalog(root).update(record)
            except (Damaged, Deleted, NeedsNewer):
                _log.warning("%s could not be told which copies are not its own", record.folder)
            finally:
                record.rest()
        with _forks_alone(root):
            forks = _forks(root)
            forks[own] = {**forks.get(own, {}), **forks.pop(id, {})}
            _write_forks(root, forks)
    for copy, node in _forks(root).get(own, {}).items():
        _name_fork(root / folder_name(own), copy, node)


def _tell_all(state: Path) -> None:
    """Have every converted conversation name those that came in under a new id by that one. Once for each new id:
    where one record cannot be read now, the next step does it again."""
    root = state / places.CONVERSATIONS
    if not (new := old_ids.untold(old_form.new_ids(root))):
        return
    wanted = {id: own for id, own in _to_tell(root).items() if id in new}
    told = [_tell(root, folder, wanted) for folder in (old_form.folders(root) if wanted else ()) if (folder / RECORD).exists()]
    if not all(told):
        return
    with _forks_alone(root):
        ids = old_form.new_ids(root)
        for id, own in new.items():
            if ids[id]["id"] == own:
                ids[id]["told"] = True
        write_json_atomic(root / WORK / old_ids.IDS, ids)


def _tell(root: Path, folder: Path, new: dict[str, str]) -> bool:
    """Whether nothing is left to tell this one."""
    try:
        if visit(folder, lambda db: reading.item(db, "op", _NOTE)) is None:
            return True
        record = Record(folder)
        try:
            if links.rename_in(record, new):
                open_catalog(root).update(record)
        finally:
            record.rest()
    except (Damaged, Deleted, NeedsNewer):
        _log.warning("%s could not be told of the new ids %s", folder, sorted(new.values()))
    except _PASSING as error:
        if _is_full(error):
            raise
        _log.warning("%s was not told of the new ids %s yet", folder, sorted(new.values()), exc_info=True)
        return False
    return True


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


__all__ = ["Converted", "Refused", "Step", "WORK", "convert", "convert_here", "convert_some", "logs_of", "make", "remove",
           "waiting"]
