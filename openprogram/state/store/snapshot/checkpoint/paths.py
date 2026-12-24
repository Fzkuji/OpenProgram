"""Path hashing + directory layout for mutation recovery snapshots.

The backup store mirrors Claude Code's fileHistory.ts in spirit: keep
original copies of files BEFORE an agent's first edit in a given turn,
keyed by ``(turn_id, original_path)``. Restoring a turn means walking
its directory and copying each backup back to its original location.

Layout::

    ~/.openprogram/conversations/<name of the id>/file-undo/
    └── <turn_id>/
        ├── manifest.json     # { backup_basename → original_abs_path }
        ├── <hash>.<version>   # immutable before image
        └── <hash>.after.<version>  # immutable after image

``<hash>`` is a short content-addressed-ish basename derived from the
original path (we want backups to be readable when humans poke around,
not collision-free across paths). Legacy unsuffixed blobs remain readable. Referenced versions are retained
until their turn is pruned; files are never overwritten in place.
The manifest is the source of truth
for "which backup belongs to which path".

Beside the turn directories sit ``checkpoints/`` and ``blobs/`` (one recovery
point per prompt, see ``prompt_checkpoints``). What became of a rewind is in the
record of the conversation (``operations``).
"""
from __future__ import annotations

import hashlib
import os
import sys
import unicodedata
from pathlib import Path
from typing import Callable, Iterable

from openprogram.host._platform.filesystem import deep_directory, filesystem_path, on_disk_path


#: How the path of a file that is not on this computer's disk starts: on a paired computer, or on the
#: machine a project's folder is on (``machine://<id>/<absolute path there>``).
ELSEWHERE = ("mesh://", "machine://")


def is_elsewhere(path: object) -> bool:
    """Whether a recorded path names a file that is not on this computer's disk."""
    return str(path).startswith(ELSEWHERE)


def session_backup_root(session_dir: Path) -> Path:
    """What files were before the conversation changed them: beside its record, so it goes where the record goes.

    A session id, a turn id and a versioned blob name together pass Windows'
    260 characters below an ordinary home folder.
    """
    return deep_directory(Path(session_dir) / "file-undo")


def turn_backup_dir(session_dir: Path, turn_id: str) -> Path:
    """Per-turn directory under the session backup root."""
    return session_backup_root(session_dir) / turn_id


def turn_manifest_path(session_dir: Path, turn_id: str) -> Path:
    return turn_backup_dir(session_dir, turn_id) / "manifest.json"


def path_basename(original_path: str) -> str:
    """Stable basename for a backup file derived from its original path.

    Uses the last 12 chars of an sha1 plus the original filename tail
    for human readability — so when someone runs ``ls`` they can guess
    what each backup was for without needing the manifest.
    """
    h = hashlib.sha1(original_path.encode("utf-8")).hexdigest()[:12]
    tail = Path(original_path).name.replace("/", "_")[:40] or "file"
    return f"{h}_{tail}"


def one_file_has_many_paths() -> bool:
    """Whether two spellings of a path can name one file on this system."""
    return os.name == "nt" or sys.platform == "darwin"


#: ``_PC_CASE_SENSITIVE`` of macOS, which Python has no name for.
_CASE_SENSITIVE = 11


def _names_matter(path: str) -> bool:
    """Whether the macOS volume ``path`` is on tells names apart by case; it never does by Unicode form."""
    folder = os.path.dirname(path)
    while True:
        try:
            return os.pathconf(folder, _CASE_SENSITIVE) != 0
        except (FileNotFoundError, NotADirectoryError, PermissionError):
            above = os.path.dirname(folder)
            if above == folder:
                return True
            folder = above
        except OSError:
            return True  # Not said: two names are two files.


def _folded(path: str) -> str:
    """``path`` without case and Unicode form, as a macOS volume compares names."""
    return path.casefold() if path.isascii() else unicodedata.normalize(
        "NFC", unicodedata.normalize("NFD", path).casefold())


def _macos_key(path: str) -> str:
    folded = _folded(path)
    given = path if path.isascii() else unicodedata.normalize("NFC", path)
    return given if folded == given or _names_matter(path) else folded


def listed_key(path: str) -> str:
    """What the spellings of one path as the disk lists it and as a tool names it share, without asking the disk.

    Two files can share it too: :func:`names_one_file` tells.
    """
    return os.path.normcase(path) if os.name == "nt" else _folded(path) if one_file_has_many_paths() else path


def recorded_path(path: str, seen: dict[str, str] | None = None) -> str:
    """The one spelling a file is recorded and compared under.

    A tool names a file the way the model wrote it and a shell scan names it
    the way the disk does. On Windows the two differ by separator, case and
    8.3 names for one file (:func:`filesystem.on_disk_path`). POSIX paths and
    the paths of files elsewhere are recorded as given; macOS spellings are only compared.
    """
    if os.name != "nt" or is_elsewhere(path):
        return path
    return on_disk_path(path, seen)


