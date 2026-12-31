"""Taking content away for good: a purge of messages, and the deletion of a conversation.

A purge empties nodes and keeps their rows, so that the chain holds, every
reader is told, and an import does not bring them back. It has a second half
that can fail, because an open reader, a kill or a full disk leaves the text in
the journal: the mark ``clean`` stands until no file holds it any more.
"""
from __future__ import annotations

import logging
import os
import sqlite3
import time
from collections.abc import Callable, Collection, Iterable, Iterator
from pathlib import Path
from typing import Any

from openprogram.host._platform.disk_space import DiskFull, has_room, is_disk_full
from openprogram.host._platform.filesystem import (
    filesystem_path, read_json_or_none, remove_file, remove_tree, retry_sharing_violation, sync_directory,
    write_json_atomic)

from . import reading
from .database import ASIDE, Busy, Damaged, Deleted, NeedsNewer, StoreError, close_here
from .documents import DOCUMENT, WAITING_MESSAGES
from .files import IN_FILE, is_stored_name
from .old_form import CHATS, PROJECTS, RECOVERY, StillOld, folders, is_presumed
from .old_ids import NOTE, was_another
from .packing import dumps, loads, pack, unpack
from .record import RECORD, Record, folder_name, id_of, open_record
from .salvage import DAMAGED, WORK
from .schema import HELD, SIDES
from .scrub import scrub
from .write import Write, now

_log = logging.getLogger(__name__)

#: The old form of the conversations, kept beside the new one until the owner removes it.
FORMER = "conversations-before"
#: Ends the name of a folder in ``.trash`` whose deletion may not be noted in ``.deleted`` yet. The name itself says so
#: as long as the disk had no room for the note.
_NOT_NOTED = ".deleted"
#: With less than this left SQLite can report an I/O error instead of a full disk: the index of a journal takes 32 KB.
_NO_ROOM = 1024 ** 2
_STALE = 24 * 3600
#: How long a file is held for a node that is still to be written, in milliseconds: a message may wait in a queue.
_HELD_FOR = 7 * 24 * 3600 * 1000
_HELD_TOO_LONG = "SELECT key FROM item WHERE space=? AND changed<?"
#: Pages overwritten in one hold of the lock: 8 MB, about 20 ms.
_SCRUB = 4096


def purge(record: Record, ids: Iterable[str]) -> bool:
    """Take these messages out of the conversation for good, with everything they called and what arrived during them.

    What was made from them goes too: summaries that cover one, shortened
    results, operations, and the items put with ``node=``. A message that
    arrived during one and has its own place on a branch stays there. ``True``
    once no file of this conversation holds the text; until then ``clean()``
    goes on.
    A fork has its own copy: :func:`copies_of` names them. The working folder
    and the before-images of edited files are not touched.
    """
    wanted = list(ids)
    with record.write() as w:
        numbers = [n for id in wanted if (n := w.find(id)) is not None]
        gone = set(reading.belonging(w._db, numbers))
        gone.update(reading.belonging(w._db, reading.summaries_of(w._db, gone)))
        files: set[str] = set()
        for n in gone:
            files |= {stored for stored, in w.sql("SELECT stored FROM file WHERE node=?", (n,))}
            w.sql("DELETE FROM body WHERE id BETWEEN ?1 AND ?1 + ?2", (n * SIDES, SIDES - 1))
            for table in ("part", "stream", "file"):
                w.sql(f"DELETE FROM {table} WHERE node=?", (n,))
            w.sql("UPDATE node SET name=NULL, brief=NULL, attrs=NULL, status='purged', ended=coalesce(ended, ?1), "
                  "hidden=coalesce(hidden, ?1), changed=?1 WHERE n=?2", (w.stamp, n))
            w.sql("UPDATE item SET value=NULL, changed=? WHERE node=? AND value IS NOT NULL", (w.stamp, n))
        forget_stubs(w, gone)
        _forget_mentions(w, gone)
        if gone:
            w.forget_text(sorted(files))
            w.put("clean", "purge", True)
    return clean(record)


def forget_stubs(w: Write, gone: set[int]) -> None:
    """A shortened result is a piece of the result."""
    files = w.database.files
    for node, idx, form, text, attrs in w.sql(
            "SELECT node, idx, form, text, attrs FROM part INDEXED BY part_view WHERE type='view'").fetchall():
        states = loads(files.value(form, text))
        kept = [entry for entry in states if entry[0] not in gone]
        if len(kept) < len(states):
            if form.endswith(IN_FILE):
                w.sql("DELETE FROM file WHERE stored=? AND node=?", (text, node))
                w.forget_text([text])
            w.sql("DELETE FROM part WHERE node=? AND idx=?", (node, idx))
            w.rows("part", [(node, idx, "view", "text", None, pack(dumps(kept)), attrs)])
            w.set(node)


