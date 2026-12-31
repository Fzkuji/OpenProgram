"""Online orchestration for incremental memory-workspace maintenance."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

from ..management import MemoryConfig
from ..management.transaction import BatchCommit
from .state import (
    RuntimeStateStore,
    ChatTurn,
    should_global_manage,
    should_incremental_write,
    should_local_reorganize,
)


def unwritten_turns(
    records: list[ChatTurn], marked_ids: set[str] | frozenset[str],
) -> list[ChatTurn]:
    """Every unmarked record on the branch, preserving chronological order.

    Does not stop at the newest marked record, so an unmarked earlier turn
    (e.g. after a partial cross-layer write or merged branch) is never stranded.
    """
    return [record for record in records if record.message_id not in marked_ids]


def _parse(value: str | None) -> datetime | None:
    """An ISO 8601 stamp as an aware datetime, or None if it is not one.

    A date-only stamp — what a written record carries — parses naive,
    and subtracting a naive datetime from an aware ``now`` raises, so
    anything without an offset is read as UTC.
    """
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


class OnlineMemoryRuntime:
    def __init__(
        self,
        memory_dir: Path,
        *,
        token_counter: Callable[[str], int],
        token_threshold: int = 8_000,
        turn_threshold: int = 0,
        local_batch_threshold: int = 20,
        local_token_threshold: int = 300_000,
        memory_config: MemoryConfig | None = None,
    ):
        self.memory_dir = Path(memory_dir)
        self.store = RuntimeStateStore(self.memory_dir)
        self.token_counter = token_counter
        self.token_threshold = token_threshold
        self.turn_threshold = max(0, int(turn_threshold))
        self.local_batch_threshold = local_batch_threshold
        self.local_token_threshold = local_token_threshold
        self.memory_config = memory_config or MemoryConfig()

    def pending(
        self,
        records: list[ChatTurn],
        marked_ids: set[str] | frozenset[str] = frozenset(),
    ) -> list[ChatTurn]:
        return unwritten_turns(records, marked_ids)

    def process(
        self,
        records: list[ChatTurn],
        writer,
        *,
        marked_ids: set[str] | frozenset[str] = frozenset(),
        mark=None,
        validate: Callable[[], None] | None = None,
        now: datetime | None = None,
        force: bool = False,
        history_message: str = "memory: incremental transaction",
    ) -> bool:
        """Write one batch: the writer, the source marks, one commit.

        Writing never organizes. The write is counted here, and the
        organize pass (``writing.organize_changed``) reads those counters
        from the scheduler and the idle watcher, so a write costs the same
        however large the memory has grown.
        """
        now = now or datetime.now(timezone.utc)
        batch = tuple(self.pending(records, marked_ids))
        if not batch:
            return False
        token_count = sum(self.token_counter(record.content) for record in batch)
        last_timestamp = max(
            (
                stamp for stamp in
                (_parse(record.timestamp) for record in batch)
                if stamp is not None
            ),
            default=now,
        )
        if not force and not should_incremental_write(
            token_count,
            last_timestamp,
            now,
            token_threshold=self.token_threshold,
            idle_after=timedelta(minutes=self.memory_config.writer_idle_minutes),
            unprocessed_turns=len(batch),
            turn_threshold=self.turn_threshold,
        ):
            return False

        # Only the actual editing agent needs a staged copy. Extraction
        # and verification may wait for models without a workspace lock.
        def record_history() -> None:
            try:
                self.store.git_commit(f"{history_message} ({len(batch)} turns)")
            finally:
                # An accepted write counts even if its history commit fails.
                state = self.store.load()
                state.local_batches += 1
                state.local_tokens += token_count
                state.write_commits_since_global += 1
                self.store.save(state)

        commit = BatchCommit(
            self.memory_dir, validate or (lambda: None), record_history,
            mark=(lambda: mark(batch)) if mark is not None else None,
        )
        if writer(commit, batch) is None:
            return False
        # An installed edit finishes inside its workspace transaction. A
        # clean decline ([]), which has no install, advances here instead.
        commit.finish()
        return True

    def organize_due(self, now: datetime | None = None) -> bool:
        """Whether enough has been written since the last organize pass."""
        now = now or datetime.now(timezone.utc)
        state = self.store.load()
        return should_local_reorganize(
            state.local_batches,
            state.local_tokens,
            batch_threshold=self.local_batch_threshold,
            token_threshold=self.local_token_threshold,
        ) or should_global_manage(
            _parse(state.last_global_at),
            now,
            new_write_commits=state.write_commits_since_global,
        )
