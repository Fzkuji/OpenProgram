"""How the Worker's work is charged to what asked for it."""
from __future__ import annotations

from scripts.testing.perf import work_paths
from scripts.testing.perf.work_counter import OWN, Counts


def test_work_that_no_request_is_charged_for_is_in_the_total() -> None:
    """A listener of the Worker's own can read a conversation again while a message waits for it."""
    counts = Counts()
    counts.unasked = "background"
    with counts.at_work("send"):
        counts.add("files_opened", 2, "log.py read")
    counts.add("files_opened", 3, "log.py read")
    with counts.at_work(OWN):
        counts.add("files_opened", 5, "counter.py read")

    assert counts.take("send")["files_opened"] == {"log.py read": 2}
    assert counts.take_all() == {"files_opened": {"log.py read for send": 2, "log.py read for background": 3}}


def test_an_idle_worker_is_judged_by_its_quietest_stretch() -> None:
    windows = [{"sql_statements": {"queue": 90}}, {"sql_statements": {"queue": 7}, "files_opened": {"lock": 1}},
               *[{"sql_statements": {"queue": 5}, "files_opened": {"lock": 2}}] * 4]
    assert work_paths._idle(windows) == {"sql_statements": {"queue": 5}, "files_opened": {"lock": 1}}
