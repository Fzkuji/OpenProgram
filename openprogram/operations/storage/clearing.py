"""Removing one category: only what its question names, and nothing that is in use.

:func:`clear` does one at a time and answers what was freed and what stayed.
A removal that ends half way leaves whole files behind, so the next one goes on
with them; nothing has to be repaired after a restart.
"""
from __future__ import annotations

import logging
import os
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from openprogram.host._platform.language import tr
from openprogram.host._platform.disk_space import bytes_below

from . import update_copies
from .categories import BY_ID

_log = logging.getLogger(__name__)

#: What a run deleted this short a while ago stays: the run may still be deleting.
TRASH_KEPT_SECONDS = 600
#: Below ``logs``: the security audit log that Settings and `openprogram permissions` read. It is never cleared.
AUDIT_LOG = ("events.jsonl", "events.jsonl.1")


class ClearError(Exception):
    """Why nothing was cleared: ``code`` is stable, the message is for people."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


_one_at_a_time = threading.Lock()
_now: str | None = None


def running() -> str | None:
    """The category that is being cleared now."""
    return _now


def _state() -> Path:
    from openprogram.state.paths import get_state_dir

    return Path(get_state_dir())


def clearable(identifier: str, measured: dict[str, Any] | None) -> int:
    """How much :func:`clear` would free, as it was measured; backups are listed now.

    What the last clearing had to leave, such as lists and locks, is not counted (``stays``).
    """
    measured = measured or {}
    if identifier == "backups":
        sizes = measured.get("update_copies") or {}
        return sum(size for _path, size in _older_backups()) + sum(sizes.get(row["name"], 0) for row in update_copies.listed()[1:])
    if identifier == "browser":
        return measured.get("recordings", 0)
    stays = (measured.get("stays") or {}).get(identifier, 0)
    if identifier == "logs":
        stays = max(stays, sum(bytes_below(_state() / "logs" / name) for name in AUDIT_LOG))
    return max(0, (measured.get("categories") or {}).get(identifier, 0) - stays)


def clear(identifier: str) -> dict[str, Any]:
    """Clear a category; ``freed`` bytes, and in ``left`` how many of its parts stayed because they are in use.

    Raises :class:`ClearError`. Blocks for as long as the deletion takes.
    """
    global _now
    category = BY_ID.get(identifier)
    if category is None or not category.loses:
        raise ClearError("not_clearable", tr("This cannot be cleared here.", "这一项不能在这里清理。"))
    if not _one_at_a_time.acquire(blocking=False):
        raise ClearError("busy", tr("Something is being cleared already.", "正在进行另一项清理。"))
    from openprogram.state import disk_reserve

    try:
        _now = identifier
        disk_reserve.use()      # locks and journals take a little room before anything is freed
        freed, left = _CLEAR[identifier]()
        disk_reserve.keep()
    finally:
        _now = None
        _one_at_a_time.release()
    from . import report

    # What is left is counted now, so that the sizes shown are right without another measurement. Not where
    # something in use stayed, which can be large, nor for the browser, whose data was not to go.
    report.cleared(identifier, freed, None if left or identifier == "browser" else _remains(identifier))
    _log.info("cleared %s: %d bytes freed, %d parts left", identifier, freed, left)
    return {"category": identifier, "freed": freed, "left": left}


def _remains(identifier: str) -> int:
    state = _state()
    more = state.glob("worker.log.*") if identifier == "logs" else ()
    return sum(bytes_below(path) for path in (*map(state.joinpath, BY_ID[identifier].paths), *more))


def _remove(paths: Iterator[Path] | list[Path]) -> tuple[int, int]:
    """Delete files and folders; the bytes freed and how many could not go whole."""
    from openprogram.operations.self_update.versions.removal import remove_tree

    freed = left = 0
    for path in paths:
        size = bytes_below(path)
        if path.is_dir():
            remove_tree(path)
        else:
            _delete_file(path)
        remains = bytes_below(path) if os.path.lexists(path) else 0
        freed += max(0, size - remains)
        left += os.path.lexists(path)
    return freed, left


def _delete_file(path: Path) -> None:
    from openprogram.host._platform.filesystem import remove_file

    try:
        remove_file(path, read_only=True)
    except FileNotFoundError:
        pass
    except OSError:
        _log.info("%s stays: it is in use", path)


def _children(folder: Path) -> list[Path]:
    try:
        return sorted(folder.iterdir())
    except OSError:
        return []


def _former() -> tuple[int, int]:
    from openprogram.operations.convert_records import conversion
    from openprogram.state.store.record.removal import FORMER

    if conversion.waiting(_state()):
        raise ClearError("in_use", tr("Some conversations are still to be converted from these files.",
                                      "还有对话需要从这些文件转换。"))
    # Loose files say which projects the old conversations were in, and take no space.
    return _remove([path for path in _children(_state() / FORMER) if path.is_dir()])


def _snapshots() -> tuple[int, int]:
    from openprogram.state.store.snapshot import project_snapshots

    freed = left = 0
    for row in project_snapshots.usage():
        if not row["bytes"]:
            continue
        try:
            deleted = project_snapshots.delete(row["id"])
        except (KeyError, OSError, project_snapshots.NoSnapshot):
            deleted = False
        freed, left = (freed + row["bytes"], left) if deleted else (freed, left + 1)
    return freed, left


def _older_backups() -> list[tuple[Path, int]]:
    """The automatic backups and those from before a restore, except the newest of them."""
    from openprogram.operations import backup, backup_requests

    try:
        rows = [row for row in backup_requests.list_backups() if row["kind"] in ("auto", "pre-restore")]
        folder = backup.backups_dir()
    except OSError:
        return []
    return [(folder / row["name"], row["size"]) for row in rows[1:]]


def _backups() -> tuple[int, int]:
    from openprogram.operations import backup_requests

    if backup_requests.running() or backup_requests.pending_restore():
        raise ClearError("in_use", tr("A backup or a restore is running.", "正在备份或恢复。"))
    freed, left = _remove([path for path, _size in _older_backups()])
    for row in update_copies.listed()[1:]:
        try:
            size, gone = update_copies.delete(row["name"])
        except OSError:
            size, gone = 0, False
        freed, left = freed + size, left + (not gone)
    return freed, left


def _trash() -> tuple[int, int]:
    from openprogram.host.sandbox import trash_retention
    from openprogram.host.sandbox.recoverable_delete import trash_base
    from openprogram.models.usage.harnesses import manage

    base = trash_base()
    before = bytes_below(base)
    trash_retention.prune(base, trash_retention.Policy(max_age_days=TRASH_KEPT_SECONDS / 86400, max_bytes=0))
    manage.purge(before=time.time() - TRASH_KEPT_SECONDS)
    after = bytes_below(base)
    return max(0, before - after), len(trash_retention.runs(base)) + len(manage.trash())


def _caches() -> tuple[int, int]:
    from openprogram.host._platform.runtime_layout import for_state
    from openprogram.operations.self_update.versions import retention
    from openprogram.state.code_index import close_pooled_repo_indices

    state = _state()
    # An open index cannot be deleted on Windows; the next search opens and fills a new one.
    close_pooled_repo_indices()
    paths = [state.joinpath(*path.split("/")) for path in BY_ID["caches"].paths if not path.startswith("runtime/")]
    freed, left = _remove([path for path in paths if path.exists()])
    built, held = retention.clear_downloads(for_state(state), state)
    return freed + built, left + held


def _logs() -> tuple[int, int]:
    freed = left = 0
    state = _state()
    for path in (*state.glob("worker.log*"), *state.glob("web-dev-live.log"), *(state / "logs").rglob("*")):
        if path.is_symlink() or not path.is_file() or path.parent.name == "logs" and path.name in AUDIT_LOG:
            continue
        size = bytes_below(path)
        # Whoever writes a log holds it open in append mode and goes on at the start of the emptied file.
        try:
            os.truncate(path, 0)
        except OSError:
            left += 1
            continue
        freed += max(0, size - bytes_below(path))
        # Only what was moved aside goes. macOS and Linux would delete a log that is still written to, and
        # all that follows would be lost with it.
        if path.suffix[1:].isdigit():
            _delete_file(path)
    return freed, left


def _recordings() -> tuple[int, int]:
    folder = _state() / "computer-use"
    # ``locks`` belongs to what runs now.
    return _remove([path for name in ("video", "audio") for path in _children(folder / name)])


_CLEAR: dict[str, Callable[[], tuple[int, int]]] = {
    "former": _former, "snapshots": _snapshots, "backups": _backups, "trash": _trash, "caches": _caches,
    "logs": _logs, "browser": _recordings,
}


__all__ = ["ClearError", "TRASH_KEPT_SECONDS", "clear", "clearable", "running"]
