"""The Start menu's applications, desktop and Store alike, and which of them a process belongs to.

They are read from the shell's AppsFolder, the list ``Get-StartApps`` prints,
through COM: names arrive as Unicode whatever the console code page, and each
entry carries the program its shortcut starts, which ``Get-StartApps`` leaves
out.
"""
from __future__ import annotations

import functools
import logging
import os
from pathlib import PureWindowsPath
import platform
import re
import struct
import threading
import time
from typing import Any, Iterable

from . import win32

_log = logging.getLogger(__name__)

READ_SECONDS = 20.0
KEEP_SECONDS = 60.0
# A failed read is tried again sooner, and not on every call.
KEEP_FAILED_SECONDS = 10.0
# How long a permission decision waits for the first list.
KNOWN_SECONDS = 3.0

# Entries that open a shell folder, whose windows belong to a program the entry does not name.
_SHELL_FOLDER_PROGRAMS = {"microsoft.windows.explorer": "explorer.exe"}
# The browsers whose web app shortcuts start a proxy program beside them; Brave keeps Chrome's name for it.
_PROXIED_BROWSERS = ("chrome", "msedge", "brave", "vivaldi")

_LOCK = threading.Lock()
# When the list was read, the entries, and why there are none ("" when there are).
_CACHE: tuple[float, list[dict[str, str]], str] | None = None
# The last list that could be read, and the thread that reads the next one for known().
_KNOWN: list[dict[str, str]] = []
_READER: threading.Thread | None = None


def from_items(items: Iterable[Any]) -> list[dict[str, str]]:
    """AppsFolder items as ``{name, app_id, program, arguments}``, sorted by name."""
    out = []
    for item in items:
        name, app_id = item.Name, item.Path
        if not name or not app_id:
            continue
        program, arguments = (item.ExtendedProperty(f"System.Link.{key}") for key in ("TargetParsingPath", "Arguments"))
        out.append({"name": str(name), "app_id": str(app_id), "program": str(program or ""),
                    "arguments": str(arguments or "")})
    return sorted(out, key=lambda row: row["name"].lower())


def _read() -> list[dict[str, str]]:
    win32.com()
    from comtypes.client import CreateObject
    return from_items(CreateObject("Shell.Application", dynamic=True).NameSpace("shell:AppsFolder").Items())


def _load() -> tuple[list[dict[str, str]], str]:
    done: dict[str, Any] = {}

    def run() -> None:
        try:
            done["rows"] = _read()
        except Exception as exc:  # noqa: BLE001 - any COM failure means no list; the reason is reported
            done["why"] = str(exc) or type(exc).__name__

    # On a thread of its own, so a shell that does not answer holds nobody longer than READ_SECONDS.
    reader = threading.Thread(target=run, name="computer-use-start-menu", daemon=True)
    reader.start()
    reader.join(READ_SECONDS)
    if done.get("rows"):
        return done["rows"], ""
    return [], done.get("why") or ("the shell listed none" if "rows" in done else
                                   f"the shell did not answer within {READ_SECONDS:g} seconds")


def _cached() -> tuple[list[dict[str, str]], str]:
    global _CACHE, _KNOWN
    if platform.system() != "Windows":
        return [], ""
    with _LOCK:
        if _CACHE is not None:
            read_at, rows, why = _CACHE
            if time.monotonic() - read_at < (KEEP_FAILED_SECONDS if why else KEEP_SECONDS):
                return rows, why
        rows, why = _load()
        if why:
            _log.warning("the Start menu's applications could not be read: %s", why)
        else:
            _KNOWN = rows
        _CACHE = (time.monotonic(), rows, why)
        return rows, why


def entries() -> list[dict[str, str]]:
    """The Start menu's applications, kept for a minute; none when they cannot be read."""
    return _cached()[0]


def known() -> list[dict[str, str]]:
    """The last list that could be read, however old, for a caller that must not wait for the shell.

    An old list is read again in the background. Only the first one is
    waited for, KNOWN_SECONDS at most.
    """
    global _READER
    if platform.system() != "Windows":
        return []
    cached = _CACHE
    if cached is None or time.monotonic() - cached[0] >= (KEEP_FAILED_SECONDS if cached[2] else KEEP_SECONDS):
        reader = _READER
        if reader is None or not reader.is_alive():
            reader = _READER = threading.Thread(target=_cached, name="computer-use-start-menu-refresh", daemon=True)
            reader.start()
        if cached is None:
            reader.join(KNOWN_SECONDS)
    return _KNOWN


