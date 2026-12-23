"""The conversion of a long conversation costs what its length says, and holds only one conversation at a time."""
from __future__ import annotations

import time
import tracemalloc
from pathlib import Path

from openprogram.operations.convert_records import convert_some
from openprogram.state.store.record import Record
from tests.support.old_conversations import folder, write_long


def _cpu(state: Path, turns: int) -> float:
    nodes = write_long(state, "long", turns)
    began = time.process_time()
    result, = convert_some(state).results
    assert result.state == "converted", result
    return (time.process_time() - began) / nodes


def test_the_work_for_a_message_does_not_grow_with_the_conversation(tmp_path: Path) -> None:
    _cpu(tmp_path / "first", 20)        # what is loaded once
    short, long = (min(_cpu(tmp_path / f"{turns}.{again}", turns) for again in range(2)) for turns in (100, 800))
    assert long < 2 * short, (long, short)
    # At most 3 minutes for the 176,000 messages and calls of a profile of 500 conversations.
    assert long < 0.001, long


def test_the_record_is_far_smaller_than_the_log(tmp_path: Path) -> None:
    write_long(tmp_path, "long", 200)
    log = (folder(tmp_path, "long") / "main.jsonl").stat().st_size
    convert_some(tmp_path)
    assert (tmp_path / "conversations/long/record.sqlite").stat().st_size < log / 3


def test_memory_follows_the_largest_conversation_and_not_their_number(tmp_path: Path) -> None:
    peaks = []
    for number in (1, 5):
        state = tmp_path / str(number)
        for at in range(number):
            write_long(state, f"long{at}", 100)
        tracemalloc.start()
        try:
            convert_some(state)
            peaks.append(tracemalloc.get_traced_memory()[1])
        finally:
            tracemalloc.stop()
    size = (state / "conversations-before/long0/main.jsonl").stat().st_size
    assert peaks[1] < 1.3 * peaks[0]
    # The largest log of the profile, 2.3 GB with 60 MB of present content, needs 1.2 GB; the process may have 2 GB.
    assert peaks[0] < 10 * size, (peaks[0], size)


def test_a_record_is_closed_when_the_next_conversation_begins(tmp_path: Path) -> None:
    for at in range(3):
        write_long(tmp_path, f"long{at}", 3)
    convert_some(tmp_path)
    for at in range(3):
        assert [path.name for path in sorted((tmp_path / f"conversations/long{at}").iterdir())] == ["record.lock", "record.sqlite"]
        assert Record(tmp_path / f"conversations/long{at}").is_whole()
