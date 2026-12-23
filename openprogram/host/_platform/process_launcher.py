"""Start an external command at a cost that does not depend on this process's memory.

CPython starts a child on macOS with ``fork``, which copies the page tables of
the whole process while it holds the interpreter lock, and leaves every page
to be copied or mapped again when this process next writes to it: about 90 ms
of processor time a start in a process of 900 MB that is in use, during which
no other thread runs. ``posix_spawn`` creates the new program directly and
costs 0.5-0.7 ms at every size, but CPython uses it only for a start without a
working directory, a session, a process group or closed descriptors.

:func:`install` replaces the one primitive below every start in CPython,
``_posixsubprocess.fork_exec``. ``subprocess``, ``asyncio``, ``multiprocessing``
and every package that uses them reach it with their own checks, pipes and
error reports unchanged, so callers keep writing ``subprocess.Popen`` and no
call can miss the launcher. The Worker, the CLI and the processes that run
tools install it before anything else; a program embedding OpenProgram is left
as it is.

What the child gets is what ``fork_exec`` gives it:

* only standard input, output and error and the descriptors passed on purpose
  (``POSIX_SPAWN_CLOEXEC_DEFAULT``; with ``close_fds=False`` the inheritable
  ones);
* a session or process group of its own, the working directory, the
  environment, and the default disposition of the signals Python ignores;
* this process's signal mask, priority, limits, sandbox and responsible
  process, which macOS checks for privacy grants. :func:`spawn` can make the
  child its own responsible process instead (``own_responsibility``).

``preexec_fn``, ``user``, ``group``, ``extra_groups`` and ``umask`` need code to
run between ``fork`` and ``exec`` and still fork; product code uses none of them
(``tests/contracts/core/test_process_launch_boundary.py``).

Linux keeps ``vfork``, which shares the memory map instead of copying it, and
Windows keeps ``CreateProcess``, which never copies one: :func:`install` does
nothing there.
"""
from __future__ import annotations

import errno
import functools
import os
import signal
import sys
from types import SimpleNamespace
from typing import Any, Iterable, Sequence

from .lean_imports import on_use

# A command-line call that starts nothing does not pay for it.
ctypes = on_use("ctypes")

# <spawn.h> on macOS.
_SETPGROUP = 0x0002
_SETSIGDEF = 0x0004
_SETSID = 0x0400
_CLOEXEC_DEFAULT = 0x4000

#: <fcntl.h>: open a directory to enter it, which needs no read permission.
_O_SEARCH = 0x40000000 | 0x00100000

#: How many arguments ``_posixsubprocess.fork_exec`` takes: 23 in CPython 3.11
#: to 3.13, and from 3.14 on 22, without the last (whether it may use ``vfork``).
#: A call of another shape goes to CPython's own function.
_FORK_EXEC_ARGUMENTS = (22, 23)

_fork_exec: Any = None


def install() -> None:
    """Take over this process's starts of external commands (macOS only)."""
    global _fork_exec
    if sys.platform != "darwin" or _fork_exec is not None:
        return
    import _posixsubprocess

    _fork_exec = _posixsubprocess.fork_exec
    _posixsubprocess.fork_exec = _start
    # subprocess binds the function by name when it is imported.
    loaded = sys.modules.get("subprocess")
    if loaded is not None and hasattr(loaded, "_fork_exec"):
        loaded._fork_exec = _start


def installed() -> bool:
    return _fork_exec is not None


def _start(*arguments: Any) -> int:
    """``_posixsubprocess.fork_exec`` through :func:`spawn` where it can do it."""
    if len(arguments) not in _FORK_EXEC_ARGUMENTS or _libc() is None:
        return _fork_exec(*arguments)
    (args, programs, close_fds, keep, cwd, environment, p2cread, _p2cwrite, _c2pread, c2pwrite, _errread, errwrite,
     _errpipe_read, errpipe_write, restore_signals, new_session, process_group,
     gid, gids, uid, umask, preexec_fn) = arguments[:22]
    if (preexec_fn is not None or gid is not None or gids is not None or uid is not None or umask >= 0
            or (new_session and process_group >= 0)):
        return _fork_exec(*arguments)
    # A failed start is raised here instead of being written to the error
    # pipe, whose reader would then wait for a process that never was.
    return spawn(args, programs, cwd=cwd, environment=environment, stdin=p2cread, stdout=c2pwrite, stderr=errwrite,
                 keep=[fd for fd in keep if fd != errpipe_write], close_fds=bool(close_fds),
                 restore_signals=bool(restore_signals), new_session=bool(new_session), process_group=process_group)


