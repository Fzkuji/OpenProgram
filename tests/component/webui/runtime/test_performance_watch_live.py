"""The performance log's live parts: its writer thread, the loop monitor on a
real loop, the reply middleware and the frames route in a real app."""
from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import threading
import time

from fastapi import FastAPI
from fastapi.testclient import TestClient

from openprogram.interfaces.server.routes import performance_frames
from openprogram.interfaces.server.server_runtime import loop_lag, slow_replies
from openprogram.operations.diagnostics import performance_fields, performance_log
from openprogram.operations.diagnostics.performance_log import PerfLog


def _lines(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


def test_the_writer_thread_writes_lines_soon(tmp_path):
    log = PerfLog(tmp_path / "performance.jsonl")
    try:
        log.record("frame", ms=80)
        deadline = time.monotonic() + 5
        while not (tmp_path / "performance.jsonl").exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert _lines(tmp_path / "performance.jsonl")[0]["ms"] == 80
    finally:
        log.close()


def test_the_monitor_measures_a_blocked_loop():
    lines = []

    async def main():
        watch = loop_lag.watch_running_loop(lambda kind, **f: lines.append(f))
        await asyncio.sleep(0.15)
        time.sleep(0.3)  # holds the loop
        await asyncio.sleep(0.25)
        watch.stop()

    asyncio.run(main())
    assert lines, "the blocked loop was not seen"
    worst = max(lines, key=lambda f: f["ms"])
    assert worst["ms"] >= 150
    stacks = [call for look in worst.get("looks", []) for call in look["stack"]]
    assert any("test_performance_watch_live.py" in call and call.endswith(" main") for call in stacks), stacks


def test_one_second_of_a_held_loop_is_one_lag_line_and_one_stack(caplog):
    lines = []

    async def main():
        watch = loop_lag.watch_running_loop(lambda kind, **f: lines.append(f))
        await asyncio.sleep(0.5)
        time.sleep(1.4)  # one second and what the slowest heartbeat may miss of it
        await asyncio.sleep(0.4)
        watch.stop()

    with caplog.at_level("WARNING", logger="openprogram.interfaces.server.server_runtime.loop_stall"):
        asyncio.run(main())
    long = [line for line in lines if line["ms"] >= 1000]
    assert len(long) == 1 and len(long[0]["looks"]) == loop_lag.SAMPLES
    said = [record.getMessage() for record in caplog.records]
    assert len(said) == 2 and " main" in said[0] and said[1] == "the Worker answers again"


def test_the_monitors_wake_an_idle_loop_and_its_thread_ten_times_a_second_at_most(monkeypatch):
    """Each beat is one wake of the loop and one of the thread, and a wake is up to
    two context switches: ten stay under the limit of 25 a second."""
    beats, looks = [], []
    woke, check = loop_lag.LoopLagMonitor.woke, loop_lag.LoopLagMonitor.check
    monkeypatch.setattr(loop_lag.LoopLagMonitor, "woke", lambda self, due: (beats.append(1), woke(self, due))[1])
    monkeypatch.setattr(loop_lag.LoopLagMonitor, "check", lambda self: (looks.append(1), check(self))[1])

    async def main():
        watch = loop_lag.watch_running_loop(lambda kind, **f: None)
        deadline = time.monotonic() + 20  # a busy computer makes it look at work for longer
        while watch.monitor._quiet_beats < loop_lag.REST_AFTER and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        beats.clear(), looks.clear()
        await asyncio.sleep(2.0)
        watch.stop()
        return len(beats) + len(looks)

    assert asyncio.run(main()) <= 20


def _app(lines, threshold):
    app = FastAPI()

    @app.get("/api/items/{item_id}")
    async def item(item_id: str):
        await asyncio.sleep(0.02)
        return {"id": item_id}

    app.add_middleware(slow_replies.SlowReplyMiddleware,
                       record=lambda kind, **f: lines.append((kind, f)), threshold=threshold)
    return app


def test_a_slow_reply_is_named_by_its_route_pattern():
    lines = []
    with TestClient(_app(lines, 0.0)) as client:
        assert client.get("/api/items/abc").json() == {"id": "abc"}
    kind, fields = lines[0]
    assert kind == "http"
    assert fields["route"] == "/api/items/{item_id}" and fields["method"] == "GET"
    assert fields["status"] == 200 and fields["ms"] >= 0


def test_a_quick_reply_is_not_logged():
    lines = []
    with TestClient(_app(lines, 60.0)) as client:
        client.get("/api/items/abc")
    assert lines == []


def test_frames_are_bounded_and_logged(monkeypatch):
    lines = []
    monkeypatch.setattr(performance_log, "record", lambda kind, **f: lines.append((kind, f)))
    app = FastAPI()
    performance_frames.register(app)
    frame = {"ms": 120.5, "blocking": 70, "route": "/chat", "entry": "long-animation-frame", "at": 5,
             "scripts": [{"url": "/_next/static/chunks/a.js", "fn": "f" * 999, "pos": 10, "ms": 90,
                          "invoker": "onclick", "extra": "dropped"}] * 9}
    with TestClient(app) as client:
        response = client.post("/api/performance/frames", json={"frames": [frame, {"ms": "x"}, "junk"]})
        assert response.status_code == 204
        assert client.post("/api/performance/frames", json={"frames": "no"}).status_code == 400
        assert client.post("/api/performance/frames", content=b"x" * (performance_frames.MAX_BODY + 1)).status_code == 413
    assert len(lines) == 1
    kind, fields = lines[0]
    assert kind == "frame" and fields["ms"] == 120.5 and fields["route"] == "/chat"
    assert len(fields["scripts"]) == performance_fields.MAX_SCRIPTS
    assert len(fields["scripts"][0]["fn"]) == 300 and "extra" not in fields["scripts"][0]


def test_a_collection_at_any_line_of_the_waiting_thread_does_not_block_it():
    """The collector calls back in whichever thread allocates, also in the one that waits to be told."""
    from openprogram.interfaces.server.server_runtime.collection_pauses import FullCollections

    pending, looks = [0], []
    collections = FullCollections(collect=lambda: None, pending=lambda: pending[0], limit=300)

    def look():
        looks.append(1)
        collections._stopped = len(looks) == 5

    collections.look = look

    def at_every_line(_frame, _event, _argument):
        pending[0] = 300
        collections.collected("stop", {"generation": 1})
        return at_every_line

    def run():
        sys.settrace(at_every_line)
        collections._run()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(10)
    assert not thread.is_alive() and len(looks) == 5


def test_a_collection_inside_the_performance_log_does_not_wait_for_it(tmp_path):
    """The collector may run in a thread that holds the locks a line needs."""
    code = f"""
import gc, sys, threading, time
from pathlib import Path
from openprogram.interfaces.server.server_runtime import collection_pauses
from openprogram.operations.diagnostics.performance_log import PerfLog

log = PerfLog(Path({str(tmp_path / "performance.jsonl")!r}))
watch = collection_pauses.PauseLog(log.record, threshold=0)
threading.Thread(target=watch.run, daemon=True).start()
gc.callbacks.append(watch)
for lock in (log._lock, log._queue.mutex):
    with lock:
        gc.collect()
        gc.collect()
watch.stop()
end = time.monotonic() + 20
while time.monotonic() < end:
    log.flush()
    if log.path.exists() and log.path.read_text().count('"gc"') >= 4:
        sys.exit(0)
    time.sleep(0.01)
sys.exit("the collections were not recorded")
"""
    done = subprocess.run([sys.executable, "-c", code], timeout=60, capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
