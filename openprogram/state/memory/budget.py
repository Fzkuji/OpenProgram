"""Each memory's daily cap on organizing.

Writing is bounded per conversation (a step cap per run, one batch at a
time), so a write never needs a daily limit, and stopping it would lose
nothing but delay everything. Organizing is the open-ended part: a pass
over changed Topics, nightly regrouping, repairs. A fault there (a model
that keeps failing a check, a pass that keeps finding work) costs tokens
nobody sees, so each memory (the personal one, each project's, each
Agent's) has its own daily budget for it, ``memory.organize.daily_tokens``
(3M by default, 0 for none). A busy project reaching it leaves the others
untouched; its organizing waits for the next local day and resumes where it
stopped, with the files it did not reach first.

The count is the memory's own run history (``agent-history.jsonl`` in its
runtime directory), which records every run's tokens, failed runs
included, so no other layer is asked.
"""
from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_DAILY_TOKENS = 3_000_000

#: The run stages that count as organizing.
ORGANIZE_STAGES = ("organize", "regroup")


def _day_start(now: float) -> float:
    return datetime.fromtimestamp(now).replace(
        hour=0, minute=0, second=0, microsecond=0).timestamp()


def next_day(now: float | None = None) -> float:
    """When the cap resets: the next local midnight."""
    now = time.time() if now is None else now
    return (datetime.fromtimestamp(_day_start(now)) + timedelta(days=1)).timestamp()


def daily_limit(config: dict[str, Any] | None = None) -> int:
    from .management.config import load_memory_config

    return load_memory_config(config).organize_daily_tokens


def _counts(stage: Any) -> bool:
    return isinstance(stage, str) and stage.startswith(ORGANIZE_STAGES)


def organized_today(memory_dir: Path, *, now: float | None = None) -> int:
    """Tokens this memory's organizing runs used since local midnight."""
    from .workspace_layout import runtime_dir

    now = time.time() if now is None else now
    since = _day_start(now)
    path = runtime_dir(Path(memory_dir)) / "agent-history.jsonl"
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return 0
    total = 0
    # Newest last: read back until the day began.
    for line in reversed(lines):
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict):
            continue
        ts = entry.get("ts")
        if isinstance(ts, (int, float)) and ts < since:
            break
        if _counts(entry.get("stage")):
            total += int(entry.get("input_tokens") or 0) + int(entry.get("output_tokens") or 0)
    return total


def organize_capped(memory_dir: Path, *, now: float | None = None,
                    config: dict[str, Any] | None = None) -> bool:
    """True while this memory has used today's organizing budget. Never raises."""
    try:
        limit = daily_limit(config)
        if limit <= 0:
            return False
        spent = organized_today(memory_dir, now=now)
    except Exception as exc:  # noqa: BLE001 - an unreadable history never stops memory
        logger.debug("memory organize budget unavailable: %s", exc)
        return False
    if spent >= limit:
        logger.info("memory %s: organizing used %d of %d tokens today; waiting for tomorrow",
                    memory_dir, spent, limit)
        return True
    return False


__all__ = ["DEFAULT_DAILY_TOKENS", "ORGANIZE_STAGES", "daily_limit", "next_day",
           "organize_capped", "organized_today"]
