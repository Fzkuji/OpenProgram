from __future__ import annotations

import os

import pytest


@pytest.mark.skipif(os.name != "nt", reason="covers Windows msvcrt lock semantics")
def test_same_process_lock_probe_reports_the_holder(tmp_path, monkeypatch) -> None:
    from openprogram.host.worker import paths
    from openprogram.host.worker.lock import WorkerLock, is_held_by

    monkeypatch.setattr(paths, "state_dir", lambda: tmp_path)
    lock = WorkerLock()
    assert lock.try_acquire() is True
    try:
        probe = WorkerLock()
        assert probe.try_acquire() is False
        assert probe.holder_pid == os.getpid()
        assert is_held_by(os.getpid()) is True
    finally:
        lock.release()

    assert is_held_by(os.getpid()) is False


def test_asking_who_holds_the_lock_makes_nobody_the_worker(tmp_path, monkeypatch) -> None:
    from openprogram.host.worker import lock as worker_lock

    path = tmp_path / "worker.lock"
    monkeypatch.setattr(worker_lock, "lock_path", lambda: path)
    assert worker_lock.is_held_by(os.getpid()) is False
    assert worker_lock.held_in_this_process(path) is False
    assert path.read_text() == "", "a probe writes no PID"

    held = worker_lock.WorkerLock()
    assert held.try_acquire() and worker_lock.held_in_this_process(path)
    monkeypatch.setattr(worker_lock.os, "getpid", lambda: -1)      # a child forked meanwhile
    assert not worker_lock.held_in_this_process(path)
    monkeypatch.undo()
    held.release()
    assert not worker_lock.held_in_this_process(path)
