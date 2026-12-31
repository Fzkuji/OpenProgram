"""What child processes do for the conversations: convert the old ones, and keep the records in order.

Each function works for about ``seconds`` and answers with ``more`` while something is left. It can be ended at any
moment: what it has not noted as done, it does again.
"""
from __future__ import annotations

import contextlib
import logging
import os
import sqlite3
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from openprogram.host._platform.filesystem import read_json_or_none, write_json_atomic
from openprogram.runtime.execution.store.thinning import compact, thin
from openprogram.state.store.catalog import Catalog, open_catalog, purge
from openprogram.state.store.catalog.catalog import stamp_of
from openprogram.state.store.catalog.removal import clean as clean_lists, follow
from openprogram.state.store.record import old_form, reading, removal
from openprogram.state.store.record.database import Busy, Damaged, Deleted, StoreError
from openprogram.state.store.record.record import RECORD, Record, folder_name, record_at, visit
from openprogram.state.store.record.salvage import repair

_log = logging.getLogger(__name__)

_DAY = 86_400_000
#: Milliseconds after which each is done again.
LOOK_EVERY = 50 * 60_000      # a purge that could not end is reported to its owner only when it has
COMPARE_EVERY = 7 * _DAY
CHECK_EVERY = 30 * _DAY
THIN_EVERY = _DAY
#: The owner can take the deletion of a message back this long.
DELETED_FOR = _DAY
#: The space with the messages the owner deleted, one item for each time.
#: What the keys of the operations that deleted messages begin with.
DELETIONS = "deletion:"
_STATE = ".upkeep.json"
#: The search index of the former program, beside the old conversations. It was made from their logs, and that program makes
#: it again; nothing here reads it. SQLite's two files beside it go first: without the index they mean nothing.
_FORMER_INDEX = ("search_index.sqlite-wal", "search_index.sqlite-shm", "search_index.sqlite")


def convert(state: str, first: list[str], seconds: float, rest: float = 0.0,
            starting: Callable[[Path | None], bool] | None = None) -> dict[str, Any]:
    """One step of the conversion; the ids that are records now, and whether more wait. ``convert_some`` says what
    the arguments mean."""
    from openprogram.operations.convert_records import convert_some

    step = convert_some(state, first=first, seconds=seconds, rest=rest, starting=starting)
    return {"converted": [result.now or result.id for result in step.results if result.state == "converted"], "more": step.more}


def keep(root: str, seconds: float) -> dict[str, Any]:
    """One step of the upkeep. ``repaired`` names the conversations of which something was lost."""
    return _Upkeep(Path(root), seconds).step()


