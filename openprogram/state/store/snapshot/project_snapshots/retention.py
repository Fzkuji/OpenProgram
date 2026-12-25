"""How long snapshots are kept, and how much of them.

A change goes :data:`MAX_AGE_DAYS` after it was made, and later while a rewind
of an existing conversation reads it. All projects together may use
:data:`MAX_TOTAL_BYTES`; above that the oldest changes of the largest store go
first, so that one project does not remove the history of the others.

What names a private conversation that ended goes at once (:func:`forget`).
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from collections.abc import Callable, Collection
from pathlib import Path

from openprogram.host._platform.filesystem import filesystem_path, read_json_or_none, replace_file, resolved_path, under

from .repository import GitFailed
from .store import LOCK_SECONDS_AFTER, NoSnapshot, ProjectSnapshots, _write_json, stores_folder

_log = logging.getLogger(__name__)

MAX_AGE_DAYS = 30
MAX_TOTAL_BYTES = 5 * 1024 ** 3
#: Above it a store whose folder is gone goes before the others, once nobody rewound in it for this long.
_GONE_DAYS = 7
INTERVAL_SECONDS = 24 * 3600.0
#: After so many bytes of new and changed files the stores are gone over before the day is over.
GROWTH_BYTES = 512 * 1024 ** 2
STAMP = ".expired"
#: A snapshot nothing names yet may be the one another conversation is about to name.
_NAMED_SOON_SECONDS = 600.0
#: An object no snapshot names stays this long: another process may be about to name it.
_UNNAMED = "2.hours.ago"
_GC_SECONDS = 3600.0

_running = threading.Lock()


def read_changes(folder: Path) -> list[dict]:
    """The recorded changes of a store, oldest first."""
    rows = []
    try:
        with (folder / "changes.jsonl").open(encoding="utf-8") as stream:
            for line in stream:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue  # A write that was cut off.
                if isinstance(row, dict):
                    rows.append(row)
    except OSError:
        return []
    return rows


def append_change(folder: Path, row: dict) -> None:
    """Add a change to those of a store. The caller holds the store."""
    with (folder / "changes.jsonl").open("a+b") as stream:
        line = json.dumps(row, ensure_ascii=True).encode("ascii") + b"\n"
        if stream.tell():
            stream.seek(-1, os.SEEK_END)
            if stream.read(1) != b"\n":
                line = b"\n" + line  # The write before was cut off.
        stream.write(line)


def read_running(folder: Path) -> list[dict]:
    """What has a snapshot before it and none after: its ``session``, when it ``started`` and the snapshot ``before``.

    What was left running (``left``) is kept as long as a change is.
    """
    rows = []
    for mark in (folder / "running").glob("*.json"):
        row = read_json_or_none(mark)
        if not isinstance(row, dict) or time.time() - float(row.get("started") or 0) > (
                MAX_AGE_DAYS * 86400 if row.get("left") else 86400):
            mark.unlink(missing_ok=True)  # Its process ended before it could.
        else:
            rows.append(row)
    return rows


def _turn_is_kept(session: str, turn: str) -> bool:
    """Whether a rewind can still read the turn's records."""
    from openprogram.state.store import default_store
    from openprogram.state.store.session.files.placement import is_deleted
    from openprogram.state.store.snapshot.checkpoint.paths import turn_manifest_path

    store = default_store()
    if is_deleted(store.root_path, session):
        return False
    return turn_manifest_path(store._session_dir(session), turn).is_file()


def expire(
    store: ProjectSnapshots, *, now: float | None = None, turn_is_kept: Callable[[str, str], bool] = _turn_is_kept,
    drop: int = 0,
) -> bool:
    """Drop what is past its age, and the ``drop`` oldest changes whatever their age. Whether anything went."""
    now = time.time() if now is None else now
    oldest = now - MAX_AGE_DAYS * 86400
    with store.locked():
        changes = read_changes(store.folder)

        def stays(row: dict) -> bool:
            if float(row.get("ended") or 0) >= oldest:
                return True
            try:
                return turn_is_kept(str(row.get("session") or ""), str(row.get("turn") or ""))
            except Exception:  # noqa: BLE001 - a conversation that cannot be read is not a deleted one
                _log.warning("the conversation of a snapshot cannot be read", exc_info=True)
                return True

        kept = [row for row in changes[drop:] if stays(row)]
        taken = store.taken()
        named = {*_named(store, kept), max(taken, key=taken.get, default=None)}
        gone = {id for id, moment in taken.items() if id not in named and (moment < now - 86400 or drop)}
        if len(kept) == len(changes) and not gone:
            return False
        _write_lines(store.folder / "changes.jsonl", kept)
        _drop(store, taken, gone)
        if drop:
            # The size decides what goes next, so it has to be real.
            _remove_unnamed(store)
            return True
    _pack(store)
    return True


def _named(store: ProjectSnapshots, changes: list[dict]) -> set:
    """The snapshots that ``changes`` and what runs now need."""
    return {row.get(side) for row in changes for side in ("before", "after")} | {
        row.get("before") for row in read_running(store.folder)}