def _forget_mentions(w: Write, gone: set[int]) -> None:
    for key, cell in w.sql("SELECT key, value FROM item WHERE space='op' AND value IS NOT NULL").fetchall():
        value = loads(unpack(cell))
        if not gone.isdisjoint(value.get("nodes") or ()):
            # The key stays, so that a repeated request is still answered; there is nothing left to undo.
            w.put("op", key, {**value, "state": "purged", "facts": {}})
    for key, cell in w.sql("SELECT key, value FROM item WHERE space='branch' AND value IS NOT NULL").fetchall():
        value = loads(unpack(cell))
        if (kept := without_name(value, gone)) != value:
            w.put("branch", key, kept)
    first = [] if w.get("field", "_user_titled") else [n for n, in w.sql("SELECT min(n) FROM node WHERE role='user'")]
    if not gone.isdisjoint(w.get("field", "title_from") or first):      # one nobody typed was made from what was said
        for key in ("title", "title_from", "_auto_titled", "_title_gen_count"):     # so that it gets another
            w.put("field", key, None)


def without_name(branch: dict[str, Any], gone: Collection[int]) -> dict[str, Any]:
    """The value of a branch without a name that was made from one of these nodes, also in the name it keeps aside."""
    made = branch.get("name_from")
    if made is not None and not set(gone).isdisjoint(made if isinstance(made, list) else [made]):
        branch = {key: value for key, value in branch.items() if key not in ("name", "name_from")}
    if isinstance(label := branch.get("label"), dict):
        branch = {**branch, "label": without_name(label, gone)}
    return branch


def clean(record: Record) -> bool:
    """The second half of a purge: ``True`` when no file holds what was removed. Repeat it until then.

    It reads the whole file, in pieces that let writers in between, and goes
    on where it stopped. A full disk is no error here: there is space again
    later, and until then the answer is ``False``.
    """
    try:
        return _clean(record)
    except (sqlite3.OperationalError, OSError) as error:
        _log.warning("what was purged from %s is not gone from the disk yet: %s", record.path, error)
        return False
    finally:
        record._used()


def _clean(record: Record) -> bool:
    while True:
        with record._locked():
            connection = record._writer()
            marks = reading.items(connection, "clean")
            if not marks:
                return True
            at = marks.get("next", 1)
            if at == 1:
                connection.execute("PRAGMA incremental_vacuum").fetchall()
            if record._fold("TRUNCATE")[0]:
                return False    # a reader still sees the state before
            following = None
            if "text" in marks:
                record._drop()  # what it has read of these pages is no longer what they hold
                following = scrub(record.path, record.PAGE, at, _SCRUB)
            if following is None and not _remove_waiting(record, marks):
                return False
            # In the same hold of the lock: this is also what makes every other connection read the pages again.
            with record._transaction(lambda connection: record._begin_write(connection, removed_too=True)) as w:
                for key in marks:
                    if following is None:
                        w.put("clean", key, None)
                if following is not None:
                    w.put("clean", "next", following)


def _remove_waiting(record: Record, marks: dict[str, Any]) -> bool:
    """The files no node names any more, what a repair left, and after a purge the old form of the conversation."""
    connection = record._writer()
    waiting = [stored for stored in marks.get("files") or [] if is_stored_name(stored) and not _is_named(connection, stored)]
    paths = [record.files.path(stored) for stored in waiting]
    done = True
    if "text" in marks:
        paths += Path(record.folder).glob(f"{DAMAGED}*")
        paths.append(Path(record.path + ASIDE))
        done = _remove(Path(record.folder, WORK))
    done = all([record.files.discard(str(path)) for path in paths]) and done
    _prune_audio_transcript_cache(record, paths)
    for folder in {path.parent for path in paths}:
        sync_directory(folder)      # before the mark goes: a power failure must not bring one back
    return ("purge" not in marks or _remove(_former_folder(record))) and done


def _prune_audio_transcript_cache(record: Record, discarded_paths: list[Path]) -> None:
    """Drop cached transcripts for stored audio files that were physically purged."""
    if not discarded_paths:
        return
    stems = {p.stem for p in discarded_paths if p.stem}
    if not stems:
        return
    from openprogram.state.audio_attachments import prune_audio_cache_entries

    prune_audio_cache_entries(record.folder, stems)


