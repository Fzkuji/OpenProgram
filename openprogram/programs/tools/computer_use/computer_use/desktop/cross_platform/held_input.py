"""Letting go of a key or a mouse button when the process that pressed it is killed.

The operating system keeps a key down until something sends the event that
lets it go, also when the process that pressed it no longer exists: a Worker
killed in the middle of a drag would leave the user with a button held. A
killed process runs no cleanup, so a small process of its own knows what is
down. It reads that from a pipe whose only other end the Worker holds. The
system closes that end however the Worker ends, and the helper then lets go
of whatever was not let go of before, and exits.

The helper starts with the first key or button pressed and exits after
``IDLE_SECONDS`` in which nothing was down. It gets its own session, on
Windows a parent that has already ended, so ending the Worker together with
its child processes does not end it first.

Only input the whole system sees is told to it. What is posted to one window
or one process changes no key of the keyboard.

This file is also the helper's program (:func:`main`). It is started by path,
without ``site`` and without OpenProgram, so it uses the standard library only.
"""
from __future__ import annotations

from contextlib import contextmanager, nullcontext
import ctypes
import os
import subprocess
import sys
import threading
import time
from types import ModuleType
from typing import Callable, Iterable, Iterator

#: Marks the helper's events as OpenProgram's own, as ``INPUT_TAG`` and ``SYNTHETIC_EVENT_USER_DATA`` do.
EVENT_TAG = 0x4F504355
IDLE_SECONDS = 60.0
# A helper that was not used for this long is replaced before the next press, so that the press never meets one
# that is about to exit.
REPLACE_SECONDS = 30.0
# While the screen is locked or an elevation prompt is open, Windows takes no input. The helper tries again.
RETRY_SECONDS = 0.5
RETRIES = 240

SCRIPT = os.path.abspath(__file__)


def _log():
    # The helper itself reports to nobody.
    import logging
    return logging.getLogger(__name__)


# -- in the process that presses ----------------------------------------------


def _start() -> subprocess.Popen:
    """The helper, reading its standard input."""
    options: dict = {}
    program = sys.executable
    if sys.platform == "win32":
        # The interpreter of a virtual environment is a launcher that keeps the real one in a job of its own.
        program = getattr(sys, "_base_executable", "") or program
        options["creationflags"] = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        options["start_new_session"] = True
    process = subprocess.Popen(
        [program, "-I", "-S", SCRIPT, "start" if sys.platform == "win32" else "serve"], stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, bufsize=0, cwd=os.path.abspath(os.sep), **options)
    if os.name == "posix":
        os.set_blocking(process.stdin.fileno(), False)
    # Collects the exit code, so an ended helper does not stay in the process table.
    threading.Thread(target=process.wait, name="held-input-helper", daemon=True).start()
    return process


