"""What a snapshot covers in a project folder, read from the folder itself.

Git stores the contents, but it follows a Windows junction, refuses some
names, reads ``.gitignore`` and keeps neither empty folders nor permissions.
So the folder is listed here, Git is given the names that belong in the
snapshot, and the rest is noted beside it.
"""
from __future__ import annotations

import os
import re
import stat
from collections import Counter
from typing import Callable, Collection, Iterable, NamedTuple

from openprogram.host._platform.cloud_files import content_is_away
from openprogram.host._platform.filesystem import deep_directory, is_link_metadata
from openprogram.state.store.snapshot.checkpoint.workspace_scan import SKIP_DIRS

MAX_FILES = 50_000
MAX_BYTES = 2 * 1024 ** 3
#: The largest file that is stored without being tracked by the project's Git.
MAX_FILE_BYTES = 10 * 1024 ** 2

#: Names Git cannot open or refuses on Windows: devices, and what Windows drops or reads otherwise.
_REFUSED_ON_WINDOWS = re.compile(
    r"(?i)^(?:con|prn|aux|nul|conin\$|conout\$|(?:com|lpt)[0-9\u00b9\u00b2\u00b3])(?:[ .:].*)?$|[ .]$|[<>:\"|?*\x00-\x1f]|^git~\d+$")


class TooLarge(Exception):
    """The folder holds more than a snapshot may."""


class Notes(NamedTuple):
    """What a snapshot does not hold, and what Git does not keep of what it holds. Paths are relative, with ``/``."""

    #: Each path left out, with ``folder``, ``["link", target]``, ``special``, ``name``, ``away``, ``ignored`` or
    #: ``["large", size, mtime]``. A link whose target cannot be read is only ``link``. ``ignored`` is a large
    #: folder that the project's Git ignores.
    #: What lies below a folder named here is not known either.
    left_out: dict[str, str | list]
    #: Files and folders that could not be read.
    unread: tuple[str, ...]
    #: Folders with nothing in them.
    empty: tuple[str, ...]
    #: The permission bits most files have, and the files that have others.
    mode: str
    modes: dict[str, tuple[str, ...]]
    #: The same for the folders, the project's own as ``""``. Empty on Windows, and in a snapshot from before this was noted.
    folder_mode: str = ""
    folder_modes: dict[str, tuple[str, ...]] = {}

    def knows(self, path: str) -> bool:
        """Whether the snapshot says what was at ``path``: its content, or that nothing was there."""
        return self.why_left_out(path) is None and not any(name in self.unread for name in with_folders(path))

    def why_left_out(self, path: str) -> str | list | None:
        """The reason ``path``, or a folder above it, is in :attr:`left_out`."""
        return next((self.left_out[name] for name in with_folders(path) if name in self.left_out), None)

    def mode_by_path(self) -> dict[str, str]:
        """The permission bits of the files that do not have :attr:`mode`."""
        return {path: mode for mode, paths in self.modes.items() for path in paths}

    def mode_of_folder(self) -> Callable[[str], int | None]:
        """A function that returns the permission bits of a folder, where they are known."""
        others = {path: mode for mode, paths in self.folder_modes.items() for path in paths}
        return lambda path: int(others.get(path, self.folder_mode), 8) if self.folder_mode and self.knows(path) else None

    def as_json(self) -> dict:
        return self._asdict()

    @classmethod
    def from_json(cls, value: dict) -> "Notes":
        return cls(value["left_out"], tuple(value["unread"]), tuple(value["empty"]), value["mode"],
                   {mode: tuple(paths) for mode, paths in value["modes"].items()}, value.get("folder_mode", ""),
                   {mode: tuple(paths) for mode, paths in value.get("folder_modes", {}).items()})


class Listing(NamedTuple):
    #: Each file with its size, its time of change, the time of its record (on Windows, of its making)
    #: and its inode, which is 0 where a folder does not list it, as on Windows.
    files: dict[str, tuple[int, int, int, int]]
    notes: Notes
    bytes: int


def with_folders(path: str) -> list[str]:
    """The folders above ``path``, the topmost first, and ``path``."""
    parts = path.split("/")
    return ["/".join(parts[:end]) for end in range(1, len(parts) + 1)]


def kind_of(reason: str | list | None) -> str | None:
    """The kind of a reason in :attr:`Notes.left_out`."""
    return reason[0] if isinstance(reason, list) else reason


def _link(path: str) -> str | list:
    try:
        return ["link", os.readlink(path)]
    except OSError:
        return "link"


def _refused(name: str) -> bool:
    if name.casefold() == ".git":
        return True
    if os.name == "nt" and _REFUSED_ON_WINDOWS.search(name):
        return True
    try:
        os.fsencode(name).decode("utf-8") if os.name == "nt" else os.fsencode(name)
    except UnicodeError:  # Half of a surrogate pair, which Windows allows in a name.
        return True
    return False