def _is_named(db: sqlite3.Connection, stored: str) -> bool:
    """Whether a node names this file, or it is held for one that is still to be written."""
    return db.execute("SELECT EXISTS(SELECT 1 FROM file WHERE stored=?1) OR EXISTS("
                      "SELECT 1 FROM item WHERE space=?2 AND key=?1)", (stored, HELD)).fetchone()[0] == 1


def sweep_files(record: Record) -> int:
    """Remove what writes that never finished left in ``files/``, and what was held and never named; how many.
    For the bulk process."""
    late = now() - _HELD_FOR
    if record.read(lambda db: db.execute(_HELD_TOO_LONG, (HELD, late)).fetchone()):
        with record.write() as w:
            # A message of a person keeps its files as long as it waits.
            waiting = str(w.get(DOCUMENT, WAITING_MESSAGES) or "")
            for stored, in w.sql(_HELD_TOO_LONG, (HELD, late)).fetchall():
                if stored not in waiting:
                    w.sql("DELETE FROM item WHERE space=? AND key=?", (HELD, stored))
    try:
        names = os.listdir(filesystem_path(record.files.folder))
    except FileNotFoundError:
        return 0
    removed = 0
    discarded: list[Path] = []
    before = time.time() - _STALE       # a write may be about to name a younger one
    for name in names:
        path = filesystem_path(os.path.join(record.files.folder, name))
        with record._locked():
            known = is_stored_name(name) and _is_named(record._writer(), name)
            if not known and os.stat(path).st_mtime < before:
                if record.files.discard(path):
                    removed += 1
                    discarded.append(Path(path))
    _prune_audio_transcript_cache(record, discarded)
    record._used()
    return removed


# -- a whole conversation ------------------------------------------------------


def remove(record: Record) -> None:
    """The owner deletes the conversation. Every writer gets ``Deleted`` from now on; :func:`restore` undoes it."""
    with record.write_removed() as w:
        w.change("field", "removed", lambda since: since or now())


def restore(record: Record) -> None:
    """Undo :func:`remove`."""
    with record.write_removed() as w:
        w.put("field", "removed", None)


def delete(record: Record) -> bool:
    """Delete the conversation with its folder for good.

    What stays is ``.deleted/<id>``: it names the foreign conversations this
    one followed, so that no import brings it back, its forks, and whether it
    was ``converted`` from the old form. ``False``
    when Windows refuses because another process has a file open: the
    conversation is removed all the same, and :func:`finish_deletions`
    empties the folder later.

    On a disk without room for these notes the folder goes first
    (:func:`_delete_unnoted`). An error means that the conversation is there as
    before, or removed in its record only, and that this can be called again.
    """
    folder = Path(record.folder)
    mark: dict[str, Any] = {"id": id_of(folder.name), "deleted": now()}
    try:
        try:
            remove(record)
            mark.update(record.read(_kept_of_deleted))
        except Damaged:
            _log.warning("%s is damaged: what it followed and its forks are not known", record.path)
        _write_mark(folder, mark)
    except (sqlite3.Error, StoreError, OSError) as error:
        if not has_no_room(error, folder.parent):
            raise
        _log.warning("the disk is full, so %s is deleted before that is noted", folder)
        return _delete_unnoted(record, mark)
    return _empty(record)


def _kept_of_deleted(db: sqlite3.Connection) -> dict[str, Any]:
    """What is still known of a conversation that is gone."""
    found = {"sources": reading.items(db, "source"), "forked_from": reading.item(db, "field", "forked_from"),
             "forks": sorted(reading.items(db, "fork")), "converted": reading.item(db, "op", NOTE) is not None}
    id = reading.item(db, "field", "id")
    return {**found, "id": id} if id else found


def _write_mark(folder: Path, mark: dict[str, Any]) -> None:
    write_json_atomic(folder.parent / ".deleted" / folder.name, mark, durable=True)


def has_no_room(error: BaseException, root: Path) -> bool:
    """Whether a conversation below ``root`` could not be read or written because the disk is full."""
    if is_disk_full(error):
        return True
    code = getattr(error, "sqlite_errorcode", None) or getattr(error.__cause__, "sqlite_errorcode", None) or 0
    return code & 0xFF in (sqlite3.SQLITE_IOERR, sqlite3.SQLITE_CANTOPEN) and not has_room(root, _NO_ROOM)


