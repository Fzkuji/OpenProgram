"""Folder entries only Windows has, as the trash names, recognises and copies them.

* Git Bash gives a file any name POSIX allows. A character Windows forbids is
  kept on disk as one of Unicode's private use area; a name that ends in a dot
  or a blank, or is a device's (``nul``), is written as it is, and an ordinary
  Win32 call then opens another file (``a`` for ``a.``) or the device.
* A junction is a folder's second name. It is moved, copied and removed as a
  link; what it points to is never touched.

Nothing here changes a path, or finds a junction, off Windows.
"""
from __future__ import annotations

import os
import re

from openprogram.host._platform.filesystem import copy_junction, is_directory_link

_EXTENDED = "\\\\?\\"
#: As Cygwin and MSYS keep them: U+F000 and the character's own code.
_ON_DISK = {code: 0xF000 + code for code in (*range(1, 32), *map(ord, '"*:<>?|'))}
_SHOWN = {kept: code for code, kept in _ON_DISK.items()}
#: What comes before the names: ``\\?\``, a drive.
_HEAD = re.compile(r"(?:[\\/]{2}[?.][\\/])?(?:[A-Za-z]:(?=[\\/]|$))?")
_DEVICE = re.compile(r"(?:con|prn|aux|nul|conin\$|conout\$|(?:com|lpt)[0-9\u00b9\u00b2\u00b3]) *(?:[.:].*)?",
                     re.IGNORECASE | re.DOTALL)


def named_literally(path: str) -> str:
    """``path`` as given, or, where Win32 would read a name in it as another,
    absolute with the extended-length prefix, which keeps every name."""
    if os.name != "nt" or path.startswith(_EXTENDED):
        return path
    names = re.split(r"[\\/]", path)
    if not any(name not in {"", ".", ".."} and (name[-1] in ". " or _DEVICE.fullmatch(name)) for name in names):
        return path
    drive, rest = os.path.splitdrive(path.replace("/", "\\"))
    if not rest.startswith("\\"):
        # below the current folder, or below that of the drive
        rest = os.path.splitdrive(os.path.abspath(drive or "."))[1] + "\\" + rest
    drive = drive or os.path.splitdrive(os.getcwd())[0]
    kept: list[str] = []
    for name in rest.split("\\"):
        if name == "..":
            del kept[-1:]
        elif name not in {"", "."}:
            kept.append(name)
    root = "UNC\\" + drive[2:] if drive.startswith("\\\\") else drive
    return _EXTENDED + "\\".join([root, *kept])


def on_disk(path: str) -> str:
    """The Win32 path of what Git Bash calls ``path``, its root already a Windows one."""
    if os.name != "nt":
        return path
    head = _HEAD.match(path).group()
    return named_literally(head + path[len(head):].translate(_ON_DISK))


def shown(path: str) -> str:
    """``path`` as Git Bash prints it, for a message."""
    if os.name != "nt":
        return path
    return path.removeprefix(_EXTENDED).translate(_SHOWN)


def is_junction(path: str) -> bool:
    return is_directory_link(path) and not os.path.islink(path)


__all__ = ["copy_junction", "is_junction", "named_literally", "on_disk", "shown"]
