"""Persistent pinned block IDs for ``topics/core.md``.

Pinned blocks are always prioritized first (in file order) when rendering
the core section of ``MEMORY.md`` under ``core_max_tokens``, and are never
dropped before unpinned paragraphs. Stored in ``<runtime_dir>/core-pins.json``
with owner-only (``0o600``) permissions.
"""
from __future__ import annotations

import json
import logging
import threading
from pathlib import Path
from typing import Iterable

from .._io import atomic_write
from ..workspace_layout import ensure_runtime_dir, runtime_dir

logger = logging.getLogger(__name__)

PINS_FILE = "core-pins.json"
PINS_SCHEMA_VERSION = 1
_LOCK = threading.Lock()


def _path(memory_dir: Path | str, *, create_dir: bool = False) -> Path:
    root = Path(memory_dir)
    base = ensure_runtime_dir(root) if create_dir else runtime_dir(root)
    return base / PINS_FILE


def _normalize_id(block_id: str) -> str:
    return str(block_id or "").strip().lstrip("^")


def _dedupe(items: Iterable[object]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for raw in items:
        if not isinstance(raw, str):
            continue
        bid = _normalize_id(raw)
        if bid and bid not in seen:
            seen.add(bid)
            result.append(bid)
    return result


def load_pinned(memory_dir: Path | str) -> list[str]:
    """Return pinned ``topics/core.md`` block IDs in persisted order.

    Missing or corrupt files read as an empty list.
    """
    path = _path(memory_dir)
    if not path.is_file():
        return []
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(payload, dict):
        return []
    raw = payload.get("pinned")
    if not isinstance(raw, list):
        return []
    return _dedupe(raw)


def _save_pinned(memory_dir: Path | str, pinned: list[str]) -> None:
    path = _path(memory_dir, create_dir=True)
    rendered = json.dumps(
        {"version": PINS_SCHEMA_VERSION, "pinned": pinned},
        ensure_ascii=False,
        indent=2,
    ) + "\n"
    atomic_write(path, rendered, mode=0o600)


def set_pinned(memory_dir: Path | str, block_id: str, pinned: bool) -> list[str]:
    """Pin or unpin ``block_id`` in ``memory_dir`` and return the updated list."""
    bid = _normalize_id(block_id)
    if not bid:
        raise ValueError("block_id is required")
    with _LOCK:
        current = load_pinned(memory_dir)
        if pinned:
            if bid not in current:
                current.append(bid)
        else:
            current = [item for item in current if item != bid]
        _save_pinned(memory_dir, current)
        return list(current)


__all__ = [
    "PINS_FILE",
    "PINS_SCHEMA_VERSION",
    "load_pinned",
    "set_pinned",
]