def problem() -> str:
    """Why :func:`entries` is empty, as a sentence, or ""."""
    why = _cached()[1]
    return (f"The Start menu's applications could not be read ({why}), so an application that is not running "
            "cannot be started by name.") if why else ""


def _program_path(row: dict[str, str]) -> PureWindowsPath:
    return PureWindowsPath(row.get("program", ""))


def _same_program(program: str, exe: str) -> bool:
    """Whether two paths name one file, also through a junction or a short name."""
    if program.lower() == exe.lower():
        return True
    try:
        return PureWindowsPath(program).name.lower() == PureWindowsPath(exe).name.lower() and os.path.samefile(program, exe)
    except OSError:
        return False


def entry_for(entries: list[dict[str, str]], exe: str, app_id: str = "") -> dict[str, str] | None:
    """The entry a process belongs to: by its package's application id, else by its program, else by its name.

    Several entries can start one program (a command prompt with a set-up
    script); the one that starts it without arguments is the program's own.
    Programs of different applications can share a file name, so an entry
    whose program has that name in another folder is not the process's.
    """
    if app_id:
        for row in entries:
            if row["app_id"].lower() == app_id.lower():
                return row
    path = PureWindowsPath(exe)
    file, stem = path.name.lower(), path.stem.lower()
    if not file:
        return None

    def rank(row: dict[str, str]) -> tuple[int, bool, bool] | None:
        named = "".join(row["name"].split()).lower() == "".join(stem.split())
        identity, program = row["app_id"].lower(), _program_path(row)
        if _same_program(row.get("program", ""), exe):
            place = 0
        elif program.name.lower() == file:
            # A launcher in the application's folder starts the program of the same name in a version's folder.
            place = 1 if path.is_relative_to(program.parent) else 2
        else:
            # The id of an entry without one of its own is the program's path below a known folder.
            below = re.sub(r"^\{[^}]*\}\\", "", identity)
            by_id = below.endswith(".exe") and f"\\{exe.lower()}".endswith(f"\\{below}")
            place = 1 if by_id or _SHELL_FOLDER_PROGRAMS.get(identity) == file else 2
        return None if place == 2 and not named else (place, bool(row.get("arguments")), not named)

    ranked = [(found, position) for position, found in enumerate(map(rank, entries)) if found is not None]
    return entries[min(ranked)[1]] if ranked else None


def entry_of(entries: list[dict[str, str]], pid: int, exe: str) -> dict[str, str] | None:
    """The entry the process ``pid`` belongs to. rundll32 shows windows of many DLLs, so its command line decides."""
    if PureWindowsPath(exe).stem.lower() != "rundll32":
        return entry_for(entries, exe, win32._app_model_id(pid))
    from openprogram.host._platform.processes import process_command_line
    command = process_command_line(pid).lower()
    return next((row for row in entries if _program_path(row).stem.lower() == "rundll32" and row["arguments"]
                 and command.endswith(row["arguments"].lower())), None)


def programs(row: dict[str, str]) -> tuple[str, ...]:
    """The names of the programs whose window an entry opens, the application's own first; none when unknown."""
    path, arguments = _program_path(row), row.get("arguments", "")
    stem = path.stem.lower()
    if path.suffix.lower() != ".exe":
        file = _SHELL_FOLDER_PROGRAMS.get(row["app_id"].lower(), "")
        return (PureWindowsPath(file).stem,) if file else ()
    if stem == "rundll32":
        dll = win32._dll(f"rundll32 {arguments}")
        return (dll, path.stem) if dll else (path.stem,)
    if stem.endswith("_proxy"):
        beside = (name for name in (stem.removesuffix("_proxy"), *_PROXIED_BROWSERS)
                  if os.path.exists(path.with_name(f"{name}.exe")))
        return (next(beside, stem.removesuffix("_proxy")), path.stem)
    # A Squirrel updater starts the application it is told to.
    started = re.search(r'--processStart(?:AndWait)?[ =]+"?([^"]+?\.exe)', arguments, re.IGNORECASE)
    return (PureWindowsPath(started.group(1)).stem,) if started else (path.stem,)