def spawn(args: Sequence[Any], programs: Sequence[Any], *, cwd: Any = None,
          environment: Sequence[bytes] | None = None, stdin: int = -1, stdout: int = -1, stderr: int = -1,
          keep: Iterable[int] = (), close_fds: bool = True, restore_signals: bool = True,
          new_session: bool = False, process_group: int = -1, own_responsibility: bool = False) -> int:
    """Start the first of ``programs`` that exists with ``args`` and return its pid.

    ``environment`` is ``KEY=value`` strings, or ``None`` for this process's.
    A standard stream of -1 is this process's own. Raises the ``OSError`` that
    ``subprocess`` raises, naming the program or the working directory.
    """
    argument_array = _strings(args)
    environment_array = _strings(_own_environment() if environment is None else environment)
    directory = None if cwd is None else _bytes(cwd)
    candidates = [_bytes(program) for program in programs]
    if not candidates:
        raise ValueError("no program to start")
    libc = _libc()
    if libc is None:
        raise OSError(errno.ENOTSUP, "posix_spawn is not available here")
    streams, copies = _above_standard((stdin, stdout, stderr))
    attributes, actions = ctypes.c_void_p(), ctypes.c_void_p()
    try:
        _check(libc.posix_spawnattr_init(ctypes.byref(attributes)), "posix_spawnattr_init")
        try:
            _check(libc.posix_spawn_file_actions_init(ctypes.byref(actions)), "posix_spawn_file_actions_init")
            try:
                _set_attributes(libc, attributes, close_fds, restore_signals, new_session, process_group,
                                own_responsibility)
                _set_actions(libc, actions, streams, keep, close_fds, directory)
                return _first(libc, candidates, args, cwd, directory, actions, attributes,
                              argument_array, environment_array)
            finally:
                libc.posix_spawn_file_actions_destroy(ctypes.byref(actions))
        finally:
            libc.posix_spawnattr_destroy(ctypes.byref(attributes))
    finally:
        for fd in copies:
            os.close(fd)


def _set_attributes(libc: Any, attributes: Any, close_fds: bool, restore_signals: bool, new_session: bool,
                    process_group: int, own_responsibility: bool) -> None:
    flags = _CLOEXEC_DEFAULT if close_fds else 0
    if restore_signals:
        flags |= _SETSIGDEF
        # The ones Python ignores: SIGPIPE, SIGXFZ (absent here) and SIGXFSZ.
        ignored = ctypes.c_uint32((1 << (signal.SIGPIPE - 1)) | (1 << (signal.SIGXFSZ - 1)))
        _check(libc.posix_spawnattr_setsigdefault(ctypes.byref(attributes), ctypes.byref(ignored)),
               "posix_spawnattr_setsigdefault")
    if new_session:
        flags |= _SETSID
    if process_group >= 0:
        flags |= _SETPGROUP
        _check(libc.posix_spawnattr_setpgroup(ctypes.byref(attributes), process_group), "posix_spawnattr_setpgroup")
    if own_responsibility:
        # Not a documented function, so looked up only for the start that needs it.
        _check(ctypes.CDLL(None).responsibility_spawnattrs_setdisclaim(ctypes.byref(attributes), ctypes.c_int(1)),
               "responsibility_spawnattrs_setdisclaim")
    _check(libc.posix_spawnattr_setflags(ctypes.byref(attributes), flags), "posix_spawnattr_setflags")


def _set_actions(libc: Any, actions: Any, streams: Sequence[int], keep: Iterable[int], close_fds: bool,
                 directory: bytes | None) -> None:
    kept = set(keep)
    for target, source in enumerate(streams):
        if source != -1:
            _check(libc.posix_spawn_file_actions_adddup2(ctypes.byref(actions), source, target),
                   "posix_spawn_file_actions_adddup2")
        elif target in kept or (close_fds and _inheritable(target)):
            kept.add(target)
            continue
        kept.discard(target)
    for fd in sorted(kept):
        _check(libc.posix_spawn_file_actions_addinherit_np(ctypes.byref(actions), fd),
               "posix_spawn_file_actions_addinherit_np")
    if directory is not None:
        _check(libc.posix_spawn_file_actions_addchdir_np(ctypes.byref(actions), directory),
               "posix_spawn_file_actions_addchdir_np")


