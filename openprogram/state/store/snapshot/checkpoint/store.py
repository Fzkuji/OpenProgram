"""Per-session exact file-mutation journal and recovery snapshots."""
from __future__ import annotations

import difflib
import hashlib
import io
import json
import logging
import os
import shutil
import stat
import subprocess
import time
from collections import Counter
from typing import Any
import uuid
from collections.abc import Callable, Collection, Iterable
from contextlib import contextmanager
from pathlib import Path
from openprogram.host._platform.filesystem import (
    PRIVATE_DIRECTORY_MODE, deep_directory, filesystem_path, is_link_metadata, plain_path, under,
)

from . import manifest
from .manifest import content_key, contents_after_first_write
from .operations import HALF_WAY, UNDECIDED, FileOperations
from .paths import (
    first_spelling,
    is_elsewhere,
    listed_key,
    names_one_file,
    one_file_has_many_paths,
    one_row_per_file,
    path_basename,
    path_key,
    session_backup_root,
    turn_backup_dir,
    turn_manifest_path,
)
from .prompt_checkpoints import PromptCheckpoints, current_mutation_sequence, record_writer
from openprogram.host._platform.filesystem import (
    publish_new_file, read_json_or_none, remove_file, replace_file, retry_sharing_violation, sync_directory,
)

_log = logging.getLogger(__name__)


_STATS_MAX_BYTES = 1024 * 1024
# Matching takes up to 20 ms at this many line pairs, about what a git call costs.
_STATS_MAX_PAIRS = 10_000
_DIR_FD_APPLY_SUPPORTED = (
    hasattr(os, "O_DIRECTORY")
    and hasattr(os, "O_NOFOLLOW")
    and os.open in os.supports_dir_fd
    and os.stat in os.supports_dir_fd
    and os.stat in os.supports_follow_symlinks
    and os.rename in os.supports_dir_fd
    and os.link in os.supports_dir_fd
    and os.link in os.supports_follow_symlinks
    and os.unlink in os.supports_dir_fd
    and os.mkdir in os.supports_dir_fd
    and os.rmdir in os.supports_dir_fd
)


class MutationJournalError(RuntimeError):
    """A trusted mutation could not be recorded safely."""


def _io_elsewhere(path: str, operation: str) -> Callable[..., Any] | None:
    """What reads (``inspect``) or writes (``apply``) a file on another machine's disk; None for a path no
    machine here has, such as an older ``mesh://`` one."""
    if not str(path).startswith("machine://"):
        return None
    from openprogram.state.facts import host as host_facts
    return host_facts.file_there(operation)


def _digest(path: Path) -> str:
    value = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            value.update(chunk)
    return f"sha256:{value.hexdigest()}"


def _digest_fd(descriptor: int) -> str:
    value = hashlib.sha256()
    os.lseek(descriptor, 0, os.SEEK_SET)
    for chunk in iter(lambda: os.read(descriptor, 1024 * 1024), b""):
        value.update(chunk)
    return f"sha256:{value.hexdigest()}"


def _file_kind(mode: int) -> str:
    if stat.S_ISREG(mode):
        return "regular"
    if stat.S_ISLNK(mode):
        return "symlink"
    if stat.S_ISDIR(mode):
        return "directory"
    return "special"


def _has_nul(path: Path) -> bool:
    with path.open("rb") as handle:
        return b"\0" in handle.read(8192)


def text_lines(content: bytes) -> list[str]:
    """A file's lines as a diff shows them, each with its end: a change of
    line ends is a change of those lines. Only a newline ends a line."""
    return list(io.StringIO(content.decode("utf-8", errors="replace")))


def _line_stats(before: Path | None, after: Path | None) -> tuple[dict, str]:
    paths = [path for path in (before, after) if path is not None]
    if any(path.stat().st_size > _STATS_MAX_BYTES for path in paths):
        binary = any(_has_nul(path) for path in paths)
        return {"added": None, "removed": None, "binary": binary}, (
            "binary" if binary else "large"
        )
    raw_before = before.read_bytes() if before is not None else b""
    raw_after = after.read_bytes() if after is not None else b""
    if b"\0" in raw_before or b"\0" in raw_after:
        return {"added": None, "removed": None, "binary": True}, "binary"
    added, removed = _count_changed_lines(
        text_lines(raw_before), text_lines(raw_after), before, after,
    )
    return {"added": added, "removed": removed, "binary": False}, "available"


def _count_changed_lines(
    old: list[str], new: list[str], before: Path | None, after: Path | None,
) -> tuple[int, int]:
    """``(added, removed)``. Matching is quadratic in repeated lines, so it sees
    only the part that differs, and git counts that when it is long."""
    start, end = 0, min(len(old), len(new))
    while start < end and old[start] == new[start]:
        start += 1
    tail = 0
    while tail < end - start and old[-1 - tail] == new[-1 - tail]:
        tail += 1
    old = old[start:len(old) - tail]
    new = new[start:len(new) - tail]
    if not old or not new:
        return len(new), len(old)
    if len(old) * len(new) > _STATS_MAX_PAIRS:
        counted = _git_line_counts(before, after) if before is not None and after is not None else None
        if counted is not None:
            return counted
        # Without git: lines that only moved are not counted.
        held, wanted = Counter(old), Counter(new)
        return (wanted - held).total(), (held - wanted).total()
    added = removed = 0
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(
        a=old, b=new, autojunk=False,
    ).get_opcodes():
        if tag in {"insert", "replace"}:
            added += j2 - j1
        if tag in {"delete", "replace"}:
            removed += i2 - i1
    return added, removed


def _git_line_counts(before: Path, after: Path) -> tuple[int, int] | None:
    from openprogram.host._platform.process_ownership import no_window_creation_flags
    from openprogram.state.files.git_long_paths import LONG_PATH_OPTIONS

    try:
        # The user's git settings must not change what counts as a line. The
        # caller holds the conversation lock, so the wait is short.
        done = subprocess.run(
            ["git", "-c", "core.autocrlf=false", *LONG_PATH_OPTIONS, "diff", "--no-index", "--numstat", "--text",
             "--no-ext-diff", "--no-textconv", "--", plain_path(before), plain_path(after)],
            capture_output=True, stdin=subprocess.DEVNULL, timeout=1,
            creationflags=no_window_creation_flags(),
        )
        added, removed, _names = done.stdout.split(b"\t", 2)
        return int(added), int(removed)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def with_provenance(row: dict) -> dict:
    """A record as read, with a change only seen around a shell command as ``observed``.

    Anyone could have written such a change while the command ran, so no
    operation puts it back unasked. Older records call these changes exact
    and are recognised by their operation.
    """
    if (row.get("recoverability", "exact") == "exact" and row.get("operation") == "bash"
            and not is_elsewhere(row.get("path") or "")):
        return {**row, "recoverability": "observed"}
    return row


def folder_root(row: dict) -> str | None:
    """The folder below which a restore of this record may make the folders that are gone.

    The project's folder as it was recorded, or the folder the command ran in.
    """
    root = (row.get("project_locator") or {}).get("recorded_root") or row.get("workspace_root")
    # A project folder that went with its files is made again in the folder it was in.
    return os.path.dirname(root) if root and row.get("root_removed") else root


def folder_modes(path: str, below: str | None, mode_of: Callable[[str], int | None]) -> dict[str, str]:
    """The access rights of the folders of ``path`` under ``below``, for a restore that has to make them again.

    Empty on Windows, where a new folder takes its rights from the one it is in.
    """
    found: dict[str, str] = {}
    if os.name == "nt" or not below:
        return found
    folder = os.path.dirname(path)
    while folder != below and under(folder, below):
        if (mode := mode_of(folder)) is not None:
            found[folder] = f"{mode & 0o777:04o}"
        folder = os.path.dirname(folder)
    return found


def _mode_now(folder: str) -> int | None:
    try:
        info = os.lstat(folder)
    except OSError:
        return None
    return info.st_mode if stat.S_ISDIR(info.st_mode) else None


def pair_moves(created: dict[str, Any], gone: dict[str, Any]) -> dict[str, str]:
    """The file that is gone each new file continues, by equal keys; one of the same name first.

    A key identifies a file or its content; a path whose key is ``None`` is left out.
    """
    sources: dict[Any, list[str]] = {}
    for path, key in sorted(gone.items()):
        if key is not None:
            sources.setdefault(key, []).append(path)
    found = {}
    for path, key in sorted(created.items()):
        if key is None or key not in sources:
            continue
        candidates = sources[key]
        name = os.path.basename(path)
        found[path] = next((each for each in candidates if os.path.basename(each) == name), candidates[0])
        if len(candidates) > 1:
            candidates.remove(found[path])
    return found


def one_of(
    wanted: Iterable[str | None], contents: dict[str, list[str | None]], returning: dict[str, dict],
) -> dict[str, str | None]:
    """For each file the last of its ``contents`` that is ``wanted``, unless it goes back to that one itself."""
    wanted = set(wanted) - {None}
    return {path: next((key for key in reversed(keys) if key in wanted and key != content_key(returning.get(path))), None)
            for path, keys in contents.items()}


def names_before(rows: list[dict]) -> Callable[[str], set[str]]:
    """For a file in these records, every name its content had in them, its own included.

    A command's record says which file it moved (``moved_from``). An edit tool's
    move is two records, so a file also continues each one that let go of its content.
    """
    left: dict[str, set[str]] = {}
    for row in rows:
        for state in (row.get("before"), *contents_after_first_write(row)[:-1]) if row.get("path") else ():
            if (key := content_key(state)) and key != content_key(row.get("after")):
                left.setdefault(key, set()).add(row["path"])
    earlier: dict[str, set[str]] = {}
    for row in rows:
        if row.get("path"):
            earlier.setdefault(row["path"], set()).update(
                *(left.get(content_key(state), ()) for state in contents_after_first_write(row)),
                [row["moved_from"]] if row.get("moved_from") else ())

    def names(path: str) -> set[str]:
        found, ahead = set(), {path}
        while ahead:
            found |= ahead
            ahead = {source for each in ahead for source in earlier.get(each, ())} - found
        return found

    return names


def _only_observed(paths: list[str]) -> dict:
    return {
        "status": "unavailable",
        "actions": [],
        "conflicts": [],
        "unavailable": paths,
        "observed": paths,
        "error": "these files changed while a command ran; nothing else was recorded",
    }