def path_key(path: str) -> str:
    """What two recorded paths of one file have in common."""
    if not one_file_has_many_paths() or is_elsewhere(path):
        return path
    return os.path.normcase(on_disk_path(path)) if os.name == "nt" else _macos_key(path)


def file_key(path: str, seen: dict[str, str] | None = None) -> str:
    """What the recorded paths of one file, and of no other, have in common.

    A file that exists goes by the name its folder lists, which also keeps two
    files apart in a Windows folder set to tell names apart by case. The disk
    no longer names a file that is gone, so its paths are compared without
    case: a file renamed from ``a.py`` to ``A.py`` and then deleted is one file.
    On macOS the volume says whether case matters. ``seen`` belongs to one reading,
    which asks the disk once for each path.
    """
    if os.name != "nt" or is_elsewhere(path):
        return path_key(path)
    asked = f"{path}\0key"     # no path has this name
    if seen is not None and asked in seen:
        return seen[asked]
    listed = on_disk_path(path, seen)
    key = listed if os.path.lexists(filesystem_path(listed)) else os.path.normcase(listed)
    if seen is not None:
        seen[asked] = key
    return key


def names_one_file(first: str, second: str) -> bool:
    """Whether two recorded paths name one file."""
    if first == second:
        return True
    if not one_file_has_many_paths() or is_elsewhere(first) or is_elsewhere(second):
        return False
    if os.name != "nt":
        return _folded(first) == _folded(second) and path_key(first) == path_key(second)
    one, other = (os.path.normcase(os.path.abspath(path)) for path in (first, second))
    # Only an 8.3 name, which has a tilde, needs the disk to be told apart.
    if one != other and "~" not in one + other:
        return False
    return file_key(first) == file_key(second)


def has_two_spellings(paths: Iterable[str]) -> bool:
    """Whether some of ``paths`` may name one file, or be recorded otherwise than given."""
    if os.name == "nt":
        return True
    paths = list(paths)
    return one_file_has_many_paths() and len({_folded(path) for path in paths}) < len(paths)


def first_spelling(paths: Iterable[str]) -> Callable[[str], str]:
    """A function that returns the first of ``paths`` that names the same file as its argument.

    A path that names none of them is returned as given.
    """
    seen: dict[str, str] = {}
    first: dict[str, str] = {}
    for path in paths:
        first.setdefault(file_key(path, seen), path)
    return lambda path: first.get(file_key(path, seen), path)


def one_row_per_file(rows: list[dict]) -> list[dict]:
    """Mutation rows of one turn, with the rows of one file joined into one.

    Records made on Windows and macOS before every tool used one spelling can
    hold a file under several paths. The joined row starts from the state the
    first write found and ends at the state the last write left. Rows are
    returned unchanged where one file has one path.
    """
    if not one_file_has_many_paths() or os.name != "nt" and len(rows) < 2:
        return rows
    seen: dict[str, str] = {}
    files: dict[str, list[dict]] = {}
    for row in rows:
        path = recorded_path(str(row.get("path") or ""), seen) if row.get("path") else ""
        files.setdefault(file_key(path, seen) if path else "", []).append({**row, "path": path})
    return [_joined(group) for group in files.values()]


def _joined(group: list[dict]) -> dict:
    if len(group) == 1:
        return group[0]
    started = lambda row: int(row.get("first_sequence") or row.get("mutation_sequence") or 0)
    first = min(group, key=started)
    last = max(group, key=lambda row: int(row.get("mutation_sequence") or 0))
    joined = {**last, "path": first["path"], "before": first.get("before"), "pre_existing": first.get("pre_existing")}
    if all(row.get("first_sequence") for row in group):
        joined["first_sequence"] = started(first)
    else:
        joined.pop("first_sequence", None)
    between = [state for row in group for state in (*(row.get("between") or []), *(
        () if row is last else ({**(row.get("after") or {}), "sequence": row.get("mutation_sequence")},)))]
    if between:
        joined["between"] = sorted(between, key=lambda state: int(state.get("sequence") or 0))
    if any(row.get("recorded_by") == "tool" for row in group):
        joined["recorded_by"] = "tool"
    # A write that only a shell scan saw makes the whole file's change such a one.
    if any(row.get("recoverability") == "observed" for row in group):
        joined["recoverability"] = "observed"
    # A file one of whose writes is unknown or unfinished is not restorable.
    for row in group:
        if row.get("recoverability") not in {"exact", "observed"}:
            joined.update({key: row[key] for key in
                           ("recoverability", "unavailable_reason", "diff_state", "after") if key in row})
    return joined