def _delete_unnoted(record: Record, mark: dict[str, Any]) -> bool:
    """Delete a conversation on a disk that has no room for a note of it.

    Its folder is renamed, which is one step and takes no space: from then on
    the conversation is gone, and the new name says that. What it held makes
    room for the note. When the folder cannot be moved, nothing was deleted.
    """
    folder = Path(record.folder)
    try:
        mark.update(record.visit(_kept_of_deleted))     # reads a record at rest without a journal
    except (StoreError, sqlite3.Error, OSError):
        _log.warning("what %s followed and its forks are not known", folder, exc_info=True)
    away = _trash_name(folder, _NOT_NOTED)
    if not _move_away(record, away):
        try:
            restore(record)
        except (StoreError, sqlite3.Error, OSError):
            pass        # nothing was noted in it either, or it is deleted when that is asked for again
        raise DiskFull("The disk is full and another program has files of this conversation open, so it was not deleted.")
    noted = _note_and_empty(away, folder, mark)
    return _remove(_former_folder(record)) and noted


def _note_and_empty(away: Path, folder: Path, mark: dict[str, Any]) -> bool:
    """Note the deletion of what is in the trash already, as early as there is room, and remove it. Whether all is done."""
    noted = False
    for contents in ((), (away / "files",), tuple(_entries(away))):
        for path in contents:
            _remove(path)
        try:
            _write_mark(folder, mark)
            noted = True
            break
        except OSError as error:
            if not is_disk_full(error):
                raise
    # Without the note its emptied folder stays: `finish_deletions` reads the name.
    return noted and _remove(away)


def discard_new(record: Record, is_used: Callable[[sqlite3.Connection], bool] = reading.is_begun) -> None:
    """Take away a conversation whose creation failed, unless another process has begun it meanwhile."""
    try:
        _empty(record, unless=is_used)
    except (Deleted, Busy, OSError, sqlite3.Error) as error:
        _log.warning("could not take away %s: %s", record.folder, error)    # it is empty, and may be created again


def _empty(record: Record, *, unless: Callable[[sqlite3.Connection], bool] | None = None) -> bool:
    away = _trash_name(Path(record.folder))
    if not _move_away(record, away, unless=unless):
        return False
    done = _remove(away)
    # What stands under its id in the old form is not what was just begun.
    return done if unless is not None else _remove(_former_folder(record)) and done


def _trash_name(folder: Path, ending: str = "") -> Path:
    return folder.parent / ".trash" / f"{folder.name}.{now()}{ending}"


def _move_away(record: Record, away: Path, *, unless: Callable[[sqlite3.Connection], bool] | None = None) -> bool:
    """Rename the folder of a record into the trash. ``False`` when Windows refuses because a file in it is open, or
    when ``unless`` says that the record is in use."""
    away.parent.mkdir(exist_ok=True)
    close_here(record.path)
    with record._locked():
        if unless is not None and unless(record._writer()):
            return False
        record._drop()
        if os.name == "nt":
            record._close_gate()    # Windows renames no folder with an open file; `removed` keeps writers out
        try:
            retry_sharing_violation(lambda: os.rename(filesystem_path(record.folder), filesystem_path(away)))
        except OSError:
            if os.name != "nt":
                raise
            return False
        record._close_gate()
    return True


def finish_deletions(root: str | os.PathLike[str]) -> int:
    """Empty what :func:`delete` could not, or did not live to; how many folders are left.

    Also what is there of a deleted conversation in the old form, whatever is left of it.
    """
    root = Path(root)
    left = 0
    for mark in sorted((root / ".deleted").glob("*")):
        folder = root / mark.name
        if (folder / RECORD).exists():
            record = Record(folder)
            try:
                if record.item("field", "removed") is None:
                    mark.unlink()       # it was put back since, from a backup
                    continue
            except Damaged:
                pass
            except NeedsNewer:
                left += 1
                continue
            _empty(record)
        elif folder.exists():
            _remove(folder)
        left += folder.exists()
    for away in sorted((root / ".trash").glob("*")):
        left += not (_finish_unnoted(away) if away.name.endswith(_NOT_NOTED) else _remove(away))
    for folder in _former_folders(root):
        left += not _remove(folder)
    return left


def _finish_unnoted(away: Path) -> bool:
    folder = away.parent.parent / away.name.removesuffix(_NOT_NOTED).rpartition(".")[0]
    if any(os.path.exists(filesystem_path(path)) for path in (folder.parent / ".deleted" / folder.name, folder / RECORD)):
        return _remove(away)    # noted, or put back since, from a backup
    mark: dict[str, Any] = {"id": id_of(folder.name), "deleted": now()}
    if os.path.exists(filesystem_path(away / RECORD)):
        try:
            mark.update(Record(away).visit(_kept_of_deleted))
        except (StoreError, sqlite3.Error, OSError):
            _log.warning("what %s followed and its forks are not known", folder, exc_info=True)
    return _note_and_empty(away, folder, mark)


