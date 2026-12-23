"""``openprogram worker start`` recognises the worker it started on Windows."""
from __future__ import annotations

import itertools
from types import SimpleNamespace

from openprogram.operations.worker import lifecycle


def test_the_worker_a_launcher_started_is_reported_as_started(tmp_path, monkeypatch, capsys) -> None:
    """The process started is the launcher; the worker, a child of it, has another PID."""
    pids = itertools.chain([None, None], itertools.repeat(99))
    launcher = SimpleNamespace(pid=10, poll=lambda: None)
    monkeypatch.setattr(lifecycle.sys, "platform", "win32")
    monkeypatch.setattr(lifecycle.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(lifecycle.paths, "log_path", lambda: tmp_path / "worker.log")
    monkeypatch.setattr(lifecycle, "current_worker_pid", lambda: next(pids))
    monkeypatch.setattr(lifecycle, "read_worker_port", lambda: 1234)
    monkeypatch.setattr(lifecycle, "_launch_detached", lambda _log, _environment: (launcher, False))

    assert lifecycle.spawn_detached(prefer_service=False) == 0

    assert "openprogram started (PID 99, port 1234)" in capsys.readouterr().out
