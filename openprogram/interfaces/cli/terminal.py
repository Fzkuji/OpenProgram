"""How commands write on a terminal: marks, colour, columns and the live line.

One mark per state, the same in every command and in the sidebar. A terminal
that cannot show a mark gets its ASCII form, ``NO_COLOR`` and a pipe get no
colour, a screen reader gets words and no line that changes in place. Only the
standard library is imported, so every command can afford it.
"""
from __future__ import annotations

import os
import shutil
import sys
import threading
import time
import unicodedata
from contextlib import contextmanager
from typing import Any, Iterable

from openprogram.host._platform.language import tr
from openprogram.state.files.text_encoding import decoded

MARKS = {
    "needs_input": ("!", "33"), "failed": ("✕", "31"), "working": ("◐", "32"),
    "unread": ("●", "34"), "idle": ("·", "2"), "done": ("✓", "32"),
}
ASCII_MARKS = {"needs_input": "!", "failed": "x", "working": "*", "unread": "o", "idle": "-", "done": "+"}
#: The same states for a screen reader.
WORDS = {"needs_input": "Needs you", "failed": "Failed", "working": "Running", "unread": "Unread", "idle": "Idle", "done": "Done"}
_WORDS_ZH = {"needs_input": "等待你处理", "failed": "失败", "working": "正在运行", "unread": "未读", "idle": "空闲", "done": "完成"}
_SPIN, _ASCII_SPIN = "◐◓◑◒", "|/-\\"
#: Seconds between two frames of a live line.
TICK = 0.25

_screen_reader = False


def set_screen_reader(on: bool) -> None:
    """``--screen-reader``: words for marks, and nothing rewritten in place."""
    global _screen_reader
    _screen_reader = bool(on)


# -- Text in terminal cells ---------------------------------------------------

def cells(text: str) -> int:
    """How many terminal columns ``text`` takes."""
    return sum(0 if unicodedata.combining(ch) else 2 if unicodedata.east_asian_width(ch) in "WF" else 1 for ch in text)


def clip(text: str, width: int, ellipsis: str = "…") -> str:
    """``text`` as one line of at most ``width`` cells, its cut end marked."""
    text = "".join(ch for ch in text if ch.isprintable())
    if cells(text) <= width:
        return text
    if width <= 0:
        return ""
    out, used = "", 0
    for ch in text:
        step = cells(ch)
        if used + step > width - 1:
            break
        out, used = out + ch, used + step
    return out + ellipsis


def fit(text: str, width: int, *, right: bool = False, ellipsis: str = "…") -> str:
    """``text`` in exactly ``width`` terminal cells."""
    text = clip(text, width, ellipsis)
    gap = " " * max(0, width - cells(text))
    return gap + text if right else text + gap


def ago(then: float, now: float) -> str:
    """``now``, ``4m``, ``2h``, ``3d``, ``5w``."""
    seconds = max(0.0, now - then)
    for size, unit in ((604800, "w"), (86400, "d"), (3600, "h"), (60, "m")):
        if seconds >= size:
            return f"{int(seconds // size)}{unit}"
    return tr("now", "刚刚")


def clock(seconds: float) -> str:
    """``4s``, ``1m 12s``, ``2h 05m``."""
    total = max(0, int(seconds))
    if total < 60:
        return f"{total}s"
    if total < 3600:
        return f"{total // 60}m {total % 60:02d}s"
    return f"{total // 3600}h {total % 3600 // 60:02d}m"


def table(headers: list[str], rows: list[list[str]]) -> str:
    """An aligned table with a rule under its headers, measured in cells."""
    if not rows:
        return ""
    texts = [[str(cell) for cell in row][:len(headers)] for row in rows]
    texts = [row + [""] * (len(headers) - len(row)) for row in texts]
    widths = [max(cells(line[i]) for line in [headers, *texts]) for i in range(len(headers))]

    def line(row: list[str]) -> str:
        # The last column is not padded, so a long one never wraps for its spaces.
        return "  ".join(text + " " * (width - cells(text)) for text, width in zip(row, widths)).rstrip()

    return "\n".join([line(headers), line(["-" * width for width in widths]), *map(line, texts)])


# -- What a stream can show -----------------------------------------------------

def is_tty(stream: Any) -> bool:
    """Whether a person can read or type at ``stream``; the null device is no terminal."""
    from openprogram.host._platform.terminal import is_terminal

    return is_terminal(stream)


