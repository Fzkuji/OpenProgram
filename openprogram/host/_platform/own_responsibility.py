"""Start a macOS process that answers for its own privacy grants.

macOS attributes a process's privacy checks (Accessibility, Screen
Recording, Calendars, ...) to its *responsible* process, which by default is
whatever application started it: a terminal, an editor, another agent. A
worker started from such a shell is checked against that application's
grants, so switching OpenProgram on in System Settings changes nothing for
it. launchd starts a job as its own responsible process, and terminals start
their shells the same way; this does it for the detached worker, so the
signed OpenProgram application it runs as is the one System Settings lists,
whoever started it.
"""
from __future__ import annotations

import os
from typing import Mapping, Sequence

from . import process_launcher


class OwnProcess:
    """The started child: ``pid`` and a ``poll`` like :class:`subprocess.Popen`."""

    def __init__(self, pid: int) -> None:
        self.pid = pid
        self.returncode: int | None = None

    def poll(self) -> int | None:
        if self.returncode is None:
            try:
                pid, status = os.waitpid(self.pid, os.WNOHANG)
            except ChildProcessError:
                return None
            if pid:
                self.returncode = os.waitstatus_to_exitcode(status)
        return self.returncode


def spawn(argv: Sequence[str], *, output: int, cwd: str,
          environment: Mapping[str, str] | None = None) -> OwnProcess:
    """Start ``argv`` in a new session, stdin from /dev/null, stdout and stderr to ``output``.

    No other descriptor is inherited. The child is its own responsible
    process (``responsibility_spawnattrs_setdisclaim``).
    """
    variables = None if environment is None else [
        os.fsencode(f"{key}={value}") for key, value in environment.items()]
    nothing = os.open(os.devnull, os.O_RDONLY)
    try:
        return OwnProcess(process_launcher.spawn(
            argv, argv[:1], cwd=cwd, environment=variables, stdin=nothing, stdout=output, stderr=output,
            new_session=True, own_responsibility=True))
    finally:
        os.close(nothing)
