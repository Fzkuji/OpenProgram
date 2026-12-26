"""Per-session checkpoint store.

Trusted file mutators persist a prepared receipt before writing and commit
the exact before/after digest, snapshots, operation, and bounded line stats
after success. What changed while a command ran is recorded as ``observed``,
from a snapshot of the project (``project_snapshots``) or a scan of the folder.

Modules:

* ``paths`` — directory layout + checkpoint-filename hashing.
* ``manifest`` — read/write the per-turn ``manifest.json``.
* ``store.CheckpointStore`` — prepare/commit/inspect mutation receipts and
  the legacy restore entry point used until the transactional planner lands.
* ``prompt_checkpoints`` — one recovery point per prompt, with shared blobs.
* ``restore_plan`` — target states to restore actions and report rows.
* ``gc`` — cap turn directories and checkpoints per session.

Typical usage::

    from openprogram.state.store.snapshot.checkpoint import CheckpointStore
    store = CheckpointStore(session_dir)
    store.backup_before_edit(turn_id, abs_path)
    # ... mutate abs_path ...
    store.commit_after_edit(turn_id, abs_path, after=content, operation="modify")
"""
from .store import CheckpointStore, BackupStore, MutationJournalError
from .garbage_collection import evict_old as gc_evict_old, MAX_TURNS
from .prompt_checkpoints import PromptCheckpoints

__all__ = [
    "CheckpointStore",
    "BackupStore",
    "MutationJournalError",
    "gc_evict_old",
    "MAX_TURNS",
    "PromptCheckpoints",
]
