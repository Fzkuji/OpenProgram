"""What the last Worker read of the outside agents, for the Worker after it.

``cache/harness-readings.json`` in the state folder holds each agent's reading, the
version its program said and the login shell's PATH, each with a stamp: the files it depends on, as they were just
before it was read. A reading whose stamp is still the same is answered at once by a
Worker that has read nothing yet, and read again behind that answer, as an old one of
its own would be. Another process, such as a command line, neither uses nor writes it:
it would end before the reading behind the answer.
"""
from __future__ import annotations

import json
import logging
import os
import threading
from pathlib import Path
from typing import Any, Iterable, Optional

_log = logging.getLogger(__name__)

_FORMAT = 1
_lock = threading.Lock()
_held: dict[Path, dict[str, dict]] = {}


def in_worker() -> bool:
    """Whether this process is the profile's Worker."""
    from openprogram.host.worker.process import current_worker_pid
    try:
        return current_worker_pid() == os.getpid()
    except OSError:
        return False


def _file() -> Path:
    from openprogram.state.paths import get_state_dir
    return Path(get_state_dir()) / "cache" / "harness-readings.json"


def _read(path: Path) -> dict[str, dict]:
    held = _held.get(path)
    if held is None:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            rows = data["kept"] if data["format"] == _FORMAT else {}
            held = {str(name): row for name, row in rows.items() if isinstance(row, dict)}
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            held = {}
        _held[path] = held
    return held


def get(name: str, stamp: Any) -> Optional[Any]:
    """The value kept under ``name`` while the files said ``stamp``; None for none or another."""
    with _lock:
        row = _read(_file()).get(name)
    # Compared as JSON gives it back, where a tuple is a list.
    if row is None or row.get("stamp") != json.loads(json.dumps(stamp)):
        return None
    return json.loads(json.dumps(row.get("value")))


def has(name: str) -> bool:
    """Whether anything is kept under ``name``, of these files or others."""
    with _lock:
        return name in _read(_file())


def put(name: str, stamp: Any, value: Any) -> None:
    """Keep ``value``, read while the files said ``stamp``. A stamp names files and their
    times, never what a sign-in file holds."""
    from openprogram.host._platform.filesystem import write_json_atomic
    row = json.loads(json.dumps({"stamp": stamp, "value": value}))
    path = _file()
    with _lock:
        held = _read(path)
        if held.get(name) == row:
            return
        held[name] = row
        try:
            # Not with the disk before it goes on: what a power cut takes is read again.
            write_json_atomic(path, {"format": _FORMAT, "kept": held}, indent=None)
        except OSError:
            _log.debug("The readings of the outside agents were not kept", exc_info=True)


def forget() -> None:
    with _lock:
        _held.clear()


def stamp_of(path: Optional[str | os.PathLike]) -> Optional[list]:
    """``path``, where its links lead and which file is there; None for none."""
    if path is None:
        return None
    try:
        real = os.path.realpath(path)
        st = os.stat(real)
    except OSError:
        return [str(path)]
    return [str(path), real, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns]


def stamps_of(paths: Iterable[Path]) -> list:
    return [stamp_of(path) for path in paths]