class HeldInput:
    """What this process holds down now, told to the helper before each press and after each release."""

    def __init__(self, start: Callable[[], subprocess.Popen] = _start,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._start = start
        self._clock = clock
        self._lock = threading.Lock()
        self._down: dict[str, None] = {}
        self._process: subprocess.Popen | None = None
        self._used = 0.0

    @contextmanager
    def sending(self, changes: Iterable[tuple[str, bool]]) -> Iterator[None]:
        """Send input in this block. ``changes`` are its keys and buttons in order, each with whether it goes up.

        One that goes down and up in the same block is not told: the system takes both together.
        """
        last = dict(changes)
        pressed = [name for name, up in last.items() if not up]
        for name in pressed:
            self.pressed(name)
        try:
            yield
        except BaseException:
            for name in pressed:
                self.released(name)
            raise
        for name, up in last.items():
            if up:
                self.released(name)

    def pressed(self, name: str) -> None:
        with self._lock:
            if name in self._down:
                return
            if not self._down and self._clock() - self._used > REPLACE_SECONDS:
                self._drop()
            self._down[name] = None
            if self._process is None or not self._write([name], "+"):
                self._renew()
            self._used = self._clock()

    def released(self, name: str) -> None:
        with self._lock:
            if name not in self._down:
                return
            del self._down[name]
            if self._process is not None and not self._write([name], "-"):
                self._drop()
                if self._down:
                    self._renew()
            self._used = self._clock()

    def _renew(self) -> None:
        """Start a helper and tell it everything that is down."""
        self._drop()
        try:
            self._process = self._start()
        except OSError:
            _log().warning("no helper lets go of held keys if this process is killed", exc_info=True)
            return
        if not self._write(list(self._down), "+"):
            self._drop()

    def _write(self, names: list[str], sign: str) -> bool:
        try:
            data = "".join(f"{sign} {name}\n" for name in names).encode("ascii")
            return os.write(self._process.stdin.fileno(), data) == len(data)
        except (OSError, ValueError):
            return False

    def _drop(self) -> None:
        process, self._process = self._process, None
        if process is not None:
            try:
                process.stdin.close()
            except OSError:
                pass  # it ended already


#: The one record of this process: a key is down for the whole computer, whichever part pressed it.
_shared = HeldInput()


def sending(changes: Iterable[tuple[str, bool]], through: object = None):
    """Send input in this block, so that what it leaves pressed is let go of also when this process is killed.

    ``through`` is the system library that takes the input. Another object in its place presses nothing.
    """
    if through is not None and not isinstance(through, (ctypes.CDLL, ModuleType)):
        return nullcontext()
    return _shared.sending(changes)


# -- in the helper ------------------------------------------------------------


def _release_on_windows(kind: str, code: str, *notes: str) -> bool:
    class Mouse(ctypes.Structure):
        _fields_ = [("dx", ctypes.c_long), ("dy", ctypes.c_long), ("data", ctypes.c_ulong),
                    ("flags", ctypes.c_ulong), ("time", ctypes.c_ulong), ("extra", ctypes.c_size_t)]

    class Key(ctypes.Structure):
        _fields_ = [("vk", ctypes.c_ushort), ("scan", ctypes.c_ushort), ("flags", ctypes.c_ulong),
                    ("time", ctypes.c_ulong), ("extra", ctypes.c_size_t)]

    class Either(ctypes.Union):
        _fields_ = [("mouse", Mouse), ("key", Key)]

    class Input(ctypes.Structure):
        _fields_ = [("type", ctypes.c_ulong), ("either", Either)]

    event = Input()
    if kind == "button":
        event.either.mouse.flags = {"left": 0x4, "right": 0x10, "middle": 0x40}[code]
        event.either.mouse.extra = EVENT_TAG
    else:
        event.type = 1
        event.either.key.vk = int(code)
        event.either.key.flags = 0x2 | (0x1 if "extended" in notes else 0)  # KEYEVENTF_KEYUP, _EXTENDEDKEY
        event.either.key.extra = EVENT_TAG
    return ctypes.WinDLL("user32").SendInput(1, ctypes.byref(event), ctypes.sizeof(Input)) == 1


def _release_on_macos(kind: str, code: str) -> bool:
    class Point(ctypes.Structure):
        _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double)]

    quartz = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
    handle = ctypes.c_void_p
    for name, result, arguments in (
        ("CGEventSourceCreate", handle, [ctypes.c_int32]),
        ("CGEventCreate", handle, [handle]),
        ("CGEventGetLocation", Point, [handle]),
        ("CGEventCreateMouseEvent", handle, [handle, ctypes.c_uint32, Point, ctypes.c_uint32]),
        ("CGEventCreateKeyboardEvent", handle, [handle, ctypes.c_uint16, ctypes.c_bool]),
        ("CGEventSetFlags", None, [handle, ctypes.c_uint64]),
        ("CGEventSetIntegerValueField", None, [handle, ctypes.c_uint32, ctypes.c_int64]),
        ("CGEventPost", None, [ctypes.c_uint32, handle]),
    ):
        function = getattr(quartz, name)
        function.restype, function.argtypes = result, arguments
    source = quartz.CGEventSourceCreate(1)  # kCGEventSourceStateHIDSystemState
    if kind == "button":
        # The event types kCGEventLeftMouseUp, RightMouseUp and OtherMouseUp, with their button numbers.
        up, number = {"left": (2, 0), "right": (4, 1), "middle": (26, 2)}[code]
        event = quartz.CGEventCreateMouseEvent(source, up, quartz.CGEventGetLocation(quartz.CGEventCreate(None)),
                                               number)
    else:
        event = quartz.CGEventCreateKeyboardEvent(source, int(code), False)
        quartz.CGEventSetFlags(event, 0)
    quartz.CGEventSetIntegerValueField(event, 42, EVENT_TAG)  # kCGEventSourceUserData
    quartz.CGEventPost(0, event)  # kCGHIDEventTap
    return True


def _release_on_linux(kind: str, code: str) -> bool:
    done = subprocess.run(["xdotool", "mouseup" if kind == "button" else "keyup", code], stdin=subprocess.DEVNULL,
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
    return done.returncode == 0


def release(name: str) -> bool:
    """Send the event that lets go of one key or button; False when the system did not take it."""
    by_system = {"win32": _release_on_windows, "darwin": _release_on_macos}
    return by_system.get(sys.platform, _release_on_linux)(*name.split())


def follow(source: int, idle: float = IDLE_SECONDS) -> list[str]:
    """Read what is down from ``source`` until the other process ends, and return what it left down, last first."""
    import queue
    read: queue.Queue[bytes] = queue.Queue()

    def pump() -> None:
        while True:
            try:
                data = os.read(source, 65536)
            except OSError:
                data = b""
            read.put(data)
            if not data:
                return

    threading.Thread(target=pump, daemon=True).start()
    down: dict[str, None] = {}
    rest = b""
    while True:
        try:
            data = read.get(timeout=None if down else idle)
        except queue.Empty:
            return []
        if not data:
            return list(reversed(down))
        *lines, rest = (rest + data).split(b"\n")
        for line in lines:
            sign, _, name = line.decode("ascii").partition(" ")
            if sign == "+":
                down[name] = None
            else:
                down.pop(name, None)


def main(arguments: list[str], let_go: Callable[[str], bool] = release) -> None:
    if arguments == ["start"]:
        # The parent of the process started here ends at once, so nothing finds it as a descendant of the Worker.
        flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
        command = [sys.executable, "-I", "-S", os.path.abspath(sys.argv[0]), "serve"]
        for extra in (subprocess.CREATE_BREAKAWAY_FROM_JOB, 0):
            try:
                subprocess.Popen(command, stdin=0, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                 creationflags=flags | extra)
                return
            except PermissionError:
                continue  # the job this process is in lets none leave it
        return
    if os.name == "posix":
        import signal
        # A service manager signals every process of the service at once. The pipe says when the Worker has ended.
        for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(number, signal.SIG_IGN)
    waiting = follow(0)
    for _ in range(RETRIES):
        waiting = [name for name in waiting if not _tried(let_go, name)]
        if not waiting:
            return
        time.sleep(RETRY_SECONDS)


def _tried(let_go: Callable[[str], bool], name: str) -> bool:
    try:
        return let_go(name)
    except (OSError, subprocess.SubprocessError):
        return False


if __name__ == "__main__":
    main(sys.argv[1:])


__all__ = ["HeldInput", "sending"]
