"""These tests drive macOS doubles unless they ask for Windows, on whichever system they run."""
from __future__ import annotations

import pytest

from openprogram.programs.applications.live_control import host


@pytest.fixture(autouse=True)
def _macos_host(monkeypatch):
    monkeypatch.setattr(host, "system", lambda: "darwin")
