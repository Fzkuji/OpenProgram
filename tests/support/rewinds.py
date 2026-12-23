"""What a process that was killed during a rewind leaves in the record of a conversation."""
from __future__ import annotations

from pathlib import Path

from openprogram.state.store.snapshot.checkpoint import CheckpointStore


def note_rewind(folder: Path, key: str = "key", *, status: str = "prepared", **facts) -> CheckpointStore:
    """Write a rewind as it stands in ``op`` with this status; the store that reads and recovers it."""
    journal = CheckpointStore(folder)
    journal.operations.save(key, {
        "transaction_id": "rewind_test", "idempotency_key": key, "turn_ids": [], "expected_head_id": "a1",
        "target_head_id": "a0", "target_msg_id": "u1", "status": status, "actions": [], "conflicts": [],
        "unavailable": [], "error": None, **facts})
    return journal
