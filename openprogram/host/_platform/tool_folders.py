"""The folders command-line tools are in that a running process's PATH may lack on Windows.

A Windows process keeps the PATH it was started with. A tool installed later
puts its folder on the PATH in the registry, which only a terminal opened
afterwards gets, and some installers use a folder they add to no PATH.
"""
from __future__ import annotations

import os
import shutil
from collections.abc import Iterable, Iterator
from pathlib import Path


def folders_with(name: str, folders: Iterable[str]) -> Iterator[str]:
    """Those of ``folders`` that hold ``name`` with any ending or none, each once, on Windows.

    A search for a program (``shutil.which``) asks for each ending of PATHEXT in each folder; this asks each
    folder once.
    """
    if os.name != "nt":     # a stand-in for Windows, in a test
        yield from dict.fromkeys(folder for folder in folders if folder and any(Path(folder).glob(f"{name}*")))
        return
    import ctypes
    from ctypes import wintypes

    from openprogram.host._platform.filesystem import _find_calls, filesystem_path

    find_first, find_close = _find_calls()
    entry = wintypes.WIN32_FIND_DATAW()
    looked: set[str] = set()
    for folder in folders:
        key = os.path.normcase(folder)
        if not folder or key in looked:
            continue
        looked.add(key)
        handle = find_first(filesystem_path(os.path.join(folder, name)) + ".*", ctypes.byref(entry))
        if handle != wintypes.HANDLE(-1).value:
            find_close(handle)
        elif ctypes.get_last_error() in (2, 3):     # ERROR_FILE_NOT_FOUND, ERROR_PATH_NOT_FOUND
            continue
        yield folder    # also one that does not let itself be listed: a program in it may still run


def which_windows(name: str, folders: Iterable[str]) -> str | None:
    """What ``shutil.which`` finds in ``folders`` on Windows. It takes no more of them than it needs."""
    if any(folders_with(name, [os.curdir])):    # Windows decides whether this one counts, and when
        return shutil.which(name, path=os.pathsep.join(folders))
    return next(filter(None, (shutil.which(name, path=folder) for folder in folders_with(name, folders))), None)


def registry_path() -> list[str]:
    """The folders on the PATH the registry has now, the machine's then the
    user's: what a terminal opened now gets. Empty on other systems."""
    try:
        import winreg
    except ImportError:
        return []
    folders: list[str] = []
    for root, name in ((winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"),
                       (winreg.HKEY_CURRENT_USER, "Environment")):
        try:
            with winreg.OpenKey(root, name) as key:
                value, _kind = winreg.QueryValueEx(key, "Path")
        except OSError:
            continue
        value = os.path.expandvars(str(value or ""))
        folders += [folder.strip() for folder in value.split(";") if folder.strip()]
    return folders


def _absolute(name: str) -> str:
    value = os.environ.get(name) or ""
    return value if value and os.path.isabs(value) else ""


def windows_user_tools() -> list[str]:
    """Where installers and package managers put a user's tools on Windows:
    npm's folder, the native installers' ``~/.local/bin``, bun's, Volta's,
    pnpm's, mise's and Cargo's."""
    home = Path.home()
    roaming = _absolute("APPDATA") or str(home / "AppData" / "Roaming")
    local = _absolute("LOCALAPPDATA") or str(home / "AppData" / "Local")
    mise = _absolute("MISE_DATA_DIR") or os.path.join(_absolute("XDG_DATA_HOME") or local, "mise")
    bun = _absolute("BUN_INSTALL")
    folders = [os.path.join(roaming, "npm"), str(home / ".local" / "bin"),
               os.path.join(bun, "bin") if bun else "", str(home / ".bun" / "bin"),
               os.path.join(local, "Volta", "bin"), os.path.join(local, "pnpm"), os.path.join(mise, "shims"),
               str(home / ".cargo" / "bin")]
    return [folder for folder in folders if folder]