# -- What comes in on a pipe ----------------------------------------------------

def read_all(stream: Any) -> str:
    """The whole of ``stream``, decoded by :func:`decoded`.

    ``sys.stdin`` alone would decode a pipe in the Windows ANSI code page.
    """
    data = getattr(stream, "buffer", stream).read()
    return decoded(data) if isinstance(data, bytes) else data or ""


def read_secret(prompt: str) -> str:
    """One secret: typed without an echo, or the next line of a pipe.

    ``getpass`` on Windows reads the console whatever standard input is, so
    without a console it would wait for ever; there a line is read from
    standard input instead. ``EOFError`` when nothing comes.
    """
    import getpass

    if sys.platform != "win32" or is_tty(sys.stdin):
        return getpass.getpass(prompt)
    print(prompt, end="", file=sys.stderr, flush=True)
    line = _piped_line(sys.stdin) if sys.stdin is not None else ""
    print(file=sys.stderr)
    if not line:
        raise EOFError("standard input ended before the secret")
    return line.rstrip("\r\n")


def _piped_line(stream: Any) -> str:
    """The next line of ``stream``, decoded by :func:`decoded`; a UTF-8 mark is no part of it.

    The text layer keeps what it has read ahead, so its encoding is set before
    the first line is read and every later line comes through it too.
    """
    try:
        stream.reconfigure(encoding="utf-8-sig", errors="surrogateescape")
    except (AttributeError, OSError, ValueError):
        pass  # Not a text layer over bytes, or it holds lines read ahead.
    line = stream.readline()
    try:
        return decoded(line.encode("utf-8", "surrogateescape"))
    except UnicodeEncodeError:
        return line


def enable_ansi(stream: Any) -> bool:
    """Whether ``stream`` takes escape sequences. A Windows console does only
    once asked to, and one before Windows 10 never does."""
    if not is_tty(stream) or os.environ.get("TERM") == "dumb":
        return False
    if sys.platform != "win32":
        return True
    import ctypes

    kernel = ctypes.windll.kernel32
    handle, mode = kernel.GetStdHandle(-12 if stream is sys.stderr else -11), ctypes.c_uint32()
    if not kernel.GetConsoleMode(handle, ctypes.byref(mode)):
        # Git Bash and other pty windows have no console mode and read them anyway.
        return bool(os.environ.get("TERM"))
    return bool(mode.value & 4 or kernel.SetConsoleMode(handle, mode.value | 4))


def can_animate(stream: Any) -> bool:
    """Whether a line may change in place on ``stream``: a person's terminal,
    not a screen reader, a dumb terminal or a build log."""
    return not _screen_reader and not os.environ.get("CI") and enable_ansi(stream)


class Style:
    """Marks, colour and width of one stream."""

    def __init__(self, width: int, *, color: bool, unicode: bool, now: float | None = None,
                 words: bool = False) -> None:
        self.width, self.color, self.unicode = max(24, width), color, unicode
        self.now = time.time() if now is None else now
        self.words = words

    @property
    def ellipsis(self) -> str:
        return "…" if self.unicode else "."

    def paint(self, text: str, code: str) -> str:
        return f"\x1b[{code}m{text}\x1b[0m" if self.color and code and text else text

    def dim(self, text: str) -> str:
        return self.paint(text, "2")

    def bold(self, text: str) -> str:
        return self.paint(text, "1")

    def mark(self, state: str) -> str:
        glyph, code = MARKS[state]
        if self.words:
            return f"{tr(WORDS[state], _WORDS_ZH[state])}:"
        return self.paint(glyph if self.unicode else ASCII_MARKS[state], code)

    def spin(self, frame: int) -> str:
        glyphs = _SPIN if self.unicode else _ASCII_SPIN
        return self.paint(glyphs[frame % len(glyphs)], MARKS["working"][1])

    def fit(self, text: str, width: int, *, right: bool = False) -> str:
        return fit(text, width, right=right, ellipsis=self.ellipsis)

    def plain(self, text: str) -> str:
        """``text`` with the separators this module writes, as the stream can show them."""
        return text if self.unicode else text.replace("·", "-").replace("→", "->").replace("…", "...").replace("−", "-")

    def hint(self, command: str) -> str:
        """The line under a message that says what to run next."""
        return f"  {self.dim('→' if self.unicode else '->')} {self.bold(command)}"


