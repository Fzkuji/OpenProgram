"""A long view's rows are counted on several threads, a short one's where the caller is."""
from __future__ import annotations

import threading

from openprogram.runtime.context.compaction import view


def _rows(n: int) -> list[list[dict]]:
    return [[{"role": "user", "content": f"message {i} " * (i % 7 + 1)}] for i in range(n)]


def test_the_counts_are_the_same_and_in_order_whichever_way_they_are_made():
    rows = _rows(view.COUNT_TOGETHER_FROM * 3)
    one_by_one = [view.estimate_history_tokens(row) for row in rows]
    assert view._count_each(rows) == one_by_one
    assert len(set(one_by_one)) > 1


def test_a_short_view_starts_no_thread_and_a_long_one_leaves_none(monkeypatch):
    seen: set[str] = set()
    real = view.estimate_history_tokens

    def counting(row):
        seen.add(threading.current_thread().name)
        return real(row)

    monkeypatch.setattr(view, "estimate_history_tokens", counting)
    view._count_each(_rows(view.COUNT_TOGETHER_FROM - 1))
    assert seen == {threading.current_thread().name}
    seen.clear()
    view._count_each(_rows(view.COUNT_TOGETHER_FROM))
    assert seen and all(name.startswith("openprogram-token-count") for name in seen)
    assert not [t for t in threading.enumerate() if t.name.startswith("openprogram-token-count")]
