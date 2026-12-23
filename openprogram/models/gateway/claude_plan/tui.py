"""Claude Code's interactive mode for a Claude plan run.

After yetone/magpie ``internal/claudetui`` (``tui.go``, ``whole.go``,
``transcript.go``, ``tap.go``, ``command.go``) and ``internal/tuidrive``
(``screen.go``, ``term.go``, ``term_unix.go``, ``dialog.go``) (MIT License,
Copyright (c) yetone). Run as a script by path, standard library only, but
for the Windows pseudo console (``host._platform.terminal.InteractivePty``)::

    python claude_plan_tui.py <claude> <claude -p's arguments>

The bridge (``claude_plan.py``) talks to it as it talks to ``claude -p
--input-format stream-json --output-format stream-json``, and it runs the
real interactive Claude Code in a pseudo-terminal of its own. A user message
is pasted into Claude Code's prompt and sent with Enter, as a person does;
what Claude Code answers is read from the session's transcript, which Claude
Code writes as it goes, and told back as stream-json: a reply as Anthropic
streams it where Claude Code loads the tap (``claude_plan_tap.js``), one
whole message at a time where it doesn't.

Anthropic counts a request by its entrypoint: the interactive mode's
``cli``, where -p's is ``sdk-cli``, which costs about twice as much of the
plan's allowance (magpie's reason). Nothing here sets the entrypoint.

An image of a message is written to a file and its path pasted; Claude Code
takes it as the image (``[Image #n]`` in its prompt) and records the path it
took in a row after the message (``[Image: source: <path>]``). A message is
checked whole against what the transcript recorded, those paths left out of
its words, and one Claude Code didn't take ends the turn as
:data:`UNPASTABLE`, for the bridge to ask it again as ``claude -p``.
"""
from __future__ import annotations

import base64
import glob
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import uuid

COLS, ROWS = 200, 50
#: How long Claude Code may take to show its prompt (magpie ``ReadyWait``).
READY_WAIT = 45.0
PASTE_WAIT = 10.0
SENT_WAIT = 3.0
WHOLE_WAIT = 2.0
TRUST_SETTLE = 0.3
END_SETTLE = 1.0
REDRAW_WAIT = 1.5
ONBOARD_TRIES = 3
DIALOG_FOOT = 160
DIALOG_BODY = 1500
TAP_WAIT = 1.0
TAP_POLL = 0.01
IMAGES_LEFT = 3600.0

#: The env names the bridge tells the helper by (magpie ``TrustEnv``, ``BypassEnv``, ``GuardEnv``).
TRUST_ENV = "OPENPROGRAM_CLAUDE_TUI_TRUST"
BYPASS_ENV = "OPENPROGRAM_CLAUDE_TUI_BYPASS"
GUARD_ENV = "OPENPROGRAM_CLAUDE_GUARD"
TAP_ENV = "OPENPROGRAM_CLAUDE_TAP"
IMAGES_PREFIX = "openprogram-claude-images-"
TAP_PREFIX = "openprogram-claude-tap-"
#: The control request that asks for the screen as it stands (magpie ``ScreenRequest``).
SCREEN_REQUEST = "openprogram_screen"
#: Begins a turn's error when its message can't be pasted (magpie ``Unpastable``).
UNPASTABLE = "this message can't be pasted into Claude Code's interactive mode: "
IMAGE_NOT_TAKEN = "Claude Code did not take an image pasted as its path"
UNTRUSTED = "Claude Code asks whether to trust the folder"
ENDED_EARLY = "Claude Code ended before it showed its prompt"
#: The bridge's mark of the user's words after a tool's result (claude_plan.py).
USER_MARK = "[user message]\n"

ANSI = re.compile(r"\x1b\[[0-9;?<>=]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[P^_][^\x1b]*\x1b\\|\x1b.")


# The screen (tuidrive/screen.go)

def _wide(ch: str) -> bool:
    return unicodedata.east_asian_width(ch) in ("W", "F")