class CheckpointStore:
    def __init__(
        self, session_dir: Path | None = None, *, recovery_root: Path | None = None,
    ):
        if session_dir is None and recovery_root is None:
            raise TypeError("session_dir or recovery_root is required")
        self.session_dir = Path(session_dir) if session_dir is not None else None
        self.recovery_root = deep_directory(recovery_root) if recovery_root is not None else None
        # ``(turn id, path)`` of older records that do not say who wrote them
        # and that the conversation cannot attribute to an edit tool.
        self.unattributed: set[tuple[str, str]] = set()
        #: What became of the rewinds, and of Undo and Redo of a turn's files, by the key of the request.
        self.operations = FileOperations(self.session_dir if self.session_dir is not None else Path())

    def _provenance(self, turn_id: str, entry: dict) -> dict:
        row = with_provenance(entry)
        if self.unattributed and row.get("recoverability") == "exact":
            path = str(row.get("path") or "")
            if (turn_id, path) in self.unattributed or one_file_has_many_paths() and any(
                turn == turn_id and names_one_file(listed, path) for turn, listed in self.unattributed
            ):
                row = {**row, "recoverability": "observed"}
        return row

    def _capture_regular(self, source: Path, destination: Path) -> dict:
        """Publish a durable, immutable version before any manifest references it."""
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination = destination.with_name(f"{destination.name}.{uuid.uuid4().hex}")
        native_source = filesystem_path(source)
        try:
            observed = os.lstat(native_source)
            if (not stat.S_ISREG(observed.st_mode) or is_link_metadata(observed)
                    or observed.st_nlink != 1):
                raise OSError("snapshot source must be an ordinary non-linked file")
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
            with os.fdopen(os.open(native_source, flags), "rb") as handle:
                before = os.fstat(handle.fileno())
                if (before.st_dev, before.st_ino) != (observed.st_dev, observed.st_ino):
                    raise OSError("snapshot source changed before opening")
                digest = hashlib.sha256()
                size = 0
                flags_out = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
                with os.fdopen(os.open(destination, flags_out, 0o600), "wb") as output:
                    for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                        output.write(chunk)
                        digest.update(chunk)
                        size += len(chunk)
                    output.flush()
                    os.fsync(output.fileno())
                after = os.fstat(handle.fileno())
                current = os.lstat(native_source)
                identity = lambda info: (info.st_dev, info.st_ino, info.st_size,
                                         info.st_mtime_ns, info.st_ctime_ns, info.st_mode)
                # Windows descriptor and pathname stat APIs can represent mode
                # and timestamps differently. Compare each API to its own
                # earlier observation; the open check binds their file identity.
                if identity(before) != identity(after) or identity(observed) != identity(current):
                    raise OSError("snapshot source changed while reading")
                if size != after.st_size:
                    raise OSError("snapshot size changed while reading")
            if os.name != "nt":
                directory = os.open(destination.parent, os.O_RDONLY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
            return {
                "kind": "regular", "digest": f"sha256:{digest.hexdigest()}",
                "blob_ref": destination.name,
                "mode": f"{stat.S_IMODE(current.st_mode):04o}", "size": size,
            }
        except OSError as exc:
            destination.unlink(missing_ok=True)
            raise MutationJournalError(f"cannot snapshot {source}: {exc}") from exc

    @staticmethod
    def _backup_name(manifest_path: Path, path: str) -> str:
        """The name a turn's manifest lists ``path`` under, else its new name.

        On Windows and macOS a turn can name one file by several paths, and an
        entry keeps the path it was first recorded with.
        """
        name = path_basename(path)
        if not one_file_has_many_paths() or is_elsewhere(path):
            return name
        files = manifest.load(manifest_path).get("files", {})
        if name in files:
            return name
        return next(
            (listed for listed, entry in files.items() if names_one_file(entry["path"], path)), name,
        )

    def backup_before_edit(
        self,
        turn_id: str,
        abs_path: str,
        *,
        content_src: str | Path | None = None,
        project_locator: dict | None = None,
    ) -> tuple[dict | None, dict] | None:
        """Prepare the record of a write; the entry before and after it, for :meth:`abort_edit`."""
        if not turn_id or not abs_path:
            return None
        manifest_path = turn_manifest_path(self.session_dir, turn_id)
        backup_name = self._backup_name(manifest_path, abs_path)
        target = Path(abs_path)
        try:
            target_stat = os.lstat(filesystem_path(target))
        except FileNotFoundError:
            target_stat = None
        except OSError as exc:
            raise MutationJournalError(f"cannot inspect {target}: {exc}") from exc

        if target_stat is not None and not stat.S_ISREG(target_stat.st_mode):
            raise MutationJournalError(
                f"unsafe file type for exact mutation: {_file_kind(target_stat.st_mode)}",
            )
        if target_stat is not None and target_stat.st_nlink != 1:
            raise MutationJournalError(
                f"hardlinked file has {target_stat.st_nlink} links",
            )
        started = self._note_writer(abs_path, "started")
        existing = manifest.load(manifest_path).get("files", {}).get(backup_name)
        if existing and existing.get("status") != "aborted":
            if existing.get("status") == "committed":
                found = self._inspect_state(abs_path)
                if not existing.get("pending") and not self._state_matches(found, existing.get("after") or {}):
                    # The entry keeps one before and one after state, so from
                    # here on it also covers a change this turn did not make.
                    manifest.mark_observed(manifest_path, backup_name)
                manifest.mark_pending(manifest_path, backup_name, {**found, "sequence": started})
            return existing, manifest.load(manifest_path)["files"][backup_name]
        backup_dir = turn_backup_dir(self.session_dir, turn_id)
        backup_dir.mkdir(parents=True, exist_ok=True)

        pre_existing = target_stat is not None
        recoverability = "exact"
        unavailable_reason = None
        if not pre_existing:
            before = {"kind": "absent"}
        else:
            source = Path(content_src) if content_src is not None else target
            try:
                source_stat = os.lstat(filesystem_path(source))
            except FileNotFoundError:
                source_stat = None
            if source_stat is None or not stat.S_ISREG(source_stat.st_mode):
                before = {"kind": "unavailable"}
                recoverability = "unavailable"
                unavailable_reason = "missing_preimage"
            else:
                before = self._capture_regular(source, backup_dir / backup_name)

        manifest.record_prepared(
            manifest_path,
            backup_name,
            abs_path,
            pre_existing=pre_existing,
            before=before,
            recoverability=recoverability,
            unavailable_reason=unavailable_reason,
            project_locator=project_locator,
            first_sequence=started,
            recorded_by="tool",
        )
        return existing, manifest.load(manifest_path)["files"][backup_name]

    def commit_after_edit(
        self, turn_id: str, abs_path: str, *, after: bytes | None, operation: str | None = None,
    ) -> None:
        """Record that ``after`` was written to the file, or that it was deleted (``None``).

        It is what the tool wrote, not what the file holds by now: somebody may have saved it again.
        """
        if not turn_id or not abs_path:
            return
        manifest_path = turn_manifest_path(self.session_dir, turn_id)
        backup_name = self._backup_name(manifest_path, abs_path)
        value = manifest.load(manifest_path)
        entry = value.get("files", {}).get(backup_name)
        if not entry:
            raise MutationJournalError(f"no prepared mutation for {abs_path}")
        backup_dir = turn_backup_dir(self.session_dir, turn_id)
        before = entry.get("before") or {
            "kind": "regular" if entry.get("pre_existing") else "absent",
        }
        after_blob: Path | None = None
        if after is None:
            written = {"kind": "absent"}
        else:
            try:
                mode = f"{stat.S_IMODE(os.lstat(filesystem_path(abs_path)).st_mode):04o}"
            except OSError:
                mode = before.get("mode") or "0644"
            written = self._capture_bytes_blob(after, backup_dir / f"{backup_name}.after", mode=mode)
            after_blob = backup_dir / written["blob_ref"]

        before_blob = (
            backup_dir / str(before.get("blob_ref"))
            if before.get("kind") == "regular" and before.get("blob_ref")
            else None
        )
        if before.get("kind") == "absent" and after is not None:
            canonical_operation = "create"
        elif before.get("kind") == "regular" and after is None:
            canonical_operation = "delete"
        else:
            canonical_operation = operation or "modify"
            if canonical_operation in {"write", "edit", "update", "add"}:
                canonical_operation = "modify"
        stats, diff_state = self._count(turn_id, before, written, before_blob, after_blob)
        mutation_sequence = self._next_mutation_sequence(
            path=abs_path, session=self.session_dir.name,
        )
        manifest.commit(
            manifest_path,
            backup_name,
            operation=canonical_operation,
            after=written,
            stats=stats,
            diff_state=diff_state,
            mutation_sequence=mutation_sequence,
            folder_modes=folder_modes(abs_path, folder_root(entry), _mode_now) if after is None else None,
        )

    @staticmethod
    def _capture_bytes_blob(data: bytes, destination: Path, *, mode: str = "0644", kind: str = "regular") -> dict:
        payload = bytes(data)
        destination = destination.with_name(f"{destination.name}.{uuid.uuid4().hex}")
        destination.parent.mkdir(parents=True, exist_ok=True)
        flags_out = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
        try:
            with os.fdopen(os.open(destination, flags_out, 0o600), "wb") as output:
                view = memoryview(payload)
                while view:
                    written = output.write(view)
                    view = view[written:]
                output.flush()
                os.fsync(output.fileno())
            sync_directory(destination.parent)
            return {
                "kind": kind,
                "digest": f"sha256:{hashlib.sha256(payload).hexdigest()}",
                "blob_ref": destination.name,
                "mode": mode,
                "size": len(payload),
            }
        except OSError as exc:
            destination.unlink(missing_ok=True)
            raise MutationJournalError(f"cannot snapshot byte payload: {exc}") from exc

    def record_external_mutation(
        self,
        turn_id: str,
        target_path: str,
        *,
        before_bytes: bytes | None,
        after_bytes: bytes | None,
        before_mode: str = "0644",
        after_mode: str = "0644",
        is_mesh: bool = False,
        operation: str = "bash",
        project_locator: dict | None = None,
        observed: bool = False,
        workspace_root: str | None = None,
        moved_from: str | None = None,
        moved_in: bool = False,
        folder_modes: dict[str, str] | None = None,
    ) -> None:
        """Persist one pre/post-mutation pair caught from bash or from a file tool that wrote elsewhere.

        ``observed`` marks a difference found around a shell command: the
        command, the user or another program may have written it. ``workspace_root``
        is the folder the command ran in; ``moved_from`` the path the file had before it;
        ``moved_in`` says that the file is older than the command and nobody knows its earlier path;
        ``folder_modes`` are the access rights of the folders a deleted file was in.
        """
        if not turn_id or not target_path:
            return
        found = None
        manifest_path = turn_manifest_path(self.session_dir, turn_id)
        backup_name = self._backup_name(manifest_path, target_path)
        backup_dir = turn_backup_dir(self.session_dir, turn_id)
        backup_dir.mkdir(parents=True, exist_ok=True)

        file_kind = "mesh_file" if is_mesh else "regular"
        absent_kind = "mesh_absent" if is_mesh else "absent"
        existing = manifest.load(manifest_path).get("files", {}).get(backup_name)
        first_started = self._note_writer(target_path, "started")
        if existing is None or existing.get("status") == "aborted":
            before_state = (
                self._capture_bytes_blob(before_bytes, backup_dir / backup_name, mode=before_mode, kind=file_kind)
                if before_bytes is not None
                else {"kind": absent_kind}
            )
            manifest.record_prepared(
                manifest_path,
                backup_name,
                target_path,
                pre_existing=before_bytes is not None,
                before=before_state,
                recoverability="observed" if observed else "exact",
                project_locator=project_locator,
                first_sequence=first_started,
            )
        else:
            before_state = existing.get("before") or {"kind": absent_kind}
            if before_bytes is not None and not is_mesh:
                found = {"kind": "regular", "size": len(before_bytes), "sequence": first_started,
                         "digest": f"sha256:{hashlib.sha256(before_bytes).hexdigest()}"}

        after_state = (
            self._capture_bytes_blob(after_bytes, backup_dir / f"{backup_name}.after", mode=after_mode, kind=file_kind)
            if after_bytes is not None
            else {"kind": absent_kind}
        )
        before_blob = (
            backup_dir / str(before_state.get("blob_ref"))
            if before_state.get("kind") in {"regular", "mesh_file"} and before_state.get("blob_ref")
            else None
        )
        after_blob = (
            backup_dir / str(after_state.get("blob_ref"))
            if after_state.get("kind") in {"regular", "mesh_file"} and after_state.get("blob_ref")
            else None
        )
        # Like the line counts, from the state before the turn's first change of the file.
        if after_bytes is not None and before_state.get("kind") == absent_kind:
            canonical_op = "create"
        elif before_bytes is not None and after_bytes is None:
            canonical_op = "delete"
        else:
            canonical_op = operation or "modify"
        stats, diff_state = self._count(turn_id, before_state, after_state, before_blob, after_blob)
        mutation_sequence = self._next_mutation_sequence(path=target_path, session=self.session_dir.name)
        manifest.commit(
            manifest_path,
            backup_name,
            operation=canonical_op,
            after=after_state,
            stats=stats,
            diff_state=diff_state,
            mutation_sequence=mutation_sequence,
            recoverability="observed" if observed else None,
            workspace_root=workspace_root,
            moved_from=moved_from,
            moved_in=moved_in,
            folder_modes=folder_modes,
            found=found,
        )

    def record_observed_changes(
        self, turn_id: str, changes: list, *, since: int, workspace_root: str,
        project_locator: dict | None = None, beside: tuple[str, ...] = (), empty_folders: list[str] | None = None,
        root_removed: bool = False, moved_in: Collection[str] = (), mode_of: Callable[[str], int | None] = lambda _folder: None,
    ) -> list[str]:
        """Record what a snapshot found around a command in one write, and return the recorded paths.

        ``changes`` have ``path``, ``before``, ``after``, ``added``, ``removed``,
        ``diff_state`` and ``moved_from``; their contents stay in the snapshots.
        ``since`` is the workspace sequence at which the snapshot before the
        command was taken; ``project_locator`` is that of the project's folder,
        without a ``path``. ``root_removed`` says that the project's folder went
        with its files. ``moved_in`` and the access rights of a folder before the
        command, which ``mode_of`` tells, are as in :meth:`record_external_mutation`.
        What an edit of this turn accounts for is left to that edit's record,
        as in :meth:`explains_change`.
        """
        if not turn_id or not changes:
            return []
        manifest_path = turn_manifest_path(self.session_dir, turn_id)
        value = manifest.load(manifest_path)
        files = value["files"]
        named = {listed_key(entry["path"]): name for name, entry in files.items()}
        below = os.path.dirname(workspace_root) if root_removed else workspace_root
        rights: dict[str, dict[str, str]] = {}

        def folders_of(path: str) -> dict[str, str]:
            folder = os.path.dirname(path)
            if folder not in rights:
                rights[folder] = folder_modes(path, below, mode_of)
            return rights[folder]

        started, moment = self._next_mutation_sequence(), time.time()
        sequence = self._next_mutation_sequence()
        recorded: list[str] = []
        joined: list[dict] = []
        for change in changes:
            path = change.path
            name = path_basename(path)
            if name not in files and (other := named.get(listed_key(path))) and names_one_file(files[other]["path"], path):
                name = other
            entry = files.get(name)
            if entry is not None and entry.get("status") != "aborted":
                if entry.get("recoverability") == "exact" and entry.get("status") == "committed":
                    if entry.get("pending"):
                        continue  # An edit is being written now and its commit records the result.
                    if self._same_recorded_state(entry.get("after") or {}, change.after):
                        if int(entry.get("first_sequence") or 0) > since and not self._same_recorded_state(
                                entry.get("before") or {}, change.before):
                            entry["recoverability"] = "observed"
                        if change.after.get("mode"):
                            entry["after"] = {**entry["after"], "mode": change.after["mode"]}
                        continue
                manifest.pass_through(entry, {**change.before, "sequence": started})
                entry.pop("pending", None)
                joined.append(entry)
            else:
                entry = files[name] = {
                    "path": path, "pre_existing": change.before["kind"] != "absent", "before": change.before,
                    "unavailable_reason": None, "prepared_at": moment, "first_sequence": started,
                    "read_sequence": since,
                    **({"project_locator": {**project_locator, "path": Path(
                        os.path.relpath(path, project_locator["recorded_root"])).as_posix()}} if project_locator else {}),
                }
            first = entry.get("before") or change.before
            modes = {**folders_of(path), **(entry.get("folder_modes") or {})} if change.after["kind"] == "absent" else {}
            entry.update({
                "status": "committed", "recoverability": "observed", "after": change.after,
                "operation": "delete" if change.after["kind"] == "absent"
                else "create" if first["kind"] == "absent" else "modify",
                "stats": {"added": change.added, "removed": change.removed, "binary": change.diff_state == "binary"},
                "diff_state": change.diff_state, "mutation_sequence": sequence, "committed_at": moment,
                "workspace_root": workspace_root,
                **({"moved_from": change.moved_from} if change.moved_from else {}),
                **({"moved_in": True} if path in moved_in else {}),
                **({"folder_modes": modes} if modes else {}),
                **({"beside": list(beside)} if beside else {}),
                **({"root_removed": True} if root_removed else {}),
            })
            recorded.append(path)
        self._count_joined(turn_id, joined)
        if empty_folders:
            value["empty_folders"] = sorted({*value.get("empty_folders", []), *empty_folders})
            modes = {folder: mode for path in empty_folders for folder, mode in folders_of(os.path.join(path, "file")).items()}
            if modes:
                value["empty_folder_modes"] = {**modes, **value.get("empty_folder_modes", {})}
        value["version"] = 2
        value["backed_at"] = value.get("backed_at") or moment
        manifest.save(manifest_path, value)
        return recorded

    def empty_folders(self, turn_ids: Iterable[str]) -> list[str]:
        """The empty folders that went while commands of these turns ran."""
        return sorted({
            folder for turn_id in self.with_history(turn_ids)
            for folder in manifest.load(turn_manifest_path(self.session_dir, turn_id)).get("empty_folders") or ()})

    def empty_folder_modes(self, turn_ids: Iterable[str]) -> dict[str, str]:
        """The access rights those folders, and the ones they were in, had first."""
        modes: dict[str, str] = {}
        for turn_id in self.with_history(turn_ids):
            held = manifest.load(turn_manifest_path(self.session_dir, turn_id)).get("empty_folder_modes") or {}
            modes = {**held, **modes}
        return modes

    def _count(
        self, turn_id: str, before: dict, after: dict, before_blob: Path | None, after_blob: Path | None,
    ) -> tuple[dict, str]:
        """``(stats, diff_state)`` between two recorded states; the earlier one may be stored in a snapshot."""
        if not before.get("snapshot"):
            return _line_stats(before_blob, after_blob)
        entry = {"before": before, "after": after}
        self._count_joined(turn_id, [entry])
        return entry["stats"], entry["diff_state"]

    def content_reader(self, turn_id: str, states: list[dict]) -> Callable[[dict], bytes | None]:
        """Reads what a file held in one of these ``states`` of the turn's records.

        Nothing for a file that was not there; ``None`` where the content is not held or is large."""
        from openprogram.state.store.snapshot.project_snapshots import contents

        read = contents.read(states, max_bytes=16 * _STATS_MAX_BYTES, each=_STATS_MAX_BYTES)

        def content(state: dict) -> bytes | None:
            if state.get("kind") in {"absent", "mesh_absent"}:
                return b""
            if state.get("digest") in read or not state.get("blob_ref") or int(state.get("size") or 0) > _STATS_MAX_BYTES:
                return read.get(state.get("digest"))
            try:
                return (turn_backup_dir(self.session_dir, turn_id) / state["blob_ref"]).read_bytes()
            except OSError:
                return None

        return content

    def _count_joined(self, turn_id: str, entries: list[dict]) -> None:
        """Count the lines of files this turn had changed before: from its first state to its last."""
        content = self.content_reader(turn_id, [entry[side] for entry in entries for side in ("before", "after")])
        deadline = time.monotonic() + 1.0
        for entry in entries:
            before, after = content(entry["before"]), content(entry["after"])
            if before is None or after is None or time.monotonic() > deadline:
                large = any(int(entry[side].get("size") or 0) > _STATS_MAX_BYTES for side in ("before", "after"))
                entry.update(stats={"added": None, "removed": None, "binary": False},
                             diff_state="large" if large else "timeout")
            elif b"\0" in before or b"\0" in after:
                entry.update(stats={"added": None, "removed": None, "binary": True}, diff_state="binary")
            else:
                added, removed = _count_changed_lines(text_lines(before), text_lines(after), None, None)
                entry.update(stats={"added": added, "removed": removed, "binary": False}, diff_state="available")

    def explains_change(
        self, turn_id: str, path: str, before: bytes | None, after: bytes | None, since: int,
    ) -> bool:
        """Whether this turn's own edit accounts for a difference found around a command.

        A turn can run an edit tool beside a command. When something else
        changed the file before that edit, the edit's record is marked too.
        """
        manifest_path = turn_manifest_path(self.session_dir, turn_id)
        name = self._backup_name(manifest_path, path)
        entry = manifest.load(manifest_path).get("files", {}).get(name)
        if not entry or entry.get("status") != "committed" or entry.get("recoverability") != "exact":
            return False

        def matches(state: dict | None, content: bytes | None) -> bool:
            if content is None:
                return (state or {}).get("kind") == "absent"
            return (state or {}).get("digest") == f"sha256:{hashlib.sha256(content).hexdigest()}"

        if entry.get("pending"):
            return True  # An edit is being written now and its commit records the result.
        if not matches(entry.get("after"), after):
            return False
        if int(entry.get("first_sequence") or 0) > since and not matches(entry.get("before"), before):
            manifest.mark_observed(manifest_path, name)
        return True

    def _note_writer(self, path: str, stage: str) -> int | None:
        try:
            return self._next_mutation_sequence(path=path, session=self.session_dir.name, stage=stage)
        except OSError:
            # Attribution is advisory; it never stops the edit.
            return None

    @staticmethod
    def _next_mutation_sequence(
        *, path: str | None = None, session: str | None = None, stage: str = "finished",
    ) -> int:
        """Allocate one durable workspace-wide mutation order value."""
        from openprogram.host._platform import locking

        from openprogram.state.paths import get_state_dir

        root = get_state_dir() / "mutation-locks"
        root.mkdir(parents=True, exist_ok=True)
        counter_path = root / "workspace-sequence"
        with (root / "workspace-sequence.lock").open("a+") as lock:
            locking.flock(lock.fileno(), locking.LOCK_EX)
            try:
                try:
                    current = int(counter_path.read_text(encoding="ascii").strip())
                except (FileNotFoundError, OSError, ValueError):
                    current = 0
                value = current + 1
                tmp = root / ".workspace-sequence.tmp"
                with tmp.open("w", encoding="ascii") as handle:
                    handle.write(str(value))
                    handle.flush()
                    os.fsync(handle.fileno())
                replace_file(tmp, counter_path)
                try:
                    self_descriptor = os.open(root, os.O_RDONLY)
                    try:
                        os.fsync(self_descriptor)
                    finally:
                        os.close(self_descriptor)
                except OSError:
                    pass  # Windows has no directory descriptor to sync
                if path and session:
                    try:
                        record_writer(path, session, value, stage)
                    except OSError:
                        # Attribution is advisory; the edit itself is journaled.
                        pass
                return value
            finally:
                locking.flock(lock.fileno(), locking.LOCK_UN)

    def abort_edit(
        self, turn_id: str, abs_path: str, error: str | None = None, *, unwritten: tuple[dict | None, dict] | None = None,
    ) -> None:
        """End an attempt that failed. One that wrote nothing gives, as ``unwritten``, what
        :meth:`backup_before_edit` returned, and the record is again as it was before it."""
        if not turn_id or not abs_path:
            return
        self._note_writer(abs_path, "aborted")
        manifest_path = turn_manifest_path(self.session_dir, turn_id)
        name = self._backup_name(manifest_path, abs_path)
        if unwritten is None:
            manifest.abort(manifest_path, name, error)
            return
        was, left = unwritten
        copied = left["before"].get("blob_ref")
        if manifest.take_back(manifest_path, name, was, left) and copied and copied != ((was or {}).get("before") or {}).get("blob_ref"):
            (turn_backup_dir(self.session_dir, turn_id) / copied).unlink(missing_ok=True)

    def with_history(self, turn_ids: Iterable[str]) -> list[str]:
        """Those of these turns that changed a file, each once. One look, however many turns there are."""
        there: set[str] = set()
        for folder in (session_backup_root(self.session_dir), Path(self.session_dir) / "file_backups"):
            try:
                there.update(os.listdir(folder))
            except OSError:
                continue
        return [turn_id for turn_id in dict.fromkeys(turn_ids) if turn_id in there]

    def list_mutations(self, turn_id: str) -> list[dict]:
        rows: list[dict] = []
        for _backup_name, entry in manifest.entries(
            turn_manifest_path(self.session_dir, turn_id),
        ):
            if entry.get("status") == "committed":
                row = dict(self._provenance(turn_id, entry))
                if row.get("pending"):
                    row.update(recoverability="unavailable", unavailable_reason="mutation_incomplete",
                               diff_state="unavailable")
                rows.append(row)
        return one_row_per_file(rows)

    def list_file_history(self, turn_id: str) -> list[dict]:
        """Project incomplete intents as unknown, never as successful mutations."""
        rows = []
        for _, entry in manifest.entries(turn_manifest_path(self.session_dir, turn_id)):
            status = entry.get("status")
            if status == "aborted":
                # Failure does not prove that the tool had no side effect.
                if self._state_matches(self._inspect_state(entry["path"]), entry.get("before") or {}):
                    continue
            elif status not in {"prepared", "committed"}:
                continue
            row = dict(self._provenance(turn_id, entry))
            if status in {"prepared", "aborted"} or entry.get("pending"):
                row.update(after={"kind": "unavailable"},
                           stats={"added": None, "removed": None, "binary": False},
                           diff_state="unavailable", recoverability="unavailable",
                           unavailable_reason="mutation_incomplete")
            rows.append(row)
        return rows

    def _inspect_state(self, path: str) -> dict:
        if is_elsewhere(path):
            inspect_fn = _io_elsewhere(path, "inspect")
            if inspect_fn is None:
                return {"kind": "unsafe_parent"}
            try:
                res = inspect_fn(str(path))
                return dict(res) if isinstance(res, dict) else {"kind": "unavailable"}
            except Exception:
                return {"kind": "unavailable"}
        try:
            chain = self._capture_parent_chain(path)
            if not _DIR_FD_APPLY_SUPPORTED:
                parent = self._verify_parent_path(path, chain)
            else:
                descriptor = self._open_verified_parent(path, chain)
        except (FileNotFoundError, NotADirectoryError):
            return {"kind": "absent"}
        except OSError:
            return {"kind": "unsafe_parent"}
        if not _DIR_FD_APPLY_SUPPORTED:
            return self._inspect_state_path(parent / Path(path).name)
        try:
            return self._inspect_state_at(descriptor, Path(path).name)
        finally:
            os.close(descriptor)

    @staticmethod
    def _capture_parent_chain(
        path: str, *, make_below: str | None = None, modes: dict[str, str] | None = None,
    ) -> dict:
        """The folders that lead to ``path``, each by its identity; none of them is a link.

        Folders that are gone raise ``FileNotFoundError``, unless they are below
        ``make_below`` and that folder is there. The chain then names them under
        ``missing``, and the restore makes them (:meth:`_make_missing_folders`).
        ``modes`` holds the access rights they had, as far as that was recorded.
        """
        target = Path(path)
        if not target.is_absolute() or not target.name:
            raise OSError(f"history path must be an absolute file path: {path}")
        parts = target.parent.parts
        if not parts:
            raise OSError(f"history path has no parent: {path}")
        current = Path(parts[0])
        root_info = os.lstat(filesystem_path(current))
        if not stat.S_ISDIR(root_info.st_mode) or is_link_metadata(root_info):
            raise OSError(f"unsafe root for history path: {path}")
        components = []
        missing: list[str] = []
        for position, name in enumerate(parts[1:], 1):
            above, current = current, current / name
            try:
                info = os.lstat(filesystem_path(current))
            except FileNotFoundError:
                if make_below is None or ".." in parts or not under(path_key(str(above)), path_key(make_below)):
                    raise
                missing = list(parts[position:])
                break
            if not stat.S_ISDIR(info.st_mode) or is_link_metadata(info):
                raise OSError(f"unsafe parent for history path: {current}")
            components.append({"name": name, "dev": info.st_dev, "ino": info.st_ino})
        chain = {
            "root": parts[0],
            "root_dev": root_info.st_dev,
            "root_ino": root_info.st_ino,
            "components": components,
        }
        if missing:
            known = {path_key(folder): mode for folder, mode in (modes or {}).items()}
            chain["missing"] = missing
            chain["missing_modes"] = [
                known.get(path_key(str(Path(*parts[:end])))) for end in range(len(parts) - len(missing) + 1, len(parts) + 1)]
        return chain

    @staticmethod
    def _verify_parent_path(path: str, chain: dict) -> Path:
        if chain.get("missing"):
            raise FileNotFoundError(f"a folder of {path} is missing")
        # Windows has no equivalent dir_fd primitive. This fallback rechecks each
        # parent with lstat but cannot prevent symlink-swap races; that weaker
        # guarantee is an accepted tradeoff for making restore available there.
        current = Path(str(chain["root"]))
        info = os.lstat(filesystem_path(current))
        if (
            not stat.S_ISDIR(info.st_mode)
            or is_link_metadata(info)
            or (info.st_dev, info.st_ino) != (
                chain.get("root_dev"), chain.get("root_ino"),
            )
        ):
            raise OSError(f"history root changed before apply: {path}")
        for component in chain.get("components", []):
            current = current / component["name"]
            info = os.lstat(filesystem_path(current))
            if (
                not stat.S_ISDIR(info.st_mode)
                or is_link_metadata(info)
                or (info.st_dev, info.st_ino) != (
                    component.get("dev"), component.get("ino"),
                )
            ):
                raise OSError(f"history parent changed before apply: {path}")
        return current

    @staticmethod
    def _open_verified_parent(path: str, chain: dict) -> int:
        if chain.get("missing"):
            raise FileNotFoundError(f"a folder of {path} is missing")
        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
        nofollow = getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(str(chain["root"]), flags | nofollow)
        try:
            info = os.fstat(descriptor)
            if (info.st_dev, info.st_ino) != (
                chain.get("root_dev"), chain.get("root_ino"),
            ):
                raise OSError(f"history root changed before apply: {path}")
            for component in chain.get("components", []):
                child = os.open(
                    component["name"], flags | nofollow, dir_fd=descriptor,
                )
                child_info = os.fstat(child)
                if (child_info.st_dev, child_info.st_ino) != (
                    component.get("dev"), component.get("ino"),
                ):
                    os.close(child)
                    raise OSError(f"history parent changed before apply: {path}")
                os.close(descriptor)
                descriptor = child
            return descriptor
        except Exception:
            os.close(descriptor)
            raise

    @staticmethod
    def _make_folder(path: str, chain: dict) -> dict:
        """Make one folder in the parent ``chain`` leads to, and return it as a component of a chain.

        Nothing that is there already is taken for it, a link least of all.
        Only the user has access to it (:meth:`_give_folder_mode`).
        """
        name = Path(path).name
        if not _DIR_FD_APPLY_SUPPORTED:
            parent = CheckpointStore._verify_parent_path(path, chain)
            native = filesystem_path(parent / name)
            os.mkdir(native)
            info = os.lstat(native)
            if not stat.S_ISDIR(info.st_mode) or is_link_metadata(info):
                raise OSError(f"history folder changed while it was made: {path}")
            return {"name": name, "dev": info.st_dev, "ino": info.st_ino}
        descriptor = CheckpointStore._open_verified_parent(path, chain)
        try:
            os.mkdir(name, PRIVATE_DIRECTORY_MODE, dir_fd=descriptor)
            info = os.stat(name, dir_fd=descriptor, follow_symlinks=False)
            if not stat.S_ISDIR(info.st_mode):
                raise OSError(f"history folder changed while it was made: {path}")
            os.fsync(descriptor)
            return {"name": name, "dev": info.st_dev, "ino": info.st_ino}
        finally:
            os.close(descriptor)

    @staticmethod
    def _give_folder_mode(path: str, chain: dict, mode: str | None) -> None:
        """Give the folder that ``chain`` leads to its earlier access rights; the user's own stay whole.

        One whose rights are not known stays the user's alone: it may have been private.
        """
        if mode is None or not _DIR_FD_APPLY_SUPPORTED:
            return
        descriptor = CheckpointStore._open_verified_parent(path, chain)
        try:
            special = stat.S_IMODE(os.fstat(descriptor).st_mode) & 0o7000
            os.fchmod(descriptor, special | 0o700 | int(mode, 8) & 0o777)
        except PermissionError:
            _log.warning("the folder %s stays private", path, exc_info=True)
        finally:
            os.close(descriptor)

    def _make_missing_folders(self, intent: dict, save: Callable[[], None]) -> None:
        """Make the folders the files of an operation go into, and note which they are.

        From here on the chains hold their identities, so each later step
        refuses another folder or a link in the place of one.
        """
        made: dict[Path, dict] = {}

        def make(folder: Path, whole: dict, mode: str | None) -> dict:
            """The folder as a component of a chain, made unless this operation did so, also under another spelling."""
            if folder in made:
                return made[folder]
            try:
                info = os.lstat(filesystem_path(folder))
            except OSError:
                info = None
            if info is not None and any((info.st_dev, info.st_ino) == (each["dev"], each["ino"]) for each in made.values()):
                made[folder] = {"name": folder.name, "dev": info.st_dev, "ino": info.st_ino}
                return made[folder]
            above = {**whole, "components": list(whole["components"])}
            component = made[folder] = self._make_folder(str(folder), above)
            intent.setdefault("made_folders", []).append({"path": str(folder), "parent_chain": above, **component})
            self._give_folder_mode(str(folder), {**above, "components": [*above["components"], component]}, mode)
            return component

        for action in intent["actions"]:
            chain = action["expected_current"].get("parent_chain")
            if not chain or not chain.get("missing"):
                continue
            whole = {key: value for key, value in chain.items() if key not in {"missing", "missing_modes"}}
            whole["components"] = list(chain["components"])
            folder = Path(chain["root"], *(component["name"] for component in whole["components"]))
            for name, mode in zip(chain["missing"], chain.get("missing_modes") or [None] * len(chain["missing"])):
                folder = folder / name
                whole["components"].append(make(folder, whole, mode))
            for state in ("expected_current", "target", "rollback"):
                action[state]["parent_chain"] = whole
        # A folder that comes back has the empty folders in it that it had.
        modes = {path_key(folder): mode for folder, mode in (intent.get("empty_folder_modes") or {}).items()}
        for path in intent.get("empty_folders") or ():
            folder = Path(path)
            above = next((parent for parent in folder.parents if parent in made), None)
            if above is None or folder in made:
                continue
            for name in folder.relative_to(above).parts:
                above = above / name
                if above not in made:
                    make(above, self._capture_parent_chain(str(above)), modes.get(path_key(str(above))))
        if made:
            save()

    def _remove_made_folders(self, intent: dict) -> None:
        """Take away the folders of an operation that was put back, as far as nothing is in them."""
        for folder in reversed(intent.get("made_folders") or []):
            path, chain, name = folder["path"], folder["parent_chain"], folder["name"]
            is_ours = lambda info, identity=(folder["dev"], folder["ino"]): stat.S_ISDIR(info.st_mode) and not is_link_metadata(info) and (
                info.st_dev, info.st_ino) == identity
            try:
                if not _DIR_FD_APPLY_SUPPORTED:
                    native = filesystem_path(self._verify_parent_path(path, chain) / name)
                    if is_ours(os.lstat(native)):
                        os.rmdir(native)
                    continue
                descriptor = self._open_verified_parent(path, chain)
                try:
                    if is_ours(os.stat(name, dir_fd=descriptor, follow_symlinks=False)):
                        os.rmdir(name, dir_fd=descriptor)
                finally:
                    os.close(descriptor)
            except OSError:
                _log.debug("the folder %s stays", path, exc_info=True)

    @staticmethod
    def _inspect_state_path(path: Path) -> dict:
        path = filesystem_path(path)
        try:
            info = os.lstat(path)
        except FileNotFoundError:
            return {"kind": "absent"}
        if is_link_metadata(info):
            return {"kind": "symlink"}
        if not stat.S_ISREG(info.st_mode):
            return {"kind": _file_kind(info.st_mode)}
        if info.st_nlink != 1:
            return {"kind": "hardlink", "links": info.st_nlink}
        file_descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0))
        try:
            return {
                "kind": "regular",
                "digest": _digest_fd(file_descriptor),
                "mode": f"{stat.S_IMODE(info.st_mode):04o}",
                "size": info.st_size,
            }
        finally:
            os.close(file_descriptor)

    @staticmethod
    def _inspect_state_at(descriptor: int, name: str) -> dict:
        try:
            info = os.stat(name, dir_fd=descriptor, follow_symlinks=False)
        except FileNotFoundError:
            return {"kind": "absent"}
        if not stat.S_ISREG(info.st_mode):
            return {"kind": _file_kind(info.st_mode)}
        if info.st_nlink != 1:
            return {"kind": "hardlink", "links": info.st_nlink}
        try:
            file_descriptor = os.open(name, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0), dir_fd=descriptor)
        except PermissionError:
            return {"kind": "unreadable"}
        try:
            return {
                "kind": "regular",
                "digest": _digest_fd(file_descriptor),
                "mode": f"{stat.S_IMODE(info.st_mode):04o}",
                "size": info.st_size,
            }
        finally:
            os.close(file_descriptor)

    @staticmethod
    def _state_matches(actual: dict, expected: dict) -> bool:
        if actual.get("kind") != expected.get("kind"):
            return False
        if expected.get("kind") in {"regular", "mesh_file"}:
            return actual.get("digest") == expected.get("digest")
        return expected.get("kind") in {"absent", "mesh_absent"}

    @staticmethod
    def _same_recorded_state(first: dict, second: dict) -> bool:
        if first.get("kind") != second.get("kind"):
            return False
        if first.get("kind") in {"regular", "mesh_file"}:
            return first.get("digest") == second.get("digest")
        return first.get("kind") in {"absent", "mesh_absent"}

    def _state_with_blob(self, turn_id: str, state: dict) -> dict:
        value = dict(state)
        if value.get("snapshot"):
            # A rewind copies the content there before it uses it.
            value["blob_path"] = str(PromptCheckpoints(self.session_dir).blob_path(str(value.get("digest"))))
        elif value.get("kind") in {"regular", "mesh_file"}:
            value["blob_path"] = str(
                turn_backup_dir(self.session_dir, turn_id)
                / str(value.get("blob_ref") or "")
            )
        return value

    @staticmethod
    def _blob_is_exact(state: dict) -> bool:
        if state.get("kind") not in {"regular", "mesh_file"}:
            return state.get("kind") in {"absent", "mesh_absent"}
        blob = Path(str(state.get("blob_path") or ""))
        if not blob.is_file():
            return False
        try:
            return _digest(blob) == state.get("digest")
        except OSError:
            return False

    def holding_lost_content(self, rows: list[dict], returning: dict[str, dict], began: int) -> set[str]:
        """The files that had, since these turns wrote them, content a command took off the disk after ``began`` without its being saved.

        ``rows`` are the turns' records in order. Such a file may be the last copy, also when it
        was changed since. It is not when that very content comes back at its path (``returning``)
        or is again at the path that lost it. The digest tells the content. Where nobody could
        read it, an edit tool's file of that very size is taken for it: a new one as it was first
        written, and one written after the loss at the path that lost it.
        """
        lost = PromptCheckpoints(self.session_dir).lost_contents(began)
        found: set[str] = set()
        seen: set[str] = set()
        observed = {row.get("path") for row in rows if row.get("recoverability") == "observed"}
        for row in rows if lost else ():
            path = row.get("path")
            is_new = path not in seen and (row.get("before") or {}).get("kind") == "absent"
            seen.add(path)
            for at, state in enumerate(contents_after_first_write(row)):
                key = content_key(state)
                if not path or key is None or key == content_key(returning.get(path)):
                    continue
                for each in lost:
                    digest = each.get("digest")
                    if digest != key and (digest or each["size"] != state.get("size") or path in observed):
                        continue
                    if (int(state.get("sequence") or 0) > each["sequence"] if names_one_file(each["path"], path)
                            else (digest or is_new and at == 0) and self._inspect_state(each["path"]).get("digest") != key):
                        found.add(path)
                        break
        return found

    def _only_copies(self, mutations: list[dict], direction: str, turn_ids: list[str]) -> list[str]:
        """Files an Undo would delete or overwrite although they are what is left of a file a command removed or overwrote.

        An Undo leaves what a command did, so that content would be nowhere. It counts
        too when the turns changed the file or moved it on since it had that content.
        """
        if direction != "revert":
            return []
        rows = sorted((row for row in mutations if row.get("path")), key=lambda row: row.get("mutation_sequence") or 0)
        first: dict[str, dict] = {}
        held: dict[str, list[str | None]] = {}
        gone: dict[str, str | None] = {}
        for row in rows:
            path, before = row["path"], row.get("before") or {}
            first.setdefault(path, before)
            if row.get("recoverability") == "observed":
                held.pop(path, None)
                if content_key(before) != content_key(row.get("after")):
                    gone[path] = content_key(before)
            else:
                held.setdefault(path, []).extend(map(content_key, contents_after_first_write(row)))
        kept = {
            path for path, source in pair_moves(one_of(gone.values(), held, first), gone).items()
            if self._inspect_state(source).get("digest") != gone[source]
        } | self.holding_lost_content(rows, first, PromptCheckpoints(self.session_dir).began_at(turn_ids))
        names = names_before(rows)
        return sorted(path for path, keys in held.items()
                      if keys[-1] is not None and keys[-1] != content_key(first[path]) and kept & names(path))

    def plan_history_operation(self, turn_id: str, direction: str) -> dict:
        if direction not in {"revert", "reapply"}:
            return {"status": "error", "error": f"unknown direction {direction!r}"}
        mutations = self.list_mutations(turn_id)
        if not mutations:
            return {"status": "error", "error": "no committed mutations"}
        only_copies = self._only_copies(mutations, direction, [turn_id])
        backup_dir = turn_backup_dir(self.session_dir, turn_id)
        actions = []
        conflicts = []
        unavailable = []
        observed = sorted(
            row["path"] for row in mutations if row.get("recoverability") == "observed"
        )
        mutations = [row for row in mutations if row.get("recoverability") != "observed"]
        if not mutations:
            return _only_observed(observed)
        for mutation in mutations:
            path = mutation.get("path") or ""
            source = mutation.get("after") if direction == "revert" else mutation.get("before")
            target = mutation.get("before") if direction == "revert" else mutation.get("after")
            if (
                not path
                or path in only_copies
                or mutation.get("recoverability") != "exact"
                or not isinstance(source, dict)
                or not isinstance(target, dict)
                or source.get("kind") not in {"regular", "absent", "mesh_file", "mesh_absent"}
                or target.get("kind") not in {"regular", "absent", "mesh_file", "mesh_absent"}
            ):
                unavailable.append(path)
                continue
            if is_elsewhere(path):
                parent_chain = []
            else:
                try:
                    parent_chain = self._capture_parent_chain(path, make_below=folder_root(mutation), modes=mutation.get("folder_modes"))
                except OSError:
                    unavailable.append(path)
                    continue
            source = {**source, "parent_chain": parent_chain}
            target = {**target, "parent_chain": parent_chain}
            missing_blob = False
            for state in (source, target):
                if state.get("kind") not in {"regular", "mesh_file"}:
                    continue
                blob = backup_dir / str(state.get("blob_ref") or "")
                if not state.get("blob_ref") or not blob.is_file():
                    missing_blob = True
                    break
            if missing_blob:
                unavailable.append(path)
                continue
            current = self._inspect_state(path)
            if self._state_matches(current, target):
                continue  # It already is what the operation would make it.
            if not self._state_matches(current, source):
                conflicts.append(path)
                continue
            actions.append({
                "path": path,
                "expected_current": source,
                "target": target,
                "rollback": source,
                "state": "pending",
                "error": None,
            })
        if unavailable:
            return {
                "status": "unavailable",
                "actions": actions,
                "conflicts": conflicts,
                "unavailable": unavailable,
                "error": "one or more mutations are not recoverable",
            }
        if conflicts:
            return {
                "status": "blocked",
                "actions": actions,
                "conflicts": conflicts,
                "unavailable": [],
                "error": "current file state does not match the recorded source",
            }
        return {
            "status": "ready",
            "actions": actions,
            "conflicts": [],
            "unavailable": [],
            "observed": sorted(observed),
        }

    def plan_rewind_operation(
        self,
        turn_ids: list[str],
        direction: str = "revert",
        only: set[str] | None = None,
    ) -> dict:
        """Fold a related turn set into one reversible action per path, or for the files ``only``.

        A file that already is what the operation would make it has no action.
        """
        if direction not in {"revert", "reapply"}:
            return {"status": "error", "error": f"unknown direction {direction!r}"}
        ordered_turn_ids = self.with_history(turn_ids)
        folded: dict[str, dict] = {}
        roots: dict[str, str] = {}
        modes: dict[str, dict[str, str]] = {}
        discontinuous: list[str] = []
        records = [
            (turn_id, mutation)
            for turn_id in reversed(ordered_turn_ids)
            for mutation in self.list_mutations(turn_id)
        ]
        # A file whose name changed only in case between turns has one path here.
        spelled = first_spelling(
            mutation["path"] for _turn_id, mutation in
            sorted(records, key=lambda item: item[1].get("mutation_sequence") or 0)
            if mutation.get("path")
        )
        unavailable: list[str] = self._only_copies([mutation for _turn_id, mutation in records], direction, ordered_turn_ids)
        if only is not None:
            only = {spelled(path) for path in only}
            records = [item for item in records if spelled(item[1].get("path") or "") in only]
            unavailable = [path for path in unavailable if spelled(path) in only]
        for _turn_id, mutation in records:
            if root := folder_root(mutation):
                roots[spelled(mutation["path"])] = root
            if mutation.get("folder_modes"):
                held = modes.setdefault(spelled(mutation["path"]), {})
                held.update({**mutation["folder_modes"], **held})
        observed = {
            spelled(mutation["path"]) for _turn_id, mutation in records
            if mutation.get("recoverability") == "observed"
        }
        if observed:
            records = [item for item in records if spelled(item[1].get("path") or "") not in observed]
        if observed and not records:
            return _only_observed(sorted(observed))
        if records and all(
            isinstance(mutation.get("mutation_sequence"), int)
            for _turn_id, mutation in records
        ):
            records.sort(key=lambda item: item[1]["mutation_sequence"])
        for turn_id, mutation in records:
            path = spelled(mutation.get("path") or "")
            before = mutation.get("before")
            after = mutation.get("after")
            if (
                not path
                or mutation.get("recoverability") != "exact"
                or not isinstance(before, dict)
                or not isinstance(after, dict)
                or before.get("kind") not in {"regular", "absent", "mesh_file", "mesh_absent"}
                or after.get("kind") not in {"regular", "absent", "mesh_file", "mesh_absent"}
            ):
                unavailable.append(path)
                continue
            before = self._state_with_blob(turn_id, before)
            after = self._state_with_blob(turn_id, after)
            if is_elsewhere(path):
                parent_chain = []
            else:
                try:
                    parent_chain = self._capture_parent_chain(path, make_below=roots.get(path), modes=modes.get(path))
                except OSError:
                    unavailable.append(path)
                    continue
            before["parent_chain"] = parent_chain
            after["parent_chain"] = parent_chain
            if not self._blob_is_exact(before) or not self._blob_is_exact(after):
                unavailable.append(path)
                continue
            current = folded.get(path)
            if current is None:
                folded[path] = {
                    "path": path,
                    "expected_current": after,
                    "target": before,
                    "rollback": after,
                    "turn_ids": [turn_id],
                    "state": "pending",
                    "error": None,
                }
                continue
            if not self._same_recorded_state(current["expected_current"], before):
                discontinuous.append(path)
                continue
            current["expected_current"] = after
            current["rollback"] = after
            current["turn_ids"].append(turn_id)

        unavailable = sorted(set(filter(None, unavailable)))
        discontinuous = sorted(set(filter(None, discontinuous)))
        if unavailable or discontinuous:
            return {
                "status": "unavailable",
                "actions": list(folded.values()),
                "conflicts": [],
                "unavailable": unavailable + discontinuous,
                "error": (
                    "one or more mutations are not recoverable"
                    if unavailable else "mutation journal is discontinuous"
                ),
            }
        actions = list(folded.values())
        if direction == "reapply":
            for action in actions:
                source = action["target"]
                target = action["expected_current"]
                action["expected_current"] = source
                action["target"] = target
                action["rollback"] = source
        actions = [action for action in actions if not self._state_matches(
            self._inspect_state(action["path"]), action["target"])]
        conflicts = [
            action["path"] for action in actions
            if not self._state_matches(
                self._inspect_state(action["path"]), action["expected_current"],
            )
        ]
        if conflicts:
            return {
                "status": "blocked",
                "actions": actions,
                "conflicts": conflicts,
                "unavailable": [],
                "error": "current file state does not match the folded source",
            }
        return {
            "status": "ready",
            "actions": actions,
            "conflicts": [],
            "unavailable": [],
            "observed": sorted(observed),
        }

    def _workspace_lock_path(self) -> Path:
        from openprogram.state.paths import get_state_dir

        root = get_state_dir() / "mutation-locks"
        root.mkdir(parents=True, exist_ok=True)
        return root / "history.lock"

    @contextmanager
    def _workspace_lock(self, _paths: list[str]):
        from openprogram.host._platform import locking

        with self._workspace_lock_path().open("a+") as handle:
            locking.flock(handle.fileno(), locking.LOCK_EX)
            try:
                yield
            finally:
                locking.flock(handle.fileno(), locking.LOCK_UN)

    def _apply_state(
        self,
        path: str,
        state: dict,
        backup_dir: Path,
        transaction_id: str,
        expected_current: dict | None = None,
    ) -> str | None:
        if is_elsewhere(path):
            apply_fn = _io_elsewhere(path, "apply")
            if apply_fn is None:
                raise OSError(f"nothing here writes {path}")
            payload: bytes | None = None
            kind = state.get("kind")
            if kind == "mesh_file":
                blob = (
                    Path(str(state.get("blob_path")))
                    if state.get("blob_path")
                    else (backup_dir / str(state.get("blob_ref") or ""))
                )
                if not blob.is_file():
                    raise OSError(f"missing recovery blob for {path}")
                if state.get("digest") and _digest(blob) != state.get("digest"):
                    raise OSError(f"recovery blob digest mismatch for {path}")
                payload = blob.read_bytes()
            elif kind != "mesh_absent":
                raise OSError(f"unsupported target state for {path}")
            apply_fn(str(path), payload, mode=str(state.get("mode") or ""))
            return None
        target = Path(path)
        tmp_name = f".{target.name}.{transaction_id}.tmp"
        guard_name = f".{target.name}.{transaction_id}.guard"
        expected = expected_current or self._inspect_state(path)
        chain = expected.get("parent_chain") or self._capture_parent_chain(path)
        if not _DIR_FD_APPLY_SUPPORTED:
            return self._apply_state_without_dir_fd(
                target,
                state,
                backup_dir,
                expected,
                chain,
                tmp_name,
                guard_name,
            )
        parent_descriptor = self._open_verified_parent(path, chain)
        try:
            if state.get("kind") == "regular":
                blob = Path(str(state.get("blob_path"))) \
                    if state.get("blob_path") else (
                        backup_dir / str(state.get("blob_ref") or "")
                    )
                if not blob.is_file():
                    raise OSError(f"missing recovery blob for {path}")
                if state.get("digest") and _digest(blob) != state.get("digest"):
                    raise OSError(f"recovery blob digest mismatch for {path}")
                tmp_descriptor = os.open(
                    tmp_name,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL
                    | getattr(os, "O_NOFOLLOW", 0),
                    0o600,
                    dir_fd=parent_descriptor,
                )
                try:
                    with blob.open("rb") as source:
                        for chunk in iter(lambda: source.read(1024 * 1024), b""):
                            view = memoryview(chunk)
                            while view:
                                written = os.write(tmp_descriptor, view)
                                view = view[written:]
                    os.fchmod(
                        tmp_descriptor,
                        int(str(state.get("mode") or "0644"), 8),
                    )
                    os.fsync(tmp_descriptor)
                finally:
                    os.close(tmp_descriptor)

            if expected.get("kind") == "regular":
                os.rename(
                    target.name, guard_name,
                    src_dir_fd=parent_descriptor, dst_dir_fd=parent_descriptor,
                )
                moved = self._inspect_state_at(parent_descriptor, guard_name)
                if not self._state_matches(moved, expected):
                    try:
                        os.rename(
                            guard_name, target.name,
                            src_dir_fd=parent_descriptor,
                            dst_dir_fd=parent_descriptor,
                        )
                    except FileExistsError:
                        pass
                    raise OSError(f"stale current state for {path}")
            elif expected.get("kind") != "absent":
                raise OSError(f"unsafe current state for {path}")

            if state.get("kind") == "regular":
                try:
                    publish_new_file(
                        tmp_name, target.name,
                        src_dir_fd=parent_descriptor,
                        dst_dir_fd=parent_descriptor,
                    )
                except FileExistsError as exc:
                    raise OSError(f"external writer created {path}") from exc
            elif state.get("kind") != "absent":
                raise OSError(f"unsupported target state for {path}")

            os.fsync(parent_descriptor)
            guard_exists = self._inspect_state_at(
                parent_descriptor, guard_name,
            ).get("kind") != "absent"
            return str(target.parent / guard_name) if guard_exists else None
        finally:
            try:
                os.unlink(tmp_name, dir_fd=parent_descriptor)
            except FileNotFoundError:
                pass
            os.close(parent_descriptor)

    def _apply_state_without_dir_fd(
        self,
        target: Path,
        state: dict,
        backup_dir: Path,
        expected: dict,
        chain: dict,
        tmp_name: str,
        guard_name: str,
    ) -> str | None:
        parent = self._verify_parent_path(str(target), chain)
        # The names beside the target are about 60 characters longer than its
        # own, so they pass 260 for a target that is still well inside it.
        tmp_path = filesystem_path(parent / tmp_name)
        guard_path = filesystem_path(parent / guard_name)
        native_target = filesystem_path(target)
        try:
            if state.get("kind") == "regular":
                blob = Path(str(state.get("blob_path"))) \
                    if state.get("blob_path") else (
                        backup_dir / str(state.get("blob_ref") or "")
                    )
                if not blob.is_file():
                    raise OSError(f"missing recovery blob for {target}")
                if state.get("digest") and _digest(blob) != state.get("digest"):
                    raise OSError(f"recovery blob digest mismatch for {target}")
                tmp_descriptor = os.open(
                    tmp_path,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0),
                    0o600,
                )
                try:
                    with blob.open("rb") as source:
                        for chunk in iter(lambda: source.read(1024 * 1024), b""):
                            view = memoryview(chunk)
                            while view:
                                written = os.write(tmp_descriptor, view)
                                view = view[written:]
                    os.chmod(tmp_path, int(str(state.get("mode") or "0644"), 8))
                    os.fsync(tmp_descriptor)
                finally:
                    os.close(tmp_descriptor)

            if expected.get("kind") == "regular":
                retry_sharing_violation(lambda: os.rename(native_target, guard_path))
                moved = self._inspect_state_path(guard_path)
                if not self._state_matches(moved, expected):
                    try:
                        retry_sharing_violation(lambda: os.rename(guard_path, native_target))
                    except FileExistsError:
                        pass
                    raise OSError(f"stale current state for {target}")
            elif expected.get("kind") != "absent":
                raise OSError(f"unsafe current state for {target}")

            if state.get("kind") == "regular":
                try:
                    publish_new_file(tmp_path, native_target)
                except FileExistsError as exc:
                    raise OSError(f"external writer created {target}") from exc
            elif state.get("kind") != "absent":
                raise OSError(f"unsupported target state for {target}")

            sync_directory(parent)
            guard_exists = self._inspect_state_path(guard_path).get("kind") != "absent"
            return str(parent / guard_name) if guard_exists else None
        finally:
            remove_file(tmp_path, read_only=True)

    def _restore_changed_guard(
        self,
        action: dict,
        guard_path: str,
        transaction_id: str,
    ) -> None:
        target = Path(action["path"])
        guard = Path(guard_path)
        applied_name = f".{target.name}.{transaction_id}.applied"
        chain = action["expected_current"].get("parent_chain") \
            or self._capture_parent_chain(action["path"])
        if not _DIR_FD_APPLY_SUPPORTED:
            self._restore_changed_guard_without_dir_fd(
                action, guard, applied_name, chain,
            )
            return
        descriptor = self._open_verified_parent(action["path"], chain)
        try:
            if self._inspect_state_at(descriptor, target.name).get("kind") != "absent":
                os.rename(
                    target.name, applied_name,
                    src_dir_fd=descriptor, dst_dir_fd=descriptor,
                )
                action["recovery_artifact"] = str(target.parent / applied_name)
            if self._inspect_state_at(descriptor, target.name).get("kind") != "absent":
                raise OSError(f"external writer recreated {target}")
            os.rename(
                guard.name, target.name,
                src_dir_fd=descriptor, dst_dir_fd=descriptor,
            )
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    def _restore_changed_guard_without_dir_fd(
        self,
        action: dict,
        guard: Path,
        applied_name: str,
        chain: dict,
    ) -> None:
        target = Path(action["path"])
        parent = self._verify_parent_path(action["path"], chain)
        applied_path = parent / applied_name
        guard_path = parent / guard.name
        if self._inspect_state_path(target).get("kind") != "absent":
            retry_sharing_violation(lambda: os.rename(filesystem_path(target), filesystem_path(applied_path)))
            action["recovery_artifact"] = str(applied_path)
        if self._inspect_state_path(target).get("kind") != "absent":
            raise OSError(f"external writer recreated {target}")
        retry_sharing_violation(lambda: os.rename(filesystem_path(guard_path), filesystem_path(target)))
        sync_directory(parent)

    @staticmethod
    def _sibling(action: dict, transaction_id: str, suffix: str) -> Path:
        target = Path(action["path"])
        return target.parent / f".{target.name}.{transaction_id}.{suffix}"

    def _unlink_sibling(self, action: dict, name: str) -> None:
        chain = action["expected_current"].get("parent_chain") or self._capture_parent_chain(action["path"])
        if not _DIR_FD_APPLY_SUPPORTED:
            remove_file(self._verify_parent_path(action["path"], chain) / name, read_only=True)
            return
        descriptor = self._open_verified_parent(action["path"], chain)
        try:
            os.unlink(name, dir_fd=descriptor)
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    def _discard_guards(self, intent: dict, save: Callable[[], None]) -> None:
        """Remove what a finished transaction left beside the files it touched.

        A guard goes only while it still holds the state the transaction moved
        aside; anything else in its place is not ours to delete. The
        transaction has already finished, so a failure here changes nothing.
        """
        transaction_id = str(intent.get("transaction_id") or "")
        try:
            for action in intent.get("actions") or []:
                for candidate, expected in (
                    (self._sibling(action, transaction_id, "guard"), action.get("rollback") or {}),
                    (self._sibling(action, f"{transaction_id}_rollback", "guard"), action.get("target") or {}),
                ):
                    try:
                        if expected.get("kind") == "regular" and self._state_matches(
                            self._inspect_state(str(candidate)), expected,
                        ):
                            self._unlink_sibling(action, candidate.name)
                    except OSError:
                        _log.warning("could not remove %s", candidate, exc_info=True)
                try:
                    self._unlink_sibling(action, self._sibling(action, transaction_id, "tmp").name)
                except OSError:
                    # Absent unless the transaction was interrupted.
                    pass
            if intent.get("status") == "rolled_back":
                self._remove_made_folders(intent)
            intent["guards_discarded"] = True
            save()
        except Exception:
            _log.warning("could not finish guard removal for %s", transaction_id, exc_info=True)

    def _put_guard_back(self, action: dict, guard: Path, expected: dict | None) -> bool:
        """Return a file moved aside by an interrupted apply to its path.

        ``expected`` is the state it must still hold; ``None`` takes any content.
        """
        moved = self._inspect_state(str(guard))
        if moved.get("kind") != "regular":
            return False
        if expected is not None and (
            expected.get("kind") != "regular" or not self._state_matches(moved, expected)
        ):
            return False
        target = Path(action["path"])
        chain = action["expected_current"].get("parent_chain") or self._capture_parent_chain(action["path"])
        try:
            if _DIR_FD_APPLY_SUPPORTED:
                descriptor = self._open_verified_parent(action["path"], chain)
                try:
                    publish_new_file(
                        guard.name, target.name,
                        src_dir_fd=descriptor, dst_dir_fd=descriptor,
                    )
                    os.fsync(descriptor)
                finally:
                    os.close(descriptor)
            else:
                parent = self._verify_parent_path(action["path"], chain)
                native_guard = filesystem_path(parent / guard.name)
                publish_new_file(native_guard, filesystem_path(target))
                sync_directory(parent)
        except OSError:
            _log.warning("could not put back %s", guard, exc_info=True)
            return False
        return True

    def _remove_second_names(self, action: dict, transaction_id: str) -> None:
        """Take away the names an apply that was killed left on a file beside its own.

        A file with two names is no ordinary file, and is not judged. The copy an apply writes first, and a file
        that was linked back from where it lay aside, are ours: their names hold the id of the transaction.
        """
        if is_elsewhere(action["path"]):
            return
        for each in (transaction_id, f"{transaction_id}_rollback"):
            guard = self._sibling(action, each, "guard")
            try:
                linked_back = os.path.samefile(filesystem_path(guard), filesystem_path(action["path"]))
            except OSError:
                linked_back = False
            for name in (self._sibling(action, each, "tmp").name, *((guard.name,) if linked_back else ())):
                try:
                    self._unlink_sibling(action, name)
                except OSError:
                    pass    # it is not there

    def _classify_interrupted_action(self, action: dict, transaction_id: str) -> str:
        """Where one action of an interrupted rewind stands on disk.

        An apply that stopped between moving the current file aside and
        linking the new one leaves the path absent; the moved file is put back
        and the action reads as it was before that step. Another program that
        still had the file open may have written to it since: that content goes
        back too, and the action reads as changed from outside.
        """
        actual = self._inspect_state(action["path"])
        if self._state_matches(actual, action["rollback"]):
            # An action may change only the permissions, and then the content is that of both.
            changed = self._state_matches(actual, action["target"]) and actual.get("mode") == action["target"].get("mode")
            return "target" if changed and actual.get("mode") != action["rollback"].get("mode") else "source"
        if self._state_matches(actual, action["target"]):
            return "target"
        if actual.get("kind") == "absent":
            if self._put_guard_back(
                action, self._sibling(action, transaction_id, "guard"), action["rollback"],
            ):
                return "source"
            if self._put_guard_back(
                action, self._sibling(action, f"{transaction_id}_rollback", "guard"), action["target"],
            ):
                return "target"
            for moved_by in (transaction_id, f"{transaction_id}_rollback"):
                if self._put_guard_back(action, self._sibling(action, moved_by, "guard"), None):
                    break
        return "external"

    def _roll_back_action(self, action: dict, backup_dir: Path, transaction_id: str) -> bool:
        """Return one touched path to its state before the transaction.

        ``False`` says that the path needs recovery. A step that stops after it
        moved the current file aside leaves the path absent, so the file is
        put back from its guard, also when the rollback itself stops there.
        """
        try:
            standing = self._classify_interrupted_action(action, transaction_id)
            if standing == "external":
                action["error"] = "external change prevents rollback"
                return False
            if standing == "target":
                self._put_back(action, transaction_id, backup_dir)
        except Exception as rollback_error:
            action["error"] = str(rollback_error)
            try:
                if self._classify_interrupted_action(action, transaction_id) != "source":
                    return False
            except OSError:
                _log.warning("could not inspect %s after its rollback failed", action["path"], exc_info=True)
                return False
        action["state"] = "rolled_back"
        return True

    @staticmethod
    def _intent_result(intent: dict) -> dict:
        committed = intent.get("status") == "committed"
        return {
            "status": intent.get("status", "error"),
            "transaction_id": intent.get("transaction_id"),
            "idempotency_key": intent.get("idempotency_key"),
            "restored_paths": [
                action["path"] for action in intent.get("actions", [])
            ] if committed else [],
            "conflicts": intent.get("conflicts", []),
            "unavailable": intent.get("unavailable", []),
            "error_code": intent.get("error_code"),
            "error": intent.get("error"),
        }

    @staticmethod
    def _rewind_intent_result(intent: dict, *, replayed: bool = False) -> dict:
        committed = intent.get("status") == "committed"
        return {
            "status": intent.get("status", "error"),
            "transaction_id": intent.get("transaction_id"),
            "idempotency_key": intent.get("idempotency_key"),
            "restored_paths": [
                action["path"] for action in intent.get("actions", [])
            ] if committed else [],
            "conflicts": intent.get("conflicts", []),
            "unavailable": intent.get("unavailable", []),
            "error_code": intent.get("error_code") or (
                "RECOVERY_REQUIRED" if intent.get("status") == "recovery_required" else None
            ),
            "error": intent.get("error"),
            "new_head_id": intent.get("target_head_id") if committed else None,
            "source_head_id": intent.get("expected_head_id"),
            "source_branch_id": intent.get("source_branch_id"),
            "target_branch_id": intent.get("target_branch_id"),
            "target_msg_id": intent.get("target_msg_id"),
            "turn_ids": intent.get("turn_ids", []),
            # The outcome of the rewind, the same on every answer for its
            # key. ``replayed`` says this call did not apply it, for the
            # work that is done once (``rewind.rewind_to``).
            "head_changed": (
                committed
                and intent.get("target_head_id") != intent.get("expected_head_id")
            ),
            "replayed": replayed,
            "mode": intent.get("mode", "code_and_conversation"),
            "skipped": intent.get("skipped", []),
            "observed": intent.get("observed", []),
        }

    def _take_back(self, intent: dict, save: Callable[[], None], backup_dir: Path) -> None:
        """Put the files an interrupted operation touched back to what they were. The caller holds the workspace.

        Its head moves in the write that ends it, so one that has not ended has not moved anything but files.
        """
        transaction_id = str(intent.get("transaction_id") or "recovery")
        actions = intent.get("actions") or []
        for action in actions:
            self._remove_second_names(action, transaction_id)
        states = [self._classify_interrupted_action(action, transaction_id) for action in actions]
        failed = "external" in states
        intent["error"] = "external state prevents deterministic recovery" if failed else "interrupted operation was taken back"
        for action in reversed(actions) if not failed else ():
            if not self._roll_back_action(action, backup_dir, transaction_id):
                failed = True
                intent["error"] = "automatic rollback could not complete"
        self._end(intent, save, failed)

    def _put_back(self, action: dict, transaction_id: str, backup_dir: Path) -> None:
        guard = self._apply_state(
            action["path"], action["rollback"], backup_dir, transaction_id + "_rollback", action["target"])
        if guard:
            action["rollback_guard_path"] = guard
        if not self._state_matches(self._inspect_state(action["path"]), action["rollback"]):
            raise OSError("rollback verification failed")

    def _end(self, intent: dict, save: Callable[[], None], failed: bool) -> None:
        """Note that nothing was changed after all, or that somebody has to look at it."""
        intent["status"] = "recovery_required" if failed else "rolled_back"
        if failed:
            intent["error_code"] = "RECOVERY_REQUIRED"
        save()
        if not failed:
            self._discard_guards(intent, save)

    def _apply_actions(self, intent: dict, save: Callable[[], None], backup_dir: Path,
                       commit: Callable[[], None]) -> None:
        """Bring every file to its target, check them all, and ``commit``; or put them all back.

        The caller holds the workspace and has noted the operation as ``applying``. Where each file stands is read
        from the disk when that is interrupted (:meth:`_classify_interrupted_action`), so nothing is noted in between.
        """
        transaction_id, touched = intent["transaction_id"], []
        try:
            self._make_missing_folders(intent, save)
            for action in intent["actions"]:
                touched.append(action)
                if not self._state_matches(self._inspect_state(action["path"]), action["expected_current"]):
                    raise OSError(f"stale current state for {action['path']}")
                guard_path = self._apply_state(
                    action["path"], action["target"], backup_dir, transaction_id, action["expected_current"])
                if guard_path:
                    action["guard_path"] = guard_path
                if not self._state_matches(self._inspect_state(action["path"]), action["target"]):
                    raise OSError(f"verification failed for {action['path']}")
                if guard_path and not self._state_matches(self._inspect_state(guard_path), action["rollback"]):
                    self._restore_changed_guard(action, guard_path, transaction_id)
                    raise OSError(f"external writer changed moved inode for {action['path']}")
                action["state"] = "verified"
            for action in intent["actions"]:
                if not self._state_matches(self._inspect_state(action["path"]), action["target"]):
                    raise OSError(f"external change after apply for {action['path']}")
            commit()
        except Exception as error:  # noqa: BLE001 - whatever stopped it, nothing may stay half done
            intent["status"] = "applying"
            failed = False
            for action in reversed(touched):
                if not self._roll_back_action(action, backup_dir, transaction_id):
                    failed = True
            intent["error"] = str(error)
            self._end(intent, save, failed)
            return
        self._discard_guards(intent, save)

    def has_unfinished_rewind(self) -> bool:
        """Whether an operation on files stopped between its beginning and its end."""
        return bool(self.operations.left(HALF_WAY))

    def rewind_under_way(self) -> bool:
        """Whether a rewind is being applied now, by any process or by this thread: who would finish
        an unfinished one waits for the same lock."""
        from openprogram.host._platform import locking

        with self._workspace_lock_path().open("a+", encoding="utf-8") as handle:
            try:
                locking.flock(handle.fileno(), locking.LOCK_EX | locking.LOCK_NB)
            except BlockingIOError:
                return True
            locking.flock(handle.fileno(), locking.LOCK_UN)
        return False

    def recover_operations(self) -> list[dict]:
        """Take back what a killed process left half way, and remove what finished ones left beside the files."""
        results = []
        for key in self.operations.left():
            with self._workspace_lock([]):
                intent = self.operations.read(key)
                if intent is None:
                    continue
                save = self._saving(key, intent)
                if intent["status"] not in UNDECIDED:
                    self._discard_guards(intent, save)
                    continue
                turn_id = intent.get("turn_id")
                self._take_back(intent, save, turn_backup_dir(self.session_dir, turn_id) if turn_id else self.session_dir)
                results.append(self._rewind_intent_result(intent, replayed=True))
        return results

    def _saving(self, key: str, intent: dict) -> Callable[[], None]:
        return lambda: self.operations.save(key, intent)

    def restored_writes(self) -> dict[tuple[str, str], int]:
        """Writes a committed rewind already took back, and no later one brought back.

        Keys are ``(turn id, path_key(path))``; the value is the workspace sequence
        through which that turn's writes to the path are gone from the file.
        """
        restored: dict[tuple[str, str], int] = {}
        # Restoring files is no write, so an undo and the redo after it have one sequence.
        for operation in sorted(self.operations.committed(), key=lambda each: (
                int(each.get("restores_through") or 0), float(each.get("asked_at") or 0))):
            through = int(operation.get("restores_through") or 0)
            brought_back = str(operation.get("target_msg_id") or "").startswith("reapply:")
            for action in operation["actions"]:
                for turn in action.get("turn_ids") or []:
                    key = (str(turn), path_key(str(action.get("path"))))
                    if brought_back:
                        restored.pop(key, None)
                    else:
                        restored[key] = through
        return restored

    def _validate_custom_history_actions(self, actions: list[dict]) -> dict:
        conflicts = []
        unavailable = []
        for action in actions:
            path = action.get("path") or ""
            if not path:
                unavailable.append(path)
                continue
            if not self._state_matches(
                self._inspect_state(path), action.get("expected_current") or {},
            ):
                conflicts.append(path)
                continue
            for state in (action.get("target") or {}, action.get("rollback") or {}):
                if not self._blob_is_exact(state):
                    unavailable.append(path)
                    break
        if unavailable:
            return {
                "status": "unavailable", "actions": actions,
                "conflicts": conflicts, "unavailable": sorted(set(unavailable)),
                "error": "custom history target is unavailable",
            }
        if conflicts:
            return {
                "status": "blocked", "actions": actions,
                "conflicts": sorted(set(conflicts)), "unavailable": [],
                "error": "current workspace does not match the source branch",
            }
        return {
            "status": "ready", "actions": actions,
            "conflicts": [], "unavailable": [],
        }

    @staticmethod
    def _plan_hash(actions: list[dict]) -> str:
        return "sha256:" + hashlib.sha256(
            json.dumps(actions, sort_keys=True).encode(),
        ).hexdigest()

    def _execute_history_intent(
        self, intent: dict, save: Callable[[], None], backup_dir: Path, *, preflight=None,
    ) -> dict:
        """Apply a prepared change of files as one: all of them or none."""
        with self._workspace_lock([action["path"] for action in intent.get("actions", [])]):
            if preflight is not None:
                current = preflight()
                if current.get("status") == "ready" and self._plan_hash(current["actions"]) != intent.get("plan_hash"):
                    current = {"error": "stale_plan"}
            else:
                current = self._current_state_of(intent, backup_dir)
            if current.get("status") != "ready":
                self._abort(intent, save, current)
                return self._intent_result(intent)
            intent["status"] = "applying"
            save()

            def commit() -> None:
                intent["status"] = "committed"
                save()
            self._apply_actions(intent, save, backup_dir, commit)
        return self._intent_result(intent)

    @staticmethod
    def _abort(intent: dict, save: Callable[[], None], current: dict) -> None:
        intent.update({
            "status": "aborted", "conflicts": current.get("conflicts", []),
            "unavailable": current.get("unavailable", []), "error": current.get("error"),
        })
        save()

    def _current_state_of(self, intent: dict, backup_dir: Path) -> dict:
        """Whether the files are as the operation expects them, and what it restores is there."""
        conflicts, unavailable = set(), set()
        for action in intent["actions"]:
            if not self._state_matches(self._inspect_state(action["path"]), action.get("expected_current") or {}):
                conflicts.add(action["path"])
            for state in (action.get("target") or {}, action.get("rollback") or {}):
                if state.get("kind") not in {"regular", "mesh_file"}:
                    continue
                blob = Path(str(state.get("blob_path") or backup_dir / str(state.get("blob_ref") or "")))
                if not blob.is_file() or (state.get("digest") and _digest(blob) != state.get("digest")):
                    unavailable.add(action["path"])
        return {
            "status": "unavailable" if unavailable else "blocked" if conflicts else "ready",
            "conflicts": sorted(conflicts), "unavailable": sorted(unavailable),
            "error": "custom history target is unavailable" if unavailable
            else "current file state does not match the recorded source",
        }

    def _manual_operation_path(self, operation_id: str) -> Path:
        if self.recovery_root is None:
            raise TypeError("recovery_root is required for manual document operations")
        if (
            not isinstance(operation_id, str)
            or len(operation_id) != 32
            or any(char not in "0123456789abcdef" for char in operation_id)
        ):
            raise ValueError("invalid operation_id")
        return self.recovery_root / "operations" / operation_id

    def _capture_manual_blob(self, source: Path, destination: Path) -> dict:
        try:
            info = os.lstat(filesystem_path(source))
        except FileNotFoundError as exc:
            raise MutationJournalError(f"snapshot source is missing: {source}") from exc
        if (not stat.S_ISREG(info.st_mode) or is_link_metadata(info)
                or info.st_nlink != 1 or info.st_size > 64 * 1024 * 1024):
            raise MutationJournalError("document source must be an ordinary file of at most 64 MiB")
        state = self._capture_regular(source, destination)
        state["sha256"] = state["digest"].removeprefix("sha256:")
        return state

    @staticmethod
    def _manual_descriptor(state: dict) -> dict:
        if state.get("kind") == "absent":
            return {"kind": "absent", "sha256": None, "mode": None, "size": 0, "blob_ref": None}
        return {
            "kind": "regular", "blob_ref": state["blob_ref"],
            "sha256": state["sha256"], "mode": state["mode"], "size": state["size"],
        }

    @contextmanager
    def _manual_operation_lock(self, operation_id: str):
        from openprogram.host._platform import locking

        operation_dir = self._manual_operation_path(operation_id)
        operation_dir.mkdir(parents=True, exist_ok=True)
        with (operation_dir / ".lock").open("a+") as handle:
            locking.flock(handle.fileno(), locking.LOCK_EX)
            try:
                yield
            finally:
                locking.flock(handle.fileno(), locking.LOCK_UN)

    def publish_document(
        self, operation_id: str, target_path: str | Path, source_path: str | Path,
        *, expected_revision: str | None = None,
        fingerprint: str, metadata: dict | None = None, make_below: str | None = None,
    ) -> dict:
        with self._manual_operation_lock(operation_id):
            return self._publish_document_locked(
                operation_id, target_path, source_path,
                expected_revision=expected_revision,
                fingerprint=fingerprint, metadata=metadata, make_below=make_below,
            )

    def _publish_document_locked(
        self, operation_id: str, target_path: str | Path, source_path: str | Path,
        *, expected_revision: str | None = None,
        fingerprint: str, metadata: dict | None = None, make_below: str | None = None,
    ) -> dict:
        """Durably publish one bounded ordinary file and return its receipt.

        With ``make_below`` the folders of ``target_path`` that are gone below that folder are made.
        """
        operation_dir = self._manual_operation_path(operation_id)
        intent_path = operation_dir / "intent.json"
        if not isinstance(fingerprint, str) or not fingerprint:
            raise ValueError("fingerprint is required")
        if intent_path.exists():
            existing = self.read_document_operation(operation_id)
            if existing.get("fingerprint") != fingerprint:
                raise ValueError("operation fingerprint conflict")
            if existing.get("status") != "prepared":
                return existing
            return existing
        target = Path(target_path)
        source = Path(source_path)
        if not target.is_absolute() or not source.is_absolute():
            raise ValueError("document paths must be absolute")
        operation_dir.mkdir(parents=True, exist_ok=True)
        before = {"kind": "absent"}
        native_target = filesystem_path(target)
        try:
            target_info = os.lstat(native_target)
        except FileNotFoundError:
            target_info = None
        if target_info is not None:
            if (not stat.S_ISREG(target_info.st_mode) or is_link_metadata(target_info)
                    or target_info.st_nlink != 1 or target_info.st_size > 64 * 1024 * 1024):
                raise MutationJournalError("document target must be an ordinary file of at most 64 MiB")
            before = self._capture_manual_blob(target, operation_dir / "before")
        candidate = self._capture_manual_blob(source, operation_dir / "candidate")
        # A publication changes bytes while retaining the target's existing
        # permissions.  Source permissions are relevant only when creating a
        # previously absent target.
        if before.get("kind") == "regular":
            candidate["mode"] = before["mode"]
        current_revision = before.get("sha256") if before["kind"] == "regular" else "absent"
        if expected_revision is not None and expected_revision != current_revision:
            raise MutationJournalError("document baseline does not match")
        parent_chain = self._capture_parent_chain(str(target), make_below=make_below)
        if before.get("kind") == "regular":
            before["blob_path"] = str(operation_dir / before["blob_ref"])
        before_state = {**before, "parent_chain": parent_chain}
        target_state = {**candidate, "parent_chain": parent_chain, "blob_path": str(operation_dir / candidate["blob_ref"])}
        if before["kind"] == "absent":
            before_state["parent_chain"] = parent_chain
        intent = {
            "version": 1, "status": "prepared", "operation_id": operation_id,
            "transaction_id": f"document_{uuid.uuid4().hex}", "fingerprint": fingerprint,
            "metadata": metadata or {}, "expected_revision": expected_revision,
            "target_path": str(target),
            "actions": [{"path": str(target), "expected_current": before_state,
                          "target": target_state, "rollback": before_state, "state": "pending", "error": None}],
            "before": self._manual_descriptor(before), "after": self._manual_descriptor(candidate),
        }

        def save() -> None:
            manifest.save(intent_path, intent)
        save()
        result = self._execute_history_intent(intent, save, operation_dir)
        if result.get("status") == "committed":
            intent["mtime"] = os.stat(native_target).st_mtime if os.path.exists(native_target) else None
            manifest.save(intent_path, intent)
        result.update({"fingerprint": fingerprint, "before": intent["before"], "after": intent["after"],
                       "revision": candidate["sha256"], "mtime": intent.get("mtime")})
        return result

    def put_back_document(self, target_path: str | Path) -> None:
        """Return a document that an unfinished publication left moved aside.

        A publication renames the current file before it puts the new one in
        its place; one that ended in between leaves the document absent. An
        existing file, whatever it holds, is left alone.
        """
        if self.recovery_root is None or os.path.lexists(filesystem_path(target_path)):
            return
        operations = Path(self.recovery_root) / "operations"
        if not operations.is_dir():
            return
        with self._workspace_lock([str(target_path)]):
            for intent_path in operations.glob("*/intent.json"):
                intent = read_json_or_none(intent_path)
                if not isinstance(intent, dict) or intent.get("status") in {"committed", "rolled_back", "aborted"}:
                    continue
                transaction_id = str(intent.get("transaction_id") or "")
                for action in intent.get("actions") or []:
                    if action.get("path") != str(target_path):
                        continue
                    self._classify_interrupted_action(action, transaction_id)
                    if os.path.lexists(filesystem_path(target_path)):
                        return

    def read_document_operation(self, operation_id: str) -> dict:
        path = self._manual_operation_path(operation_id) / "intent.json"
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (FileNotFoundError, OSError, json.JSONDecodeError) as exc:
            if isinstance(exc, FileNotFoundError):
                return {"status": "not_found", "operation_id": operation_id}
            return {"status": "recovery_required", "operation_id": operation_id,
                    "error_code": "RECOVERY_REQUIRED", "error": "invalid document intent"}
        if not isinstance(value, dict):
            return {"status": "recovery_required", "operation_id": operation_id,
                    "error_code": "RECOVERY_REQUIRED", "error": "invalid document intent"}
        def valid_descriptor(descriptor: object) -> bool:
            if not isinstance(descriptor, dict) or descriptor.get("kind") not in {"absent", "regular"}:
                return False
            if descriptor["kind"] == "absent":
                return descriptor.get("size") == 0
            return (
                isinstance(descriptor.get("blob_ref"), str)
                and bool(descriptor["blob_ref"])
                and descriptor["blob_ref"] not in {".", ".."}
                and Path(descriptor["blob_ref"]).name == descriptor["blob_ref"]
                and isinstance(descriptor.get("sha256"), str)
                and len(descriptor["sha256"]) == 64
                and all(char in "0123456789abcdef" for char in descriptor["sha256"])
                and isinstance(descriptor.get("mode"), str)
                and isinstance(descriptor.get("size"), int)
                and descriptor["size"] >= 0
            )
        invalid = (
            value.get("operation_id") != operation_id
            or not valid_descriptor(value.get("before"))
            or not valid_descriptor(value.get("after"))
        )
        if invalid or value.get("status") in {"prepared", "applying"}:
            value = {**value, "status": "recovery_required", "error_code": "RECOVERY_REQUIRED",
                     "error": "invalid or incomplete document operation requires recovery"}
        after = value.get("after")
        revision = after.get("sha256") if isinstance(after, dict) else None
        return {"status": value.get("status", "error"), "transaction_id": value.get("transaction_id"),
                "operation_id": value.get("operation_id", operation_id), "fingerprint": value.get("fingerprint"),
                "before": value.get("before"), "after": value.get("after"),
                "revision": revision, "mtime": value.get("mtime"),
                "error_code": value.get("error_code"), "error": value.get("error")}

    @staticmethod
    def rewind_plan_hash(
        turn_ids: list[str],
        expected_head_id: str | None,
        target_head_id: str | None,
        actions: list[dict],
        source_branch_id: str | None = None,
    ) -> str:
        return "sha256:" + hashlib.sha256(
            json.dumps({
                "turn_ids": turn_ids,
                "expected_head_id": expected_head_id,
                "target_head_id": target_head_id,
                "actions": actions,
                **({"source_branch_id": source_branch_id} if source_branch_id else {}),
            }, sort_keys=True).encode(),
        ).hexdigest()

    def apply_history_operation(
        self,
        turn_id: str,
        direction: str,
        *,
        idempotency_key: str | None = None,
    ) -> dict:
        key = self.turn_operation(turn_id, direction, idempotency_key or uuid.uuid4().hex)
        existing = self.operations.read(key)
        if existing is not None:
            if existing["status"] in UNDECIDED:
                self.recover_operations()
                existing = self.operations.read(key) or existing
            return self._intent_result(existing)
        plan = self.plan_history_operation(turn_id, direction)
        if plan.get("status") != "ready":
            return {
                **plan,
                "transaction_id": None,
                "restored_paths": [],
            }
        intent = {
            "transaction_id": f"{direction}_{uuid.uuid4().hex}",
            "idempotency_key": idempotency_key,
            "turn_id": turn_id,
            "direction": direction,
            "plan_hash": self._plan_hash(plan["actions"]),
            "status": "prepared",
            "actions": plan["actions"],
            "conflicts": [],
            "unavailable": [],
            "error": None,
        }
        save = self._saving(key, intent)
        save()
        return self._execute_history_intent(
            intent, save, turn_backup_dir(self.session_dir, turn_id),
            preflight=lambda: self.plan_history_operation(turn_id, direction),
        )

    @staticmethod
    def turn_operation(turn_id: str, direction: str, key: str) -> str:
        """What a request to undo or redo the files of one turn is kept under."""
        return f"{direction}:{turn_id}:{key}"

    def apply_rewind_operation(
        self,
        turn_ids: list[str],
        *,
        expected_head_id: str | None,
        target_head_id: str | None,
        get_head,
        commit: Callable[[Callable[[], None]], bool],
        idempotency_key: str | None = None,
        target_msg_id: str | None = None,
        source_branch_id: str | None = None,
        target_branch_id: str | None = None,
        expected_plan_hash: str | None = None,
        custom_actions: list[dict] | None = None,
        action_planner: Callable[[], Any] | None = None,
        intent_extra: dict | None = None,
    ) -> dict:
        """Apply one file plan, and move the head in the write that notes it as done.

        ``commit(end)`` changes the conversation and calls ``end()`` inside
        the same write; ``False`` when the conversation moved on, and then
        every file is put back. Without files that write is all there is.

        The plan is ``custom_actions``, or made here from the turns. ``action_planner``
        returns the actions for the disk as it is; it runs under the lock of
        the workspace, so a change in between aborts as a stale plan.
        """
        key = idempotency_key or uuid.uuid4().hex
        existing = self.operations.read(key)
        if existing is not None:
            return self._answer_again(key, existing, target_msg_id, expected_plan_hash)

        def file_plan(again: bool) -> dict:
            if again and action_planner is not None:
                planned = action_planner()
                if isinstance(planned, dict):
                    return planned
                return self._validate_custom_history_actions(planned)
            if custom_actions is not None:
                return self._validate_custom_history_actions(custom_actions)
            return self.plan_rewind_operation(turn_ids)

        nothing = {"transaction_id": None, "restored_paths": [], "new_head_id": None, "head_changed": False}
        plan = file_plan(False)
        if plan.get("status") != "ready":
            return {**plan, **nothing}

        def hash_of(actions: list[dict]) -> str:
            return self.rewind_plan_hash(turn_ids, expected_head_id, target_head_id, actions, source_branch_id)

        plan_hash = hash_of(plan["actions"])
        if expected_plan_hash and expected_plan_hash != plan_hash:
            return {"status": "aborted", "conflicts": [], "unavailable": [], "error": "stale_plan", **nothing}
        intent = {
            "transaction_id": f"rewind_{uuid.uuid4().hex}",
            "idempotency_key": key,
            "turn_ids": turn_ids,
            "expected_head_id": expected_head_id,
            "target_head_id": target_head_id,
            "actions": plan["actions"],
            "target_msg_id": target_msg_id,
            "source_branch_id": source_branch_id,
            "target_branch_id": target_branch_id,
            "plan_hash": plan_hash,
            "asked_at": time.time(),
            "status": "prepared",
            "conflicts": [],
            "unavailable": [],
            "error": None,
            **(intent_extra or {}),
        }
        save = self._saving(key, intent)

        def end() -> None:
            intent["status"] = "committed"
            save()

        def move() -> None:
            try:
                moved = commit(end)
            except Exception:
                # What is told after the write may fail; the write itself stands.
                if (self.operations.read(key) or {}).get("status") != "committed":
                    raise
                _log.warning("the rewind %s is done, but not everyone was told", key, exc_info=True)
                return
            if not moved:
                raise OSError("stale_head")

        if not intent["actions"]:
            intent["restores_through"] = current_mutation_sequence()
            try:
                move()
            except OSError as error:
                self._abort(intent, save, {"error": str(error)})
            return self._rewind_intent_result(intent)
        save()
        with self._workspace_lock([action["path"] for action in intent["actions"]]):
            if get_head() != expected_head_id:
                current = {"error": "stale_head"}
            else:
                current = file_plan(True)
                if current.get("status") == "ready" and hash_of(current["actions"]) != plan_hash:
                    current = {"error": "stale_plan"}
            if current.get("status") != "ready":
                self._abort(intent, save, current)
                return self._rewind_intent_result(intent)
            intent["status"] = "applying"
            # Every write up to here is one this restore takes back.
            intent["restores_through"] = current_mutation_sequence()
            save()
            self._apply_actions(intent, save, self.session_dir, move)
        return self._rewind_intent_result(intent)

    def _answer_again(self, key: str, existing: dict, target_msg_id: str | None, expected_plan_hash: str | None) -> dict:
        """The first result of a request that came again."""
        if target_msg_id != existing.get("target_msg_id") or (
                expected_plan_hash and expected_plan_hash != existing.get("plan_hash")):
            return {
                "status": "idempotency_conflict",
                "transaction_id": existing.get("transaction_id"),
                "restored_paths": [],
                "conflicts": [],
                "unavailable": [],
                "error": "idempotency key is bound to another rewind request",
                "new_head_id": None,
                "head_changed": False,
            }
        if existing["status"] in UNDECIDED:
            self.recover_operations()
            existing = self.operations.read(key) or existing
        return self._rewind_intent_result(existing, replayed=True)

    def restore_turn(self, turn_id: str) -> list[str]:
        """Legacy best-effort restore; task B replaces this execution path."""
        restored: list[str] = []
        manifest_path = turn_manifest_path(self.session_dir, turn_id)
        backup_dir = turn_backup_dir(self.session_dir, turn_id)
        for backup_name, entry in manifest.entries(manifest_path):
            if (entry.get("status") == "aborted"
                    or self._provenance(turn_id, entry).get("recoverability") == "observed"):
                continue
            original = entry.get("path") or ""
            pre_existing = bool(entry.get("pre_existing"))
            if not original:
                continue
            try:
                if is_elsewhere(original):
                    apply_fn = _io_elsewhere(original, "apply")
                    if apply_fn is None:
                        continue
                    if not pre_existing:
                        apply_fn(str(original), None)
                    else:
                        source = backup_dir / str((entry.get("before") or {}).get("blob_ref") or backup_name)
                        if not source.is_file():
                            continue
                        apply_fn(str(original), source.read_bytes())
                    restored.append(original)
                    continue
                if not pre_existing:
                    if Path(original).exists():
                        remove_file(original, read_only=True)
                        restored.append(original)
                    continue
                source = backup_dir / str((entry.get("before") or {}).get("blob_ref") or backup_name)
                if not source.exists():
                    continue
                destination = Path(original)
                destination.parent.mkdir(parents=True, exist_ok=True)
                tmp = destination.with_suffix(destination.suffix + ".restore.tmp")
                try:
                    shutil.copy2(source, tmp)
                    mode = (entry.get("before") or {}).get("mode")
                    if mode is not None:
                        os.chmod(tmp, int(mode, 8))
                    if os.name == "nt" and os.path.isfile(filesystem_path(destination)):
                        # Windows replaces no read-only file.
                        os.chmod(filesystem_path(destination), stat.S_IWRITE)
                    replace_file(tmp, destination)
                finally:
                    remove_file(tmp, read_only=True)
                restored.append(original)
            except OSError:
                continue
        return restored

    def list_backed_paths(self, turn_id: str) -> list[str]:
        """The files a turn changed."""
        return [
            entry.get("path", "")
            for _name, entry in manifest.entries(
                turn_manifest_path(self.session_dir, turn_id),
            )
            if entry.get("path") and entry.get("status") != "aborted"
        ]


BackupStore = CheckpointStore
