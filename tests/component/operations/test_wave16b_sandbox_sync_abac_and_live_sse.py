"""Live events that one Worker publishes and another one streams."""
from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from openprogram.state.backend_adapter import (
    LocalSQLiteStateAdapter,
    reset_state_backend_adapter,
)
from openprogram.state.live_events import (
    LiveEventBus,
    reset_live_event_bus,
)


def _isolate_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    import openprogram.state.paths as paths

    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(home / ".openprogram"))
    monkeypatch.delenv("OPENPROGRAM_PROFILE", raising=False)
    monkeypatch.setattr(paths, "_root_mode_checked", set())
    state = home / ".openprogram"
    state.mkdir(parents=True, exist_ok=True)
    return state


@pytest.fixture(autouse=True)
def _clean_wave16b_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _isolate_home(tmp_path, monkeypatch)
    reset_live_event_bus()
    reset_state_backend_adapter()
    yield
    reset_live_event_bus()
    reset_state_backend_adapter()


def test_a_second_worker_resumes_a_live_stream_after_the_event_already_seen(tmp_path: Path):
    shared_adapter = LocalSQLiteStateAdapter(tmp_path / "shared_pubsub.db")
    try:
        bus_w1 = LiveEventBus(adapter=shared_adapter)
        bus_w2 = LiveEventBus(adapter=shared_adapter)

        seq1 = bus_w1.publish("chan:1", "step.started", {"step": "a"}, workspace_id="ws-sse")
        seq2 = bus_w1.publish("chan:1", "step.completed", {"step": "a", "done": True}, workspace_id="ws-sse")
        assert seq2 > seq1

        async def _consume_worker2_resume() -> list[str]:
            frames: list[str] = []
            async for frame in bus_w2.stream_sse("chan:1", after_seq=seq1, once=True):
                frames.append(frame)
            return frames

        resumed = asyncio.run(_consume_worker2_resume())
        assert len(resumed) == 1
        assert f"id: {seq2}" in resumed[0]
        assert "event: step.completed" in resumed[0]
    finally:
        shared_adapter.close()