class Grid:
    """The screen as a terminal shows it: what is drawn put in its cells,
    where the cursor is moved to, so a screen drawn again only where it
    changed is read as it is (magpie ``Grid``)."""

    def __init__(self, cols: int = COLS, rows: int = ROWS) -> None:
        self.cols, self.rows = cols, rows
        self.cells = [[" "] * cols for _ in range(rows)]
        self.row = self.col = 0
        self.pending = b""

    def text(self) -> str:
        return "\n".join("".join(c for c in r if c).rstrip(" ") for r in self.cells)

    def _clamp(self) -> None:
        self.row = min(max(self.row, 0), self.rows - 1)
        self.col = min(max(self.col, 0), self.cols)

    def _line_feed(self) -> None:
        if self.row < self.rows - 1:
            self.row += 1
            return
        self.cells.pop(0)
        self.cells.append([" "] * self.cols)

    def _put(self, ch: str) -> None:
        w = 2 if _wide(ch) else 1
        if self.col + w > self.cols:
            self.col = 0
            self._line_feed()
        self.cells[self.row][self.col] = ch
        if w == 2 and self.col + 1 < self.cols:
            self.cells[self.row][self.col + 1] = ""
        self.col += w

    def _erase(self, row: int, start: int, end: int) -> None:
        for i in range(max(start, 0), min(end, self.cols)):
            self.cells[row][i] = " "

    def draw(self, data: bytes) -> None:
        if self.pending:
            data, self.pending = self.pending + data, b""
        i = 0
        while i < len(data):
            c = data[i]
            if c == 0x1B:
                n = self._escape(data[i:])
                if n == 0:
                    if len(data) - i < 4096:
                        self.pending = data[i:]
                    return
                i += n
                continue
            if c == 0x0D:
                self.col = 0
            elif c in (0x0A, 0x0B, 0x0C):
                self._line_feed()
            elif c == 0x08:
                self.col = max(self.col - 1, 0)
            elif c == 0x09:
                self.col = min((self.col // 8 + 1) * 8, self.cols - 1)
            elif c < 0x20 or c == 0x7F:
                pass
            else:
                size = 1 if c < 0x80 else 2 if c < 0xE0 else 3 if c < 0xF0 else 4
                if i + size > len(data):
                    self.pending = data[i:]
                    return
                ch = data[i:i + size].decode("utf-8", "replace")
                for one in ch:
                    self._put(one)
                i += size
                continue
            i += 1

    def _escape(self, b: bytes) -> int:
        if len(b) < 2:
            return 0
        kind = b[1:2]
        if kind == b"[":
            i = 2
            while i < len(b) and 0x20 <= b[i] <= 0x3F:
                i += 1
            params = b[2:i].decode("latin-1")
            while i < len(b) and 0x20 <= b[i] <= 0x2F:
                i += 1
            if i >= len(b):
                return 0
            self._csi(params, chr(b[i]))
            return i + 1
        if kind in (b"]", b"P", b"^", b"_"):
            for i in range(2, len(b)):
                if b[i] == 0x07 and kind == b"]":
                    return i + 1
                if b[i] == 0x1B and i + 1 < len(b) and b[i + 1:i + 2] == b"\\":
                    return i + 2
            return 0
        if kind in (b"(", b")", b"*", b"+", b"#", b"%"):
            return 0 if len(b) < 3 else 3
        if kind == b"D":
            self._line_feed()
        elif kind == b"E":
            self.col = 0
            self._line_feed()
        elif kind == b"M":
            self.row = max(self.row - 1, 0)
        return 2

    def _csi(self, params: str, final: str) -> None:
        if params[:1] in ("?", ">", "<", "="):
            return
        ps = []
        for p in params.split(";"):
            try:
                ps.append(int(p))
            except ValueError:
                ps.append(0)

        def arg(i: int, default: int) -> int:
            return ps[i] if i < len(ps) and ps[i] > 0 else default
        if final == "A":
            self.row -= arg(0, 1)
        elif final in ("B", "e"):
            self.row += arg(0, 1)
        elif final in ("C", "a"):
            self.col += arg(0, 1)
        elif final == "D":
            self.col -= arg(0, 1)
        elif final == "E":
            self.row, self.col = self.row + arg(0, 1), 0
        elif final == "F":
            self.row, self.col = self.row - arg(0, 1), 0
        elif final in ("G", "`"):
            self.col = arg(0, 1) - 1
        elif final == "d":
            self.row = arg(0, 1) - 1
        elif final in ("H", "f"):
            self.row, self.col = arg(0, 1) - 1, arg(1, 1) - 1
        elif final == "K":
            if 0 <= self.row < self.rows:
                how = arg(0, 0)
                if how == 0:
                    self._erase(self.row, self.col, self.cols)
                elif how == 1:
                    self._erase(self.row, 0, self.col + 1)
                elif how == 2:
                    self._erase(self.row, 0, self.cols)
        elif final == "J":
            how = arg(0, 0)
            self._clamp()
            if how == 0:
                self._erase(self.row, self.col, self.cols)
                for r in range(self.row + 1, self.rows):
                    self._erase(r, 0, self.cols)
            elif how == 1:
                for r in range(self.row):
                    self._erase(r, 0, self.cols)
                self._erase(self.row, 0, self.col + 1)
            elif how in (2, 3):
                for r in range(self.rows):
                    self._erase(r, 0, self.cols)
        elif final == "X":
            self._erase(self.row, self.col, self.col + arg(0, 1))
        self._clamp()


def _decoration(ch: str) -> bool:
    o = ord(ch)
    return 0x2500 <= o <= 0x259F or 0x23BA <= o <= 0x23BD


def screen_words(s: str) -> str:
    """``s``'s words one space apart, without the lines boxes are drawn with (magpie ``words``)."""
    return " ".join("".join(" " if _decoration(c) else c for c in s).split())


# The terminal (tuidrive/term.go, term_unix.go)

class Term:
    """Claude Code's terminal: the program in it, what it drew, and the way
    to type to it."""

    def __init__(self) -> None:
        self.cond = threading.Condition()
        self.screen = bytearray()
        self.grid = Grid()
        self.cleared = time.monotonic()
        self.version = 0
        self.nread = 0
        self.exited = threading.Event()
        self.exit_code: int | None = None
        self.master = -1
        self.proc: subprocess.Popen | None = None
        self.pty = None  # Windows: the pseudo console, in place of master and proc

    def start(self, argv: list[str], env: dict[str, str]) -> None:
        if sys.platform == "win32":
            self._start_windows(argv, env)
            return
        import fcntl
        import pty
        import struct
        import termios
        master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", ROWS, COLS, 0, 0))
        try:
            self.proc = subprocess.Popen(argv, stdin=slave, stdout=slave, stderr=slave, env=env,
                                         start_new_session=True, close_fds=True)
        finally:
            os.close(slave)
        self.master = master
        threading.Thread(target=self._read, name="claude-tui-read", daemon=True).start()

    def _start_windows(self, argv: list[str], env: dict[str, str]) -> None:
        from openprogram.host._platform.process_ownership import end_descendants_with_this_process
        from openprogram.host._platform.terminal import InteractivePty, cmd_script_arguments
        try:
            if argv[0].lower().endswith((".cmd", ".bat")):
                argv = cmd_script_arguments(argv[0], argv[1:], env)
            # the bridge ends this helper outright: what Claude Code started ends with it
            end_descendants_with_this_process()
            self.pty = InteractivePty(argv, env=env, cols=COLS, rows=ROWS)
        except OSError:
            raise
        except Exception as exc:  # noqa: BLE001 - an argument no batch file takes
            raise OSError(str(exc)) from exc
        threading.Thread(target=self._read_windows, name="claude-tui-read", daemon=True).start()

    def _drawn(self, data: bytes) -> None:
        self.nread += len(data)
        # where the cursor is, and what terminal it is
        if b"\x1b[6n" in data:
            self.write("\x1b[1;1R")
        if b"\x1b[c" in data or b"\x1b[0c" in data:
            self.write("\x1b[?62;c")
        self.feed(data)

    def _read_windows(self) -> None:
        # a pseudo console's output has no end of its own: it is read until
        # Claude Code has ended and nothing is left
        while True:
            alive = self.pty.alive
            text = self.pty.read_nonblocking(0.2)
            if text:
                self._drawn(text.encode("utf-8", "replace"))
            elif not alive:
                break
        self.exit_code = self.pty.wait(timeout=5)
        with self.cond:
            self.exited.set()
            self.cond.notify_all()

    def _read(self) -> None:
        while True:
            try:
                data = os.read(self.master, 64 << 10)
            except OSError:
                break
            if not data:
                break
            self._drawn(data)
        if self.proc is not None:
            try:
                self.exit_code = self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.exit_code = None
        with self.cond:
            self.exited.set()
            self.cond.notify_all()

    def feed(self, data: bytes) -> None:
        with self.cond:
            self.screen += data
            if len(self.screen) > 256 << 10:
                del self.screen[:len(self.screen) - (128 << 10)]
            self.grid.draw(data)
            self.version += 1
            self.cond.notify_all()

    def write(self, text: str) -> None:
        if self.pty is not None:
            self.pty.write(text, raw=True)
            return
        data = text.encode("utf-8")
        while data:
            n = os.write(self.master, data)
            data = data[n:]

    def wait(self, timeout: float, version: int | None = None) -> None:
        """Wait for something drawn since ``version`` (now's), the end, or ``timeout``."""
        with self.cond:
            seen = self.version if version is None else version
            self.cond.wait_for(lambda: self.version != seen or self.exited.is_set(), timeout)

    def plain(self) -> str:
        with self.cond:
            raw = bytes(self.screen)
        return ANSI.sub(" ", raw.decode("utf-8", "replace"))

    def clear_screen(self) -> None:
        with self.cond:
            self.screen.clear()
            self.cleared = time.monotonic()

    def seen(self) -> str:
        p = self.plain()
        if p.strip():
            return p
        with self.cond:
            if time.monotonic() - self.cleared < REDRAW_WAIT:
                return p
            return self.grid.text()

    def now(self) -> str:
        with self.cond:
            return self.grid.text()

    def last_screen(self) -> str:
        plain, now = self.plain(), self.now()
        p = screen_words(plain) or screen_words(now) or " ".join(plain.split()) or " ".join(now.split())
        if not p:
            return f"nothing on its screen ({self.nread} bytes read)"
        return p[-600:]

    def rows(self) -> list[str]:
        return [w for w in (screen_words(r) for r in self.now().split("\n")) if w]

    def screen_rows(self) -> list[str]:
        rows = self.now().split("\n")
        while rows and not rows[-1].strip():
            rows.pop()
        return rows

    def stop(self) -> None:
        if self.pty is not None:
            if self.pty.alive:
                self.pty.kill()
            self.pty.close()
            return
        proc = self.proc
        if proc is None or proc.poll() is not None:
            return
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except OSError:
            pass
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass


# Dialogs (tuidrive/dialog.go)

def _tail_after(words: str, end: int) -> int:
    return len(words[end:])


def options_dialog(words: str, ask: str, *rows: re.Pattern) -> bool:
    """``words`` end on a question: each option row with only the footer under it, its ask in reach."""
    start, end = len(words), -1
    for row in rows:
        found = list(row.finditer(words))
        if not found:
            return False
        start, end = min(start, found[-1].start()), max(end, found[-1].end())
    if _tail_after(words, end) > DIALOG_FOOT:
        return False
    h = words.rfind(ask)
    return h >= 0 and (h >= start or _tail_after(words[:start], h) <= DIALOG_BODY)


def heading_dialog(words: str, ask: str) -> bool:
    h = words.rfind(ask)
    return h >= 0 and _tail_after(words, h + len(ask)) <= DIALOG_BODY


def last_match_near(pattern: re.Pattern, words: str, n: int) -> bool:
    found = list(pattern.finditer(words))
    return bool(found) and _tail_after(words, found[-1].end()) <= n


def last_at(pattern: re.Pattern, text: str) -> int:
    found = list(pattern.finditer(text))
    return found[-1].start() if found else -1


TRUST_NO = re.compile(r"❯\s*No,\s*exit")
TRUST_YES = re.compile(r"❯\s*Yes,\s*I trust")
BYPASS_YES = re.compile(r"❯\s*Yes,\s*I accept")
NO_ROW = re.compile(r"No,\s*exit")
TRUST_ROW = re.compile(r"Yes,\s*I trust")
BYPASS_ROW = re.compile(r"Yes,\s*I accept")
TRUST_ASK, BYPASS_ASK, CHROME_ASK, THEME_ASK = ("trust this folder", "Bypass Permissions mode",
                                                "keep browser tools off", "Choose the text style")
RESUME_ROW = re.compile(r"(?:1\.|❯)\s*Resume\b")
NEW_CONV_ROW = re.compile(r"Start a new conversation")
SUMMARY_ROW = re.compile(r"Resume from summary")
FULL_SESSION_ROW = re.compile(r"Resume full session as-is")
RESUME_ASK, OLDER_RESUME_ASK, SUMMARY_RESUME_ASK = ("Resume this conversation?",
                                                    "We recommend resuming from a summary.",
                                                    "Resuming from a summary uses less.")
SIGN_IN = re.compile(r"Select login method|Log in with your Claude account|claude\.ai/oauth/authorize")
FIRST_RUN = re.compile(r"Security notes:.*Press Enter to continue")
TERMINAL_SETUP = re.compile(r"terminal setup\?.*Esc to skip")
PROMPT_RULE = re.compile(r"^\s*─{20,}\s*$")
IMAGE_SHOWN = re.compile(r"\[Image #(\d+)\]")
TEXT_SHOWN = re.compile(r"\[Pasted text #(\d+)")
TEXT_LAST = re.compile(r"\[Pasted text #(\d+) \+\d+ lines\]")
IMAGE_END = re.compile(r"(?i)\.(?:png|jpe?g|gif|webp)[\"']?(?:[ \t\n]|$)")
IMAGE_SOURCE = "[Image: source: "


def resume_dialog(words: str) -> bool:
    return (options_dialog(words, RESUME_ASK, RESUME_ROW, NEW_CONV_ROW)
            or options_dialog(words, OLDER_RESUME_ASK, SUMMARY_ROW, FULL_SESSION_ROW)
            or options_dialog(words, SUMMARY_RESUME_ASK, SUMMARY_ROW, FULL_SESSION_ROW))


# Pasting (tui.go)

PART_UNITS, PART_BREAKS, PART_BYTES = 780, 2, 1000
TYPED_HEAD, TYPED_TAIL, TYPED_HEAD_PARTS, TYPED_TAIL_PARTS = 64 << 10, 192 << 10, 500, 1500
EXIT_WORDS = ("exit", "quit", ":q", ":q!", ":wq", ":wq!")
IMAGE_TYPES = {"image/png": ".png", "image/jpeg": ".jpg", "image/gif": ".gif", "image/webp": ".webp"}


def _bidi_mark(o: int) -> bool:
    return o in (0x061C, 0x200E, 0x200F) or 0x202A <= o <= 0x202E or 0x2066 <= o <= 0x2069


def paste_clean(text: str) -> str:
    """``text`` without an escape that would end a paste early, nor other
    control characters or bidi marks, its lines ended by ``\\n``."""
    out = []
    for ch in text.replace("\r\n", "\n"):
        o = ord(ch)
        if ch == "\r" or o in (0x2028, 0x2029):
            out.append("\n")
        elif ch in ("\n", "\t"):
            out.append(ch)
        elif o < 0x20 or 0x7F <= o <= 0x9F or _bidi_mark(o):
            continue
        else:
            out.append(ch)
    return "".join(out)


def _no_format(text: str) -> str:
    return "".join(ch for ch in text if unicodedata.category(ch) != "Cf")


def held_bare(text: str) -> bool:
    t = _no_format(paste_clean(text)).strip()
    return bool(t) and t[0] in "/!" or t in EXIT_WORDS


def pasteable(text: str, busy: bool) -> str:
    """``text`` as a paste can carry it, not opening with what Claude Code's
    prompt takes as a command, a shell line, a memory or a background task."""
    text = paste_clean(text)
    t = text.lstrip(" \t\n")
    if t and t[0] in "/!#&":
        text = USER_MARK + t if busy else "\n" + t
    return text


def _utf16(ch: str) -> int:
    return 2 if ord(ch) > 0xFFFF else 1


def parts(text: str) -> list[str]:
    """``text`` cut into the parts Claude Code takes as typed words: each
    within PART_UNITS, PART_BYTES and PART_BREAKS, cut after a line break,
    else after a space, else between characters, and never with a line that
    ends naming an image file (magpie ``parts``)."""
    cuts = {m.start() + 1 for m in IMAGE_END.finditer(text)}
    out: list[str] = []
    start = 0
    while start < len(text):
        units = size = breaks = 0
        line = space = -1
        end = len(text)
        i = start
        while i < len(text):
            if i > start and i in cuts:
                end = i
                break
            ch = text[i]
            add_units = 4 if ch == "\t" else _utf16(ch)
            add_bytes = len(ch.encode("utf-8"))
            if ch == "\n" and breaks == PART_BREAKS:
                end = i
                break
            if units + add_units > PART_UNITS or size + add_bytes > PART_BYTES:
                end = line if line > start else space if space > start else _char_end(text, start, i)
                break
            units += add_units
            size += add_bytes
            i += 1
            if ch == "\n":
                breaks += 1
                line = i
            elif ch in (" ", "\t"):
                space = i
        if end <= start:
            end = start + 1
        out.append(text[start:end])
        start = end
    return out


def _char_end(text: str, start: int, i: int) -> int:
    """Where to cut between ``start`` and ``i`` mid-word, before marks that join
    what follows to what comes before (magpie ``charEnd``)."""
    end = i
    while end > start:
        if unicodedata.category(text[end]) not in ("Mn", "Me", "Cf") and \
                unicodedata.category(text[end - 1]) != "Cf":
            return end
        end -= 1
    return i


def typed_split(ps: list[str]) -> tuple[list[str], str, list[str]]:
    h = n = 0
    while h < len(ps) and h < TYPED_HEAD_PARTS and n + len(ps[h]) <= TYPED_HEAD:
        n += len(ps[h])
        h += 1
    t, n = len(ps), 0
    while t > h and len(ps) - t < TYPED_TAIL_PARTS and n + len(ps[t - 1]) <= TYPED_TAIL:
        t -= 1
        n += len(ps[t])
    if t == h:
        return ps, "", []
    return ps[:h], "".join(ps[h:t]), ps[t:]


def typed_wait(n: int) -> float:
    return PASTE_WAIT + n // (16 << 10)


def shown_wait(n: int) -> float:
    return PASTE_WAIT + n // (64 << 10)


def _last_mark(pattern: re.Pattern, prompt: str) -> int:
    found = list(pattern.finditer(prompt))
    if not found or found[-1].end() != len(prompt):
        return 0
    return int(found[-1].group(1))


# A message checked whole (whole.go)

_MARK = re.compile(r'</?pasted_content id="\w+">|\[Image #\d+\]')


def message_words(s: str) -> str:
    """A message's words one space apart, as Claude Code keeps what is
    pasted: a run of white space, a paste tag or an image mark a space, a
    format character nothing (magpie ``words``)."""
    s = _MARK.sub(" ", s)
    s = "".join(ch for ch in s if unicodedata.category(ch) != "Cf")
    return " ".join(s.split())


def same_words_but(a: str, b: str, taken: list[str]) -> tuple[bool, int]:
    """``a`` and ``b`` have the same words, any of ``taken`` left out of ``a``
    where ``b`` doesn't hold it: a path Claude Code took as the image, as it
    says in a row after the message (magpie ``sameWordsBut``)."""
    x, y = message_words(a), message_words(b)
    if x == y:
        return True, 0
    n = 0
    for path in taken:
        if not path or path in y:
            continue
        for form in (f'"{path}"', f"'{path}'", path):
            if form in x:
                x = message_words(x.replace(form, " ", 1))
                n += 1
                break
        if x == y:
            return True, n
    return x == y, n


def image_sources(message: dict) -> list[str]:
    """The paths a meta row says were taken as images (magpie ``imageSources``)."""
    out = []
    for block in message.get("content") or [] if isinstance(message.get("content"), list) else []:
        text = block.get("text") if isinstance(block, dict) and block.get("type") == "text" else ""
        if text and text.startswith(IMAGE_SOURCE) and text.endswith("]"):
            out.append(text[len(IMAGE_SOURCE):-1])
    return out


def prompt_row(message: dict) -> tuple[str, int]:
    content = message.get("content")
    if isinstance(content, str):
        return content, 0
    words, images = [], 0
    for block in content or []:
        if isinstance(block, dict) and block.get("type") == "text":
            words.append(str(block.get("text") or ""))
        elif isinstance(block, dict) and block.get("type") == "image":
            images += 1
    return "\n".join(words), images


def is_prompt(message: dict) -> bool:
    content = message.get("content")
    if isinstance(content, str):
        return bool(content)
    if not isinstance(content, list) or not content:
        return False
    return not any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content)


def whole_in(sent: str, images: int, said: list[tuple[str, int]], taken: list[str]) -> str:
    """``""`` when a row the transcript recorded since the message was sent has
    its words and images, or none it could read came; else why not."""
    if not said:
        return ""
    got, got_images, whole, unexplained = 0, images, False, False
    for words, row_images in said:
        extra = row_images - images
        if extra > 0 and sum(1 for p in taken if p and p in sent) < extra:
            unexplained = True
            continue
        same, n = same_words_but(sent, words, taken)
        if not same:
            got = max(got, len(message_words(words).replace(" ", "")))
            continue
        if row_images < 0 or row_images - n >= images:
            return ""
        whole, got_images = True, max(0, row_images - n)
    if unexplained:
        return ""
    sent_letters = len(message_words(sent).replace(" ", ""))
    if whole:
        got = sent_letters
    if got_images < images:
        return f"Claude Code recorded {got_images} of the message's {images} images"
    if got < sent_letters:
        return f"Claude Code recorded {got} of the message's {sent_letters} characters"
    return "Claude Code recorded the message otherwise than it was pasted"


# The arguments and environment (tui.go)

def interactive_args(pargs: list[str]) -> list[str]:
    """``claude -p`` arguments made the interactive mode's: the same model,
    tools, MCP servers, settings, effort, system prompt and session, without
    what only -p takes; the bridge's MCP tools (and the web search -p was
    given) allowed without a prompt (magpie ``interactiveArgs``)."""
    out: list[str] = []
    allowed = ["mcp__openprogram"]
    i = 0
    while i < len(pargs):
        a = pargs[i]
        if a in ("-p", "--print", "--verbose", "--include-partial-messages", "--dangerously-skip-permissions",
                 "--no-session-persistence", "--replay-user-messages"):
            i += 1
            continue
        if a in ("--output-format", "--input-format", "--thinking-display", "--json-schema", "--permission-mode"):
            i += 2
            continue
        if a == "--tools" and i + 1 < len(pargs):
            allowed += [t for t in re.split(r"[, ]+", pargs[i + 1]) if t]
        out.append(a)
        i += 1
    return [*out, "--permission-mode", "default", "--allowedTools", ",".join(allowed), "--no-chrome"]


def child_env(extra: dict[str, str]) -> dict[str, str]:
    """The environment for Claude Code: the helper's, without what a Claude
    Code above it marks its own children with, in a terminal it can draw in
    (magpie ``childEnv``)."""
    out = {}
    for k, v in os.environ.items():
        if k in ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_CHILD_SESSION", "CLAUDE_CODE_SESSION_ID",
                 "CLAUDE_CODE_SESSION_ATTENDED", "CLAUDE_CODE_EXECPATH", "CLAUDE_PID", "CLAUDE_EFFORT", "TERM",
                 "COLUMNS", "LINES", GUARD_ENV, TRUST_ENV, BYPASS_ENV) or k.startswith("CLAUDE_CODE_MESSAGING_"):
            continue
        if k in extra:
            continue
        out[k] = v
    out.update(extra)
    out["TERM"] = "xterm-256color"
    return out


