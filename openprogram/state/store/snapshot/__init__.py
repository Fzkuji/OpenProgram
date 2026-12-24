"""Revert / record helpers — undo + concurrency safety.

Group ③ of ``store/`` (see ``store/README.md`` and
``docs/design/runtime/file-management.md``). The "undo" layer plus the guard that
keeps it trustworthy.

Contents:
  * ``checkpoint/``    — exact per-turn mutation receipts and recovery
                         snapshots used by trusted file mutators; what
                         changed around a command is marked ``observed``.
  * ``project_snapshots/`` — the project folder before and after a command,
                         in a private Git repository.
  * ``read_tracking``  — read-before-edit freshness gate: refuse to write
                         a file the agent never read / that changed on
                         disk since (Claude-Code-style).

``from openprogram.state.store.snapshot import read_tracking`` /
``from openprogram.state.store.snapshot.checkpoint import CheckpointStore``.
"""
from . import read_tracking
from .checkpoint import CheckpointStore, BackupStore, gc_evict_old, MAX_TURNS

__all__ = [
    "read_tracking",
    "CheckpointStore",
    "BackupStore",
    "gc_evict_old",
    "MAX_TURNS",
]