def _drop(store: ProjectSnapshots, taken: dict[str, float], gone: set[str]) -> None:
    """Drop the names of the snapshots ``gone``; their contents stay until Git removes what nothing names."""
    refs = [line.split() for line in store.stored.run(
        "for-each-ref", "--format=%(objectname) %(refname)", "refs/snapshots").stdout.decode("ascii").splitlines()]
    store.stored.run("update-ref", "--stdin", "-z", input="".join(
        f"delete {ref}\0{id}\0" for id, ref in refs if id in gone).encode("ascii"))
    _write_json(store.folder / "snapshots.json", {id: moment for id, moment in taken.items() if id not in gone})


def _remove_unnamed(store: ProjectSnapshots) -> None:
    """Remove the contents that no snapshot names now. The caller holds the store, so nothing is written meanwhile.

    What is packed is only copied, so that the store is not held for long.
    """
    store.cleaning = True
    try:
        store.stored.run("-c", "pack.window=0", "gc", "--quiet", "--prune=now", seconds=_GC_SECONDS, background=True)
    finally:
        store.cleaning = False


def is_named(store: ProjectSnapshots, session: str) -> bool:
    """Whether something in the store names the conversation."""
    return any(row.get("session") == session or session in (row.get("beside") or ())
               for row in (*read_changes(store.folder), *read_running(store.folder)))


def to_forget(store: ProjectSnapshots, session: str) -> None:
    """Note that :func:`forget` is due, so that it is made up for when it fails or the process ends."""
    folder = store.folder / "forget"
    folder.mkdir(exist_ok=True)
    (folder / session).touch()


def forget(store: ProjectSnapshots, session: str, own: Collection[str] = ()) -> None:
    """Remove what names a conversation, and the contents that only its snapshots hold.

    ``own`` are snapshots it took that no change names. What another
    conversation recorded stays, with the files as they were in the folder then.
    """
    try:
        # The index and the newest snapshot, from which the next one starts, are the folder as it is now.
        store.take(after=True)
        present = True
    except NoSnapshot as reason:
        _log.info("%s is not looked at while a conversation is forgotten: %s", store.root, reason)
        present = False
    with store.locked(LOCK_SECONDS_AFTER):
        changes = read_changes(store.folder)
        kept = [row for row in changes if row.get("session") != session]
        own = {*own, *(row.get(side) for row in changes if row.get("session") == session for side in ("before", "after"))}
        for mark in (store.folder / "running").glob("*.json"):
            row = read_json_or_none(mark)
            if isinstance(row, dict) and row.get("session") == session:
                own.add(row.get("before"))
                mark.unlink(missing_ok=True)
        _write_lines(store.folder / "changes.jsonl", [
            {**row, "beside": [name for name in row.get("beside") or () if name != session]} for row in kept])
        if not present:
            store.forget_index()
        taken = store.taken()
        named = _named(store, kept) | ({max(taken, key=taken.get, default=None)} if present else set())
        soon = time.time() - _NAMED_SOON_SECONDS
        _drop(store, taken, {id for id, moment in taken.items() if id not in named and (id in own or moment < soon)})
        _remove_unnamed(store)
        (store.folder / "forget" / session).unlink(missing_ok=True)


def _pack(store: ProjectSnapshots) -> None:
    """Pack a store, and remove what no snapshot names; snapshots may be taken meanwhile."""
    store.stored.run("gc", "--quiet", f"--prune={_UNNAMED}", seconds=_GC_SECONDS, background=True)


def _write_lines(path: Path, rows: list[dict]) -> None:
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.write_text("".join(json.dumps(row, ensure_ascii=True) + "\n" for row in rows), encoding="ascii", newline="\n")
    replace_file(temporary, path)


def stores(base: Path) -> list[ProjectSnapshots]:
    """Every store below ``base``, also one whose first copy goes on or was cut off."""
    from .store import _stores, _stores_lock

    found = []
    try:
        folders = [entry for entry in base.iterdir() if entry.is_dir()]
    except OSError:
        return []
    for folder in folders:
        root = (read_json_or_none(folder / "folder.json") or {}).get("root")
        if isinstance(root, str) and root:
            with _stores_lock:
                known = _stores.get(str(folder))
            found.append(known or ProjectSnapshots(root, base))
    return found


def _folder_is_gone(store: ProjectSnapshots) -> bool:
    """Whether the folder was deleted or moved. On a drive that is not connected the folder above it is not there either."""
    return not os.path.lexists(filesystem_path(store.root)) and os.path.isdir(filesystem_path(os.path.dirname(store.root)))


def _is_of_a_removed_worktree(store: ProjectSnapshots, base: Path) -> bool:
    worktrees = resolved_path(base.parent / "worktrees")
    return under(os.path.normcase(store.root), os.path.normcase(worktrees)) and _folder_is_gone(store)


