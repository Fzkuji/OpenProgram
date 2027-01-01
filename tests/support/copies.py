"""Folders the tests prepare once and then hand to each test as a copy.

A repository with a commit takes a dozen Git processes and a hundred file
operations to build; copying the finished folder takes one call where the
file system can clone it (APFS), and stays a plain copy elsewhere.
"""
from __future__ import annotations

import atexit
from collections.abc import Callable
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

from tests.support.executables import CHECKED

_PREPARED: dict[Callable[[Path], object], tuple[Path, object]] = {}


def copy_folder(source: Path, target: Path) -> Path:
    """Make ``target``, which does not exist yet, the same as ``source``; links stay links."""
    sys.audit("os.mkdir", os.fspath(target), 0o777, -1)  # tests/support/host_guard.py cannot see the call below
    if not _cloned(source, target):
        shutil.copytree(source, target, symlinks=True)
    CHECKED.take_below(target)
    return target


def unregister_macos_bundles(*roots: Path) -> None:
    """Unregister any temporary ``*.app`` bundles under ``roots`` from macOS LaunchServices."""
    if sys.platform != "darwin":
        return
    lsregister = Path(
        "/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister"
    )
    if not lsregister.is_file():
        return
    bundles: list[str] = []
    for root in roots:
        if not root.is_dir():
            continue
        stack = [root]
        while stack:
            current = stack.pop()
            try:
                with os.scandir(current) as entries:
                    for entry in entries:
                        try:
                            if not entry.is_dir(follow_symlinks=False):
                                continue
                        except OSError:
                            continue
                        if entry.name.lower().endswith(".app"):
                            bundles.append(entry.path)
                        stack.append(Path(entry.path))
            except OSError:
                continue
    if bundles:
        try:
            subprocess.run([str(lsregister), "-u", *bundles], capture_output=True, timeout=15)
        except (OSError, subprocess.SubprocessError):
            pass


def _remove_prepared(folder: Path) -> None:
    unregister_macos_bundles(folder)
    shutil.rmtree(folder, ignore_errors=True)


def remove_folder(folder: Path) -> None:
    """Remove a copy whose test has ended."""
    CHECKED.give_back(folder)
    unregister_macos_bundles(folder)
    shutil.rmtree(folder, ignore_errors=True)


def _cloned(source: Path, target: Path) -> bool:
    if sys.platform != "darwin":
        return False
    import ctypes

    clone = getattr(ctypes.CDLL(None, use_errno=True), "clonefile", None)
    return clone is not None and clone(os.fsencode(source), os.fsencode(target), 0) == 0


def prepared(build: Callable[[Path], object]) -> tuple[Path, object]:
    """The folder ``build`` filled when it was first asked for in this process, and what it returned.

    Nobody writes to it: a test takes copies of what is inside."""
    if build not in _PREPARED:
        folder = Path(tempfile.mkdtemp(prefix="openprogram-test-prepared-")).resolve()
        atexit.register(_remove_prepared, folder)
        _PREPARED[build] = folder, build(folder)
    return _PREPARED[build]


def copy_checkouts(source: Path, target: Path) -> None:
    """Copy every folder of ``source`` into ``target``, repositories with their linked worktrees.

    A repository and its worktrees name each other by their full paths, and
    Git takes a copied file for a changed one until it has looked at it."""
    folders = [copy_folder(folder, target / folder.name) for folder in sorted(source.iterdir())]
    old, new = str(source.resolve()), str(target.resolve())
    checkouts = [folder for folder in folders if (folder / ".git").is_dir()]
    for folder in folders:
        for known in folder.glob("**/worktrees/*/gitdir"):
            link = Path(known.read_text(encoding="utf-8").strip().replace(old, new, 1))
            known.write_text(f"{link}\n", encoding="utf-8")
            link.write_text(link.read_text(encoding="utf-8").replace(old, new, 1), encoding="utf-8")
            checkouts.append(link.parent)
    for checkout in checkouts:
        subprocess.run(["git", "update-index", "-q", "--refresh"], cwd=checkout, check=True, capture_output=True)
