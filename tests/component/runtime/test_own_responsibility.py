"""A detached macOS worker answers for its own privacy grants."""
import sys
import time

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="macOS responsibility")


def test_spawned_process_writes_to_the_log_and_is_reaped(tmp_path):
    from openprogram.host._platform import own_responsibility

    log = tmp_path / "worker.log"
    with open(log, "a", encoding="utf-8") as stream:
        process = own_responsibility.spawn(
            ["/bin/sh", "-c", 'pwd; echo "$MARK"; echo err >&2; exit 3'],
            output=stream.fileno(), cwd=str(tmp_path), environment={"MARK": "here"})
    deadline = time.monotonic() + 10
    while process.poll() is None and time.monotonic() < deadline:
        time.sleep(0.05)
    assert process.returncode == 3
    assert log.read_text().split() == [str(tmp_path.resolve()), "here", "err"]


def test_detached_worker_is_started_as_its_own_responsible_process(tmp_path, monkeypatch):
    from openprogram.host._platform import own_responsibility
    from openprogram.operations.worker import lifecycle

    started = []

    class Process:
        pid = 4545

        @staticmethod
        def poll():
            return None

    def spawn(command, *, output, cwd, environment):
        started.append((command, cwd, environment))
        return Process()

    calls = iter([None, 4545])
    monkeypatch.setattr(lifecycle, "current_worker_pid", lambda: next(calls))
    monkeypatch.setattr(lifecycle, "read_worker_port", lambda: 18100)
    monkeypatch.setattr(lifecycle.paths, "log_path", lambda: tmp_path / "worker.log")
    monkeypatch.setattr(lifecycle, "_detached_worker_command", lambda: ["/runtime/OpenProgram", "worker", "run"])
    monkeypatch.setattr(own_responsibility, "spawn", spawn)
    monkeypatch.setattr(lifecycle.subprocess, "Popen", lambda *a, **k: pytest.fail("Popen keeps the caller responsible"))
    monkeypatch.setattr(lifecycle.time, "sleep", lambda _seconds: None)
    assert lifecycle.spawn_detached(prefer_service=False) == 0
    assert started and started[0][0][0] == "/runtime/OpenProgram"
