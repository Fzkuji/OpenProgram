"""Where the summary scan of each transcript stopped (``service.summaries``): a cache, nothing else.

``<state>/imports/transcript_scans.json``. A listing opens thousands of files,
most of which stand as they were.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Optional

from openprogram.state.store.session.files.atomic_file import atomic_write_text
from openprogram.state.store.session.files.session_lock import registry_file_lock


def default_root() -> Path:
    from openprogram.state.paths import get_state_dir
    return get_state_dir() / "imports"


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