def program_of(entries: list[dict[str, str]], name: str) -> str:
    """The program of the application whose Start menu name or application id is ``name``; "" when there is none.

    An entry that only starts another application's program (a command
    prompt with a set-up script) is not that application, and a package's
    application has no program here.
    """
    wanted = name.strip().lower()
    row = next((row for row in entries if wanted in (row["name"].lower(), row["app_id"].lower())), None)
    return _own_program(entries, row) if row else ""


def _own_program(entries: list[dict[str, str]], row: dict[str, str]) -> str:
    """The program of an entry that is its application's own; "" for one that starts another application's."""
    found = programs(row)
    if not found:
        return ""
    path = _program_path(row)
    if path.suffix.lower() == ".exe" and path.stem.lower() == found[0].lower():
        file = f"\\{path.name.lower()}"
        same_file = [other for other in entries if other.get("program", "").lower().endswith(file)]
        if entry_for(same_file, row["program"]) is not row:
            return ""
    return found[0]


@functools.lru_cache(maxsize=1024)
def _package_program_name(app_id: str) -> str:
    return PureWindowsPath(win32._package_program(app_id)).stem


def _full_names(entries: list[dict[str, str]], row: dict[str, str]) -> tuple[str, ...]:
    """What names an entry in full, in lower case: its Start menu name, its application id and its own program, a
    package's included (Paint and mspaint). A web app's browser does not name the web app."""
    program = _own_program(entries, row) or _package_program_name(row["app_id"])
    own = () if not program or _program_path(row).stem.lower().endswith("_proxy") else (program.lower(),)
    return (row["name"].lower(), row["app_id"].lower(), *own)


def named(entries: list[dict[str, str]], name: str) -> list[dict[str, str]]:
    """The entries ``name`` names in full, those of that Start menu name or application id before those of that program."""
    wanted = name.strip().lower()
    found = [(names.index(wanted) > 1, position) for position, row in enumerate(entries)
             if wanted in (names := _full_names(entries, row))]
    return [entries[position] for _, position in sorted(found)]


def names_of(entries: list[dict[str, str]], name: str) -> tuple[str, ...]:
    """Every name of the application called ``name``: its Start menu name, its application id and the programs whose
    window it opens, which can be another application's (a web app's browser, the cmd of a prompt with a set-up
    script); that application does not get this one's names. A name no application has in full gives those of the
    applications it is part of, one of which it would open."""
    wanted = name.strip().lower()
    if not wanted:
        return ()
    rows = named(entries, wanted)
    if not rows:
        for row in entries:
            title, _app_id, *program = _full_names(entries, row)
            if any(wanted in text for text in (title, *program)):
                rows.append(row)
    return tuple(dict.fromkeys(text for row in rows for text in (
        row["name"], row["app_id"], *programs(row), _package_program_name(row["app_id"])) if text))


def _is_console(row: dict[str, str]) -> bool:
    """Whether an entry starts a console program, whose window belongs to the terminal Windows opens for it."""
    program = row.get("program") or win32._package_program(row["app_id"])
    suffix = PureWindowsPath(program).suffix.lower()
    if suffix != ".exe":
        return suffix in (".bat", ".cmd")
    try:
        with open(program, "rb") as file:
            header = file.read(0x40)
            file.seek(struct.unpack_from("<I", header, 0x3C)[0])
            image = file.read(0x5E)
        return image[:4] == b"PE\0\0" and struct.unpack_from("<H", image, 0x5C)[0] == 3  # IMAGE_SUBSYSTEM_WINDOWS_CUI
    except (OSError, struct.error):
        return False


def window_hosts(row: dict[str, str]) -> frozenset[str]:
    """The programs, named in lower case, that open the entry's window in a process of their own, which may be
    running already: a terminal, File Explorer for a shell folder, the browser of a web app."""
    program = row.get("program", "")
    path = PureWindowsPath(program)
    if program.startswith("::") or path.stem.lower() == "control" or program and os.path.isdir(program):
        return frozenset({"explorer"})
    if path.stem.lower().endswith("_proxy"):
        return frozenset({programs(row)[0].lower()})
    if _is_console(row):
        return frozenset({"windowsterminal"} | ({"cmd"} if path.suffix.lower() != ".exe" and program else set()))
    return frozenset()


__all__ = ["entries", "entry_for", "entry_of", "from_items", "known", "named", "names_of", "problem", "program_of", "programs",
           "window_hosts"]
