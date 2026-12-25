"""One recovery point per prompt that starts a turn.

Layout under ``file-undo/`` of the conversation::

    checkpoints/<user_msg_id>.json   # {path: state} at the moment of the prompt
    blobs/<sha256>                   # immutable content shared by checkpoints

A checkpoint lists every file the session has edited so far, so a change made
by a shell command or by hand between prompts is captured by the next prompt.
A file first appears in the checkpoint of the prompt whose turn first edits it:
a checkpoint names the turns that run for its prompt (``turn_ids``), and an edit
is recorded in the checkpoint of the turn that makes it. Two branches of one
conversation can run turns at once, so that is not always the newest one.
Capturing never fails the turn or the tool: a file that cannot be read is
recorded as ``unavailable`` and shows up as skipped at restore time.
"""
from __future__ import annotations

import copy
import hashlib
import json
import logging
import os
import shutil
import stat
import threading
import time
import uuid
from collections.abc import Iterable, Mapping
from contextlib import contextmanager
from pathlib import Path
from types import MappingProxyType

from openprogram.host._platform.filesystem import filesystem_path, is_link_metadata

from . import manifest
from .paths import (
    file_key, has_two_spellings, is_elsewhere, names_one_file, path_key, recorded_path, session_backup_root,
)
from openprogram.host._platform.filesystem import replace_file

_log = logging.getLogger(__name__)

CHECKPOINT_DIRECTORY = "checkpoints"
BLOB_DIRECTORY = "blobs"
ORIGIN_FILE = "origin.json"
MAX_WRITERS_PER_PATH = 32
MAX_GAP_PATHS = 200


def _unavailable(reason: str) -> dict:
    return {"kind": "unavailable", "reason": reason}