def style(stream: Any = None) -> Style:
    """What ``stream`` (stdout by default) can show."""
    stream = sys.stdout if stream is None else stream
    try:
        "◐◓✕✓●·…→−".encode(getattr(stream, "encoding", None) or "ascii")
        unicode = True
    except (UnicodeEncodeError, LookupError):
        unicode = False
    tty = is_tty(stream)
    color = enable_ansi(stream) and not os.environ.get("NO_COLOR") and not _screen_reader
    width = shutil.get_terminal_size((100, 30)).columns if tty or os.environ.get("COLUMNS") else 100
    return Style(width, color=color, unicode=unicode, words=_screen_reader)


def say(state: str, text: str, *, hint: str | Iterable[str] = (), detail: str = "", stream: Any = None) -> None:
    """A message: its mark and first line, what else to know, and what to run."""
    stream = sys.stdout if stream is None else stream
    pen = style(stream)
    lines = [f"{pen.mark(state)} {pen.plain(text)}"]
    if detail:
        lines += ["  " + pen.dim(pen.plain(line)) for line in detail.splitlines()]
    lines += [pen.hint(command) for command in ([hint] if isinstance(hint, str) else hint) if command]
    print("\n".join(lines), file=stream, flush=True)


# -- The live line --------------------------------------------------------------

class Live:
    """One line at the bottom that changes in place, with lines kept above it.

    ``show`` sets what it says; its clock runs by itself from a thread. ``keep``
    prints a line that stays. Where a line cannot change in place ``show``
    prints nothing, and only kept lines appear.
    """

    def __init__(self, stream: Any = None, *, animate: bool | None = None) -> None:
        self.stream = sys.stderr if stream is None else stream
        self.animate = can_animate(self.stream) if animate is None else animate
        self.pen = style(self.stream)
        self.text = self.detail = ""
        self.since: float | None = None
        self._drawn = False
        self._frame = 0
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def __enter__(self) -> Live:
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()

    def _write(self, text: str) -> None:
        try:
            self.stream.write(text)
            self.stream.flush()
        except (OSError, ValueError, UnicodeEncodeError):
            # The terminal went away; what the command does goes on.
            self.animate = False

    def _line(self) -> str:
        pen = self.pen
        width = shutil.get_terminal_size((100, 30)).columns - 1
        timer = "" if self.since is None else clock(time.monotonic() - self.since)
        tail = "".join(f"   {part}" for part in (timer, pen.plain(self.detail)) if part)
        text = clip(pen.plain(self.text), max(8, width - 2 - cells(tail)), pen.ellipsis)
        tail = clip(tail, max(0, width - 2 - cells(text)), pen.ellipsis)
        return f"{pen.spin(self._frame)} {text}{pen.dim(tail)}"

    def _draw(self) -> None:
        if self.animate and self.text:
            self._write(f"\r{self._line()}\x1b[K")
            self._drawn = True

    def _erase(self) -> None:
        if self._drawn:
            self._write("\r\x1b[K")
            self._drawn = False

    def _run(self) -> None:
        while not self._stop.wait(TICK):
            with self._lock:
                self._frame += 1
                if self.text:
                    self._draw()

    def show(self, text: str, detail: str = "", *, since: float | None = None, timed: bool = True) -> None:
        """Say what goes on now. The clock starts again when ``text`` changes."""
        if not self.animate:
            return
        with self._lock:
            if text != self.text or since is not None:
                self.since = (time.monotonic() if since is None else since) if timed else None
            self.text, self.detail = text, detail
            if self._thread is None:
                self._write("\x1b[?25l")
                self._thread = threading.Thread(target=self._run, daemon=True, name="openprogram-live-line")
                self._thread.start()
            self._draw()

    def keep(self, line: str) -> None:
        """Print ``line`` above the live line, where it stays."""
        with self._lock:
            self._erase()
            self._write(line + "\n")
            self._draw()

    def hide(self) -> None:
        """Take the live line away until the next ``show``."""
        with self._lock:
            self._erase()
            self.text = ""

    @contextmanager
    def aside(self):
        """The line out of the way while something else writes on the terminal."""
        with self._lock:
            self._erase()
            yield
            self._draw()

    def close(self) -> None:
        """Take the line away for good and give the cursor back."""
        self._stop.set()
        thread, self._thread = self._thread, None
        with self._lock:
            self.hide()
            if thread is not None:
                self._write("\x1b[?25h")
        if thread is not None:
            thread.join(1)


