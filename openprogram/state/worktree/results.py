"""What Git ignores in a worktree that is about to be removed, such as the results of an experiment.

A merge does not bring it into the project, and ``git worktree remove``
deletes it. So it is moved to the trash first, and the worktree's record names
it. What is made again by itself does not count: installed packages, caches,
build output, and the copies ``.worktreeinclude`` made.
"""
from __future__ import annotations

import filecmp
import logging
import os
from collections.abc import Iterator

from openprogram.host._platform.filesystem import filesystem_path
from openprogram.state.facts import host as host_facts
from openprogram.state.files.search_scope import SKIPPED_FOLDERS
from openprogram.state.store.snapshot.checkpoint.workspace_scan import SKIP_DIRS
from openprogram.state.worktree.types import Worktree

_log = logging.getLogger(__name__)

#: ``Worktree.results_at`` of what was moved to the trash.
TRASH = "trash"
#: How many names the record of a worktree keeps.
NAMES_MAX = 50
_MADE_AGAIN = SKIP_DIRS | SKIPPED_FOLDERS | {"target", ".turbo", ".gradle", "DerivedData", ".DS_Store", "Thumbs.db", "desktop.ini"}
_MADE_AGAIN_ENDINGS = (".pyc", ".egg-info", ".tsbuildinfo")


def _is_made_again(name: str) -> bool:
    return name in _MADE_AGAIN or name.endswith(_MADE_AGAIN_ENDINGS)


def _files(root: str, name: str) -> Iterator[str]:
    """The files at or below ``name`` that are not made again, relative to ``root`` with ``/``."""
    path = os.path.join(root, *name.split("/"))
    if os.path.islink(path) or not os.path.isdir(path):
        yield name
        return
    for folder, folders, files in os.walk(filesystem_path(path)):
        folders[:] = [each for each in folders if not _is_made_again(each)]
        below = os.path.relpath(folder, filesystem_path(path)).replace(os.sep, "/")
        for file in files:
            if not _is_made_again(file):
                yield f"{name}/{file}" if below == "." else f"{name}/{below}/{file}"


def of(worktree: Worktree) -> list[str]:
    """The files and whole folders Git ignores in the worktree that would be lost with it, relative with ``/``."""
    from openprogram.state.worktree.manager import _run_git

    root = worktree.worktree_path
    if not root or not os.path.isdir(root):
        return []
    rc, out, err = _run_git("ls-files", "-z", "--others", "--ignored", "--exclude-standard", "--directory", cwd=root)
    if rc != 0:
        raise OSError(f"git did not name the ignored files of {root}: {err.strip()}")
    named = [name.rstrip("/") for name in out.split("\0") if name.rstrip("/")]
    # Git also names the folders above what it ignores when nothing else is in them.
    above = {name[:at] for name in named for at, letter in enumerate(name) if letter == "/"}
    copied = set(worktree.include_synced)

    def is_lost(file: str) -> bool:
        parts = file.split("/")
        try:
            return file not in copied or not filecmp.cmp(
                os.path.join(root, *parts), os.path.join(worktree.source_repo, *parts), shallow=False)
        except OSError:
            return True

    return sorted(name for name in named if name not in above and not any(map(_is_made_again, name.split("/")))
                  and any(map(is_lost, _files(root, name))))


def put_away(worktree: Worktree) -> bool:
    """Move the results of a worktree to the trash and name them in its record; whether its folder can go.

    Restored, they are at the same place in the project, since the worktree is gone by then.
    Its folder stays when they do not all fit into the trash, which is limited
    (``execution.trash_max_mb``), or one cannot be moved. Its branch is free then.
    """
    from openprogram.state.worktree.manager import _run_git

    root = worktree.worktree_path
    names: list[str] = []
    try:
        names = of(worktree)
        if not names:
            return True
        host_facts.move_to_trash(
            {os.path.join(root, *name.split("/")): os.path.join(worktree.source_repo, *name.split("/")) for name in names},
            owner="worktrees", run=worktree.id,
            origin={"kind": "worktree", "worktree_id": worktree.id, "session_id": worktree.parent_session})
        worktree.results, worktree.results_at = names[:NAMES_MAX], TRASH
        return True
    except Exception:  # noqa: BLE001 - a merge is done by now, and nothing may be lost after it
        _log.warning("the worktree folder %s stays with what Git ignores in it", root, exc_info=True)
        left = [name for name in names if os.path.lexists(filesystem_path(os.path.join(root, *name.split("/"))))]
        worktree.results = [*left, *(name for name in names if name not in left)][:NAMES_MAX]
        worktree.results_at, worktree.results_in_trash = root, worktree.results[len(left):]
        _run_git("checkout", "--detach", "--quiet", cwd=root)
        return False


def told(worktree: Worktree) -> str:
    """A sentence about them for who removed the worktree, or ``""``."""
    if not worktree.results:
        return ""
    def listed(names: list[str]) -> str:
        return ", ".join(names[:10]) + (" and others" if len(names) > 10 else "")

    if worktree.results_at == TRASH:
        return f"Git ignores {listed(worktree.results)}; they were moved to the trash (openprogram trash list)."
    moved = worktree.results_in_trash
    left = [name for name in worktree.results if name not in moved]
    return " ".join([
        *([f"Git ignores {listed(left)}; the folder {worktree.results_at} was kept because of them."] if left else []),
        *([f"Git ignores {listed(moved)}; they were moved to the trash (openprogram trash list) before that failed."] if moved else [])])


__all__ = ["NAMES_MAX", "TRASH", "of", "put_away", "told"]
