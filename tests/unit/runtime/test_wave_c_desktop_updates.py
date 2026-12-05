"""Unit tests for Wave C Worker vs Desktop update-polling deduplication."""
from __future__ import annotations

from openprogram.interfaces.server import server
from openprogram.operations.self_update.github_release import availability


def test_desktop_managed_updates_suppresses_worker_availability_poll(monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr("openprogram.operations.worker.runner.trial_mode", lambda: False)
    monkeypatch.setattr(availability, "start", lambda: calls.append("started"))

    monkeypatch.setenv("OPENPROGRAM_DESKTOP_MANAGED_UPDATES", "1")
    assert server._start_release_check_sync() is False
    assert calls == []

    monkeypatch.delenv("OPENPROGRAM_DESKTOP_MANAGED_UPDATES", raising=False)
    assert server._start_release_check_sync() is True
    assert calls == ["started"]