def config_dir() -> str:
    return os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(os.path.expanduser("~"), ".claude")


def mcp_listed(args: list[str]) -> str:
    """The file the bridge's MCP helper writes once Claude Code listed its tools, ``""`` for none."""
    for i, a in enumerate(args):
        if a != "--mcp-config" or i + 1 >= len(args):
            continue
        try:
            servers = json.loads(args[i + 1]).get("mcpServers") or {}
        except (ValueError, AttributeError):
            continue
        for server in servers.values():
            margs = server.get("args") or []
            if len(margs) == 4 and os.path.basename(str(margs[0])) == "mcp.py":
                return str(margs[3])
    return ""


# The tap (tap.go)

LIMIT_WINDOWS = (("five_hour", "5h"), ("seven_day", "7d"), ("seven_day_overage_included", "7d_oi"))


def rate_limit_info(headers: dict[str, str]) -> dict | None:
    """A reply's allowance, from its headers, as -p tells it (magpie ``rateLimitInfo``)."""
    def num(name: str):
        value = str(headers.get("anthropic-ratelimit-unified-" + name) or "").strip()
        try:
            return float(value) if value else None
        except ValueError:
            return None
    windows = {}
    for kind, window in LIMIT_WINDOWS:
        used, reset = num(window + "-utilization"), num(window + "-reset")
        if used is not None and reset is not None:
            win = {"utilization": used, "resetsAt": int(round(reset))}
            status = str(headers.get(f"anthropic-ratelimit-unified-{window}-status") or "").strip()
            if status in ("allowed", "allowed_warning", "rejected"):
                win["status"] = status
            windows[kind] = win
    if not windows:
        return None
    info = {"unifiedWindows": windows}
    if headers.get("anthropic-ratelimit-unified-status"):
        info["status"] = headers["anthropic-ratelimit-unified-status"]
    return info


