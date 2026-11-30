"""The performance log's live parts: its writer thread, the loop monitor on a
real loop, the reply middleware and the frames route in a real app."""
from __future__ import annotations

import asyncio
import json
import time

from fastapi import FastAPI
from fastapi.testclient import TestClient

from openprogram.interfaces.server.routes import performance_frames
from openprogram.interfaces.server.server_runtime import loop_lag, slow_replies
from openprogram.operations.diagnostics import performance_log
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
    assert len(fields["scripts"]) == performance_frames.MAX_SCRIPTS
    assert len(fields["scripts"][0]["fn"]) == 300 and "extra" not in fields["scripts"][0]

