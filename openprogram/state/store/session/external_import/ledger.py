"""Which external transcripts were imported, into which session, how far.

``<state>/imports/external_sessions.json`` maps ``"<agent>:<source id>"``
to the session it became, the number of source turns written, the
fingerprint and content digest of the last one, and the time of the
source's last message. That is what lets a second import skip an
unchanged source, append the new turns of a grown one (finishing a turn
that was still running), and start a fresh session when the source was
rewound or the imported session moved on.

Each change to an entry is appended to ``external_sessions.journal.jsonl``
as it is made, and the journal is folded into the ledger and removed when
the pass saves it: a pass ended in the middle, even by a kill, loses none
of what it recorded. The session a source becomes has an id made from the
source (``session_id_for``), so making it a second time is the same
session, never a copy.
"""
from __future__ import annotations

import contextlib
import json
import logging
import shutil
import time
import uuid
from pathlib import Path
from typing import Any, Iterator, Optional

from openprogram.host._platform.filesystem import replace_file
from openprogram.state.files.unchanged import Unchanged
from openprogram.state.store.session.files.atomic_file import atomic_write_text
from openprogram.state.store.session.files.session_lock import registry_file_lock

_log = logging.getLogger(__name__)

_FILE = "external_sessions.json"
#: The entries changed since the ledger was last saved, one JSON line each.
_JOURNAL = "external_sessions.journal.jsonl"
#: Session ids of imported conversations are made in this namespace.
_SESSIONS = uuid.UUID("6f1c3d2e-8a47-5b19-9c0e-2d4f7a8b1e53")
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


def session_id_for(agent: str, source_id: str, after: Optional[str] = None) -> str:
    """The id of the session a source is imported into: the same each time it is made.

    A pass ended between making the session and recording it makes it again
    on the next pass, into the same session, whose turns are written by id.
    ``after`` is the session the source went to before (rewound, or its
    session gone), so a second session for one source has an id of its own.
    Sessions imported before ids were made this way keep the ids they have.
    """
    name = key(agent, source_id) if not after else f"{key(agent, source_id)} after {after}"
    return f"local_{uuid.uuid5(_SESSIONS, name)}"


class Ledger:
    def __init__(self, root: Optional[Path] = None):
        self.root = Path(root) if root else default_root()
        self.path = self.root / _FILE
        self.backup_path = self.root / _BACKUP
        self.journal_path = self.root / _JOURNAL
        self.entries: dict[str, dict[str, Any]] = {}
        #: Open while a pass holds the ledger: each ``put`` is appended to it.
        self._journal = None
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
        self._replay()
        return self

    def _replay(self) -> None:
        """Apply what a pass recorded after the ledger was last saved."""
        try:
            text = self.journal_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return
        except (OSError, UnicodeDecodeError):
            _log.warning("%s cannot be read: its conversations are read again", self.journal_path,
                         exc_info=True)
            return
        for line in text.splitlines():
            try:
                change = json.loads(line)
            except ValueError:
                continue  # cut off by a kill: its conversation is read again
            if (isinstance(change, dict) and isinstance(change.get("key"), str)
                    and isinstance(change.get("entry"), dict)):
                self.entries[change["key"]] = change["entry"]

    def open_journal(self) -> None:
        """Record each ``put`` from now on as it is made, until ``save``."""
        self.root.mkdir(parents=True, exist_ok=True)
        journal = open(self.journal_path, "a+", encoding="utf-8", newline="\n")  # noqa: SIM115 - closed by save
        if journal.tell():
            journal.seek(journal.tell() - 1)
            ended = journal.read(1) == "\n"
            if not ended:
                journal.write("\n")  # a line cut off by a kill stays a line of its own
        self._journal = journal

    def save(self) -> None:
        text = json.dumps({"version": 1, "sources": self.entries}, ensure_ascii=False)
        if text != self._saved:
            self.root.mkdir(parents=True, exist_ok=True)
            self._keep_backup()
            atomic_write_text(self.path, text)
            self._saved = text
        self._end_journal()

    def _end_journal(self) -> None:
        """Remove the journal, once what it holds is in the ledger file."""
        journal, self._journal = self._journal, None
        if journal is not None:
            journal.close()
        try:
            self.journal_path.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            _log.debug("%s not removed: it is applied again", self.journal_path, exc_info=True)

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
        name = key(agent, source_id)
        self.entries[name] = entry
        if self._journal is not None:
            self._journal.write(json.dumps({"key": name, "entry": entry}, ensure_ascii=False) + "\n")
            self._journal.flush()  # in the operating system's hands: a kill of this process keeps it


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
#: Guards that file: the Utility host, the Worker and the CLI may list at once.
_SCANS_LOCK = "transcript-scans"


def _read_scans(root: Path) -> dict[str, dict[str, Any]]:
    try:
        data = json.loads((root / _SCANS).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def load_scans(root: Optional[Path] = None) -> dict[str, dict[str, Any]]:
    """Where each transcript's summary scan stopped, keyed by path.

    A cache only: losing it costs one full rescan, so it has a lock of its
    own, held for one read or write and never during a scan.
    """
    root = Path(root or default_root())
    if not (root / _SCANS).exists():
        return {}
    try:
        with registry_file_lock(root, _SCANS_LOCK):
            return _read_scans(root)
    except OSError:  # a TimeoutError too
        return {}


def save_scans(scans: dict[str, dict[str, Any]], root: Optional[Path] = None) -> None:
    """Record how far each file was read. What another listing recorded meanwhile stays:
    a file it read further, and one this listing did not look at that still exists."""
    root = Path(root or default_root())
    try:
        with registry_file_lock(root, _SCANS_LOCK):
            merged = dict(scans)
            for path, scan in _read_scans(root).items():
                ours = scans.get(path)
                if not isinstance(scan, dict):
                    continue
                if _further(path, scan, ours) if ours is not None else Path(path).exists():
                    merged[path] = scan
            atomic_write_text(root / _SCANS, json.dumps(merged, ensure_ascii=False))
    except OSError:
        pass


def _further(path: str, scan: dict[str, Any], ours: dict[str, Any]) -> bool:
    """Whether ``scan`` is of the same file, read with the same rules, and got further."""
    offset = int(scan.get("offset") or 0)
    if (scan.get("inode"), scan.get("cleaner")) != (ours.get("inode"), ours.get("cleaner")) \
            or offset <= int(ours.get("offset") or 0):
        return False
    try:
        return offset <= Path(path).stat().st_size  # beyond it, the file was rewritten shorter since
    except OSError:
        return True


@contextlib.contextmanager
def locked(root: Optional[Path] = None) -> Iterator[Ledger]:
    """The ledger, loaded under its lock and saved on the way out.

    Saved after a failure too: what the pass wrote before it failed is in the
    store, and a ledger that did not know of it would have it written again.
    Each entry changed is in the journal as soon as it is changed, for a pass
    that does not get to the end.
    """
    ledger = Ledger(root)
    ledger.root.mkdir(parents=True, exist_ok=True)
    with registry_file_lock(ledger.root, "external-imports"):
        ledger.load()
        try:
            ledger.open_journal()
            yield ledger
        finally:
            ledger.save()