def _tap_parent() -> str:
    """The temp folder, in its short (8.3) name where a Windows user name puts
    a blank in it, which ``BUN_OPTIONS`` cannot carry."""
    folder = tempfile.gettempdir()
    if sys.platform == "win32" and " " in folder:
        import ctypes
        short = ctypes.create_unicode_buffer(32768)
        if ctypes.windll.kernel32.GetShortPathNameW(folder, short, len(short)):
            return short.value
    return folder


class Tap:
    """What ``claude_plan_tap.js`` writes: the main turn's replies as Anthropic streams them."""

    def __init__(self, shim: "Shim") -> None:
        self.shim = shim
        self.dir = tempfile.mkdtemp(prefix=f"{TAP_PREFIX}{os.getpid()}-", dir=_tap_parent())
        self.out = os.path.join(self.dir, "tap.jsonl")
        js = os.path.join(self.dir, "tap.js")
        shutil.copyfile(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "claude_plan_tap.js"), js)
        open(self.out, "wb").close()
        self.file = open(self.out, "rb")
        self.part = b""
        self.on = False
        self.open: dict[int, dict] = {}
        self.ended: set[int] = set()
        self.started: set[str] = set()
        self.dropped: set[str] = set()
        self.limits = None
        self.limits_of = 0
        self.told_of = 0
        self.lock = threading.RLock()
        # BUN_OPTIONS is split at white space, with no quoting
        if any(c in js for c in " \t\r\n"):
            raise OSError("the tap's path has a space")
        # a backslash there escapes the character after it; Bun takes / in a Windows path
        opts = "--preload " + (js.replace("\\", "/") if sys.platform == "win32" else js)
        if os.environ.get("BUN_OPTIONS", "").strip():
            opts = os.environ["BUN_OPTIONS"].strip() + " " + opts
        self.env = {"BUN_OPTIONS": opts, TAP_ENV: self.out}
        if os.environ.get(GUARD_ENV):
            self.env[GUARD_ENV] = os.environ[GUARD_ENV]

    def drop(self) -> None:
        try:
            self.file.close()
        except OSError:
            pass
        shutil.rmtree(self.dir, ignore_errors=True)

    def read(self) -> None:
        with self.lock:
            while True:
                line = self.file.readline()
                if not line:
                    return
                self.part += line
                if not self.part.endswith(b"\n"):
                    return
                raw, self.part = self.part, b""
                try:
                    self.line(json.loads(raw))
                except ValueError:
                    continue

    def line(self, line: dict) -> None:
        n = int(line.get("s") or 0)
        if n in self.ended:
            return
        if line.get("tap"):
            self.on = line["tap"] == "on"
        elif line.get("open"):
            self.open[n] = {"id": "", "stopped": False, "limits": rate_limit_info(line.get("h") or {})}
        elif isinstance(line.get("e"), dict):
            event = line["e"]
            st = self.open.get(n)
            if event.get("type") == "message_start":
                st = {"id": str((event.get("message") or {}).get("id") or ""), "stopped": False,
                      "limits": st["limits"] if st else None}
                self.open[n] = st
                if st["id"] in self.dropped:
                    self.keep_limits(n, st)
                    return
                self.started.add(st["id"])
                if st["limits"] is not None and n > self.told_of:
                    self.shim.emit({"type": "rate_limit_event", "rate_limit_info": st["limits"]})
                    self.told_of = n
                    if self.limits_of < n:
                        self.limits, self.limits_of = None, 0
                st["limits"] = None
            if st is None or not st["id"] or st["id"] in self.dropped:
                return
            if event.get("type") == "message_stop":
                st["stopped"] = True
            self.event(event)
        elif line.get("end"):
            self.end(n)

    def end(self, n: int) -> None:
        st = self.open.pop(n, None)
        self.ended.add(n)
        self.keep_limits(n, st)
        if st is not None and st["id"] and not st["stopped"] and st["id"] not in self.dropped:
            self.event({"type": "message_stop"})

    def event(self, event: dict) -> None:
        self.shim.emit({"type": "stream_event", "event": event, "session_id": self.shim.sid,
                        "parent_tool_use_id": None})

    def going(self, bare: bool) -> bool:
        return any(not bare or not st["id"] for st in self.open.values())

    def before(self, message_id: str) -> None:
        """Before the transcript's message is told: a message streamed is told
        after its stream began, for the bridge to leave its whole rows out;
        one whose stream hasn't come within TAP_WAIT is told whole."""
        with self.lock:
            self.read()
            if not self.on or message_id in self.started or message_id in self.dropped:
                return
            until = time.monotonic() + TAP_WAIT
            while self.going(True) and time.monotonic() < until:
                time.sleep(TAP_POLL)
                self.read()
                if message_id in self.started:
                    return
            self.dropped.add(message_id)

    def settle(self) -> None:
        """Before a turn's end is told: its streams end first."""
        with self.lock:
            self.read()
            until = time.monotonic() + TAP_WAIT
            while self.going(False) and time.monotonic() < until:
                time.sleep(TAP_POLL)
                self.read()
            for n in list(self.open):
                self.end(n)
            if self.limits is not None:
                self.shim.emit({"type": "rate_limit_event", "rate_limit_info": self.limits})
                self.limits, self.limits_of = None, 0

    def keep_limits(self, n: int, st: dict | None) -> None:
        if st is None or st.get("limits") is None:
            return
        if n > self.told_of and n >= self.limits_of:
            self.limits, self.limits_of = st["limits"], n
        st["limits"] = None


