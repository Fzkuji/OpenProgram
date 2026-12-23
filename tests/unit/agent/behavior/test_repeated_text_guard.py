"""The repeated-text guard finds the same periods as a full suffix comparison, without its cost."""
from __future__ import annotations

import random
import sys

from openprogram.runtime.agent.loop import guards
from openprogram.runtime.agent.loop.guards import _RepeatedTextGuard


def _repeated_by_definition(guard: _RepeatedTextGuard) -> bool:
    """Some period in range, repeated to the end of the tail often enough and over enough bytes."""
    tail = guard._tail
    n = len(tail)
    for period in range(guard._min_period_chars, min(guard._max_period_chars, n // guard._min_count) + 1):
        same = 0
        while same < n - period and tail[-1 - same] == tail[-1 - same - period]:
            same += 1
        count = 1 + same // period
        if count >= guard._min_count and count * len(tail[-period:].encode()) >= guard._min_total_bytes:
            return True
    return False


def test_the_same_tails_count_as_repeated_as_by_the_definition():
    rng = random.Random(7)
    found = 0
    for _ in range(600):
        alphabet = rng.choice(["ab", "abcdefgh ", "中文字符测试的", "a中-é "])
        guard = _RepeatedTextGuard(
            min_period_chars=rng.choice([4, 32]), max_period_chars=rng.choice([60, 200]),
            min_total_bytes=rng.choice([64, 1024]), min_count=rng.choice([2, 5, 8]), tail_chars=2048,
        )
        unit = "".join(rng.choice(alphabet) for _ in range(rng.randint(1, 220)))
        lead = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 100)))
        tail = (lead + unit * rng.randint(1, 30))[-2048:]
        if rng.random() < 0.3:
            tail = tail[:-3]
        guard._tail = tail
        expected = _repeated_by_definition(guard)
        found += expected
        assert guard._is_repeated_suffix() is expected
    assert 100 < found < 500


def _lines_run(guard: _RepeatedTextGuard) -> int:
    """Python lines the check executes, which counts its work without a clock."""
    lines = 0

    def trace(frame, event, _arg):
        nonlocal lines
        if frame.f_code.co_filename != guards.__file__:
            return None
        lines += event == "line"
        return trace

    before = sys.gettrace()
    sys.settrace(trace)
    try:
        guard._is_repeated_suffix()
    finally:
        sys.settrace(before)
    return lines


def test_ordinary_text_costs_no_work_per_character():
    rng = random.Random(1)
    guard = _RepeatedTextGuard()
    guard._tail = "".join(chr(0x4E00 + rng.randrange(500)) for _ in range(guard._tail_chars))
    assert _lines_run(guard) < 30
