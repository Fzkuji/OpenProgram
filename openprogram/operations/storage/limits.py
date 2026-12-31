"""What is kept within a limit without being asked: logs, preview pictures, code indexes and copies made before an update.

The Worker's daily pass calls :func:`apply`, which also makes the space that is kept for deleting. Snapshots, automatic backups, the
trash, versions and recordings keep their own limits, where each of them is written.
"""
from __future__ import annotations

import logging
import os
import sqlite3
import time
from contextlib import closing, suppress
from pathlib import Path

from openprogram.host._platform.filesystem import filesystem_path

_log = logging.getLogger(__name__)

#: A longer log moves to ``<name>.1``, in place of the one there.
LOG_BYTES = 16 * 1024 ** 2
#: The oldest preview pictures go above this.
THUMBNAIL_BYTES = 200 * 1024 ** 2
#: A code index nothing was written to for this long goes; the next search in that folder makes another.
INDEX_SECONDS = 90 * 86400


def apply() -> None:
    from openprogram.operations.worker.lifecycle import rotate_worker_log
    from openprogram.state import disk_reserve
    from openprogram.state.paths import get_state_dir

    from . import update_copies

    state = Path(get_state_dir())
    rotate_worker_log(state / "worker.log")
    logs = state / "logs"
    # A model server that OpenProgram started writes its own log for as long as it runs.
    for log in (logs / "runtime.log", logs / "ink-startup.log", *logs.glob("local-server-*.log")):
        rotate_worker_log(log, limit_bytes=LOG_BYTES, keep=1)
    remove_oldest(state / "cache" / "file-thumbnails", limit_bytes=THUMBNAIL_BYTES)
    remove_old_indexes(state / "repo_index", unused_seconds=INDEX_SECONDS)
    update_copies.remove_older()
    disk_reserve.keep()


def _files(folder: Path, pattern: str = "*") -> list[tuple[Path, os.stat_result]]:
    found = []
    for path in folder.glob(pattern):
        try:
            if path.is_file() and not path.is_symlink():
                found.append((path, path.stat()))
        except OSError:
            continue
    return found


def _delete(path: Path) -> bool:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        _log.info("%s stays for now: it is in use", path)
        return False
    return True


def remove_oldest(folder: Path, *, limit_bytes: int) -> int:
    """Delete the files written longest ago while ``folder`` holds more than ``limit_bytes``; how many."""
    files = sorted(_files(folder), key=lambda each: each[1].st_mtime)
    total = sum(info.st_size for _path, info in files)
    removed = 0
    for path, info in files:
        if total <= limit_bytes:
            break
        if _delete(path):
            total -= info.st_size
            removed += 1
    return removed


def remove_old_indexes(folder: Path, *, unused_seconds: float) -> int:
    """Delete the code indexes nothing was written to for ``unused_seconds``; how many. The others lose their journals."""
    cutoff = time.time() - unused_seconds
    removed = 0
    for path, info in _files(folder, "*.sqlite"):
        journal = path.with_name(path.name + "-wal")
        written = info.st_mtime
        if journal.exists():
            with suppress(OSError):
                written = max(written, journal.stat().st_mtime)
            _fold(path)
        if written >= cutoff or journal.exists():       # still with a journal: it is open now
            continue
        removed += _delete(path)
    return removed


def _fold(database: Path) -> None:
    """Move the journal that a killed process left into the database. SQLite deletes it unless somebody has it open."""
    with suppress(sqlite3.Error), closing(sqlite3.connect(filesystem_path(database), timeout=1)) as connection:
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()


__all__ = ["INDEX_SECONDS", "LOG_BYTES", "THUMBNAIL_BYTES", "apply", "remove_old_indexes", "remove_oldest"]