# The transcript told as -p's stream-json (transcript.go)

class Translator:
    def __init__(self, shim: "Shim") -> None:
        self.shim = shim
        self.failed = False

    def row(self, raw: bytes) -> None:
        try:
            r = json.loads(raw)
        except ValueError:
            return
        if not isinstance(r, dict) or r.get("isSidechain"):
            return
        kind = r.get("type")
        message = r.get("message") if isinstance(r.get("message"), dict) else {}
        shim = self.shim
        if kind == "queue-operation":
            if r.get("operation") == "enqueue":
                shim.heard(str(r.get("content") or ""), -1)
                shim.saw_row()
        elif kind == "user":
            if not r.get("isMeta") and is_prompt(message):
                self.failed = False
                shim.heard(*prompt_row(message))
                shim.saw_row()
            if r.get("isMeta"):
                shim.heard_taken(image_sources(message))
            result = r.get("toolUseResult")
            if isinstance(result, dict):
                shim.emit({"type": "user", "tool_use_result": result})
        elif kind == "assistant":
            model, msg_id = message.get("model"), str(message.get("id") or "")
            if model != "<synthetic>" and msg_id and shim.tap is not None:
                shim.tap.before(msg_id)
            line = {"type": "assistant", "message": message}
            # the row's place in the session: the bridge branches a
            # conversation off there (cutSession)
            if r.get("uuid"):
                line["uuid"] = r["uuid"]
            if r.get("requestId"):
                line["request_id"] = r["requestId"]
            if r.get("error") is not None:
                line["error"] = r["error"]
            shim.emit(line)
            if model != "<synthetic>" or not r.get("isApiErrorMessage"):
                return
            text = "".join(str(c.get("text") or "") for c in message.get("content") or []
                           if isinstance(c, dict) and c.get("type") == "text")
            self.failed = True
            if shim.tap is not None:
                shim.tap.settle()
            info = (r.get("apiErrorParams") or {}).get("rate_limit_info") if isinstance(r.get("apiErrorParams"), dict) else None
            if info:
                shim.emit({"type": "rate_limit_event", "rate_limit_info": info})
            shim.turn_over()
            shim.emit({"type": "result", "subtype": "error_during_execution", "is_error": True, "result": text,
                       "api_error_status": r.get("apiErrorStatus") or 0, "session_id": shim.sid})
        elif kind == "system" and r.get("subtype") == "turn_duration":
            if shim.tap is not None:
                shim.tap.settle()
            if not self.failed:
                shim.emit({"type": "result", "subtype": "success", "is_error": False, "session_id": shim.sid})
            self.failed = False
            shim.turn_over()


