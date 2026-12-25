"""What is remembered of the person's own computers.

``own-computers.json`` holds, per paired computer, what is shared with it,
what both had when they were last the same, which items the person keeps
apart, and how the last run ended. ``own-computers/`` holds what only this
computer can use for a while: ``runs/`` the content each run replaced, so
that it can be undone, ``moves/`` the conversations on their way from here
or to here, ``arriving/`` and ``leaving/`` their files.

A run can hold a former key, so only the person can read these files.
"""
from __future__ import annotations

import json
import logging
import re
import secrets
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Optional

from openprogram.host._platform import changes
from openprogram.host._platform.filesystem import PRIVATE_DIRECTORY_MODE, read_json_or_none, remove_tree
from openprogram.host.machines import canonical_id, list_machines
from openprogram.state import paths
from openprogram.state.files.private import _private_atomic_update, _private_file_lock

_log = logging.getLogger(__name__)

FILE = "own-computers.json"
FOLDER = "own-computers"
#: So many runs can be undone, on each computer.
RUNS_KEPT = 20
#: So many conversations that went on elsewhere are known, to take the place of the old one when they come back.
LEFT_KEPT = 500
#: Signalled when anything a page shows of it changed.
TOPIC = "own.computers"
_ID = re.compile(r"[0-9]{8}-[0-9]{6}-[0-9a-f]{6}")
_writing = threading.RLock()
_told: dict[tuple[str, int, int], dict[str, Any]] = {}


def new_id() -> str:
    return time.strftime("%Y%m%d-%H%M%S-") + secrets.token_hex(3)


def is_id(value: Any) -> bool:
    return isinstance(value, str) and _ID.fullmatch(value) is not None


def folder(name: str) -> Path:
    place = paths.get_state_dir() / FOLDER / name
    if not place.is_dir():
        place.mkdir(parents=True, exist_ok=True, mode=PRIVATE_DIRECTORY_MODE)
    return place


def _path() -> Path:
    return paths.get_state_dir() / FILE


def _read(path: Path) -> dict[str, Any]:
    found = read_json_or_none(path)
    return found if isinstance(found, dict) else {}


def write_json(path: Path, value: Any) -> None:
    text = json.dumps(value, ensure_ascii=False).encode("utf-8")
    _private_atomic_update(path, lambda _raw: text, root=paths.get_state_dir())


# --- the computers -------------------------------------------------------------

def computers() -> dict[str, dict[str, Any]]:
    return _by_current_id(_read(_path()).get("computers"))


def _by_current_id(found: Any) -> dict[str, dict[str, Any]]:
    """What is remembered of each computer under the id its entry has now: two entries that turned out to be one
    computer are one from then on (``machines.merge_machines``). Of two records the one that is on counts, then the
    one of the entry that stayed."""
    now = {earlier: machine.id for machine in list_machines() for earlier in machine.also}
    records: dict[str, dict[str, Any]] = {}
    for key, value in found.items() if isinstance(found, dict) else ():
        current = now.get(key, key)
        if isinstance(value, dict) and (current not in records or (bool(value.get("on")), key == current)
                                        > (bool(records[current].get("on")), key != current)):
            records[current] = value
    return records


def computer(machine_id: str) -> dict[str, Any]:
    return computers().get(canonical_id(machine_id)) or {}


def update_computer(machine_id: str, change: Callable[[dict[str, Any]], Any]) -> dict[str, Any]:
    """Change what is remembered of one computer, on what the file has now."""
    machine_id = canonical_id(machine_id)

    def update(document: dict[str, Any]) -> None:
        document["computers"] = _by_current_id(document["computers"])
        kept = document["computers"].get(machine_id)
        kept = document["computers"][machine_id] = kept if isinstance(kept, dict) else {}
        change(kept)
        # What is remembered of a computer that was removed is of no use any more. What was shared stays on both.
        there = {machine.id for machine in list_machines()} | {machine_id}
        for gone in document["computers"].keys() - there:
            del document["computers"][gone]

    return update_document(update)["computers"][machine_id]


def update_document(change: Callable[[dict[str, Any]], Any]) -> dict[str, Any]:
    document: dict[str, Any] = {}

    def update(raw: bytes | None) -> bytes:
        nonlocal document
        try:
            found = json.loads(raw) if raw else {}
        except ValueError:
            found = {}
        document = found if isinstance(found, dict) else {}
        if not isinstance(document.get("computers"), dict):
            document["computers"] = {}
        change(document)
        return json.dumps(document, ensure_ascii=False, indent=1).encode("utf-8")

    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    _private_atomic_update(path, update, root=path.parent)
    changes.signal(TOPIC)
    return document


def installation() -> str:
    """A name for this installation, by which another computer recognizes it. Made at the first question."""
    found = _read(_path()).get("installation")
    if isinstance(found, str) and found:
        return found
    return update_document(lambda document: document.setdefault("installation", secrets.token_hex(8)))["installation"]


# --- the runs ------------------------------------------------------------------

def _run_path(run_id: str) -> Path:
    if not is_id(run_id):
        raise LookupError(run_id)
    return folder("runs") / f"{run_id}.json"


def run(run_id: str) -> Optional[dict[str, Any]]:
    return _read(_run_path(run_id)) or None


def save_run(value: dict[str, Any]) -> None:
    write_json(_run_path(value["id"]), value)


