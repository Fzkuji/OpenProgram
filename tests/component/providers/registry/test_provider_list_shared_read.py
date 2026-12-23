"""Readers of the provider list who ask together share one computation."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import threading
import time

from openprogram.models.listing import listing
from openprogram.state import paths


def test_readers_asking_together_share_a_read_that_begins_after_they_asked(tmp_path, monkeypatch):
    began, go_on = threading.Event(), threading.Event()
    state = {"value": "old", "reads": 0}
    asking: list[int] = []

    def compute():
        state["reads"] += 1
        value = state["value"]
        if state["reads"] == 1:
            began.set()
            assert go_on.wait(10)
        return [{"id": value}]

    monkeypatch.setattr(listing, "_list_providers", compute)
    monkeypatch.setattr(paths, "get_config_path", lambda: asking.append(1) or tmp_path / "config.json")
    with ThreadPoolExecutor(7) as pool:
        first = pool.submit(listing.list_providers)
        assert began.wait(10)
        # Changed while the first read runs: the readers after it must see it.
        state["value"] = "new"
        entered = len(asking)
        later = [pool.submit(listing.list_providers) for _ in range(6)]
        deadline = time.monotonic() + 10
        while len(asking) < entered + 6 and time.monotonic() < deadline:
            time.sleep(0.01)
        time.sleep(0.1)  # from asking for the path to standing in the queue
        go_on.set()
        assert first.result(10) == [{"id": "old"}]
        answers = [future.result(10) for future in later]
    assert answers == [[{"id": "new"}]] * 6 and state["reads"] == 2
    answers[0][0]["note"] = "mine"
    assert "note" not in answers[1][0], "each reader has rows of its own"
