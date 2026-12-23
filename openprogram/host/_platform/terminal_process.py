"""A program in a Windows pseudo console (ConPTY), handled like a ``Popen``."""
from __future__ import annotations

import codecs
from collections.abc import Callable, Sequence
import queue
import re
import subprocess
import threading
import time

from openprogram.host._platform.process_ownership import ProcessTreeOwner
from openprogram.host._platform.terminal import InteractivePty

#: What the console's host asks of the terminal it writes to, before and after
#: the program's own output: its window, focus reports and win32 key events.
_HOST_REQUESTS = re.compile(rb"\x1b\[(?:1t|\?(?:1004|9001)[hl])")
#: The console writes out what a program printed at its end within this time.
_LAST_OUTPUT_SECONDS = 0.3


class TerminalProcess:
    """One program with a terminal and no window; a Job Object holds everything it starts.

    A thread of the caller's reads the output with :meth:`read` until that
    returns ``b""``; a program that writes faster waits. With
    ``ends_with_program`` the output ends when the program does. Programs it
    left running keep the console, unseen, for as long as they run, because
    Windows ends them with it. Otherwise the output ends with :meth:`close`.
    """

    stdin = None
    stdout = None

    def __init__(self, argv: Sequence[str], env: dict[str, str] | None = None, *, cwd: str | None = None,
                 cols: int = 120, rows: int = 30, tree: ProcessTreeOwner, ends_with_program: bool = True) -> None:
        self.args = list(argv)
        self.returncode: int | None = None
        self._tree = tree
        self._pty = InteractivePty(self.args, env, cols=cols, rows=rows, cwd=cwd, tree=tree, reader_thread=False)
        self.pid = self._pty.pid
        self._closing = threading.Lock()
        self._closed = False
        self._output: queue.Queue = queue.Queue(maxsize=64)
        self._output_ended = False
        self._input: queue.Queue = queue.Queue()
        self._decoder = codecs.getincrementaldecoder("utf-8")("replace")
        #: Characters :meth:`write` was given and the console has not taken yet.
        self.waiting = 0
        self._waiting_lock = threading.Lock()
        threading.Thread(target=self._feed, name="terminal-input", daemon=True).start()
        threading.Thread(target=self._pump, name="terminal-output", daemon=True).start()
        if ends_with_program:
            threading.Thread(target=self._end_with_program, name="terminal-end", daemon=True).start()

    @property
    def _handle(self) -> int:
        return self._pty.handle

    def poll(self) -> int | None:
        try:
            return self.wait(0)
        except subprocess.TimeoutExpired:
            return None

    def wait(self, timeout: float | None = None) -> int:
        if self.returncode is None:
            self.returncode = self._pty.wait(timeout)
        return self.returncode

    def read(self) -> bytes:
        """The next output, waiting for it; ``b""`` once it has ended."""
        chunk = self._output.get()
        if not chunk:
            self._output.put(b"")  # the end stays the end
        return chunk

    def _pump(self) -> None:
        while chunk := self._pty.read():
            chunk = _HOST_REQUESTS.sub(b"", chunk)
            if chunk and not self._output_ended:
                self._output.put(chunk)
        self._end_output()

    def _end_output(self) -> None:
        if not self._output_ended:
            self._output_ended = True
            self._output.put(b"")

    def _left_running(self) -> bool:
        try:
            return not self._closed and self._tree.console_members(self, output_open=False)[0] > 0
        except (OSError, RuntimeError):  # the tree was ended
            return False

    def _end_with_program(self) -> None:
        self.wait()
        if self._left_running():
            time.sleep(_LAST_OUTPUT_SECONDS)
            self._end_output()
            while self._left_running():
                time.sleep(1)
        self._tree.release()
        self.close()

    def write(self, data: bytes | str, done: Callable[[], None] | None = None) -> None:
        """Hand input to the thread that writes it, because a write waits while the console has no room.

        ``done`` is called there once the console has taken it, or dropped
        it because the terminal is closed. A line ends
        with the Enter key, a carriage return: a pseudo console takes a line
        feed for another key, so each becomes one, as a POSIX terminal takes both.
        """
        text = data if isinstance(data, str) else self._decoder.decode(data)
        text = text.replace("\r\n", "\r").replace("\n", "\r")
        with self._waiting_lock:
            self.waiting += len(text)
        self._input.put((text, done))

    def _feed(self) -> None:
        while (item := self._input.get()) is not None:
            text, done = item
            if not self._closed:
                self._pty.write(text, raw=True)
            with self._waiting_lock:
                self.waiting -= len(text)
            if done is not None:
                done()

    def resize(self, cols: int, rows: int) -> None:
        self._pty.resize(cols, rows)

    def kill(self) -> None:
        """End the program and everything it started."""
        self._tree.terminate()

    terminate = kill

    def close(self) -> None:
        """End the program if it still runs, and the console, which writes out its last output first."""
        with self._closing:
            if not self._closed:
                self._closed = True
                self._input.put(None)
                self._pty.close()


__all__ = ["TerminalProcess"]