class _Upkeep:
    def __init__(self, root: Path, seconds: float) -> None:
        self.root = root
        self.end = time.monotonic() + seconds
        self.repaired: list[str] = []
        self.stamps: dict[str, int] = {}    # what the catalog was made from
        noted = read_json_or_none(root / _STATE)
        noted = noted if isinstance(noted, dict) else {}
        #: When every conversation was last looked at, how far the present round is, and when each file was checked.
        self.looked: int = noted.get("looked") or 0
        self.at: str = noted.get("at") or ""
        self.checked: dict[str, int] = noted.get("checked") or {}
        #: When a round last removed the rows of runs that are long over, and whether the present one does.
        self.thinned: int = noted.get("thinned") or 0
        self.thins: bool = bool(noted.get("thins"))

    def step(self) -> dict[str, Any]:
        if not self.root.is_dir():
            return {"repaired": [], "more": False}
        catalog = open_catalog(self.root)
        more = False
        if not self.at:
            removal.finish_deletions(self.root)
            _remove_former_index(self.root)
            with contextlib.suppress(OSError):
                catalog.note_old()      # an old folder may have gone, or come back with its drive
            for id in catalog.to_check():
                if self._check(catalog, folder_name(id)):
                    catalog.checked(id)
            if _now() - (catalog.compared or 0) >= COMPARE_EVERY:
                for name in catalog.compare().unreadable:
                    self._check(catalog, name)
        if self.at or _now() - self.looked >= LOOK_EVERY:
            more = self._look_at_each(catalog)
        if not more:
            # Also after what was purged in this round. The index of many conversations takes longer than one step.
            more = clean_lists(self.root, self.end) is None
        return {"repaired": self.repaired, "more": more}

    def _look_at_each(self, catalog: Catalog) -> bool:
        """Go on with the round through all conversations; whether some are left."""
        self.stamps = catalog.stamps()
        if not self.at:
            self.thins = _now() - self.thinned >= THIN_EVERY
        names = sorted(entry.name for entry in os.scandir(self.root) if entry.name[0] != "." and entry.is_dir())
        self.checked = {name: at for name, at in self.checked.items() if name in set(names)}
        for name in names:
            if name <= self.at:
                continue
            self._look(catalog, name)
            self.at = name
            if time.monotonic() >= self.end:
                self._note()
                return True
        self.at, self.looked = "", _now()
        if self.thins:
            compact(self.root.parent)
            self.thins, self.thinned = False, _now()
        self._note()
        return False

    def _note(self) -> None:
        write_json_atomic(self.root / _STATE, {"looked": self.looked, "at": self.at, "checked": self.checked,
                                               "thinned": self.thinned, "thins": self.thins})

    def _look(self, catalog: Catalog, name: str) -> None:
        # One seen for the first time was written or converted a short while ago.
        if _now() - self.checked.setdefault(name, _now()) >= CHECK_EVERY:
            self._check(catalog, name)
        try:
            record = record_at(self.root / name)
            id, stamp, unclean, deletions = visit(record, lambda db: (
                reading.item(db, "field", "id"), stamp_of(db), reading.items(db, "clean"), reading.items(db, "op", DELETIONS)))
            # Purging cannot be undone, so one that does not say when it was made waits.
            old = {key: about["facts"] for key, about in deletions.items() if about["state"] == "done"
                   and about["facts"].get("created_at") and _now() - about["facts"]["created_at"] * 1000 >= DELETED_FOR}
            thinned = thin(record, _now() / 1000) if self.thins else 0
            if unclean or old:
                self._finish(record, old)
            elif thinned:
                record.rest()
                catalog.update(record)
            elif id is not None and self.stamps.get(id, -1) < stamp:
                catalog.update(record)      # its writer ended before it told the catalog
        except (Deleted, FileNotFoundError):
            pass
        except Damaged:
            self._check(catalog, name)
        except (StoreError, OSError, sqlite3.Error):
            _log.warning("%s is looked at again in an hour", name, exc_info=True)

    @staticmethod
    def _finish(record: Record, old: dict[str, Any]) -> None:
        """What was removed goes for good."""
        from openprogram.runtime.permissions.audit import forget_event_text

        if old:
            forget_event_text(record.folder)        # first: until the operation says purged, all of this is repeated
        try:
            for key, about in old.items():
                purge(record, about.get("deleted") or [])
                with record.write() as w:       # said by the purge already, except of messages that are not there
                    w.put("op", key, {**w.get("op", key), "state": "purged", "facts": {}})
            if not old and removal.clean(record):
                follow(record)      # whoever purged it may have ended before the catalog and the index heard of it
        finally:
            record.rest()

    def _check(self, catalog: Catalog, name: str) -> bool:
        """Let SQLite read the whole file, repair it when it finds damage, and remove files no message names.

        ``False`` when another process was in the way.
        """
        folder = self.root / name
        try:
            try:
                whole = visit(folder, lambda db: db.execute("PRAGMA quick_check(1)").fetchone()[0]) == "ok"
            except Damaged:
                whole = False
            if not whole:
                lost = repair(folder).lost
                _log.error("%s was damaged and is repaired; %d messages are lost", folder / RECORD, len(lost))
                id = record_at(folder).session_id
                catalog.compare([id])
                self.repaired.append(id)
            record = record_at(folder)
            if os.path.isdir(record.files.folder):
                removal.sweep_files(record)
                record.rest()
            self.checked[name] = _now()
        except (Deleted, FileNotFoundError):
            pass
        except (Busy, StoreError, OSError, sqlite3.Error):
            _log.warning("%s could not be checked", folder / RECORD, exc_info=True)
            return False
        return True


def _remove_former_index(root: Path) -> None:
    """Once no old conversation waits: gigabytes, and the text of messages that were deleted since."""
    files = [path for name in _FORMER_INDEX if (path := root.parent / old_form.PROJECTS / name).is_file()]
    try:
        if not files or old_form.due(root) is not None:
            return
        for path in files:
            path.unlink(missing_ok=True)
    except OSError:
        _log.warning("the search index of the former program is removed in an hour", exc_info=True)


def _now() -> int:
    return time.time_ns() // 1_000_000


__all__ = ["convert", "keep"]
