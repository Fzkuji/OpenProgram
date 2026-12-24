"""What was brought over, kept so that it can be updated and undone.

``imports/app-setup.json`` holds, per item, the digest of its source and of
the copy made of it (a source that changed is offered as an update, one that
did not is not offered again); the digests of the memories; and the last
imports with what each replaced. A folder an import replaced is kept in
``imports/backups/<import>/`` as long as the import is listed. The file can
hold a server's former configuration, so only the person can read it.
"""
from __future__ import annotations

import json
import secrets
import time
from pathlib import Path
from typing import Any

from openprogram.host._platform.filesystem import move_folder, read_json_or_none, remove_tree
from openprogram.state import paths
from openprogram.state.files.private import _private_atomic_update

LEDGER = Path("imports") / "app-setup.json"
BACKUPS = Path("imports") / "backups"
#: So many imports are listed, and can be undone.
KEPT_RUNS = 20


class Journal:
    def __init__(self) -> None:
        kept = read_json_or_none(paths.get_state_dir() / LEDGER)
        self.data: dict[str, Any] = kept if isinstance(kept, dict) else {}
        #: The ids the other apps have now; of a hook, only its content tells whether it changed.
        self.listed: frozenset[str] = frozenset()
        #: The listed item that gets a name as a slash command, by that name in lower case.
        self.promised: dict[str, Any] = {}

    def _part(self, name: str, empty: Any) -> Any:
        if not isinstance(self.data.get(name), type(empty)):
            self.data[name] = empty
        return self.data[name]

    @property
    def items(self) -> dict[str, dict[str, Any]]:
        """Per item: ``source`` and ``written`` digests, its ``target``, and ``removed`` once undone."""
        return self._part("items", {})

    @property
    def memory(self) -> dict[str, list[str]]:
        """Per memory item the digests of the records brought over: the memory
        agents rewrite the text, so what is here cannot be compared with the source."""
        return self._part("memory", {})

    @property
    def runs(self) -> list[dict[str, Any]]:
        return self._part("runs", [])

    def save(self) -> None:
        for run in self.runs[:-KEPT_RUNS]:
            folder = paths.get_state_dir() / BACKUPS / str(run["id"])
            if folder.is_dir():
                remove_tree(folder, ignore_errors=True)
        self.data["runs"] = self.runs[-KEPT_RUNS:]
        path = paths.get_state_dir() / LEDGER
        path.parent.mkdir(parents=True, exist_ok=True)
        text = json.dumps(self.data, ensure_ascii=False, indent=1).encode("utf-8")
        _private_atomic_update(path, lambda _raw: text, root=paths.get_state_dir())


class Run:
    """One import while it runs. It is saved item by item: one the worker is
    stopped in the middle of is listed with what it had copied, and can be undone."""

    def __init__(self, journal: Journal) -> None:
        self.journal = journal
        self.id = time.strftime("%Y%m%d-%H%M%S-") + secrets.token_hex(3)
        self.results: list[dict[str, Any]] = []
        self.conversations: list[dict[str, Any]] = []
        self._backups = 0
        self._row: dict[str, Any] | None = None

    def set_aside(self, folder: Path) -> str:
        """Move ``folder`` into this import's backups; its name there."""
        self._backups += 1
        kept = paths.get_state_dir() / BACKUPS / self.id / str(self._backups)
        kept.parent.mkdir(parents=True, exist_ok=True)
        move_folder(folder, kept)
        return f"{self.id}/{self._backups}"

    def add(self, result: dict[str, Any]) -> None:
        """An item was copied."""
        self.results.append(result)
        self.save()

    def save(self) -> None:
        """List the import, when it changed something, and save."""
        if self._row is None and (self.results or self.conversations):
            self._row = {"id": self.id, "at": time.time(), "results": self.results,
                         "conversations": self.conversations}
            self.journal.runs.append(self._row)
        self.journal.save()


def backup_folder(name: str) -> Path:
    return paths.get_state_dir() / BACKUPS / name