def told_runs(tell: Callable[[dict[str, Any]], dict[str, Any]]) -> list[dict[str, Any]]:
    """What ``tell`` says of each run, the newest first. A run holds whole skills, and pages ask often, so an answer is
    kept as long as its file is the same."""
    said = {}
    for path in sorted(folder("runs").glob("*.json"), reverse=True):
        if not is_id(path.stem):
            continue
        try:
            facts = path.stat()
        except OSError:
            continue
        at = (str(path), facts.st_mtime_ns, facts.st_size)
        told = _told.get(at)
        if told is None and (found := _read(path)):
            told = tell(found)
        if told is not None:
            said[at] = told
    _told.clear()
    _told.update(said)
    return list(said.values())


def _forget_old_runs() -> None:
    for path in sorted(folder("runs").glob("*.json"), reverse=True)[RUNS_KEPT:]:
        for old in (path, path.with_name(path.name + ".bak")):
            try:
                old.unlink(missing_ok=True)
            except OSError:
                _log.debug("%s was not removed", old, exc_info=True)


@contextmanager
def changing_items() -> Iterator[None]:
    """Held while items are written here, by this process or another one.

    A process that ended in the middle of an item left that item's former
    content in its run: it is put back first.
    """
    marker = folder("runs") / "writing"
    with _writing, _private_file_lock(marker, root=paths.get_state_dir(), timeout=60.0):
        _put_back(marker)
        yield
        _forget_old_runs()


def _put_back(marker: Path) -> None:
    from . import items

    try:
        found = run(marker.read_text(encoding="utf-8").strip())
    except (OSError, LookupError):
        found = None
    for row in (found or {}).get("rows") or ():
        if row.get("state") == "writing":
            try:
                items.put_back(row)
                row["state"] = "put_back"
            except Exception:  # noqa: BLE001 - the next comparison shows it as different
                _log.warning("%s was not put back", row["id"], exc_info=True)
                row["state"] = "failed"
            save_run(found)
    marker.unlink(missing_ok=True)


class Run:
    """The items one run writes on this computer, each saved before it is written."""

    def __init__(self, run_id: str, machine_id: str, name: str) -> None:
        self.value: dict[str, Any] = run(run_id) or {
            "id": run_id, "machine_id": machine_id, "name": name, "at": time.time(), "rows": []}

    def write(self, ident: str, before: Any, content: Any, facts: dict[str, Any]) -> dict[str, Any]:
        from . import items

        row = {**facts, "id": ident, "before": before, "state": "writing"}
        self.value["rows"].append(row)
        self.save()
        marker = folder("runs") / "writing"
        marker.write_text(self.value["id"], encoding="utf-8")
        try:
            items.write(ident, content)
        except BaseException:
            self.value["rows"].remove(row)
            try:
                items.put_back(row)
            finally:
                self.save()
                marker.unlink(missing_ok=True)
            raise
        row["state"] = "done"
        self.save()
        marker.unlink(missing_ok=True)
        return row

    def save(self) -> None:
        if self.value["rows"] or self.value.get("sent"):
            save_run(self.value)
        else:
            _run_path(self.value["id"]).unlink(missing_ok=True)


# --- the conversations on their way ----------------------------------------------

def note_left(to: str, session_id: str, last: int) -> None:
    """Conversation ``session_id`` here goes on as ``to`` on another computer; ``last`` is its last message."""
    def change(document: dict[str, Any]) -> None:
        left = document.get("left")
        left = document["left"] = left if isinstance(left, dict) else {}
        left[to] = {"session_id": session_id, "last": last}
        for old in list(left)[:-LEFT_KEPT]:
            del left[old]
    update_document(change)


def left_as(to: str) -> dict[str, Any]:
    found = (_read(_path()).get("left") or {}).get(to) if to else None
    return found if isinstance(found, dict) else {}


def move(move_id: str) -> Optional[dict[str, Any]]:
    return (_read(folder("moves") / f"{move_id}.json") or None) if is_id(move_id) else None


def save_move(value: dict[str, Any]) -> None:
    write_json(folder("moves") / f"{value['id']}.json", value)
    changes.signal(TOPIC)


def moves() -> list[dict[str, Any]]:
    """The moves of the last weeks, the newest first."""
    return [found for path in sorted(folder("moves").glob("*.json"), reverse=True)
            if is_id(path.stem) and (found := _read(path))]


def forget_move(move_id: str) -> None:
    if is_id(move_id):
        (folder("moves") / f"{move_id}.json").unlink(missing_ok=True)
        changes.signal(TOPIC)


def forget_old(name: str, seconds: float, before: Callable[[Path], None] = lambda _path: None) -> None:
    """Remove what nobody asked about for so long from ``arriving``, ``leaving`` or ``moves``; ``before`` is called first."""
    now = time.time()
    for path in folder(name).iterdir():
        try:
            if now - path.stat().st_mtime > seconds:
                before(path)
                remove_tree(path) if path.is_dir() else path.unlink(missing_ok=True)
        except Exception:  # noqa: BLE001 - it is tried again the next time
            _log.debug("%s was not removed", path, exc_info=True)


__all__ = ["FILE", "FOLDER", "RUNS_KEPT", "TOPIC", "Run", "changing_items", "computer", "computers", "folder",
           "forget_move", "forget_old", "installation", "is_id", "left_as", "move", "moves", "new_id", "note_left", "run", "save_move", "save_run",
           "told_runs", "update_computer", "update_document", "write_json"]
