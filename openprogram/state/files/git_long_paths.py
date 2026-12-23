"""Worktrees whose files pass Windows' 260-character path limit.

A worktree sits below the state folder, or where the user chose, so a file
whose path fits in the repository's own folder can be too long in the
worktree. Git for Windows opens such paths once ``core.longpaths`` is set,
which it is not by default.
"""
from __future__ import annotations

import os
from typing import Callable

#: Options for every git command that reads or writes a worktree's files.
LONG_PATH_OPTIONS: tuple[str, ...] = ("-c", "core.longpaths=true") if os.name == "nt" else ()

_MAX_PATH = 260


def keep_long_paths(worktree: str, run: Callable[..., tuple[int, str]]) -> None:
    """Let git commands run later in ``worktree`` reach the files checked out there.

    A command the agent or the user types passes no option, so the setting has
    to be in the repository's configuration, which its worktrees share. It is
    written only when a file of this worktree needs it and nothing sets it yet.
    ``run(*arguments)`` runs git in the worktree and returns its exit code and output.
    """
    if os.name != "nt":
        return
    code, listed = run("ls-files", "-z")
    room = _MAX_PATH - len(os.path.abspath(worktree)) - 1
    if code or not any(len(name) >= room for name in listed.split("\0")):
        return
    _code, values = run("config", "--show-origin", "--get-all", "core.longpaths")
    # LONG_PATH_OPTIONS is listed as well, with the command line as its origin.
    if all(line.startswith("command line:") for line in values.splitlines()):
        run("config", "core.longpaths", "true")


__all__ = ["LONG_PATH_OPTIONS", "keep_long_paths"]
