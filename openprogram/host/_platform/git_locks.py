"""Lock files of git commands that are ended before they finish.

git writes the new content of the index into ``index.lock`` and renames it
into place. While that file exists, every other command that changes the
index fails. git deletes the file when it stops by itself, but not when it is
killed.

On POSIX git also deletes it when it is asked to end (``SIGTERM``), so
:func:`let_git_end` asks before a time limit kills it, and no lock is deleted
from outside: a lock another git holds could be deleted there just as well.
Windows has no such request, but refuses to delete a file another git has
open, so :func:`remove_locks_left_by` deletes the lock there.
"""
from __future__ import annotations

import logging
import os
import subprocess
from pathlib import PurePath

from openprogram.host._platform.filesystem import remove_file

_log = logging.getLogger(__name__)

#: Commands that only read, such as ``git status`` and ``git diff``, also lock
#: the index, to store what they learned about unchanged files. With this set
#: in their environment they do not.
READ_WITHOUT_LOCKS = {"GIT_OPTIONAL_LOCKS": "0"}

#: Git's credential managers open a window that asks for a sign-in, also from a
#: command nobody watches; ``GIT_TERMINAL_PROMPT`` does not keep them from it.
#: With this set they answer with what they have stored, or fail.
NO_SIGN_IN_WINDOW = {"GCM_INTERACTIVE": "never"}

#: The file each command locks for as long as it works on it.
_LOCKED = {
    **dict.fromkeys(("add", "apply", "checkout", "cherry-pick", "commit", "merge", "mv", "read-tree", "rebase",
                     "reset", "restore", "revert", "rm", "stash", "switch", "update-index"), "index"),
    "fetch": "shallow",
}
_OPTIONS_WITH_A_VALUE = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env"}


#: How long git may take to delete its lock files before it is killed.
_END_SECONDS = 3.0


def is_git(command) -> bool:
    """Whether ``command``, a list of arguments, runs git."""
    if not command or isinstance(command, (str, bytes, os.PathLike)):
        return False
    return PurePath(os.fsdecode(command[0])).stem.lower() == "git"


def let_git_end(process) -> None:
    """Ask a running git to end and wait briefly for it. The caller kills what is left.

    Only git itself is asked. A filter it waits for must not end first: git
    could take the filter's failure for the content of a file.
    """
    if os.name == "nt" or process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=_END_SECONDS)
    except subprocess.TimeoutExpired:
        pass


def remove_locks_left_by(command, *, since: float, cwd=None, env=None) -> None:
    """Delete the lock file ``command`` left on Windows when it was ended.

    ``since`` is the ``time.time()`` the command was started at: an older lock
    belongs to another git, and the command would have failed on it at once.
    Does nothing for a command that is not git or locks nothing for long, and
    nothing on POSIX, where a lock another git holds could be deleted too.
    """
    if os.name != "nt" or not is_git(command):
        return
    words = [os.fsdecode(word) for word in command]
    at = 1
    while at < len(words) and words[at].startswith("-"):
        at += 2 if words[at] in _OPTIONS_WITH_A_VALUE else 1
    locked = _LOCKED.get(words[at]) if at < len(words) else None
    if locked is None:
        return
    try:
        # A worktree has an index of its own, away from its .git file.
        found = subprocess.run(
            [*words[:at], "rev-parse", "--path-format=absolute", "--git-path", locked],
            cwd=cwd, env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=10,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        lock = os.fsdecode(found.stdout).strip().splitlines()[-1:]
        if found.returncode or not lock or not os.path.isabs(lock[0]):
            return
        path = lock[0] + ".lock"
        # Some file systems keep times in steps of two seconds.
        if os.stat(path).st_mtime >= since - 2:
            # This fails for a lock another git still has open.
            remove_file(path)
    except FileNotFoundError:
        pass
    except (OSError, subprocess.SubprocessError) as exc:
        _log.warning("the lock file of an ended git %s stays: %s", words[at], exc)


__all__ = ["NO_SIGN_IN_WINDOW", "READ_WITHOUT_LOCKS", "is_git", "let_git_end", "remove_locks_left_by"]
