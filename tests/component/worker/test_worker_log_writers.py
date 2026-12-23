"""Processes that hold the worker log while it is rotated or written by another."""
from __future__ import annotations

import subprocess
import sys

import pytest

from openprogram.operations.worker import lifecycle
from openprogram.operations.worker.lifecycle import rotate_worker_log

_ECHO = "import sys\nfor line in sys.stdin: print(line.strip(), flush=True); print('written', file=sys.stderr, flush=True)"


@pytest.fixture
def launch(monkeypatch):
    """Launch a process as ``spawn_detached`` does, with pipes to steer it by."""
    popen = subprocess.Popen

    def with_pipes(command, *, stdout, **_options):
        return popen(command, stdin=subprocess.PIPE, stdout=stdout, stderr=subprocess.PIPE)

    monkeypatch.setattr(lifecycle, "_detached_worker_command", lambda: [sys.executable, "-I", "-c", _ECHO])
    monkeypatch.setattr(lifecycle.subprocess, "Popen", with_pipes)
    if sys.platform == "darwin":  # There the launch is a posix_spawn with the same output.
        monkeypatch.setattr(lifecycle.sys, "platform", "linux")
    return lambda log: lifecycle._launch_detached(log, None)[0]


def _lines(log) -> list[str]:
    return [line for line in log.read_text().splitlines() if line and "--- worker starting" not in line]


def _say(worker: subprocess.Popen, text: str) -> None:
    worker.stdin.write(text.encode() + b"\n")
    worker.stdin.flush()
    assert worker.stderr.readline().strip() == b"written"


def test_a_launched_worker_writes_at_the_top_after_its_log_was_rotated(tmp_path, launch):
    log = tmp_path / "worker.log"
    log.write_text("x" * 2048)
    worker = launch(log)
    try:
        _say(worker, "before")
        assert rotate_worker_log(log, limit_bytes=1024) is True
        _say(worker, "after")
    finally:
        worker.communicate(timeout=20)

    assert log.read_bytes().split() == [b"after"]
    assert _lines(tmp_path / "worker.log.1") == ["x" * 2048, "before"]


def test_two_workers_keep_each_others_lines(tmp_path, launch):
    # A successor writes its log while the worker it replaces still runs.
    log = tmp_path / "worker.log"
    old, new = launch(log), launch(log)
    try:
        for number in range(3):
            _say(old, f"old{number}")
            _say(new, f"new{number}")
    finally:
        old.communicate(timeout=20)
        new.communicate(timeout=20)

    assert _lines(log) == ["old0", "new0", "old1", "new1", "old2", "new2"]


@pytest.mark.skipif(sys.platform != "win32", reason="cmd holds a file it redirects to without write sharing")
def test_a_log_that_cannot_be_truncated_keeps_its_generations(tmp_path):
    log = tmp_path / "worker.log"
    log.write_text("x" * 2048)
    (tmp_path / "worker.log.1").write_text("gen1\n")
    holder = subprocess.Popen(f'cmd.exe /d /c (echo held 1>&2 & set /p LINE=) >> "{log}"', stdin=subprocess.PIPE,
                              stderr=subprocess.PIPE, creationflags=subprocess.CREATE_NO_WINDOW)
    try:
        assert holder.stderr.readline().strip() == b"held"
        assert rotate_worker_log(log, limit_bytes=1024) is False
    finally:
        holder.communicate(b"\r\n", timeout=20)

    assert (tmp_path / "worker.log.1").read_text() == "gen1\n"
    assert not (tmp_path / "worker.log.2").exists()