def _former_folders(root: Path) -> Iterator[Path]:
    """What is left in the old form of conversations the owner deleted. One that is only presumed so is not among them."""
    def is_gone(name: str) -> bool:
        return os.path.exists(filesystem_path(root / ".deleted" / name)) and not is_presumed(root, name)
    try:
        yield from [folder for folder in folders(root.parent / FORMER) if is_gone(folder.name)]
        for project in folders(root.parent / PROJECTS):
            chats = project / CHATS
            for folder in (*folders(chats), *folders(chats / RECOVERY)):
                if is_gone(name := folder_name(folder.name)) and not was_another(root, name):
                    yield folder
    except OSError:
        _log.warning("not every folder of the old form can be looked at", exc_info=True)


def remove_former(state: Path, name: str) -> bool:
    """Remove the old folder of a conversation that was put away, by the name of its folder."""
    return _remove(state / FORMER / name)


def _former_folder(record: Record) -> Path:
    folder = Path(record.folder)
    return folder.parent.parent / FORMER / folder.name


def _entries(folder: Path) -> list[Path]:
    try:
        return [folder / name for name in sorted(os.listdir(filesystem_path(folder)))]
    except OSError:
        return []


def _remove(path: Path) -> bool:
    if os.path.exists(there := filesystem_path(path)):
        try:
            remove_tree(path) if os.path.isdir(there) else remove_file(path)
        except OSError:
            return False
    return True


# -- forks ---------------------------------------------------------------------


#: The space of a copy whose messages have ids of its own: under ``ids``, the id of each in the first one → its own.
COPIED = "fork.ids"


def copies_of(record: Record, ids: Iterable[str]) -> dict[str, list[str]]:
    """Which other conversations still hold these messages: conversation → message ids.

    A fork has its own copy, and so has what it was forked from. A purge asks
    the owner about each one; the deleted ones between them are passed through.
    One that cannot be read now is named with all messages. A message is also
    held by a summary that was written from it. A copy that gave the messages
    ids of its own (``COPIED``) is asked for those, and named with the ones it
    was asked about.
    """
    root = Path(record.folder).parent
    found: dict[str, list[str]] = {}

    def further(db: sqlite3.Connection, here: dict[str, str]) -> list[tuple[str, dict[str, str]]]:
        """The relatives, each with the ids the messages have there → those asked about."""
        origin = (reading.item(db, "field", "forked_from") or {}).get("conversation")
        own = {new: old for old, new in (reading.item(db, COPIED, "ids") or {}).items()}
        return [(other, {own[id]: asked for id, asked in here.items() if id in own} if own and other == origin else here)
                for other in _relatives_in(db)]

    def look(db: sqlite3.Connection, here: dict[str, str]) -> tuple[list[tuple[str, dict[str, str]]], list[str]]:
        copied = reading.item(db, COPIED, "ids")
        if copied:
            here = {**{copied[id]: asked for id, asked in here.items() if id in copied},
                    **{id: asked for id, asked in here.items() if id not in copied}}
        return further(db, here), [asked for id, asked in here.items() if _holds(db, id)]
    wanted = {id: id for id in ids}
    seen, todo = {record.session_id}, record.read(lambda db: further(db, wanted))
    while todo:
        other_id, here = todo.pop()
        if other_id in seen:
            continue
        seen.add(other_id)
        try:
            relatives, held = open_record(other_id, root=root).visit(lambda db, here=here: look(db, here))
        except Deleted:
            mark = read_json_or_none(root / ".deleted" / folder_name(other_id)) or {}
            relatives, held = [(other, here) for other in _family(mark.get("forks") or (), mark.get("forked_from"))], []
        except FileNotFoundError:
            continue  # its creation never finished
        except (Busy, Damaged, NeedsNewer, StillOld):
            relatives, held = [], list(here.values())    # not known, so the owner is asked
        todo += relatives
        if held:
            found[other_id] = held
    return found


def _holds(db: sqlite3.Connection, id: str) -> bool:
    row = db.execute("SELECT n, status FROM node WHERE id=?", (id,)).fetchone()
    return row is not None and (row[1] != "purged" or bool(reading.summaries_of(db, {row[0]})))


def _relatives_in(db: sqlite3.Connection) -> list[str]:
    return _family(reading.items(db, "fork"), reading.item(db, "field", "forked_from"))


def _family(forks: Iterable[str], origin: dict[str, Any] | None) -> list[str]:
    return [*forks, *([origin["conversation"]] if origin else ())]


__all__ = ["clean", "copies_of", "delete", "finish_deletions", "has_no_room", "purge", "remove", "restore", "sweep_files"]
