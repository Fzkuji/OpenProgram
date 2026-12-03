"""The user's Downloads, Desktop and Documents folders as the system keeps them.

After yetone/magpie ``internal/appdir/userdirs.go`` and
``userdirs_windows.go`` (MIT License, Copyright (c) yetone). The user or the
system may have moved them off ``~/<kind>``: Windows' known folder (which
OneDrive or the folder's Location tab moves to another drive), the XDG user
folder on Linux and the BSDs (``$XDG_CONFIG_HOME/user-dirs.dirs``, written
in the user's language: ``~/下载`` on a Chinese desktop), and ``~/<kind>``
on a Mac, where it can't be moved. A failed lookup is ``~/<kind>``.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Optional

DOWNLOADS = "Downloads"
DESKTOP = "Desktop"
DOCUMENTS = "Documents"

#: The user-dirs.dirs variable of each folder.
XDG_NAMES = {DOWNLOADS: "XDG_DOWNLOAD_DIR", DESKTOP: "XDG_DESKTOP_DIR", DOCUMENTS: "XDG_DOCUMENTS_DIR"}

#: Windows' known folder ids (FOLDERID_Downloads, _Desktop, _Documents, _Profile).
KNOWN_FOLDERS = {
    DOWNLOADS: "{374DE290-123F-4565-9164-39C4925E467B}",
    DESKTOP: "{B4BFCC3A-DB2C-424C-B029-7FE99A87C641}",
    DOCUMENTS: "{FDD39AD0-238F-46AF-ADB4-6C85480369C7}",
}
PROFILE = "{5E6C858F-0E22-4760-9AFE-EA3317B67173}"


def user_folder(kind: str, home: Optional[Path] = None) -> Path:
    """Where the system keeps the user's folder ``kind``."""
    home = Path(home) if home is not None else Path.home()
    if sys.platform == "win32":
        found = windows_folder(home, kind)
        if found:
            return Path(found)
    elif sys.platform != "darwin":
        found = xdg_user_dir(home, kind)
        if found:
            return Path(found)
    return home / kind


def downloads(home: Optional[Path] = None) -> Path:
    return user_folder(DOWNLOADS, home)


def xdg_user_dir(home: Path, kind: str) -> str:
    """``kind``'s folder from user-dirs.dirs, as xdg-user-dir reads it: a
    quoted ``"$HOME/…"`` or absolute path, the last line for it winning. A
    file that can't be read, or has no usable line for it, is ``""``."""
    name = XDG_NAMES.get(kind)
    if not name:
        return ""
    cfg = os.environ.get("XDG_CONFIG_HOME") or ""
    if not os.path.isabs(cfg):
        cfg = str(Path(home) / ".config")
    try:
        text = (Path(cfg) / "user-dirs.dirs").read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return ""
    got = ""
    for line in text.splitlines():
        key, eq, value = line.strip().partition("=")
        if not eq or key.strip() != name:
            continue
        found = xdg_value(home, value.strip())
        if found:
            got = found
    return got


def xdg_value(home: Path, value: str) -> str:
    """A user-dirs.dirs value as a path: ``"$HOME/x"`` under home, ``"/x"`` as
    it is, a backslash keeping the character after it. Anything else
    (unquoted, relative, another variable) is ``""``, as the spec allows
    only these two."""
    if len(value) < 2 or value[0] != '"' or value[-1] != '"':
        return ""
    out, i, inner = [], 0, value[1:-1]
    while i < len(inner):
        if inner[i] == "\\" and i + 1 < len(inner):
            i += 1
        out.append(inner[i])
        i += 1
    text = "".join(out)
    if text == "$HOME":
        return str(home)
    if text.startswith("$HOME/"):
        return str(Path(home).joinpath(*text[len("$HOME/"):].split("/")))
    if text.startswith("/"):
        return os.path.normpath(text)
    return ""


def windows_folder(home: Path, kind: str) -> str:
    """The known folder ``kind`` when ``home`` is the profile Windows keeps it
    for: a home OpenProgram was given of its own (USERPROFILE set to another
    folder) keeps its own ``home\\kind``."""
    path, profile = known_folder(kind)
    if not path or not profile:
        return ""
    if os.path.normcase(os.path.normpath(profile)) != os.path.normcase(os.path.normpath(str(home))):
        return ""
    return path


def known_folder(kind: str) -> tuple[str, str]:
    """SHGetKnownFolderPath of ``kind`` and of the profile folder, made or not
    (KF_FLAG_DONT_VERIFY); ``("", "")`` off Windows or when it can't be read."""
    guid = KNOWN_FOLDERS.get(kind)
    if not guid or sys.platform != "win32":
        return "", ""
    return _shell_folder(guid), _shell_folder(PROFILE)


def _shell_folder(guid: str) -> str:
    try:
        import ctypes
        from ctypes import wintypes
        import uuid

        class GUID(ctypes.Structure):
            _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD), ("Data3", wintypes.WORD),
                        ("Data4", wintypes.BYTE * 8)]

        raw = uuid.UUID(guid).bytes_le
        folder = GUID.from_buffer_copy(raw)
        out = ctypes.c_wchar_p()
        kf_flag_dont_verify = 0x00004000
        shell32 = ctypes.windll.shell32  # type: ignore[attr-defined]
        if shell32.SHGetKnownFolderPath(ctypes.byref(folder), kf_flag_dont_verify, None, ctypes.byref(out)) != 0:
            return ""
        try:
            return out.value or ""
        finally:
            ctypes.windll.ole32.CoTaskMemFree(out)  # type: ignore[attr-defined]
    except (OSError, AttributeError, ValueError, ImportError):
        return ""