# The shim (tui.go)

class Shim:
    def __init__(self, path: str, pargs: list[str]) -> None:
        self.args = interactive_args(pargs)
        self.path = path
        self.term = Term()
        self.out_lock = threading.Lock()
        self.held: list[bytes] | None = None
        self.rows_cond = threading.Condition()
        self.rows = 0
        self.said: list[tuple[str, int]] | None = None
        self.taken: list[str] = []
        self.busy = False
        self.images = ""
        self.nimages = 0
        self.listed = mcp_listed(self.args)
        self.tap: Tap | None = None
        self.sid = ""
        resume = named = ""
        for i, a in enumerate(self.args):
            if a == "--resume" and i + 1 < len(self.args):
                resume = self.args[i + 1]
            if a == "--session-id" and i + 1 < len(self.args):
                named = self.args[i + 1]
        self.sid = resume or named
        if not self.sid:
            self.sid = str(uuid.uuid4())
            self.args += ["--session-id", self.sid]
        self.projects = os.path.join(config_dir(), "projects")

    # what is told

    def emit(self, value: dict) -> None:
        data = (json.dumps(value, ensure_ascii=False) + "\n").encode("utf-8")
        with self.out_lock:
            if self.held is not None:
                self.held.append(data)
                return
            sys.stdout.buffer.write(data)
            sys.stdout.buffer.flush()

    def tell(self, value: dict) -> None:
        """Past what is held: a turn's failure, an answer to a look at the screen."""
        data = (json.dumps(value, ensure_ascii=False) + "\n").encode("utf-8")
        with self.out_lock:
            sys.stdout.buffer.write(data)
            sys.stdout.buffer.flush()

    def hold(self) -> None:
        with self.out_lock:
            if self.held is None:
                self.held = []

    def unhold(self, why: str) -> str:
        with self.out_lock:
            held, self.held = self.held, None
            if not why and held:
                sys.stdout.buffer.write(b"".join(held))
                sys.stdout.buffer.flush()
        return why

    def say(self, why: str) -> None:
        # the screen first, why last: the bridge keeps only stderr's last lines
        lines = [f"claude-tui: screen| {r}" for r in self.term.rows()] + [f"claude-tui: {why}"]
        sys.stderr.write("\n".join(lines) + "\n")
        sys.stderr.flush()

    # rows the transcript recorded

    def saw_row(self) -> None:
        with self.rows_cond:
            self.rows += 1
            self.busy = True
            checking = self.said is not None
            self.rows_cond.notify_all()
        if checking:
            self.hold()

    def heard(self, words: str, images: int) -> None:
        with self.rows_cond:
            if self.said is not None and (words or images > 0):
                self.said.append((words, images))
                self.rows_cond.notify_all()

    def heard_taken(self, paths: list[str]) -> None:
        with self.rows_cond:
            if self.said is not None and paths:
                self.taken += paths
                self.rows_cond.notify_all()

    def turn_over(self) -> None:
        with self.rows_cond:
            self.busy = False

    def transcript(self) -> str:
        found = glob.glob(os.path.join(glob.escape(self.projects), "*", self.sid + ".jsonl"))
        return found[0] if found else ""

    # starting

    def run(self) -> int:
        offset = 0
        path = self.transcript()
        if path:
            try:
                offset = os.path.getsize(path)
            except OSError:
                offset = 0
        extra: dict[str, str] = {}
        try:
            self.tap = Tap(self)
            extra = self.tap.env
        except OSError:
            self.tap = None
        try:
            self.term.start([self.path, *self.args], child_env(extra))
        except OSError as exc:
            self.say(f"Claude Code's interactive mode could not start ({exc})")
            return 1
        threading.Thread(target=_drop_left, daemon=True).start()
        lines: list[bytes] = []
        lines_cond = threading.Condition()
        ended = threading.Event()

        def reading() -> None:
            for raw in sys.stdin.buffer:
                if self.looked(raw):
                    continue
                with lines_cond:
                    lines.append(raw)
                    lines_cond.notify_all()
            ended.set()
            with lines_cond:
                lines_cond.notify_all()
        threading.Thread(target=reading, name="claude-tui-in", daemon=True).start()
        try:
            why = self.ready()
            if why:
                self.say(why)
                return 1
            self.emit({"type": "system", "subtype": "init", "session_id": self.sid})
            threading.Thread(target=self.tail, args=(offset,), name="claude-tui-tail", daemon=True).start()
            while True:
                with lines_cond:
                    lines_cond.wait_for(lambda: lines or ended.is_set() or self.term.exited.is_set())
                    if not lines:
                        if self.term.exited.is_set():
                            # what it wrote last is told before the helper ends
                            time.sleep(0.2)
                        return 0
                    raw = lines.pop(0)
                why = self.take(raw)
                if why:
                    self.say(why)
                    return 1
        finally:
            self.term.stop()
            self.drop_images()
            if self.tap is not None:
                self.tap.drop()

    def tools_listed(self) -> bool:
        return not self.listed or os.path.exists(self.listed)

    def prompt(self) -> str:
        """The prompt as the screen shows it: the rows between the screen's last two rules."""
        rows = self.term.now().split("\n")
        end = -1
        for i in range(len(rows) - 1, -1, -1):
            if not PROMPT_RULE.match(rows[i]):
                continue
            if end < 0:
                end = i
                continue
            return " ".join(" ".join(rows[i + 1:end]).split())
        return ""

    def ready(self) -> str:
        """Wait for Claude Code's prompt, answering what a person would; ``""``
        once it shows, else why not (magpie ``ready``)."""
        deadline = time.monotonic() + READY_WAIT
        answered = 0
        prompted = False
        yes_at = down_at = ends_at = 0.0
        shown_at: dict[str, float] = {}
        pressed: dict[str, int] = {}
        folder = os.getcwd() or "the folder it runs in"

        def onboard(screen: str, key: str) -> str:
            if screen not in shown_at:
                shown_at[screen] = time.monotonic()
            if time.monotonic() - shown_at[screen] < TRUST_SETTLE:
                return ""
            if pressed.get(screen, 0) >= ONBOARD_TRIES:
                return ("Claude Code's interactive mode stays on its first-run screens, its onboarding not done; run "
                        f"Claude Code once in a terminal and go through them: {self.term.last_screen()}")
            pressed[screen] = pressed.get(screen, 0) + 1
            shown_at.pop(screen, None)
            self.term.clear_screen()
            self.term.write(key)
            return ""
        while True:
            version = self.term.version
            p = self.term.seen()
            words = " ".join(p.split())
            at_prompt = self.prompt().startswith("❯")
            if not resume_dialog(words):
                shown_at.pop("resume", None)
            ends = ""
            if at_prompt:
                pass
            elif options_dialog(words, TRUST_ASK, TRUST_ROW) and os.environ.get(TRUST_ENV) != "1":
                ends = f"{UNTRUSTED} ({folder}), which only its user answers"
            elif options_dialog(words, BYPASS_ASK, BYPASS_ROW) and os.environ.get(BYPASS_ENV) != "1":
                ends = ("Claude Code's interactive mode runs in Bypass Permissions mode and asks to accept it, which "
                        f"only its user answers: {self.term.last_screen()}")
            elif SIGN_IN.search(p) and last_match_near(SIGN_IN, words, DIALOG_BODY):
                ends = f"Claude Code's interactive mode asks to sign in: {self.term.last_screen()}"
            if not ends:
                ends_at = 0.0
            elif not ends_at:
                ends_at = time.monotonic()
            if at_prompt:
                pass
            elif ends:
                if time.monotonic() - ends_at >= END_SETTLE:
                    return ends
            elif last_match_near(FIRST_RUN, words, DIALOG_FOOT):
                why = onboard("notes", "\r")
                if why:
                    return why
            elif last_match_near(TERMINAL_SETUP, words, DIALOG_FOOT):
                why = onboard("terminal", "\x1b")
                if why:
                    return why
            elif (options_dialog(words, TRUST_ASK, TRUST_ROW) or options_dialog(words, BYPASS_ASK, BYPASS_ROW)) \
                    and answered < 3:
                no = last_at(TRUST_NO, p)
                yes = max(last_at(TRUST_YES, p), last_at(BYPASS_YES, p))
                if yes > no:
                    if not yes_at:
                        yes_at = time.monotonic()
                    if time.monotonic() - yes_at >= TRUST_SETTLE:
                        answered += 1
                        yes_at = 0.0
                        self.term.clear_screen()
                        self.term.write("\r")
                elif no >= 0:
                    yes_at = 0.0
                    if time.monotonic() - down_at >= 1:
                        down_at = time.monotonic()
                        self.term.write("\x1b[B")
            elif heading_dialog(words, CHROME_ASK):
                if onboard("chrome", "\x1b"):
                    return ("Claude Code's interactive mode asks whether to use Claude in Chrome and takes no answer; "
                            f"run Claude Code once in a terminal and answer it: {self.term.last_screen()}")
            elif heading_dialog(words, THEME_ASK):
                why = onboard("theme", "\r")
                if why:
                    return why
            elif resume_dialog(words):
                if onboard("resume", "\x1b"):
                    return ("Claude Code's interactive mode asks whether to resume the conversation and takes no "
                            f"answer: {self.term.last_screen()}")
            elif "❯ " in p:
                at_prompt = True
            if at_prompt:
                if self.tools_listed():
                    # a moment for its input to be listened to, and the tools just listed taken up
                    time.sleep(0.3)
                    return ""
                prompted = True
            if self.term.exited.is_set():
                return f"{ENDED_EARLY} (exit {self.term.exit_code}): {self.term.last_screen()}"
            if time.monotonic() > deadline:
                if prompted:
                    return ("Claude Code showed its prompt, but hadn't listed the tools of OpenProgram's tool server "
                            f"in {READY_WAIT:.0f}s")
                return f"Claude Code showed no prompt in {READY_WAIT:.0f}s: {self.term.last_screen()}"
            self.term.wait(0.2, version)

    # the bridge's lines

    def looked(self, raw: bytes) -> bool:
        if SCREEN_REQUEST.encode() not in raw:
            return False
        try:
            m = json.loads(raw)
        except ValueError:
            return False
        if m.get("type") != "control_request" or (m.get("request") or {}).get("subtype") != SCREEN_REQUEST:
            return False
        self.tell({"type": "control_response", "response": {"subtype": "success", "request_id": m.get("request_id"),
                                                            "response": {"rows": self.term.screen_rows()}}})
        return True

    def take(self, raw: bytes) -> str:
        try:
            m = json.loads(raw)
        except ValueError:
            return ""
        if not isinstance(m, dict):
            return ""
        if m.get("type") == "control_request":
            subtype = (m.get("request") or {}).get("subtype")
            response = {"subtype": "success", "request_id": m.get("request_id"), "response": {}}
            if subtype != "initialize":
                response = {"subtype": "error", "request_id": m.get("request_id"),
                            "error": f"Claude Code's interactive mode takes no {subtype} request"}
            self.emit({"type": "control_response", "response": response})
            return ""
        if m.get("type") != "user":
            return ""
        try:
            pieces = self.user_pieces((m.get("message") or {}).get("content"))
        except ValueError as exc:
            self.emit({"type": "result", "subtype": "error_during_execution", "is_error": True, "session_id": self.sid,
                       "result": UNPASTABLE + str(exc)})
            return ""
        why, unpastable = self.send(pieces)
        self.drop_images()
        if unpastable:
            # the prompt holds the path as words: the turn is told it failed,
            # for the bridge to ask it as claude -p, and this Claude Code ends
            self.tell({"type": "result", "subtype": "error_during_execution", "is_error": True, "session_id": self.sid,
                       "result": UNPASTABLE + why})
        if why:
            return why
        if m.get("uuid"):
            self.emit({"type": "command_lifecycle", "command_uuid": m["uuid"], "state": "queued"})
        return ""

    # images (the paths Claude Code takes as images)

    def write_image(self, source: dict) -> str:
        if source.get("type") != "base64":
            raise ValueError(f"an image by {source.get('type')}")
        try:
            data = base64.b64decode(source.get("data") or "", validate=True)
        except ValueError as exc:
            raise ValueError(f"an image's data: {exc}") from None
        media = source.get("media_type") or ""
        if not media:
            media = "image/png" if data[:8] == b"\x89PNG\r\n\x1a\n" else "image/jpeg" if data[:3] == b"\xff\xd8\xff" \
                else "image/gif" if data[:4] == b"GIF8" else "image/webp" if data[8:12] == b"WEBP" else ""
        ext = IMAGE_TYPES.get(media)
        if not ext:
            raise ValueError(f"a {media or 'unknown'} image")
        if not self.images:
            self.images = tempfile.mkdtemp(prefix=f"{IMAGES_PREFIX}{os.getpid()}-")
        self.nimages += 1
        path = os.path.join(self.images, f"image-{self.nimages}{ext}")
        with open(path, "wb") as handle:
            handle.write(data)
        os.chmod(path, 0o600)
        return path

    def drop_images(self) -> None:
        if self.images:
            shutil.rmtree(self.images, ignore_errors=True)
            self.images = ""

    def user_pieces(self, content) -> list[tuple[str, str]]:
        """A user message as it is pasted: its text blocks one after another,
        an image block written to a file of its own (``(text, image path)``)."""
        if isinstance(content, str):
            return [(content, "")]
        out: list[tuple[str, str]] = []
        buf: list[str] = []
        for block in content or []:
            kind = block.get("type") if isinstance(block, dict) else None
            if kind == "text":
                if not block.get("text"):
                    continue
                if buf or out:
                    buf.append("\n\n")
                buf.append(block["text"])
            elif kind == "image":
                path = self.write_image(block.get("source") or {})
                if buf:
                    buf.append("\n\n")
                    out.append(("".join(buf), ""))
                    buf = []
                out.append(("", path))
            else:
                raise ValueError(f"a {kind} block")
        if buf or not out:
            out.append(("".join(buf), ""))
        return out

    def image_taken(self, after: int) -> int:
        for m in IMAGE_SHOWN.finditer(self.term.plain()):
            if int(m.group(1)) > after:
                return int(m.group(1))
        n = _last_mark(IMAGE_SHOWN, self.prompt())
        return n if n > after else 0

    def paste_image(self, path: str, after: int) -> int:
        """Paste an image file's path and wait for the prompt to show it taken as an image."""
        self.term.clear_screen()
        self.term.write("\x1b[200~" + path + "\x1b[201~")
        by = time.monotonic() + PASTE_WAIT
        while True:
            version = self.term.version
            n = self.image_taken(after)
            if n:
                return n
            if self.term.exited.is_set():
                raise _Ended(f"Claude Code ended (exit {self.term.exit_code}): {self.term.last_screen()}")
            if time.monotonic() > by:
                raise _Unpasted(f"{IMAGE_NOT_TAKEN}: {self.term.last_screen()}")
            self.term.wait(0.1, version)

    # words

    def text_taken(self, tail: str, after: int) -> tuple[int, bool]:
        p = self.term.plain()
        for m in TEXT_SHOWN.finditer(p):
            if int(m.group(1)) > after:
                return int(m.group(1)), True
        words = " ".join(tail.split())
        if words and words in " ".join(p.split()):
            return after, True
        on = self.prompt()
        n = _last_mark(TEXT_LAST, on)
        if n > after:
            return n, True
        if words and on.endswith(words):
            return after, True
        return 0, False

    def shown(self, text: str, after: int, wait: float) -> int:
        if not text:
            return after
        tail = text.strip()
        if "\n" in tail:
            tail = tail[tail.rfind("\n") + 1:].strip()
        tail = tail[-16:]
        by = time.monotonic() + wait
        while True:
            version = self.term.version
            n, ok = self.text_taken(tail, after)
            if ok:
                return n
            if self.term.exited.is_set():
                raise _Ended(f"Claude Code ended (exit {self.term.exit_code}): {self.term.last_screen()}")
            if time.monotonic() > by:
                return after
            self.term.wait(0.1, version)

    def type_text(self, text: str, after: int) -> int:
        head, middle, tail = typed_split(parts(text))

        def write(ps: list[str]) -> None:
            for i, p in enumerate(ps):
                if i == len(ps) - 1:
                    self.term.clear_screen()
                self.term.write("\x1b[200~" + p + "\x1b[201~")
        write(head)
        if not middle:
            return self.shown(text, after, typed_wait(len(text)))
        self.term.clear_screen()
        self.term.write("\x1b[200~" + middle + "\x1b[201~")
        head_text = "".join(head)
        after = self.shown(middle, after, typed_wait(len(head_text)) + shown_wait(len(middle)) - PASTE_WAIT)
        write(tail)
        rest = "".join(tail)
        return self.shown(rest, after, typed_wait(len(rest)))

    def check_whole(self, sent: str, images: int) -> str:
        self.hold()
        by = time.monotonic() + WHOLE_WAIT
        while True:
            with self.rows_cond:
                said, taken = list(self.said or []), list(self.taken)
            why = whole_in(sent, images, said, taken)
            if not why:
                return self.unhold("")
            if self.term.exited.is_set():
                return self.unhold(f"{why}; Claude Code ended (exit {self.term.exit_code}): {self.term.last_screen()}")
            if time.monotonic() > by:
                return self.unhold(why)
            with self.rows_cond:
                self.rows_cond.wait(0.1)

    def send(self, pieces: list[tuple[str, str]]) -> tuple[str, bool]:
        """Paste a message's pieces into Claude Code's prompt and press Enter,
        again while the message hasn't reached the transcript; ``(why, unpastable)``."""
        with self.rows_cond:
            before, busy = self.rows, self.busy
            self.said, self.taken = [], []
        try:
            pasted: list[str] = []
            images = marker = 0
            bare = False
            for i, (text, image) in enumerate(pieces):
                if image:
                    images += 1
                    marker = self.paste_image(image, marker)
                    continue
                if i == 0:
                    bare = held_bare(text)
                if bare:
                    text = _no_format(text)
                text = pasteable(text, busy) if i == 0 else paste_clean(text)
                if i == 0 and len(pieces) == 1 and not text.strip():
                    text = "."
                pasted.append(text + "\n")
                marker = self.type_text(text, marker)
            time.sleep(0.15)
            for _ in range(4):
                self.term.write("\r")
                by = time.monotonic() + SENT_WAIT
                while True:
                    with self.rows_cond:
                        sent = self.rows > before
                    if sent:
                        why = self.check_whole("".join(pasted), images)
                        return why, bool(why)
                    if self.term.exited.is_set():
                        return f"Claude Code ended (exit {self.term.exit_code}): {self.term.last_screen()}", False
                    if time.monotonic() > by:
                        break
                    with self.rows_cond:
                        self.rows_cond.wait(0.05)
            return f"Claude Code did not take the message: {self.term.last_screen()}", False
        except _Unpasted as exc:
            return str(exc), True
        except _Ended as exc:
            return str(exc), False
        finally:
            with self.rows_cond:
                self.said, self.taken = None, []
            self.unhold("")

    # the transcript

    def tail(self, offset: int) -> None:
        path = ""
        while not path:
            path = self.transcript()
            if path:
                break
            if self.term.exited.is_set():
                return
            time.sleep(0.1)
        translator = Translator(self)
        with open(path, "rb") as handle:
            handle.seek(offset)
            part = b""
            while True:
                line = handle.readline()
                if line:
                    part += line
                    if part.endswith(b"\n"):
                        translator.row(part)
                        part = b""
                    continue
                if self.tap is not None:
                    self.tap.read()
                if self.term.exited.is_set():
                    rest = handle.read()
                    for row in (part + rest).splitlines():
                        translator.row(row)
                    if self.tap is not None:
                        self.tap.settle()
                    return
                time.sleep(TAP_POLL if self.tap is not None and self.tap.going(False) else 0.05)


