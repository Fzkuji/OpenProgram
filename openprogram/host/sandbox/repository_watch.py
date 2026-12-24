"""Moves away what a sandboxed command made in the places Git takes programs and configuration from.

``protected_writes`` names these places. bubblewrap and the integrity labels of
Windows keep only what exists when the command starts, so a new
``.git/commondir``, for one, is possible while the command runs. This module
looks right after it ended: what appeared is moved to the trash (``openprogram
trash list`` shows it), a changed pointer of a linked worktree gets its earlier
content back, and the command's standard error says so. Nothing is written to
the repository beforehand, except that a missing ``hooks`` folder is made, which
``git init`` makes too.

Two things stay open. While the command runs, a Git outside the sandbox reads
what it made. And what the user makes in one of these places outside the sandbox
during that time is moved away too, since nothing tells the two apart; the
sentence that says so names the place it is kept at. For a background command
and a language server this is the whole time it runs.

:func:`prepare` writes a record of the places in the state folder, and the
process that runs the command holds a lock on it until it has looked. When that
process is ended first, as on a timeout, the process that started it finds the
record without a lock and looks itself, a few seconds later; when that one has
ended too, the next sandboxed command does.

As a program this file runs a command (``bwrap`` or ``wsl.exe``) and looks
afterwards. It imports nothing of OpenProgram until it has to, because every
command in a repository waits for it to start.
"""
from __future__ import annotations

import atexit
import contextlib
import json
import logging
import os
import signal
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

_log = logging.getLogger(__name__)

#: The exit code of a command that was not started, as in ``windows_write_limit``.
_EXIT_NOT_STARTED = 125
_PASS_SECONDS = 2
#: A record this young can belong to a command whose process has not locked it yet.
_STARTING_SECONDS = 2
#: A record that no command has taken for this long belongs to one that never started.
_UNUSED_SECONDS = 86400
#: ``.new`` until the process of the command has taken the record.
_WAITING, _TAKEN = ".new", ".json"


def _records() -> Path:
    from openprogram.state.paths import get_state_dir
    return Path(get_state_dir()) / "sandbox" / "repository-watch"


_UNREADABLE = "unreadable"
#: How often a file that cannot be read is tried again, and after how long: on Windows a
#: virus scanner or another Git opens one for a moment without sharing it.
_TRIES, _PAUSE_SECONDS = 10, 0.05


def _content(path: str) -> str | None:
    """What stands at ``path``, to compare; None when nothing does."""
    for _ in range(_TRIES):
        content = _read(path)
        if content != _UNREADABLE:
            return content
        time.sleep(_PAUSE_SECONDS)
    return _UNREADABLE


def _read(path: str) -> str | None:
    from openprogram.host._platform.filesystem import filesystem_path
    path = filesystem_path(path)
    try:
        if os.path.islink(path):
            return "link:" + os.readlink(path)
        if os.path.isdir(path):
            return "folder"
        with open(path, "rb") as stream:
            return "file:" + stream.read().decode("latin-1")
    except FileNotFoundError:
        return None
    except OSError:
        return _UNREADABLE


def prepare(cwd: str, policy: Any) -> str | None:
    """Write the record for a command that starts in ``cwd``; None where there is nothing to look at."""
    from openprogram.host.sandbox import _writable_roots, protected_writes, recoverable_delete

    if protected_writes.lifted(policy.writable_roots):
        return None
    roots = _writable_roots(cwd, policy)
    files: dict[str, str | None] = {}
    for path in protected_writes.repository_git_paths(cwd):
        if not protected_writes.writable(path, roots):
            continue
        if os.path.basename(path) == "hooks":
            with contextlib.suppress(OSError):  # Then it is one of the places to look at.
                os.mkdir(path)
        if not os.path.lexists(path):
            files[path] = None
    for path in protected_writes.linked_worktree_files(cwd):
        if protected_writes.writable(path, roots):
            files[path] = _content(path)
    if not files:
        return None
    folder = _records()
    folder.mkdir(parents=True, exist_ok=True)
    name = uuid.uuid4().hex
    record = folder / (name + _WAITING)
    trash = recoverable_delete.trash_base() / "sandbox" / f"repository-{name}"
    record.write_text(json.dumps({"files": files, "trash": str(trash)}), encoding="utf-8")
    _look_after_ended_commands()
    return str(record)


def wrap(record: str, argv: list[str]) -> list[str]:
    """``argv`` run by this file, which looks at ``record`` afterwards."""
    return [sys.executable, "-I", os.path.abspath(__file__), record, *argv]


def _look(record: dict[str, Any]) -> list[str]:
    """Undo what a command did in the places of ``record``; one sentence for each."""
    said = []
    for path, before in record["files"].items():
        now = _content(path)
        if now is None or now == before:
            continue
        folder, name = os.path.split(path)
        if name == "HEAD" and now == "folder":
            continue  # Git takes no folder of this name.
        if os.path.normcase(os.path.realpath(folder)) != os.path.normcase(folder):
            continue  # The command put a link in its place: the file belongs to another repository.
        if before == _UNREADABLE:
            # Nothing to compare with or to put back: without the file Git fails in that worktree.
            said.append(f"{path} could not be read before the command, so whether the command changed it is not "
                        "known. Look at it before you use Git there: Git reads as configuration what it names.")
            continue
        from openprogram.host.sandbox.recoverable_delete import move_to_trash
        try:
            moved = move_to_trash(path, trash_root=record["trash"])
            if before is not None and before.startswith("file:"):
                with open(path, "xb") as stream:
                    stream.write(before.removeprefix("file:").encode("latin-1"))
        except OSError as error:
            said.append(f"{path} could not be put right ({error}). Look at it before you use Git there: "
                        "Git runs or reads as configuration what it names.")
            continue
        said.append(f"{path} is not kept, because Git outside the sandbox runs or reads as configuration what it "
                    f"names. It is in the trash now: {moved['trash_path'] if moved else ''}"
                    + (". Its earlier content is back." if before is not None else
                       ". If you made it yourself in the meantime, move it back from there."))
    return said


