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

import ctypes
import os
from typing import Mapping, Sequence

# <spawn.h> on macOS.
_POSIX_SPAWN_SETSID = 0x0400
_POSIX_SPAWN_CLOEXEC_DEFAULT = 0x4000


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


def _check(code: int, step: str) -> None:
    if code:
        raise OSError(code, f"{step}: {os.strerror(code)}")


def spawn(argv: Sequence[str], *, output: int, cwd: str,
          environment: Mapping[str, str] | None = None) -> OwnProcess:
    """Start ``argv`` in a new session, stdin from /dev/null, stdout and stderr to ``output``.

    No other descriptor is inherited. The child is its own responsible
    process (``responsibility_spawnattrs_setdisclaim``).
    """
    libc = ctypes.CDLL(None, use_errno=True)
    attributes = ctypes.c_void_p()
    actions = ctypes.c_void_p()
    _check(libc.posix_spawnattr_init(ctypes.byref(attributes)), "posix_spawnattr_init")
    try:
        _check(libc.posix_spawn_file_actions_init(ctypes.byref(actions)), "posix_spawn_file_actions_init")
        try:
            _check(libc.posix_spawnattr_setflags(
                ctypes.byref(attributes), ctypes.c_short(_POSIX_SPAWN_SETSID | _POSIX_SPAWN_CLOEXEC_DEFAULT)),
                "posix_spawnattr_setflags")
            _check(libc.responsibility_spawnattrs_setdisclaim(ctypes.byref(attributes), ctypes.c_int(1)),
                   "responsibility_spawnattrs_setdisclaim")
            _check(libc.posix_spawn_file_actions_addopen(
                ctypes.byref(actions), 0, b"/dev/null", ctypes.c_int(os.O_RDONLY), ctypes.c_int(0)),
                "posix_spawn_file_actions_addopen")
            for target in (1, 2):
                _check(libc.posix_spawn_file_actions_adddup2(ctypes.byref(actions), output, target),
                       "posix_spawn_file_actions_adddup2")
            _check(libc.posix_spawn_file_actions_addchdir_np(ctypes.byref(actions), os.fsencode(cwd)),
                   "posix_spawn_file_actions_addchdir_np")
            arguments = [os.fsencode(item) for item in argv]
            argument_array = (ctypes.c_char_p * (len(arguments) + 1))(*arguments, None)
            variables = [os.fsencode(f"{key}={value}")
                         for key, value in (os.environ if environment is None else environment).items()]
            variable_array = (ctypes.c_char_p * (len(variables) + 1))(*variables, None)
            pid = ctypes.c_int()
            _check(libc.posix_spawn(ctypes.byref(pid), arguments[0], ctypes.byref(actions),
                                    ctypes.byref(attributes), argument_array, variable_array), "posix_spawn")
            return OwnProcess(pid.value)
        finally:
            libc.posix_spawn_file_actions_destroy(ctypes.byref(actions))
    finally:
        libc.posix_spawnattr_destroy(ctypes.byref(attributes))