class _Unpasted(Exception):
    pass


class _Ended(Exception):
    pass


def _drop_left() -> None:
    """Remove the image and tap folders helpers left, made over an hour ago."""
    tmp = tempfile.gettempdir()
    for d in glob.glob(os.path.join(tmp, IMAGES_PREFIX + "*")) + glob.glob(os.path.join(tmp, TAP_PREFIX + "*")):
        try:
            if os.path.isdir(d) and time.time() - os.path.getmtime(d) > IMAGES_LEFT:
                shutil.rmtree(d, ignore_errors=True)
        except OSError:
            pass


def main(argv: list[str]) -> int:
    if len(argv) < 1:
        sys.stderr.write("usage: claude_plan_tui.py <claude> [claude -p's arguments]\n")
        return 2
    if sys.platform == "win32":
        # the bridge reads UTF-8, and a pipe's stderr has the ANSI code page
        sys.stderr.reconfigure(encoding="utf-8")
    shim = Shim(argv[0], argv[1:])

    def stop(*_args) -> None:
        shim.term.stop()
        shim.drop_images()
        if shim.tap is not None:
            shim.tap.drop()
        os._exit(1)
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    return shim.run()


if __name__ == "__main__":
    if sys.platform == "win32":
        # the pseudo console is OpenProgram's; this script's own folder stays
        # off the path, where its mcp.py would hide the mcp package
        sys.path[0] = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), *[os.pardir] * 4))
        code = main(sys.argv[1:])
        sys.stdout.flush()
        sys.stderr.flush()
        # the thread that waits for the bridge's next line holds stdin, which
        # makes the interpreter's own end a crash there
        os._exit(code)
    sys.exit(main(sys.argv[1:]))