class Steps:
    """A list of steps, all shown from the start, each ticked in its place.

    Where lines cannot change in place, one line per step is printed as it ends.
    """

    def __init__(self, names: list[str], stream: Any = None, *, animate: bool | None = None) -> None:
        self.stream = sys.stdout if stream is None else stream
        self.animate = can_animate(self.stream) if animate is None else animate
        self.names = list(names)
        self.state: dict[str, tuple[str, float, str]] = {}
        self.current = ""
        self.started = time.monotonic()
        self._drawn = self._frame = 0
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def __enter__(self) -> Steps:
        if self.animate:
            self.stream.write("\x1b[?25l")
            self._draw()
            self._thread = threading.Thread(target=self._run, daemon=True, name="openprogram-steps")
            self._thread.start()
        return self

    def __exit__(self, *_: Any) -> None:
        self._stop.set()
        thread, self._thread = self._thread, None
        if thread is not None:
            with self._lock:
                self._draw()
                self.stream.write("\x1b[?25h")
                self.stream.flush()
            thread.join(1)

    def _run(self) -> None:
        while not self._stop.wait(TICK):
            with self._lock:
                self._frame += 1
                self._draw()

    def _row(self, pen: Style, name: str) -> str:
        state, seconds, detail = self.state.get(name, ("idle", 0.0, ""))
        if name == self.current:
            seconds = time.monotonic() - seconds
        width = max([24, *(cells(n) for n in self.names)])
        tail = "" if state == "idle" else clock(seconds)
        if detail:
            tail += f"   {detail}"
        tail = clip(pen.plain(tail), max(0, shutil.get_terminal_size((100, 30)).columns - width - 4), pen.ellipsis)
        mark = pen.spin(self._frame) if state == "working" and self.animate else pen.mark(state)
        shown = fit(name, width)
        shown = pen.dim(shown) if state == "idle" else pen.bold(shown) if state in ("working", "failed") else shown
        return f"{mark} {shown} {pen.dim(tail) if state != 'failed' else tail}".rstrip()

    def _draw(self) -> None:
        pen = style(self.stream)
        lines = [self._row(pen, name) for name in self.names]
        up = f"\x1b[{self._drawn}A" if self._drawn else ""
        try:
            self.stream.write(up + "".join(f"\r{line}\x1b[K\n" for line in lines) + "\x1b[J")
            self.stream.flush()
        except (OSError, ValueError):
            self.animate = False
        self._drawn = len(lines)

    def start(self, name: str, detail: str = "") -> None:
        """``name`` runs now; the step before it, if still running, ended well."""
        with self._lock:
            if name == self.current:
                self.state[name] = ("working", self.state[name][1], detail)
                return
            self._settle()
            if name not in self.names:
                self.names.append(name)
            self.current = name
            self.state[name] = ("working", time.monotonic(), detail)

    def finish(self, ok: bool, detail: str = "") -> None:
        """The whole work ended: so did the running step. After a success the
        steps it did not need leave the list."""
        with self._lock:
            if self.current:
                self.end(self.current, ok, detail)
            if ok:
                self.names = [name for name in self.names if name in self.state]

    def _settle(self) -> None:
        if self.current:
            self.end(self.current, True)

    def end(self, name: str, ok: bool, detail: str = "", seconds: float | None = None) -> None:
        """``name`` ended, in ``seconds`` (since its ``start`` by default)."""
        with self._lock:
            if name not in self.names:
                self.names.append(name)
            if seconds is None:
                seconds = time.monotonic() - self.state[name][1] if name == self.current else 0.0
            if name == self.current:
                self.current = ""
            self.state[name] = ("done" if ok else "failed", seconds, detail)
            if not self.animate:
                print(self._row(style(self.stream), name), file=self.stream, flush=True)


__all__ = [
    "ASCII_MARKS", "MARKS", "WORDS", "Live", "Steps", "Style", "ago", "can_animate", "cells", "clip", "clock",
    "enable_ansi", "fit", "is_tty", "say", "set_screen_reader", "style", "table",
]
