"""Which external transcripts were imported, into which session, how far.

``<state>/imports/external_sessions.json`` maps ``"<agent>:<source id>"``
to the session it became, the number of source turns written, the
fingerprint and content digest of the last one, and the time of the
source's last message. That is what lets a second import skip an
unchanged source, append the new turns of a grown one (finishing a turn
that was still running), and start a fresh session when the source was
rewound or the imported session moved on.
"""
from __future__ import annotations

import contextlib
import json
import logging
import shutil
import time
from pathlib import Path
from typing import Any, Iterator, Optional

from openprogram.host._platform.filesystem import replace_file
from openprogram.state.files.unchanged import Unchanged
from openprogram.state.store.session.files.atomic_file import atomic_write_text
from openprogram.state.store.session.files.session_lock import registry_file_lock

_log = logging.getLogger(__name__)

_FILE = "external_sessions.json"
#: The ledger as it was a while ago, read when the ledger itself cannot be.
_BACKUP = "external_sessions.backup.json"
#: How old the backup gets before a save replaces it.
_BACKUP_SECONDS = 600


class LedgerUnreadable(RuntimeError):
    """The ledger file is there and cannot be read, and neither can its backup.

    Read as empty, every synced conversation would be made a second time and
    the ledger of what is here overwritten: a sync stops instead, until the
    file is repaired or removed.
    """


def default_root() -> Path:
    from openprogram.state.paths import get_state_dir
    return get_state_dir() / "imports"


def key(agent: str, source_id: str) -> str:
    return f"{agent}:{source_id}"


class Ledger:
    def __init__(self, root: Optional[Path] = None):
        self.root = Path(root) if root else default_root()
        self.path = self.root / _FILE
        self.backup_path = self.root / _BACKUP
        self.entries: dict[str, dict[str, Any]] = {}
        #: What the file holds, so a pass that changed no entry writes nothing.
        self._saved: Optional[str] = None

    @staticmethod
    def _text(path: Path) -> Optional[str]:
        try:
            return path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None

    @classmethod
    def _read(cls, path: Path) -> Optional[dict[str, dict[str, Any]]]:
        """The entries of a ledger file; ``None`` when there is no file. Raises on one
        that is there and is not a ledger."""
        text = cls._text(path)
        return None if text is None else cls._entries(text)

    @staticmethod
    def _entries(text: str) -> dict[str, dict[str, Any]]:
        data = json.loads(text)
        entries = data.get("sources") if isinstance(data, dict) else None
        if not isinstance(entries, dict):
            raise ValueError("no sources in the ledger")
        return entries

    def load(self) -> "Ledger":
        self._saved = None
        try:
            text = self._text(self.path)
            entries = None if text is None else self._entries(text)
            self._saved = text
        except (OSError, ValueError) as error:  # json.JSONDecodeError is a ValueError
            try:
                entries = self._read(self.backup_path)
            except (OSError, ValueError):
                entries = None
            if entries is None:
                raise LedgerUnreadable(
                    f"{self.path} cannot be read ({error}) and has no readable backup; "
                    "repair or remove it to sync again") from error
            _log.warning("%s cannot be read (%s): its backup is used", self.path, error)
        self.entries = entries if entries is not None else {}
        return self

    def save(self) -> None:
        text = json.dumps({"version": 1, "sources": self.entries}, ensure_ascii=False)
        if text == self._saved:
            return
        self.root.mkdir(parents=True, exist_ok=True)
        self._keep_backup()
        atomic_write_text(self.path, text)
        self._saved = text

    def _keep_backup(self) -> None:
        """Keep the ledger about to be replaced as the backup, if it reads and the
        backup is old."""
        try:
            if time.time() - self.backup_path.stat().st_mtime < _BACKUP_SECONDS:
                return
        except OSError:
            pass  # no backup yet
        try:
            if self._read(self.path) is None:
                return
            staged = self.backup_path.with_suffix(".tmp")
            shutil.copyfile(self.path, staged)
            replace_file(staged, self.backup_path)
        except (OSError, ValueError):
            pass  # an unreadable ledger never replaces a readable backup

    def get(self, agent: str, source_id: str) -> Optional[dict[str, Any]]:
        return self.entries.get(key(agent, source_id))

    def put(self, agent: str, source_id: str, entry: dict[str, Any]) -> None:
        self.entries[key(agent, source_id)] = entry


def _read_entries(path: Path) -> dict[str, dict[str, Any]]:
    return Ledger(path.parent).load().entries


_entries_of = Unchanged(_read_entries, limit=8)


def known(root: Optional[Path] = None) -> dict[str, dict[str, Any]]:
    """The ledger's entries for a reader that changes nothing, read again only once the file
    changed. Raises :class:`LedgerUnreadable` as :meth:`Ledger.load` does."""
    try:
        return _entries_of(Ledger(root).path)
    except FileNotFoundError:
        return {}


_SCANS = "transcript_scans.json"


def load_scans(root: Optional[Path] = None) -> dict[str, dict[str, Any]]:
    """Where each transcript's summary scan stopped, keyed by path.

    A cache only: losing it costs one full rescan, so it is read and
    written without the ledger lock.
    """
    path = Path(root or default_root()) / _SCANS
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def save_scans(scans: dict[str, dict[str, Any]], root: Optional[Path] = None) -> None:
    root = Path(root or default_root())
    try:
        root.mkdir(parents=True, exist_ok=True)
        atomic_write_text(root / _SCANS, json.dumps(scans, ensure_ascii=False))
    except OSError:
        pass


@contextlib.contextmanager
def locked(root: Optional[Path] = None) -> Iterator[Ledger]:
    """The ledger, loaded under its lock and saved on the way out.

    Saved after a failure too: what the pass wrote before it failed is in the
    store, and a ledger that did not know of it would have it written again.
    """
    ledger = Ledger(root)
    ledger.root.mkdir(parents=True, exist_ok=True)
    with registry_file_lock(ledger.root, "external-imports"):
        ledger.load()
        try:
            yield ledger
        finally:
            ledger.save()
