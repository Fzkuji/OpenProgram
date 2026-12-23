"""Where a process's ``logging`` records go.

Library code logs through ``logging`` and never configures it; the process
entry points do, once, by calling :func:`configure_process_logging`:

* the worker (``operations/worker/runner.py`` ``run_foreground``) and the
  scheduler worker (``runtime/scheduler/worker.py``) at ``INFO``: their
  stdout and stderr are their log files, so records land next to the
  ``[worker +12.3s]`` status lines;
* the foreground Server (``python -m openprogram.interfaces.server``) at
  ``INFO``;
* the CLI (``interfaces/cli/application.py`` ``main``) at ``WARNING``: the
  interactive chat shares the terminal, so only warnings and errors may
  appear there.

``OPENPROGRAM_LOG_LEVEL`` (a level name, any case) overrides the default
level in every one of them. A host that configured the root logger first (an
embedding application, pytest's log capture) keeps its handlers; only the
override is applied there. The ACP server (``interfaces/acp/server.py``)
runs inside the CLI and calls this again with ``OPENPROGRAM_ACP_LOG``'s level,
which only moves the level of the handler the CLI attached.

A log file holds many starts, so every line in it carries its date:
:func:`date_every_line` puts one in front of each line a process prints into a
file (status lines, tracebacks, a library's ``print``), and records bring
theirs. Only what is written past Python's streams stays without.
"""
from __future__ import annotations

import logging
import os
import re
import stat
import sys
import threading
import time
from typing import Any, TextIO

ENV_LEVEL = "OPENPROGRAM_LOG_LEVEL"
FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
DATE_FORMAT = "%Y-%m-%d %H:%M:%S"
#: On a terminal the day is known.
TERMINAL_DATE_FORMAT = "%H:%M:%S"
_DATED = re.compile(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d ")

# Dependencies that log every request or connection at INFO. They keep their
# warnings and errors; at DEBUG they speak in full.
QUIET_LOGGERS = ("httpx", "httpcore", "websockets", "asyncio", "mcp")
# Set on the handler this module attaches, so a later call recognises it.
_MARK = "_openprogram_process_logging"


def _level_from_env() -> int | None:
    name = os.environ.get(ENV_LEVEL, "").strip().upper()
    if not name:
        return None
    level = logging.getLevelName(name)
    return level if isinstance(level, int) else None


def _level(name: str) -> int:
    level = logging.getLevelName(name.strip().upper())
    return level if isinstance(level, int) else logging.INFO


def dated(line: str) -> str:
    """``line`` with the present date and time in front, unless it has them. An empty line stays empty."""
    return line if not line.strip() or _DATED.match(line) else time.strftime(DATE_FORMAT) + " " + line


class DatedLines:
    """A text stream that writes whole lines, each with its date.

    ``print`` writes a text and its line end apart, so two threads could share
    a line. What a thread has begun is kept until its line ends or it flushes.
    """

    def __init__(self, stream: TextIO) -> None:
        self._stream = stream
        self._begun: dict[int, str] = {}
        # A signal handler may print while its own thread is in here.
        self._lock = threading.RLock()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._stream, name)

    def write(self, text: str) -> int:
        with self._lock:
            *lines, rest = (self._begun.pop(threading.get_ident(), "") + text).split("\n")
            if rest:
                self._begun[threading.get_ident()] = rest
            if lines:
                self._stream.write("".join(dated(line) + "\n" for line in lines))
        return len(text)

    def writelines(self, lines: Any) -> None:
        for line in lines:
            self.write(line)

    def flush(self) -> None:
        with self._lock:
            if threading.get_ident() in self._begun:
                self.write("\n")
            self._stream.flush()


def _to_a_file(stream: Any) -> bool:
    try:
        return stat.S_ISREG(os.fstat(stream.fileno()).st_mode)
    except (AttributeError, OSError, ValueError):
        return False


def date_every_line() -> None:
    """Date what this process prints from now on, where its output is a file."""
    for name in ("stdout", "stderr"):
        stream = getattr(sys, name)
        if isinstance(stream, DatedLines) or not _to_a_file(stream):
            continue
        lines = DatedLines(stream)
        setattr(sys, name, lines)
        for handler in logging.getLogger().handlers:
            if getattr(handler, _MARK, False) and getattr(handler, "stream", None) is stream:
                handler.setStream(lines)  # its records can have several lines


def configure_process_logging(default_level: str = "INFO", *, stream: TextIO | None = None) -> None:
    """Send this process's log records to ``stream`` (stderr by default).

    The first call attaches one handler to the root logger. A later call in
    the same process (the CLI's ``main`` running ``worker run --foreground``
    and then the worker's own entry) adds nothing and only moves the level to
    the new default. When the root logger carries handlers somebody else
    attached, only an ``OPENPROGRAM_LOG_LEVEL`` override is applied.
    """
    root = logging.getLogger()
    env_level = _level_from_env()
    if root.handlers and not any(getattr(h, _MARK, False) for h in root.handlers):
        if env_level is not None:
            root.setLevel(env_level)
        return
    if not root.handlers:
        handler = logging.StreamHandler(stream if stream is not None else sys.stderr)
        terminal = getattr(handler.stream, "isatty", lambda: False)()
        handler.setFormatter(logging.Formatter(FORMAT, TERMINAL_DATE_FORMAT if terminal else DATE_FORMAT))
        setattr(handler, _MARK, True)
        root.addHandler(handler)
    root.setLevel(env_level if env_level is not None else _level(default_level))
    quiet = root.level > logging.DEBUG
    for name in QUIET_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING if quiet else logging.NOTSET)


__all__ = ["DatedLines", "configure_process_logging", "date_every_line", "dated", "ENV_LEVEL", "FORMAT"]