def _lock(stream: Any) -> bool:
    from openprogram.host._platform import locking
    try:
        locking.flock(stream.fileno(), locking.LOCK_EX | locking.LOCK_NB)
    except OSError:
        return False
    return True


@contextlib.contextmanager
def following(record: str | None) -> Iterator[None]:
    """Hold the record while the block runs a command, then look and say on standard error what was moved."""
    if not record:
        yield
        return
    taken = Path(record).with_suffix(_TAKEN)
    os.utime(record)
    os.rename(record, taken)
    with open(taken, "r+", encoding="utf-8") as stream:
        _lock(stream)
        content = json.load(stream)
        try:
            yield
        finally:
            for sentence in _look(content):
                sys.stderr.buffer.write(f"OpenProgram sandbox: {sentence}\n".encode("utf-8", "replace"))
            sys.stderr.flush()
    with contextlib.suppress(OSError):  # Another process looks at the record just now, and removes it.
        taken.unlink()


def check_ended() -> int:
    """Look for commands whose process was ended before it could; returns how many commands still run."""
    running = 0
    folder = _records()
    for path in folder.glob("*" + _WAITING):
        with contextlib.suppress(OSError):
            if time.time() - path.stat().st_mtime > _UNUSED_SECONDS:
                path.unlink()
    for path in folder.glob("*" + _TAKEN):
        try:
            if time.time() - path.stat().st_mtime < _STARTING_SECONDS:
                running += 1
                continue
            with open(path, "r+", encoding="utf-8") as stream:
                if not _lock(stream):
                    running += 1
                    continue
                for sentence in _look(json.load(stream)):
                    _log.warning("sandbox: %s", sentence)
            path.unlink(missing_ok=True)
        except FileNotFoundError:
            continue  # Its own process has looked.
        except (OSError, ValueError, KeyError):
            _log.warning("sandbox: the record %s could not be read", path, exc_info=True)
    return running


_thread_lock = threading.Lock()
_thread: threading.Thread | None = None
_wanted = 0.0
_at_exit = False


def _passes() -> None:
    global _thread
    from openprogram.host._platform import background_passes

    never = threading.Event()
    while True:
        background_passes.wait(never, _PASS_SECONDS)
        try:
            running = check_ended()
        except OSError:
            running = 0
        with _thread_lock:
            if running == 0 and time.monotonic() - _wanted > 60:
                _thread = None
                return


def _look_after_ended_commands() -> None:
    """Have this process look for the commands that end without looking, while it starts any."""
    global _thread, _wanted, _at_exit
    with _thread_lock:
        _wanted = time.monotonic()
        if not _at_exit:
            _at_exit = True
            atexit.register(_last_pass)
        if _thread is None:
            _thread = threading.Thread(target=_passes, name="sandbox-repository-watch", daemon=True)
            _thread.start()


def _last_pass() -> None:
    with contextlib.suppress(Exception):
        check_ended()


def _run(argv: list[str]) -> int:
    """Run ``argv`` with this process's standard streams; the signals it gets go to the command."""
    options: dict[str, Any] = {}
    if sys.platform == "win32":
        import ctypes
        # In this process's console, or without a window where it has none.
        if not ctypes.windll.kernel32.GetConsoleProcessList((ctypes.c_uint32 * 1)(), 1):
            options["creationflags"] = subprocess.CREATE_NO_WINDOW
    process: subprocess.Popen[bytes] | None = None

    def forward(number: int, _frame: Any) -> None:
        if process is not None and process.poll() is None:
            process.send_signal(number)

    if os.name == "posix":
        for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(number, forward)
    process = subprocess.Popen(argv, **options)
    while True:
        try:
            return process.wait()
        except KeyboardInterrupt:  # Windows: the command shares the console and gets it as well.
            continue


def _end(code: int) -> None:
    """End as the command did."""
    if code < 0 and os.name == "posix":
        with contextlib.suppress(OSError, ValueError):  # SIGKILL has no handler to reset.
            signal.signal(-code, signal.SIG_DFL)
        os.kill(os.getpid(), -code)
    sys.exit(code - (1 << 32) if code >= 1 << 31 else code)


def main(arguments: list[str]) -> None:
    record, *argv = arguments
    package = os.path.abspath(__file__)
    for _ in range(4):  # openprogram/host/sandbox/repository_watch.py
        package = os.path.dirname(package)
    sys.path.insert(0, package)
    code = _EXIT_NOT_STARTED
    try:
        with following(record):
            code = _run(argv)
    except OSError as error:
        sys.stderr.write(f"OpenProgram sandbox: {error}\n")
    _end(code)


if __name__ == "__main__":
    main(sys.argv[1:])
