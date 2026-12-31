"""The last measurement, the conversations by size and the space the disk has left.

:func:`measure_soon` has the Utility host's ``storage`` process walk the state
directory; :func:`cancel` ends that. The result is kept in
``cache/storage.json``, so a page shows sizes at once and says how old they
are. What is deleted meanwhile is taken off the kept sizes (:func:`cleared`).
A terminal measures in its own process (:func:`measure_here`).
"""
from __future__ import annotations

import logging
import os
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from openprogram.host._platform.filesystem import read_json_or_none, write_json_atomic
from openprogram.state.free_space import free_space

from .categories import APP_DATA, ATTACHMENTS, CATEGORIES, CONVERSATIONS

_log = logging.getLogger(__name__)

SCHEMA = 1
KEPT_FILE = "cache/storage.json"
#: A page that opens has older sizes measured again.
OLD_AFTER = 24 * 3600

_lock = threading.Lock()
_running: "_Run | None" = None
#: Why the last measurement gave no sizes: ``{"code", "message"}``.
_failed: dict[str, str] | None = None
#: The last result when it could not be written, as on a full disk, with its state directory.
_unwritten: tuple[Path, dict[str, Any]] | None = None

_ENDED = {
    "cancelled": "The measurement was cancelled.",
    "interrupted": "OpenProgram stopped before the measurement was finished.",
    "crashed": "The process that measures ended before it was finished. The log says more.",
}


class _Run:
    def __init__(self) -> None:
        self.started_at = time.time()
        self.host: Any = None
        self.cancelled = False
        #: Something was cleared after it began, so what it counts may be gone.
        self.outdated = False


def _state() -> Path:
    from openprogram.state.paths import get_state_dir

    return Path(get_state_dir())


def app_data_folder() -> str | None:
    """Where the desktop App of this profile keeps its own data; None for a state directory it does not use."""
    from openprogram.state.paths import get_active_profile

    home = Path.home()
    if get_active_profile() or _state() != home / ".openprogram":
        return None
    if sys.platform == "win32":
        base = os.environ.get("APPDATA") or str(home / "AppData" / "Roaming")
    elif sys.platform == "darwin":
        base = str(home / "Library" / "Application Support")
    else:
        base = os.environ.get("XDG_CONFIG_HOME") or str(home / ".config")
    folder = os.path.join(base, "openprogram-desktop")
    return folder if os.path.isdir(folder) else None


# -- measuring --------------------------------------------------------------------

def kept() -> dict[str, Any] | None:
    """The last measurement, or None before the first."""
    state = _state()
    if _unwritten is not None and _unwritten[0] == state:
        return _unwritten[1]
    found = read_json_or_none(state / KEPT_FILE)
    return found if isinstance(found, dict) and found.get("schema") == SCHEMA else None


def _keep(result: dict[str, Any]) -> None:
    global _unwritten
    state = _state()
    try:
        (state / KEPT_FILE).parent.mkdir(parents=True, exist_ok=True)
        write_json_atomic(state / KEPT_FILE, result, mode=0o600)
        _unwritten = None
    except OSError:
        _log.info("the measured sizes could not be written; they are kept until this process ends", exc_info=True)
        _unwritten = (state, result)


def _arguments() -> dict[str, Any]:
    return {"state": str(_state()), "app_data": app_data_folder()}


def measure_here(report: Callable[[Any], object] = lambda _value: None) -> dict[str, Any]:
    """Measure in this process and keep the result."""
    from .measure import measure

    began = time.time()
    found = measure(report=report, **_arguments())
    with _lock:
        return _keep_measured(found, began)


def _keep_measured(found: dict[str, Any], began: float) -> dict[str, Any]:
    result = {"schema": SCHEMA, "measured_at": began, "stays": (kept() or {}).get("stays") or {}, **found}
    _keep(result)
    return result


def measure_soon() -> bool:
    """Begin a measurement in a process of its own; False when one goes on already."""
    global _running, _failed
    with _lock:
        if _running is not None:
            return False
        now = _running = _Run()
        _failed = None
    threading.Thread(target=_measure, args=(now,), name="storage-measure", daemon=True).start()
    return True


def _measure(now: _Run) -> None:
    global _running, _failed
    from openprogram.operations.utility_host.service import JobFailed, own_process

    failed = None
    try:
        with own_process("storage") as host:
            now.host = host
            while True:
                if now.cancelled:
                    raise JobFailed("storage.measure", "stopping")
                began, now.outdated = time.time(), False
                found = host.call("storage.measure", _arguments())
                with _lock:
                    if not now.outdated:
                        _keep_measured(found, began)
                        break
    except JobFailed as error:
        code = error.code if error.code != "stopping" else "cancelled" if now.cancelled else "interrupted"
        failed = {"code": code, "message": _ENDED.get(code) or str(error)}
    except Exception as error:  # noqa: BLE001 - whoever looks at the page is told why
        _log.warning("the disk use could not be measured", exc_info=True)
        failed = {"code": "failed", "message": f"{type(error).__name__}: {error}"}
    finally:
        with _lock:
            _failed = None if failed and failed["code"] == "cancelled" else failed
            _running = None


