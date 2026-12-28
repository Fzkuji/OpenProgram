"""Exercise the realtime model's tools through the service, without a real user application."""
import asyncio
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, Mock

import pytest

from openprogram.programs.applications.live_control import host
from openprogram.programs.applications.live_control.frames import FrameRing
from openprogram.programs.applications.live_control.realtime import RealtimeLiveSession, realtime_tools_for_mode
from openprogram.programs.applications.live_control.service import LiveControlService


@asynccontextmanager
async def live():
    session = await LiveControlService.start(mode="background", planner_model="test/m",
                                            start_input_tap=False, start_capture=False, require_access=False)
    ex = session.executor
    ex.programs = Mock()
    ex.watched = None
    ex.on_cue = None
    rt = RealtimeLiveSession(backend=AsyncMock(), ring=FrameRing(), executor=ex)
    try:
        yield rt
    finally:
        await rt.close()
        await LiveControlService.stop(session.id)


def test_background_tools_bind_actions_to_observed_windows(monkeypatch):
    monkeypatch.setattr(host, "system", lambda: "darwin")

    async def run():
        async with live() as rt:
            assert "act_batch" in {t["name"] for t in realtime_tools_for_mode(rt.executor.mode)}
            for mode in ("dry-run", "drive"):
                assert "act_batch" not in {t["name"] for t in realtime_tools_for_mode(mode)}
            request = {"actions": [{"op": "mouse_down", "window": 15, "id": "a", "x": 20, "y": 30}]}
            result = await rt._handle_tool("act_batch", request)
            assert not result["ok"] and "watch" in result["error"]

    asyncio.run(run())


def test_group_rechecks_contacts_after_the_slowest_window_is_ready():
    from openprogram.programs.applications.live_control.commands import parse_line
    from openprogram.programs.applications.live_control.frames import Frame
    from openprogram.programs.applications.live_control.window_steps import Watch, WindowSteps

    frame = Frame(b"original", 200, 100, 0, 1)
    comp, motion = Mock(), Mock()
    comp._frame.return_value = frame.screen_area
    comp._ax_window_id.return_value = 15
    comp.background_blocker.return_value = None
    watch = Watch(7, 15, "Canvas", "org.canvas")
    watch.capture = Mock(return_value=frame)
    motion.ready.side_effect = lambda: setattr(watch.capture, "return_value", Frame(b"changed", 200, 100, 1, 2))
    with pytest.raises(ValueError, match="target changed during preparation"):
        WindowSteps._input(comp, 15, watch, frame, parse_line("drag 20 20 90 50"), lambda: None, motion=motion)
    comp.drag_points.assert_not_called()


def test_preflight_contact_cannot_change_under_a_pending_group():
    from openprogram.programs.applications.live_control.frames import Frame
    from openprogram.programs.applications.live_control.macos_drag import Motion
    from openprogram.programs.applications.live_control.window_watch import Watch

    frame = Frame(b"original", 200, 100, 0, 1)
    motion = Motion("a", Watch(7, 15, "Canvas", "org.canvas"), frame, release=True, seconds=None, event=Mock())
    motion.bind((20, 20), (90, 50))
    with pytest.raises(ValueError, match="still preparing"):
        motion.update("steer", {"x": 150, "y": 50})
    assert motion.revision == 1
    motion.pressed()
    motion.update("steer", {"x": 150, "y": 50})
    assert motion.revision == 2
