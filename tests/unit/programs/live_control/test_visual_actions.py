"""Target location cannot change the requested action, retry it, or select another surface."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from openprogram.models.providers.catalog import models
from openprogram.models.providers.streaming import stream
from openprogram.programs.applications.live_control import pointing, vision
from openprogram.programs.applications.live_control.commands import Rejected
from openprogram.programs.applications.live_control.executor import LiveExecutor
from openprogram.programs.applications.live_control.frames import Frame, FrameRing
from openprogram.programs.applications.live_control.realtime import RealtimeLiveSession
from openprogram.programs.tools.computer_use.computer_use.desktop.cross_platform.ocr import TextBox


def test_only_the_unknown_drag_endpoint_goes_to_vision(monkeypatch):
    frame = Frame(b"synthetic", 800, 400, 0, 1)
    read = Mock(return_value=[TextBox("A", 50, 60, 100, 40)])
    infer = AsyncMock(return_value=[[480, 220]])
    monkeypatch.setattr(pointing, "_read", read)
    monkeypatch.setattr(vision, "_infer", infer)
    locator = vision.Locator(lambda: "graphics/model")
    request = {"line": "drag", "target": "A", "destination": "blue folder on right"}
    found = asyncio.run(locator.locate(request, frame, space="norm1000"))
    assert found.command.args == {"x1": 125, "y1": 200, "x2": 600, "y2": 550}
    infer.assert_awaited_once_with("graphics/model", frame, ["blue folder on right"], None)
    read.assert_called_once_with(frame)
    read.return_value *= 2
    duplicate = asyncio.run(locator.locate({**request, "target": "left icon", "destination": "A"}, frame))
    assert isinstance(duplicate, Rejected) and "Multiple" in duplicate.reason
    assert infer.await_count == 1


def test_no_extra_model_and_invalid_actions_never_send_an_image(monkeypatch):
    frame = Frame(b"test", 800, 400, 0, 1)
    infer = AsyncMock()
    monkeypatch.setattr(pointing, "_read", lambda _: [])
    monkeypatch.setattr(vision, "_infer", infer)
    locator = vision.Locator(lambda: "local")
    for req in ({"line": "click", "target": "graphic"}, {"line": "click", "target": "a", "destination": "b"},
                {"line": "type", "target": "anything"}, {"line": "drag", "target": "only one"}):
        assert isinstance(asyncio.run(locator.locate(req, frame)), Rejected)
    infer.assert_not_awaited()


@pytest.mark.parametrize("reply", [
    '{"points":[[50,40]],"points":[[580,100]]}',
    '{"points":[[true,1]]}', '{"points":[[3,4.5]]}', '{"points":[[800,200]]}', '{"points":[[2,-1]]}',
    '{"points":[[1,2],[3,4]]}', '{"points":[[3,4]],"action":"delete"}', '{"points":[]}', 'not json: private',
])
def test_bad_reply_is_not_dispatched_or_echoed(monkeypatch, reply):
    monkeypatch.setattr(pointing, "_read", lambda _: [])
    monkeypatch.setattr(models, "find_model_ref", lambda *_: SimpleNamespace(input=["image"]))
    answer = SimpleNamespace(stop_reason="stop", content=[SimpleNamespace(type="text", text=reply)])
    monkeypatch.setattr(stream, "complete_simple", AsyncMock(return_value=answer))
    ex = LiveExecutor(mode="background")
    ex.execute = AsyncMock()
    rt = RealtimeLiveSession(backend=object(), executor=ex, ring=FrameRing(), locator_model=lambda: "example/test")
    rt.ring.push(jpeg=b"private", width=800, height=400)
    out = asyncio.run(rt._handle_tool("quick_step", {"line": "click", "target": "icon"}))
    assert not out["ok"] and not out["dispatched"] and "No input" in out["error"] and "private" not in str(out)
    ex.execute.assert_not_awaited()


def test_repaint_while_waiting_for_vision_sends_no_input(monkeypatch):
    monkeypatch.setattr(pointing, "_read", lambda _: [])
    ring = FrameRing()
    start = ring.push(jpeg=b"old", width=800, height=400)

    async def inference(_model, _frame, _labels, _valid):
        ring.push(jpeg=b"new", width=800, height=400)
        return [[50, 50]]

    monkeypatch.setattr(vision, "_infer", inference)
    ex = LiveExecutor(mode="background")
    ex.execute = AsyncMock()
    rt = RealtimeLiveSession(backend=object(), executor=ex, ring=ring, locator_model=lambda: "example/test")
    rt._last_screen = start
    out = asyncio.run(rt._handle_tool("quick_step", {"line": "click", "target": "icon"}, source=start.source))
    assert not out["ok"] and "View changed" in out["error"]
    ex.execute.assert_not_awaited()


def test_an_unfinished_model_answer_cannot_dispatch_a_valid_looking_point(monkeypatch):
    monkeypatch.setattr(pointing, "_read", lambda _: [])
    monkeypatch.setattr(models, "find_model_ref", lambda *_: SimpleNamespace(input=["image"]))
    answer = SimpleNamespace(stop_reason="aborted", content=[SimpleNamespace(type="text", text='{"points":[[4,5]]}')])
    monkeypatch.setattr(stream, "complete_simple", AsyncMock(return_value=answer))
    found = asyncio.run(vision.Locator(lambda: "example/test").locate(
        {"line": "click", "target": "round icon"}, Frame(b"test", 80, 40, 0, 1)))
    assert isinstance(found, Rejected) and "No input" in found.reason


@pytest.mark.parametrize("mode", ["dry-run", "drive", "background"])
def test_mode_switch_during_location_cannot_retarget_pending_input(monkeypatch, mode):
    ex = LiveExecutor(mode="background", refused=frozenset())
    monkeypatch.setattr(ex, "_screen", Mock())
    ex.execute = AsyncMock(return_value=SimpleNamespace(ok=True, error="", observed={}, cursor=None, via="test"))
    rt = RealtimeLiveSession(backend=object(), executor=ex, ring=FrameRing(), locator_model=lambda: "example/test")
    rt.ring.push(jpeg=b"before", width=800, height=400)

    async def switch(*args, **kwargs):
        ex.set_mode("drive", drive_consent=True)
        if mode != "drive":
            ex.set_mode(mode)
        return [[30, 20]]

    monkeypatch.setattr(pointing, "_read", lambda _: [])
    monkeypatch.setattr(vision, "_infer", switch)
    out = asyncio.run(rt._handle_tool("quick_step", {"line": "click", "target": "red dot"}))
    ex.execute.assert_not_awaited()
    assert not out["ok"] and not out["dispatched"]


@pytest.mark.parametrize("request_args", [{"line": "click", "target": "leftmost icon"}, {"line": 'click "Open"'}])
def test_queued_target_belongs_to_original_picture(monkeypatch, request_args):
    ex = LiveExecutor(mode="background", refused=frozenset())
    ex.execute = AsyncMock(return_value=SimpleNamespace(ok=True, error="", observed={}, cursor=None, via="test"))
    rt = RealtimeLiveSession(backend=object(), executor=ex, ring=FrameRing(), locator_model=lambda: "example/test")
    before = rt.ring.push(jpeg=b"old", width=800, height=400)
    rt._last_screen = rt.ring.push(jpeg=b"new", width=800, height=400)
    monkeypatch.setattr(pointing, "_read", lambda _: [TextBox("Open", 10, 20, 80, 40)])
    infer = AsyncMock(return_value=[[50, 40]])
    monkeypatch.setattr(vision, "_infer", infer)
    out = asyncio.run(rt._handle_tool("quick_step", request_args, source=before.source))
    ex.execute.assert_not_awaited()
    assert not out["ok"] and not out["dispatched"]
    if infer.await_count:
        assert infer.await_args.args[1] is before
