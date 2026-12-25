"""A small JSON document of the state folder that several processes read and change.

A read answers from memory while the file is the same. A change holds a lock
of this process and one between processes, starts from what the file says at
that moment, keeps the replaced file as its ``.bak``
(``state.files.last_good``) and writes only when something differs.
"""
from __future__ import annotations

import logging
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

_log = logging.getLogger(__name__)


class KeptDocument:
    """``{"version": 1, <table>: {...}, ...}`` in ``<state>/<name>``."""

    def __init__(self, name: str, *tables: str) -> None:
        self.name = name
        self.tables = tables
        self._lock = threading.RLock()
        self._read: Optional[tuple[tuple[Any, ...], dict[str, Any]]] = None

    def path(self) -> Path:
        from openprogram.state.paths import get_state_dir

        return Path(get_state_dir()) / self.name

    def _whole(self, value: Any) -> dict[str, Any]:
        """``value`` with every table; what is not a document counts as an empty one."""
        found = value if isinstance(value, dict) else {}
        for table in self.tables:
            if not isinstance(found.get(table), dict):
                found[table] = {}
        return found

    @staticmethod
    def _seen(path: Path) -> tuple[Any, ...]:
        info = path.stat()
        return str(path), info.st_mtime_ns, info.st_size, info.st_ino

    def read(self, missing: Optional[Callable[[], dict[str, Any]]] = None) -> dict[str, Any]:
        """The document; the shared object, not to be changed. ``missing`` answers while there is no file."""
        path = self.path()
        try:
            seen = self._seen(path)
        except OSError:
            return missing() if missing is not None else self._whole(None)
        held = self._read
        if held is not None and held[0] == seen:
            return held[1]
        from openprogram.host._platform.filesystem import retry_sharing_violation
        from openprogram.state.files.last_good import load_json

        try:
            value = load_json(path, retry_sharing_violation(path.read_bytes))
        except FileNotFoundError:
            value = None
        except OSError:
            _log.warning("%s cannot be read", path, exc_info=True)
            value = None
        document = self._whole(value)
        self._read = seen, document
        return document

    @contextmanager
    def changing(self) -> Iterator[tuple[dict[str, Any], bool]]:
        """The document for one change, and whether there was a file. Nothing is written when the block raises."""
        from openprogram.host._platform.filesystem import write_json_atomic
        from openprogram.state.files.last_good import keep_previous, load_json
        from openprogram.state.store.session.files.session_lock import registry_file_lock

        path = self.path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock, registry_file_lock(path.parent, path.stem):
            try:
                raw = path.read_bytes()
            except FileNotFoundError:
                raw = None
            document = self._whole(load_json(path, raw))
            before = repr(document)
            yield document, raw is not None
            if raw is not None and repr(document) == before:
                return
            document["version"] = 1
            keep_previous(path)
            write_json_atomic(path, document, ensure_ascii=False)
            self._read = self._seen(path), document


__all__ = ["KeptDocument"]
