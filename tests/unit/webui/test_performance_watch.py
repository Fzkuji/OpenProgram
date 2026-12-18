"""The performance log and what feeds it: loop lag, slow replies, the page's frames.

``operations/diagnostics/performance_log``, ``server_runtime/loop_lag``,
``server_runtime/slow_replies`` and ``routes/performance_frames``: lines are capped
per minute, rotate at a size, and are never written by the caller's thread.
"""
from __future__ import annotations

import json
import threading

from openprogram.interfaces.server.routes import performance_frames
from openprogram.interfaces.server.server_runtime import loop_lag, slow_replies
from openprogram.operations.diagnostics import performance_log
from openprogram.operations.diagnostics.performance_log import PerfLog, log_files


def _lines(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


# --- the log ------------------------------------------------------------------


def test_record_is_queued_and_written_by_flush(tmp_path):
    log = PerfLog(tmp_path / "performance.jsonl", start=False, clock=lambda: 1000.0)
    assert log.record("http", route="/api/x", ms=120)
    assert not (tmp_path / "performance.jsonl").exists(), "the caller never writes"
    log.flush()
    assert _lines(tmp_path / "performance.jsonl") == [{"t": 1000.0, "kind": "http", "route": "/api/x", "ms": 120}]


def test_each_kind_is_capped_per_minute_and_the_drop_is_counted(tmp_path):
    now = [600.0]
    log = PerfLog(tmp_path / "performance.jsonl", start=False, clock=lambda: now[0], per_minute={"lag": 2})
    assert [log.record("lag", ms=i) for i in range(5)] == [True, True, False, False, False]
    assert log.record("ws", ms=1), "another kind has its own cap"
    now[0] = 660.0
    assert log.record("lag", ms=9)
    log.flush()
    lag = [line for line in _lines(tmp_path / "performance.jsonl") if line["kind"] == "lag"]
    assert [line["ms"] for line in lag] == [0, 1, 9]
    assert lag[-1]["dropped_before"] == 3


def test_the_file_rotates_at_its_size_and_keeps_a_few(tmp_path):
    path = tmp_path / "performance.jsonl"
    log = PerfLog(path, start=False, max_bytes=200, backups=2, per_minute={"http": 10_000})
    for index in range(40):
        log.record("http", route="/api/" + "x" * 40, ms=index)
        log.flush()
    names = sorted(p.name for p in tmp_path.iterdir())
    assert names == ["performance.jsonl", "performance.jsonl.1", "performance.jsonl.2"]
    assert all(p.stat().st_size <= 200 for p in tmp_path.iterdir())
    files = log_files(tmp_path)
    assert [p.name for p in files] == ["performance.jsonl.2", "performance.jsonl.1", "performance.jsonl"], "oldest first"
    written = [line["ms"] for p in files for line in _lines(p)]
    assert written == sorted(written) and written[-1] == 39


def test_the_shared_record_never_raises(monkeypatch):
    class Broken:
        def record(self, *a, **k):
            raise OSError("disk gone")

    monkeypatch.setattr(performance_log, "_shared", Broken())
    assert performance_log.record("lag", ms=1) is False


# --- event-loop lag -----------------------------------------------------------


class _Clock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now


def test_a_late_wake_is_logged_with_the_looks_taken_while_late():
    clock, lines, looks = _Clock(), [], []

    def sample(thread_id):
        looks.append(thread_id)
        return {"stack": [f"openprogram/x.py:{len(looks)} busy"]}

    monitor = loop_lag.LoopLagMonitor(lambda kind, **f: lines.append((kind, f)), 7,
                                      clock=clock, sample=sample, sample_at=(0.05, 0.25))
    due = clock.now + 0.1
    monitor._due = due
    clock.now = due + 0.03
    monitor.check()
    assert looks == [], "not late enough for a look"
    clock.now = due + 0.06
    monitor.check()
    monitor.check()
    assert looks == [7], "one look per mark"
    clock.now = due + 0.3
    monitor.check()
    monitor.check()
    assert looks == [7, 7]
    assert abs(monitor.woke(due) - 0.3) < 1e-9
    kind, fields = lines[0]
    assert kind == "lag" and fields["ms"] == 300
    assert [look["at_ms"] for look in fields["looks"]] == [60, 300]
    assert fields["looks"][0]["stack"] == ["openprogram/x.py:1 busy"]


def test_an_on_time_wake_logs_nothing_and_forgets_its_looks():
    clock, lines = _Clock(), []
    monitor = loop_lag.LoopLagMonitor(lambda kind, **f: lines.append(f), 1, clock=clock,
                                      sample=lambda _t: {"stack": []})
    due = clock.now
    monitor._due = due
    clock.now = due + 0.01
    assert monitor.woke(due) is None
    assert lines == [] and monitor._looks == []
    monitor.check()  # no wake pending: nothing to look at
    assert monitor._looks == []


def test_the_outside_thread_sleeps_until_the_loop_would_be_late():
    clock = _Clock()
    monitor = loop_lag.LoopLagMonitor(lambda kind, **f: None, 1, clock=clock, interval=0.1,
                                      sample=lambda _t: {"stack": []}, sample_at=(0.05, 0.25))
    monitor._due = clock.now + 0.1
    assert abs(monitor.until_next_look() - 0.15) < 1e-9
    clock.now += 0.151
    monitor.check()
    assert abs(monitor.until_next_look() - 0.199) < 1e-9, "then until the next mark"
    clock.now += 0.2
    monitor.check()
    assert monitor.until_next_look() == 0.1, "every look is taken: until it wakes"


def test_a_look_names_other_threads_when_the_loop_only_waits(monkeypatch):
    monkeypatch.setattr(loop_lag, "thread_calls", lambda _t: ["asyncio/base_events.py:1 _run_once",
                                                              "selectors.py:2 select"])
    monkeypatch.setattr("openprogram.interfaces.server.server_runtime.loop_stall.busy_threads",
                        lambda _t: "worker in x.py:3 crunch")
    look = loop_lag.sample_loop(threading.get_ident())
    assert look["waiting"] is True and look["others"] == "worker in x.py:3 crunch"


def test_file_names_are_shortened_to_their_package():
    assert loop_lag._short("/a/site-packages/openprogram/x/y.py") == "openprogram/x/y.py"
    assert loop_lag._short("/repo/OpenProgram/openprogram/x/y.py") == "openprogram/x/y.py"
    assert loop_lag._short("/a/lib/python3.12/asyncio/events.py") == "asyncio/events.py"
    assert loop_lag._short("/a/site-packages/starlette/routing.py") == "starlette/routing.py"


# --- slow replies -------------------------------------------------------------


def test_an_unmatched_path_folds_its_ids():
    assert slow_replies.route_name({"path": "/s/0123456789abcdef0123/files/42"}) == "/s/:id/files/:id"
    assert slow_replies.route_name({"path": "/api/sessions"}) == "/api/sessions"


def test_a_slow_ws_action_is_logged(monkeypatch):
    lines = []
    monkeypatch.setattr(performance_log, "record", lambda kind, **f: lines.append((kind, f)))
    slow_replies.note_ws_action("load_session", 0.25, side=True)
    slow_replies.note_ws_action("list_projects", 0.01, side=False)
    assert lines == [("ws", {"action": "load_session", "ms": 250, "side": True})]


# --- the page's frames --------------------------------------------------------


def test_frames_keep_bounded_fields_only():
    frame = {"ms": 120.5, "blocking": 70, "route": "/chat", "at": 5,
             "scripts": [{"url": "/_next/static/chunks/a.js", "fn": "f" * 999, "pos": 10, "ms": 90,
                          "invoker": "onclick", "extra": "dropped"}] * 9}
    fields = performance_frames.frame_fields(frame)
    assert fields["ms"] == 120.5 and fields["route"] == "/chat"
    assert fields["entry"] == "long-animation-frame"
    assert len(fields["scripts"]) == performance_frames.MAX_SCRIPTS
    assert len(fields["scripts"][0]["fn"]) == 300 and "extra" not in fields["scripts"][0]
    assert performance_frames.frame_fields({"ms": "x"}) is None
    assert performance_frames.frame_fields({"ms": float("nan")}) is None
    assert performance_frames.frame_fields("junk") is None