def _first(libc: Any, candidates: Sequence[bytes], args: Sequence[Any], cwd: Any, directory: bytes | None,
           actions: Any, attributes: Any, argument_array: Any, environment_array: Any) -> int:
    """Start the first candidate that can be, as ``execvpe`` goes through ``PATH``."""
    pid = ctypes.c_int()
    refused = missing = 0
    for program in candidates:
        # The child looks a relative path up from its new working directory. In
        # full, because macOS has answered ENOENT for such a child it did
        # start. A script then reads the full path as its $0.
        path = program
        if directory is not None and not os.path.isabs(program):
            path = os.path.join(directory, program)
            if not os.path.isabs(path):
                path = os.path.join(os.getcwdb(), path)
        code = _absent(path) if len(candidates) > 1 else 0
        while not code:
            code = libc.posix_spawn(ctypes.byref(pid), path, ctypes.byref(actions), ctypes.byref(attributes),
                                    argument_array, environment_array)
            if not code:
                return pid.value
            if code == errno.EINTR:
                code = 0
        if code in (errno.ENOENT, errno.ENOTDIR):
            missing = code
        elif not refused:
            refused = code
    if directory is not None:
        try:
            os.close(os.open(directory, _O_SEARCH))
        except OSError as error:
            raise OSError(error.errno, os.strerror(error.errno), cwd) from None
    code = refused or missing
    raise OSError(code, os.strerror(code), _asked_for(candidates, args))


def _absent(path: bytes) -> int:
    """Why ``path`` cannot be looked at, so that a ``PATH`` search starts no
    process for each directory without the program."""
    try:
        os.stat(path)
    except OSError as error:
        return error.errno or errno.ENOENT
    return 0


def _asked_for(candidates: Sequence[bytes], args: Sequence[Any]) -> str:
    """The program as the caller wrote it, not as ``PATH`` completed it."""
    name = os.path.basename(candidates[0])
    if len(candidates) > 1 or (args and os.fsencode(args[0]) == name):
        return os.fsdecode(name)
    return os.fsdecode(candidates[0])


def _above_standard(streams: Sequence[int]) -> tuple[list[int], list[int]]:
    """``streams`` with each one numbered 0 to 2 copied higher, and the copies.

    Such a one would be overwritten while the three are put in place, or be
    left close-on-exec when it is in place already.
    """
    import fcntl
    moved: list[int] = []
    copies: list[int] = []
    try:
        for fd in streams:
            if 0 <= fd <= 2:
                copies.append(fcntl.fcntl(fd, fcntl.F_DUPFD_CLOEXEC, 3))
                fd = copies[-1]
            moved.append(fd)
    except BaseException:
        for fd in copies:
            os.close(fd)
        raise
    return moved, copies


def _inheritable(fd: int) -> bool:
    try:
        return os.get_inheritable(fd)
    except OSError:
        return False  # closed here, so closed in the child


def _own_environment() -> list[bytes]:
    found = []
    for key in os.environb:
        value = os.environb.get(key)
        if value is not None:  # another thread removed it
            found.append(key + b"=" + value)
    return found


def _bytes(value: Any) -> bytes:
    encoded = os.fsencode(value)
    if b"\0" in encoded:
        raise ValueError("embedded null byte")
    return encoded


def _strings(values: Sequence[Any]) -> Any:
    encoded = [_bytes(value) for value in values]
    return (ctypes.c_char_p * (len(encoded) + 1))(*encoded, None)


def _check(code: int, step: str) -> None:
    if code:
        raise OSError(code, f"{step}: {os.strerror(code)}")


@functools.cache
def _libc() -> Any:
    """The functions used, with their types, or ``None`` when this macOS lacks
    one. Calls release the interpreter lock."""
    library = ctypes.CDLL(None)
    reference, number, text = ctypes.c_void_p, ctypes.c_int, ctypes.c_char_p
    table = {
        "posix_spawnattr_init": [reference],
        "posix_spawnattr_destroy": [reference],
        "posix_spawnattr_setflags": [reference, ctypes.c_short],
        "posix_spawnattr_setsigdefault": [reference, reference],
        "posix_spawnattr_setpgroup": [reference, number],
        "posix_spawn_file_actions_init": [reference],
        "posix_spawn_file_actions_destroy": [reference],
        "posix_spawn_file_actions_adddup2": [reference, number, number],
        "posix_spawn_file_actions_addinherit_np": [reference, number],
        "posix_spawn_file_actions_addchdir_np": [reference, text],
        "posix_spawn": [reference, text, reference, reference, reference, reference],
    }
    functions = SimpleNamespace()
    for name, types in table.items():
        function = getattr(library, name, None)
        if function is None:
            import logging
            logging.getLogger(__name__).warning("%s is missing; starting a command copies this process's memory map", name)
            return None
        function.argtypes, function.restype = types, number
        setattr(functions, name, function)
    return functions


__all__ = ["install", "installed", "spawn"]
