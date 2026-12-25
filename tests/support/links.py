"""Links to folders, on accounts of Windows that may not make symbolic links too."""
from __future__ import annotations

import os
from pathlib import Path


def folder_link(target: Path, link: Path) -> None:
    """Make ``link`` lead to the folder ``target``: a symbolic link, or a junction on Windows.

    Windows follows both alike, and a junction needs no privilege."""
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        os.symlink(target, link, target_is_directory=True)


def can_link_files(folder: Path) -> bool:
    """Whether this account may make a symbolic link, tried in ``folder``; Windows asks for a privilege."""
    probe = folder / "link-probe"
    try:
        os.symlink("nowhere", probe)
    except OSError:
        return False
    probe.unlink()
    return True