def cancel() -> bool:
    """End the measurement; whether there was one."""
    now = _running
    if now is None:
        return False
    now.cancelled = True
    if now.host is not None:
        now.host.begin_stop()
    return True


def running() -> dict[str, Any] | None:
    """The measurement that goes on: ``started_at``, and once it has begun the ``category`` it is at, the
    ``bytes`` and the ``files`` so far."""
    now = _running
    if now is None:
        return None
    said = now.host.progress("storage.measure") if now.host is not None else None
    return {"started_at": now.started_at, **(said or {})}


def cleared(category: str, freed: int, stays: int | None) -> None:
    """Take what was just deleted off the kept sizes. ``stays`` is what the category takes now, all of
    which clearing leaves; None when that was not counted."""
    with _lock:
        if _running is not None:
            _running.outdated = True
        result = kept()
        if result is None:
            return
        size = max(0, result["categories"].get(category, 0) - freed) if stays is None else stays
        changed = {**result, "categories": {**result["categories"], category: size}}
        if stays is not None:
            changed["stays"] = {**(result.get("stays") or {}), category: stays}
        if category == APP_DATA:
            changed["recordings"] = max(0, result.get("recordings", 0) - freed)
        _keep(changed)


# -- what is shown ----------------------------------------------------------------

def view() -> dict[str, Any]:
    """The page: the categories, largest first, the copies made before updates, the disk, and what goes on."""
    from . import clearing, update_copies

    # Looked at before the result: a measurement that ends in between is in it, not still going on.
    goes_on = running()
    result = kept()
    sizes = (result or {}).get("categories") or {}
    rows = [{
        "id": each.id, "label": each.label, "label_zh": each.label_zh, "about": each.about, "about_zh": each.about_zh,
        "loses": each.loses, "loses_zh": each.loses_zh, "lossless": each.lossless, "page": each.page,
        "bytes": sizes.get(each.id, 0),
        "clearable": clearing.clearable(each.id, result) if result and each.loses else 0,
    } for each in CATEGORIES]
    measured = (result or {}).get("measured_at")
    return {
        "directory": str(_state()), "app_data": app_data_folder(), "disk": free_space(),
        "measured_at": measured, "old": measured is None or time.time() - measured > OLD_AFTER,
        "total": sum(row["bytes"] for row in rows), "unreadable": (result or {}).get("unreadable", 0),
        "categories": sorted(rows, key=lambda row: -row["bytes"]) if result else [],
        "update_copies": [{**row, "bytes": ((result or {}).get("update_copies") or {}).get(row["name"])}
                          for row in update_copies.listed()],
        "conversations": len((result or {}).get("conversations") or {}),
        "running": goes_on, "failed": _failed, "clearing": clearing.running(),
    }


def conversations(*, offset: int = 0, limit: int = 20) -> dict[str, Any]:
    """The conversations as they were measured, largest first, from ``offset``.

    ``next`` is where the next ones begin, or None. One that was deleted since
    is left out and taken off the kept sizes.
    """
    from openprogram.runtime.context.session_database import default_db
    from openprogram.state.store.record.record import RECORD, id_of, record_at

    result = kept()
    if result is None:
        return {"rows": [], "next": None, "total": 0}
    sizes: dict[str, list[int]] = result.get("conversations") or {}
    names = sorted(sizes, key=lambda name: (-sum(sizes[name]), name))
    root = _state() / "conversations"
    catalog = default_db().catalog
    rows, gone, at = [], [], max(0, offset)
    while at < len(names) and len(rows) < limit:
        name = names[at]
        at += 1
        if not (root / name / RECORD).exists():
            gone.append(name)
            continue
        one = catalog.conversation(record_at(root / name).session_id if "%%" in name else id_of(name))
        if one is None or one.created is None or one.more.get("private") or one.more.get("private_of"):
            continue
        rows.append({
            "id": one.id, "title": one.title or "", "project": one.project, "updated_at": (one.updated or 0) / 1000,
            "archived": one.archived, "messages": one.messages,
            "bytes": sum(sizes[name]), "attachments": sizes[name][1],
        })
    if gone:
        _forget(gone)
        at -= len(gone)
    left = len(names) - len(gone)
    return {"rows": rows, "next": at if at < left else None, "total": left}


def _forget(gone: list[str]) -> None:
    with _lock:
        result = kept()
        if result is None:
            return
        measured = dict(result.get("conversations") or {})
        categories = dict(result["categories"])
        for name in gone:
            for category, size in zip((CONVERSATIONS, ATTACHMENTS), measured.pop(name, (0, 0))):
                categories[category] = max(0, categories.get(category, 0) - size)
        _keep({**result, "conversations": measured, "categories": categories})


__all__ = ["OLD_AFTER", "app_data_folder", "cancel", "cleared", "conversations", "kept", "measure_here",
           "measure_soon", "running", "view"]