def list_folder(
    root: str, *, tracked: Callable[[], frozenset[str]], apart: Iterable[str] = (), own: str | None = None,
    ignored: Collection[str] = (), max_files: int = MAX_FILES, max_bytes: int = MAX_BYTES,
) -> Listing:
    """List what a snapshot of ``root`` covers.

    ``tracked`` returns the paths the project's Git tracks; ``apart`` are those
    of them in folders that are left out. ``own`` is the folder below ``root``
    that holds OpenProgram's data, if there is one, and ``ignored`` are folders
    to leave out because the project's Git ignores them. No link is entered.
    """
    base = str(deep_directory(root))
    own = os.path.normcase(own) if own else None
    files: dict[str, tuple[int, int, int, int]] = {}
    bits: dict[str, int] = {}
    try:
        folder_bits = {"": stat.S_IMODE(os.stat(base).st_mode)} if os.name != "nt" else {}
    except FileNotFoundError:
        folder_bits = {}  # The folder went as a whole: nothing is listed, and what it held is recorded as deleted.
    left_out: dict[str, str | list] = {}
    unread: list[str] = []
    empty: list[str] = []
    total = 0
    folders = [""]
    while folders:
        folder = folders.pop()
        prefix = folder + "/" if folder else ""
        held = False
        try:
            entries = os.scandir(os.path.join(base, *folder.split("/")) if folder else base)
            with entries:
                for entry in entries:
                    held = True
                    name, path = entry.name, prefix + entry.name
                    if name.casefold() == ".git":
                        left_out[path] = "folder"
                        continue
                    if _refused(name):
                        left_out[path] = "name"
                        continue
                    try:
                        # On Windows this is what the folder lists; there is no call for each file.
                        info = entry.stat(follow_symlinks=False)
                    except FileNotFoundError:
                        continue
                    except OSError:
                        unread.append(path)
                        continue
                    if entry.is_symlink() or entry.is_junction():
                        left_out[path] = _link(entry.path)
                    elif stat.S_ISDIR(info.st_mode):
                        if name in SKIP_DIRS or (own is not None and os.path.normcase(path) == own):
                            left_out[path] = "folder"
                        elif path in ignored:
                            left_out[path] = "ignored"
                        elif content_is_away(info):
                            left_out[path] = "away"  # Even listing it would download its entries.
                        else:
                            folders.append(path)
                            if folder_bits:
                                folder_bits[path] = stat.S_IMODE(info.st_mode)
                    elif not stat.S_ISREG(info.st_mode):
                        left_out[path] = "special"
                    elif content_is_away(info):
                        left_out[path] = "away"  # Reading it would download it.
                    elif info.st_size > MAX_FILE_BYTES and path not in tracked():
                        left_out[path] = ["large", info.st_size, info.st_mtime_ns]
                    else:
                        files[path] = info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_ino
                        bits[path] = stat.S_IMODE(info.st_mode)
                        total += info.st_size
                        if len(files) > max_files or total > max_bytes:
                            raise TooLarge(root)
        except FileNotFoundError:
            continue
        except OSError:
            if not folder:
                raise
            unread.append(folder)
            continue
        if not held and folder:
            empty.append(folder)
    linked: dict[str, bool] = {}
    for path in apart:
        info = _ordinary(base, path, linked)
        if info is not None:
            files[path] = info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_ino
            bits[path] = stat.S_IMODE(info.st_mode)
            total += info.st_size
    if len(files) > max_files or total > max_bytes:
        raise TooLarge(root)
    return Listing(files, Notes(
        dict(sorted(left_out.items())), tuple(sorted(unread)), tuple(sorted(empty)),
        *_most_and_others(bits, "0644"), *_most_and_others(folder_bits, ""),
    ), total)


def _most_and_others(bits: dict[str, int], none: str) -> tuple[str, dict[str, tuple[str, ...]]]:
    """The permission bits most of the paths have, or ``none`` without any, and the paths that have others."""
    common = Counter(bits.values()).most_common(1)
    if not common:
        return none, {}
    others: dict[str, list[str]] = {}
    for path, own in bits.items():
        if own != common[0][0]:
            others.setdefault(f"{own:04o}", []).append(path)
    return f"{common[0][0]:04o}", {each: tuple(sorted(paths)) for each, paths in sorted(others.items())}


def _ordinary(base: str, path: str, linked: dict[str, bool]) -> os.stat_result | None:
    """The stat of an ordinary file that no link leads to."""
    parts = path.split("/")
    if any(map(_refused, parts)):
        return None
    try:
        for end in range(1, len(parts)):
            folder = "/".join(parts[:end])
            if folder not in linked:
                linked[folder] = is_link_metadata(os.lstat(os.path.join(base, *parts[:end])))
            if linked[folder]:
                return None
        info = os.lstat(os.path.join(base, *parts))
    except OSError:
        return None
    return info if stat.S_ISREG(info.st_mode) and not is_link_metadata(info) else None


__all__ = ["Listing", "MAX_BYTES", "MAX_FILES", "MAX_FILE_BYTES", "Notes", "TooLarge", "kind_of", "list_folder", "with_folders"]
