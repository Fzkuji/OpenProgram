"""The folders command-line tools are in that a running process's PATH may lack on Windows.

A Windows process keeps the PATH it was started with. A tool installed later
puts its folder on the PATH in the registry, which only a terminal opened
afterwards gets, and some installers use a folder they add to no PATH.
"""
from __future__ import annotations

import os
from pathlib import Path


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