class PromptCheckpoints:
    def __init__(self, session_dir: Path):
        self.session_dir = Path(session_dir)
        self.root = session_backup_root(self.session_dir)
        self.directory = self.root / CHECKPOINT_DIRECTORY
        self.blobs = self.root / BLOB_DIRECTORY
        self._cache_lock = threading.Lock()
        self._manifest_cache: dict[str, tuple[tuple[int, int, int], dict]] = {}

    @contextmanager
    def _lock(self):
        from openprogram.host._platform import locking

        self.directory.mkdir(parents=True, exist_ok=True)
        with (self.directory / ".lock").open("a+") as handle:
            locking.flock(handle.fileno(), locking.LOCK_EX)
            try:
                yield
            finally:
                locking.flock(handle.fileno(), locking.LOCK_UN)

    def _path(self, user_msg_id: str) -> Path:
        return self.directory / f"{user_msg_id}.json"

    def _read_cached(
        self, user_msg_id: str, stat_info: os.stat_result | None = None,
        seen: dict[str, str] | None = None,
    ) -> dict | None:
        value = self._read_raw(user_msg_id, stat_info)
        if value is not None and isinstance(value.get("files"), dict):
            value["files"] = _one_listing_per_file(value["files"], seen)
        return value

    def _read_raw(self, user_msg_id: str, stat_info: os.stat_result | None = None) -> dict | None:
        path = self._path(user_msg_id)
        try:
            st = stat_info if stat_info is not None else os.stat(path)
        except OSError:
            with self._cache_lock:
                self._manifest_cache.pop(user_msg_id, None)
            return None
        sig = (st.st_ino, st.st_mtime_ns, st.st_size)
        with self._cache_lock:
            cached = self._manifest_cache.get(user_msg_id)
            if cached is not None and cached[0] == sig:
                return copy.deepcopy(cached[1])
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(value, dict):
            return None
        with self._cache_lock:
            self._manifest_cache[user_msg_id] = (sig, value)
        return copy.deepcopy(value)

    def get(self, user_msg_id: str) -> dict | None:
        return self._read_cached(user_msg_id)

    def all(self) -> list[dict]:
        """Every readable checkpoint, oldest first."""
        rows: list[dict] = []
        seen_ids: set[str] = set()
        seen: dict[str, str] = {}
        try:
            entries = list(os.scandir(self.directory))
        except OSError:
            return rows
        for entry in entries:
            name = entry.name
            if name.startswith(".") or not name.endswith(".json"):
                continue
            uid = name[:-len(".json")]
            seen_ids.add(uid)
            try:
                st = entry.stat()
            except OSError:
                st = None
            value = self._read_cached(uid, st, seen)
            if value is not None:
                rows.append(value)
        with self._cache_lock:
            for stale_id in list(self._manifest_cache):
                if stale_id not in seen_ids:
                    self._manifest_cache.pop(stale_id, None)
        rows.sort(key=lambda row: int(row.get("sequence") or 0))
        return rows

    def ids(self) -> set[str]:
        try:
            return {
                item.name[:-len(".json")] for item in os.scandir(self.directory)
                if item.name.endswith(".json") and not item.name.startswith(".")
            }
        except OSError:
            return set()

    def of_turn(self, turn_id: str) -> dict | None:
        """The checkpoint that names a turn; one written lately is found first."""
        def written(entry: os.DirEntry) -> int:
            try:
                return entry.stat().st_mtime_ns
            except OSError:
                return 0

        try:
            entries = [item for item in os.scandir(self.directory)
                       if item.name.endswith(".json") and not item.name.startswith(".")]
        except OSError:
            return None
        rows = (self.get(item.name[:-len(".json")]) for item in sorted(entries, key=written, reverse=True))
        return next((row for row in rows if row and turn_id in (row.get("turn_ids") or [])), None)

    def capture(self, user_msg_id: str, turn_id: str | None = None) -> None:
        """Record the tracked files as they are when a prompt starts a turn.

        ``turn_id`` is the turn the prompt starts; its edits belong here.
        """
        with self._lock():
            if self._path(user_msg_id).exists():
                return
            sequence = current_mutation_sequence()
            rows = self.all()
            latest = rows[-1] if rows else {}
            # A turn on another branch may have added a path to an older
            # checkpoint after the newest one was taken.
            known: dict[str, dict] = {}
            for row in reversed(rows):
                for path, entry in (row.get("files") or {}).items():
                    known.setdefault(path, entry)
            files = {path: self._refresh(path, entry) for path, entry in known.items()}
            manifest.save(self._path(user_msg_id), {
                "version": 1,
                "user_msg_id": user_msg_id,
                "sequence": int(latest.get("sequence") or 0) + 1,
                "created_at": time.time(),
                "captured_sequence": sequence,
                "files": files,
                **({"turn_ids": [turn_id]} if turn_id else {}),
            })

    def bind_turn(self, turn_id: str, candidates) -> str | None:
        """Give a turn with no checkpoint of its own the one it belongs to.

        ``candidates`` are turn ids and prompt ids, nearest first: the first
        that owns or is a checkpoint takes the turn. Returns that prompt's id.
        """
        with self._lock():
            rows = self.all()
            for candidate in candidates:
                for row in rows:
                    turns = row.setdefault("turn_ids", [])
                    if candidate != row.get("user_msg_id") and candidate not in turns:
                        continue
                    if turn_id not in turns:
                        turns.append(turn_id)
                        manifest.save(self._path(str(row["user_msg_id"])), row)
                    return str(row["user_msg_id"])
            return None

    def track(
        self,
        abs_path: str,
        content_src: str | Path | None = None,
        *,
        turn_id: str | None = None,
        written_since=None,
    ) -> None:
        """Add a file to its turn's checkpoint before the turn first edits it.

        A turn no checkpoint names records in the newest one. A file the
        checkpoint already lists stays as listed, except when
        ``written_since(checkpoint, others, entry)`` says a turn of a prompt
        this one does not lead to wrote it after the checkpoint read it: the
        state to return to is then the one that turn left.
        """
        abs_path = recorded_path(abs_path)
        with self._lock():
            rows = self.all()
            if not rows:
                return
            owner = next((row for row in rows if turn_id and turn_id in (row.get("turn_ids") or [])), None)
            bound = owner is not None
            if owner is None:
                owner = rows[-1]
            files = owner.setdefault("files", {})
            abs_path = _listed_as(files, abs_path)
            if abs_path in files:
                others = [row for row in rows if row is not owner]
                if not (bound and written_since and written_since(owner, others, files[abs_path])):
                    return
            files[abs_path] = self._snapshot(abs_path, content_src)
            manifest.save(self._path(str(owner["user_msg_id"])), owner)

    def track_snapshot(
        self,
        path_key: str,
        entry: dict,
        *,
        turn_id: str | None = None,
        written_since=None,
    ) -> None:
        """Record an explicit snapshot descriptor (bash or remote ``mesh://``) for the turn."""
        path_key = recorded_path(path_key)
        with self._lock():
            rows = self.all()
            if not rows:
                return
            owner = next((row for row in rows if turn_id and turn_id in (row.get("turn_ids") or [])), None)
            bound = owner is not None
            if owner is None:
                owner = rows[-1]
            files = owner.setdefault("files", {})
            path_key = _listed_as(files, path_key)
            if path_key in files:
                others = [row for row in rows if row is not owner]
                if not (bound and written_since and written_since(owner, others, files[path_key])):
                    listed = files[path_key]
                    if listed.get("kind") != "mesh_file" or "mode" in listed or "mode" not in entry:
                        return
                    # Edited first and deleted now: its access rights are asked only before it goes.
                    entry = {**listed, "mode": entry["mode"]}
            files[path_key] = dict(entry)
            manifest.save(self._path(str(owner["user_msg_id"])), owner)

    def note_shell_gaps(
        self, turn_id: str, reasons: set[str], paths: list[str], lost: Iterable[dict] = (),
        written: Mapping[str, int] = MappingProxyType({}),
    ) -> None:
        """Say what of a turn's changes to files is not recorded.

        ``reasons`` are ``scan_limit`` (the folder holds more files than a
        scan covers), ``background`` (the command outlived its scan),
        ``other_machine`` (the command ran where the folder is not on this
        computer's disk, so nothing is scanned) and ``third_party_agent`` (the
        turn ran in an agent that changes files there by its own tools);
        ``paths`` changed but have no saved copy. ``lost`` is what is known of
        the contents those files had: ``path``, ``size``, where it was read
        ``digest``, and ``sequence``, the place of the loss among the writes of
        the workspace. Only so many are kept, those first of which a file in
        ``written`` (the digests and sizes the conversation wrote) may be a copy.
        """
        with self._lock():
            rows = self.all()
            owner = next((row for row in rows if turn_id in (row.get("turn_ids") or [])), None)
            owner = owner or (rows[-1] if rows else None)
            if owner is None:
                return
            held = owner.get("shell_gaps") or {}
            value = {
                "reasons": sorted(set(held.get("reasons") or []) | reasons),
                "paths": sorted(set(held.get("paths") or []) | set(paths))[:MAX_GAP_PATHS],
            }
            known = {(row["path"], row["size"], row.get("digest")): row
                     for row in (*(held.get("lost") or []), *lost)}
            sizes = set(written.values())
            if known:
                value["lost"] = sorted(known.values(), key=lambda row: (
                    row["digest"] not in written if row.get("digest") else row["size"] not in sizes))[:MAX_GAP_PATHS]
            if value != held:
                owner["shell_gaps"] = value
                manifest.save(self._path(str(owner["user_msg_id"])), owner)

    def shell_gaps(self, user_ids: list[str]) -> tuple[list[str], list[str]]:
        """``(reasons, paths)`` noted for the listed prompts."""
        there = self.ids()
        held = [(self.get(user_id) or {}).get("shell_gaps") or {} for user_id in user_ids if user_id in there]
        return (
            sorted({reason for value in held for reason in value.get("reasons") or []}),
            sorted({path for value in held for path in value.get("paths") or []}),
        )

    def note_no_snapshot(self, turn_id: str, reason: str) -> None:
        """Say why the scan, with its limits, and no snapshot recorded what a tool of a turn changed.

        ``reason`` is that of ``project_snapshots.NoSnapshot``.
        """
        with self._lock():
            rows = self.all()
            owner = next((row for row in rows if turn_id in (row.get("turn_ids") or [])), None)
            owner = owner or (rows[-1] if rows else None)
            if owner is None:
                return
            held = owner.setdefault("no_snapshots", {}).setdefault(turn_id, [])
            if reason not in held:
                held.append(reason)
                manifest.save(self._path(str(owner["user_msg_id"])), owner)

    def no_snapshots(self, user_ids: list[str] | None = None, turn_ids: list[str] | None = None) -> list[str]:
        """The reasons noted for the turns of the listed prompts, or for ``turn_ids``."""
        there = self.ids()
        rows = self.all() if user_ids is None else [self.get(name) or {} for name in user_ids if name in there]
        return sorted({
            reason for row in rows for turn, reasons in (row.get("no_snapshots") or {}).items()
            if turn_ids is None or turn in turn_ids for reason in reasons})

    def lost_contents(self, since: int) -> list[dict]:
        """What :meth:`note_shell_gaps` was told of the contents lost after ``since``, a workspace sequence.

        What was lost before a prompt was not there when it arrived, so going
        back to it takes nothing away.
        """
        return [lost for row in self.all() for lost in (row.get("shell_gaps") or {}).get("lost") or []
                if lost["sequence"] > since]

    def began_at(self, ids: Iterable[str]) -> int:
        """The workspace sequence at which the first of these prompts, or of the prompts of these turns, arrived."""
        ids = set(ids)
        return min((int(row.get("captured_sequence") or 0) for row in self.all()
                    if not ids.isdisjoint([row.get("user_msg_id"), *(row.get("turn_ids") or [])])), default=0)

    def store_bytes_blob(self, data: bytes) -> str:
        """Persist raw bytes into the shared blob store and return the hex digest."""
        self.blobs.mkdir(parents=True, exist_ok=True)
        payload = bytes(data)
        name = hashlib.sha256(payload).hexdigest()
        destination = self.blobs / name
        if destination.exists():
            return name
        temporary = self.blobs / f".tmp-{uuid.uuid4().hex}"
        output_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
        try:
            with os.fdopen(os.open(temporary, output_flags, 0o600), "wb") as output:
                view = memoryview(payload)
                while view:
                    written = output.write(view)
                    view = view[written:]
                output.flush()
                os.fsync(output.fileno())
            if destination.exists():
                return name
            replace_file(temporary, destination)
            return name
        finally:
            temporary.unlink(missing_ok=True)

    def _refresh(self, path: str, entry: dict) -> dict:
        if entry.get("kind") in {"mesh_file", "mesh_absent"} or is_elsewhere(path):
            return dict(entry)
        try:
            info = os.lstat(filesystem_path(path))
        except FileNotFoundError:
            return {"kind": "absent", "captured_sequence": current_mutation_sequence()}
        except OSError:
            return _unavailable("unreadable")
        if (
            entry.get("kind") == "regular"
            and stat.S_ISREG(info.st_mode)
            and entry.get("size") == info.st_size
            and entry.get("mtime_ns") == info.st_mtime_ns
        ):
            return entry
        return self._snapshot(path)

    def _snapshot(self, path: str, content_src: str | Path | None = None) -> dict:
        source = str(content_src) if content_src is not None else path
        # Read before the file, so a write racing this capture counts as later.
        sequence = current_mutation_sequence()
        try:
            info = os.lstat(filesystem_path(source))
        except FileNotFoundError:
            return {"kind": "absent", "captured_sequence": sequence}
        except OSError:
            return _unavailable("unreadable")
        if is_link_metadata(info) or not stat.S_ISREG(info.st_mode):
            return _unavailable("unsafe_file_type")
        try:
            digest = self.store_blob(source)
        except OSError:
            _log.warning("checkpoint could not capture %s", path, exc_info=True)
            return _unavailable("unreadable")
        return {
            "kind": "regular",
            "digest": f"sha256:{digest}",
            "mode": f"{stat.S_IMODE(info.st_mode):04o}",
            "size": info.st_size,
            "mtime_ns": info.st_mtime_ns,
            "captured_sequence": sequence,
        }

    def store_blob(self, source: str | Path) -> str:
        """Copy a regular file into the shared store; return its hex digest."""
        self.blobs.mkdir(parents=True, exist_ok=True)
        temporary = self.blobs / f".tmp-{uuid.uuid4().hex}"
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
        try:
            with os.fdopen(os.open(filesystem_path(source), flags), "rb") as handle:
                before = os.fstat(handle.fileno())
                digest = hashlib.sha256()
                output_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
                with os.fdopen(os.open(temporary, output_flags, 0o600), "wb") as output:
                    for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                        output.write(chunk)
                        digest.update(chunk)
                    output.flush()
                    os.fsync(output.fileno())
                after = os.fstat(handle.fileno())
            if (before.st_mtime_ns, before.st_size) != (after.st_mtime_ns, after.st_size):
                raise OSError(f"{source} changed while reading")
            name = digest.hexdigest()
            destination = self.blobs / name
            if destination.exists():
                return name
            replace_file(temporary, destination)
            return name
        finally:
            temporary.unlink(missing_ok=True)

    def blob_path(self, digest: str) -> Path:
        return self.blobs / str(digest).removeprefix("sha256:")

    def targets(self, user_ids_oldest_first: list[str]) -> dict[str, dict] | None:
        """Each tracked file's state before the listed prompts' turns edited it.

        That is the listing read earliest among the listed checkpoints. A file
        the first checkpoint does not list had not been edited yet, and a turn
        that joined an earlier prompt may first edit a file after a later
        prompt's turn did, so the earliest read is not always the first
        prompt's. ``None`` means the first prompt has no checkpoint.
        """
        if not user_ids_oldest_first:
            return None
        target = self.get(user_ids_oldest_first[0])
        if target is None:
            return None
        states = [*(target.get("files") or {}).items()]
        there = self.ids()
        for user_id in user_ids_oldest_first[1:]:
            later = (self.get(user_id) or {}) if user_id in there else {}
            states.extend((later.get("files") or {}).items())
        return {path: self._with_blob(entry) for path, entry in _read_earliest(states).items()}

    def beside_other_prompts(
        self,
        user_ids_oldest_first: list[str],
        first_writes: dict[str, int],
        other_writes: dict[str, int],
        recorded: dict[str, dict] | None = None,
    ) -> tuple[dict[str, dict], set[str]]:
        """Targets for paths that turns of other prompts also wrote.

        ``first_writes`` is where the listed prompts' turns first wrote each
        path and ``other_writes`` each path's newest write by a turn outside
        the list, both as workspace sequences. A listing read before the
        other write would take that turn's work back with it, so the target
        is the earliest listing read between the two. A path with no such
        listing, or whose other write comes after the first write and so sits
        on top of the listed turns' own edits, cannot be put back without
        losing the other turn's work: those are the second value. ``recorded``
        are further listings: what a snapshot before a command found.
        """
        seen: dict[str, str] = {}
        listings = [
            {file_key(path, seen): entry for path, entry in (row.get("files") or {}).items()}
            for row in map(self.get, user_ids_oldest_first) if row
        ] + [{file_key(path, seen): entry for path, entry in (recorded or {}).items()}]
        targets: dict[str, dict] = {}
        overwritten: set[str] = set()
        for path, newest in other_writes.items():
            first = int(first_writes.get(path) or 0)
            between = [
                entry for listing in listings
                if isinstance(entry := listing.get(file_key(path, seen)), dict)
                and newest <= _read_at(entry, -1) < first
            ]
            if newest > first or not between:
                overwritten.add(path)
                continue
            targets[path] = self._with_blob(min(between, key=_read_at))
        return targets, overwritten

    def _with_blob(self, entry: dict) -> dict:
        value = dict(entry)
        if value.get("kind") not in {"regular", "mesh_file"} or value.get("snapshot"):
            return value
        blob = self.blob_path(str(value.get("digest") or ""))
        if not blob.is_file():
            return _unavailable("backup_missing")
        value["blob_path"] = str(blob)
        value.pop("mtime_ns", None)
        return value

    def read_origin(self) -> dict:
        try:
            value = json.loads((self.root / ORIGIN_FILE).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return value if isinstance(value, dict) else {}


def _one_listing_per_file(files: dict, seen: dict[str, str] | None = None) -> dict:
    """A checkpoint's listing with one entry per file, under its recorded path.

    A file an older record lists under several spellings keeps the entry
    read earliest: that is the state before the turn's first edit.
    """
    if not has_two_spellings(files):
        return files
    seen = {} if seen is None else seen
    return _read_earliest(((recorded_path(path, seen), entry) for path, entry in files.items()), seen)


def _read_earliest(listed, seen: dict[str, str] | None = None) -> dict[str, dict]:
    """Of the ``(path, entry)`` pairs of one file, the one read earliest."""
    seen = {} if seen is None else seen
    earliest: dict[str, tuple[str, dict]] = {}
    for path, entry in listed:
        key = file_key(path, seen)
        if key not in earliest or _read_before(entry, earliest[key][1]):
            earliest[key] = (path, entry)
    return dict(earliest.values())


def _listed_as(files: dict, path: str) -> str:
    """The path a checkpoint already lists a file under, else ``path``."""
    if path in files:
        return path
    return next((listed for listed in files if names_one_file(listed, path)), path)


def _read_at(entry: dict, unknown: int = 0) -> int:
    """The workspace sequence at which a listing was read."""
    value = entry.get("captured_sequence")
    return value if isinstance(value, int) and not isinstance(value, bool) else unknown


def _read_before(entry: dict, other: dict) -> bool:
    """Whether a listing is known to have been read before another."""
    first, second = _read_at(entry, -1), _read_at(other, -1)
    return 0 <= first < second


def carry_checkpoints(
    source_session_dir: Path,
    target_session_dir: Path,
    id_map: dict[str, str],
    *,
    source_session_id: str,
) -> int:
    """Copy a session's checkpoints for the copied messages to a new session.

    A checkpoint is recorded only after every blob it refers to is in place.
    """
    source = PromptCheckpoints(source_session_dir)
    target = PromptCheckpoints(target_session_dir)
    carried = 0
    for row in source.all():
        new_id = id_map.get(str(row.get("user_msg_id")))
        if not new_id:
            continue
        try:
            for entry in (row.get("files") or {}).values():
                if entry.get("kind") == "regular":
                    _copy_blob(source, target, str(entry.get("digest") or ""))
        except OSError:
            _log.warning("checkpoint %s not carried", row.get("user_msg_id"), exc_info=True)
            continue
        copied = {**row, "user_msg_id": new_id}
        if "turn_ids" in row:
            copied["turn_ids"] = [id_map.get(turn, turn) for turn in row["turn_ids"]]
        manifest.save(target._path(new_id), copied)
        carried += 1
    if carried:
        from .store import CheckpointStore
        journal = CheckpointStore(source_session_dir)
        inherited = source.read_origin().get("turn_mutations") or {}
        records = {new: rows for old, new in id_map.items()
                   if (rows := journal.list_file_history(old) or inherited.get(old, []))}
        manifest.save(target.root / ORIGIN_FILE, {
            "turn_mutations": records,
            "source_session_id": source_session_id,
            "through_sequence": current_mutation_sequence(),
        })
    return carried


def _copy_blob(source: PromptCheckpoints, target: PromptCheckpoints, digest: str) -> None:
    from_path = source.blob_path(digest)
    to_path = target.blob_path(digest)
    if to_path.exists():
        return
    target.blobs.mkdir(parents=True, exist_ok=True)
    temporary = target.blobs / f".tmp-{uuid.uuid4().hex}"
    try:
        shutil.copyfile(from_path, temporary)
        os.chmod(temporary, 0o600)
        replace_file(temporary, to_path)
    finally:
        temporary.unlink(missing_ok=True)


def _writers_root() -> Path:
    from openprogram.state.paths import get_state_dir

    return get_state_dir() / "mutation-locks" / "last-writers"


def _writers_file(path: str) -> Path:
    """Where the writers of one file are kept, under whatever path they named it by."""
    return _writers_file_named(path_key(path))


def _writers_file_named(path: str) -> Path:
    name = hashlib.sha256(path.encode("utf-8")).hexdigest()[:32]
    return _writers_root() / f"{name}.json"


def _read_writers(path: str) -> tuple[dict[str, int], dict[str, int]]:
    """``(finished, started)``: each session's newest write to a path."""
    finished, started = _read_writers_file(_writers_file(path))
    for earlier in _earlier_writers_files(path):
        older_finished, older_started = _read_writers_file(earlier)
        finished = {**older_finished, **finished}
        started = {**older_started, **started}
    return finished, started


def _earlier_writers_files(path: str) -> list[Path]:
    """Files named after a path as given, before the spellings of one file were compared."""
    return sorted(_earlier_writers_files_named(path) - {_writers_file(path)})


def _earlier_writers_files_named(path: str) -> set[Path]:
    return {_writers_file_named(path)} | ({_writers_file_named(path.replace("\\", "/"))} if os.name == "nt" else set())


def _read_writers_file(file: Path) -> tuple[dict[str, int], dict[str, int]]:
    try:
        value = json.loads(file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}, {}
    if not isinstance(value, dict):
        return {}, {}
    if "finished" not in value and value.get("session"):
        return {str(value["session"]): int(value.get("sequence") or 0)}, {}
    return dict(value.get("finished") or {}), dict(value.get("started") or {})


def record_writer(path: str, session: str, sequence: int, stage: str) -> None:
    """Note a session's write to a path through a trusted tool.

    ``stage`` is ``started`` before the file changes, ``finished`` once the
    change is journaled and ``aborted`` when it never happened. A ``started``
    write counts until one of the others arrives, so a rewind planned in the
    middle of another session's edit leaves that file alone. Callers hold the
    workspace sequence lock.
    """
    finished, started = _read_writers(path)
    if stage == "started":
        started[session] = sequence
    else:
        started.pop(session, None)
        if stage == "finished":
            finished[session] = sequence
    newest_finished = dict(sorted(finished.items(), key=lambda item: item[1])[-MAX_WRITERS_PER_PATH:])
    newest_started = dict(sorted(started.items(), key=lambda item: item[1])[-MAX_WRITERS_PER_PATH:])
    root = _writers_root()
    root.mkdir(parents=True, exist_ok=True)
    manifest.save(_writers_file(path), {"path": path, "finished": newest_finished, "started": newest_started})
    for earlier in _earlier_writers_files(path):
        earlier.unlink(missing_ok=True)  # Its rows are in the file just written.


def writers_after(path: str, sequence: int) -> list[tuple[str, int]]:
    """Each session's newest write to a path later than ``sequence``."""
    finished, started = _read_writers(path)
    latest: dict[str, int] = {}
    for session, value in (*finished.items(), *started.items()):
        latest[session] = max(latest.get(session, 0), int(value))
    return [(session, value) for session, value in latest.items() if value > sequence]


def written_since(paths: Iterable[str], sequence: int) -> dict[str, set[str]]:
    """The sessions that wrote each of ``paths`` with a trusted tool after ``sequence``.

    For many paths as the disk spells them: only those that any tool ever wrote are looked up.
    """
    try:
        listed = set(os.listdir(_writers_root()))
    except OSError:
        return {}
    found = {}
    for path in paths:
        # On Windows ``path_key`` asks the disk how it spells the path, which here is known.
        own = _writers_file_named(os.path.normcase(path)) if os.name == "nt" else _writers_file(path)
        if own.name in listed or any(
                file.name in listed for file in _earlier_writers_files_named(path)):
            if sessions := {session for session, _ in writers_after(path, sequence)}:
                found[path] = sessions
    return found


def current_mutation_sequence() -> int:
    from openprogram.state.paths import get_state_dir

    counter = get_state_dir() / "mutation-locks" / "workspace-sequence"
    try:
        return int(counter.read_text(encoding="ascii").strip())
    except (OSError, ValueError):
        return 0