def bound_total(base: Path, max_bytes: int | None = None) -> None:
    """Drop the oldest changes of the largest store until all together are small enough."""
    limit = MAX_TOTAL_BYTES if max_bytes is None else max_bytes
    sizes = {store: store.stored.size() for store in stores(base) if store.complete()}
    packed: set[ProjectSnapshots] = set()
    unused = time.time() - _GONE_DAYS * 86400
    for store in sorted(filter(_folder_is_gone, sizes), key=sizes.get, reverse=True):
        # What is left of it is of less use than the history of a project that is there.
        if sum(sizes.values()) > limit and max(store.taken().values(), default=0) < unused and _remove(store):
            del sizes[store]
    while sizes and sum(sizes.values()) > limit:
        largest = max(sizes, key=sizes.get)
        if largest not in packed:
            # Often that alone is enough, and nothing has to go.
            _pack(largest)
            packed.add(largest)
            sizes[largest] = largest.stored.size()
            continue
        changes = len(read_changes(largest.folder))
        if not changes:
            # What is left is one copy of a project; the next command in it makes that again.
            if not _remove(largest):
                return
            del sizes[largest]
            continue
        expire(largest, drop=max(1, changes // 4))
        sizes[largest] = largest.stored.size()


def _remove(store: ProjectSnapshots, *, running: Callable[[Path], bool] = lambda folder: bool(read_running(folder))) -> bool:
    """Remove what a store holds. ``False`` when something ``running`` needs it, or a file of it stays."""
    with store.locked():
        if running(store.folder):
            return False
        store.discard()
    return not (store.folder / "repository").exists()


def _remove_cut_off(store: ProjectSnapshots) -> None:
    """Remove a part of a first copy, whose process ended; not one that is being made."""
    try:
        with store.locked(0):
            if store.was_cut_off():
                store.discard()
    except NoSnapshot:
        pass  # The copy goes on.


def delete(store: ProjectSnapshots, is_live: Callable[[dict], bool]) -> bool:
    """Remove a store with its history because the user asked. ``False`` while something it is for still runs.

    ``is_live`` says it of a row of :func:`read_running`. The conversations
    keep their records, and those say that no saved copy exists.
    """
    if not _remove(store, running=lambda folder: any(map(is_live, read_running(folder)))):
        return False
    with store.locked():
        (store.folder / "changes.jsonl").unlink(missing_ok=True)
        for mark in (store.folder / "running").glob("*.json"):
            mark.unlink(missing_ok=True)
    return True


def expire_all(base: Path) -> None:
    """Go over every store below ``base`` once."""
    for store in stores(base):
        try:
            if store.was_cut_off():
                _remove_cut_off(store)
                continue
            if _is_of_a_removed_worktree(store, base) and _remove(store):
                (store.folder / "changes.jsonl").unlink(missing_ok=True)
                continue
            for due in (store.folder / "forget").glob("*"):
                forget(store, due.name)
            if not expire(store) and _has_many_loose_objects(store):
                _pack(store)
            if not read_changes(store.folder) and max(store.taken().values(), default=0) < time.time() - MAX_AGE_DAYS * 86400:
                _remove(store)
        except (GitFailed, NoSnapshot, OSError):
            _log.warning("snapshots of %s not cleaned", store.root, exc_info=True)
    try:
        bound_total(base)
    except (GitFailed, NoSnapshot, OSError):
        _log.warning("the size of the snapshots is not bounded", exc_info=True)


def _has_many_loose_objects(store: ProjectSnapshots) -> bool:
    """Whether there are some thousand, by the number in one of the 256 folders, as ``git gc --auto`` counts."""
    try:
        return len(os.listdir(store.stored.folder / "objects" / "17")) > 8
    except OSError:
        return False


def expire_if_due(store: ProjectSnapshots | None = None) -> None:
    """:func:`expire_all` in the background, once a day and when ``store`` has grown much."""
    stamp = stores_folder() / STAMP
    grown = store is not None and store.grown > GROWTH_BYTES
    try:
        if time.time() - stamp.stat().st_mtime < INTERVAL_SECONDS and not grown:
            return
    except OSError:
        pass
    if not _running.acquire(blocking=False):
        return
    if grown:
        store.grown = 0
    try:
        stamp.parent.mkdir(parents=True, exist_ok=True)
        stamp.touch()
        threading.Thread(target=_expire_and_release, args=(stamp.parent,), name="snapshot-expiry", daemon=True).start()
    except BaseException:
        _running.release()
        raise


def _expire_and_release(base: Path) -> None:
    try:
        expire_all(base)
    except Exception:  # noqa: BLE001 - nobody waits for this thread
        _log.warning("snapshots not cleaned", exc_info=True)
    finally:
        _running.release()


__all__ = [
    "MAX_AGE_DAYS", "MAX_TOTAL_BYTES", "append_change", "bound_total", "delete", "expire", "expire_all", "expire_if_due",
    "forget", "is_named", "read_changes", "read_running", "stores", "to_forget",
]
