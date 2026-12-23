"""How ``openprogram versions`` stops and starts a worker on Windows.

The POSIX side, which asks with a signal, is in ``test_undo.py``.
"""
from __future__ import annotations

import importlib.util
import os
from pathlib import Path
import subprocess
import sys

import pytest

from openprogram.host._platform.process_ownership import no_window_creation_flags

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows has no signal to ask a worker with")

REPOSITORY = Path(__file__).resolve().parents[4]
_spec = importlib.util.spec_from_file_location(
    "bootstrap_versions_windows", REPOSITORY / "scripts/release/bootstrap/versions.py")
versions_tool = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(versions_tool)

# A worker reduced to its lock, its PID file and its answer to a stop request.
WORKER = """
import sys, time
from pathlib import Path
from openprogram.host.worker.lock import WorkerLock
from openprogram.operations.worker import lifecycle
lock = WorkerLock()
assert lock.try_acquire()
lifecycle.write_pid_file()
print("ready", flush=True)
while sys.argv[1] == "broken" or not lifecycle.stop_requested():
    time.sleep(0.05)
Path(sys.argv[2]).write_text("saved")
lock.release()
"""


@pytest.fixture
def state(tmp_path) -> Path:
    directory = tmp_path / "state"
    directory.mkdir()
    return directory


@pytest.fixture
def start(state):
    """Start a process of the test and end it afterwards."""
    started: list[subprocess.Popen] = []

    def run(code: str, *arguments: str) -> subprocess.Popen:
        process = subprocess.Popen(
            [sys.executable, "-c", code, *arguments], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, cwd=REPOSITORY,
            env={**os.environ, "OPENPROGRAM_DATA_DIR": str(state)}, creationflags=no_window_creation_flags())
        started.append(process)
        assert process.stdout.readline().strip() == "ready"
        return process

    yield run
    for process in started:
        process.kill()
        process.communicate(timeout=20)


def test_a_worker_is_asked_to_stop_and_saves_its_tasks(state, start) -> None:
    worker = start(WORKER, "healthy", str(state / "checkpoint"))

    versions_tool._stop_worker(state)

    assert worker.wait(timeout=20) == 0
    assert (state / "checkpoint").read_text() == "saved"
    assert not (state / "worker.stop").exists()


def test_a_worker_that_does_not_answer_is_ended(state, start, monkeypatch) -> None:
    monkeypatch.setattr(versions_tool, "STOP_SECONDS", 0.5)
    worker = start(WORKER, "broken", str(state / "checkpoint"))

    versions_tool._stop_worker(state)

    assert worker.wait(timeout=20) != 0
    assert not (state / "worker.stop").exists()


def test_a_program_that_has_a_crashed_workers_pid_is_left_alone(state, start) -> None:
    other = start("print('ready', flush=True); input()")
    for name in ("worker.pid", "worker.lock"):
        (state / name).write_text(f"{other.pid}\n", encoding="utf-8")

    versions_tool._stop_worker(state)

    with pytest.raises(subprocess.TimeoutExpired):  # An ended process can need a moment to say so.
        other.wait(timeout=1)


def test_the_worker_it_starts_writes_its_log_at_the_end(state) -> None:
    from openprogram.operations.worker.lifecycle import rotate_worker_log

    log = state / "worker.log"
    log.write_text("x" * 2048)
    with versions_tool._open_append(log) as output:
        worker = subprocess.Popen(
            [sys.executable, "-I", "-c", "input(); print('after', flush=True)"],
            stdin=subprocess.PIPE, stdout=output, creationflags=no_window_creation_flags())
    assert rotate_worker_log(log, limit_bytes=1024) is True
    worker.communicate(b"\n", timeout=20)

    assert log.read_bytes().split() == [b"after"]
