"""Direct action routing, isolation and interruption in a realtime session."""
import asyncio
from dataclasses import replace
import threading
import time
from unittest.mock import Mock

import pytest

from openprogram.programs.applications.live_control import host, window_steps as ws
from openprogram.programs.applications.live_control.executor import ExecResult, LiveExecutor
from openprogram.programs.applications.live_control.frames import FrameRing
from openprogram.programs.applications.live_control.realtime import RealtimeLiveSession
from openprogram.programs.tools.computer_use.computer_use.desktop.cross_platform.tree import Node


@pytest.fixture
def voice(monkeypatch):
    monkeypatch.setattr(host, "system", lambda: "darwin")
    monkeypatch.setattr(ws, "_prepare", lambda: None)
    ex = LiveExecutor(mode="background", refused=frozenset())
    ex.programs = Mock()
    return RealtimeLiveSession(backend=object(), ring=FrameRing(), executor=ex)


def test_batch_parallel_and_partial_failure(voice, monkeypatch):
    meet = threading.Barrier(2, timeout=2)

    def operate(step, target, check):
        check()
        meet.wait()
        if step["app"] == "B":
            raise ValueError("refused")
        return {"ok": True, "app": step["app"]}

    monkeypatch.setattr(voice._windows, "_operate", operate)
    result = asyncio.run(voice._handle_tool("window_steps", {"steps": [{"op": "read", "app": a} for a in "AB"]}))
    assert not result["ok"]
    assert result["results"] == [{"ok": True, "app": "A"}, {"ok": False, "error": "refused"}]


def test_same_app_order_limit_and_modes(voice, monkeypatch):
    calls = []

    def operate(step, target, check):
        check()
        calls.append(step["window"])
        return {"ok": True}

    monkeypatch.setattr(voice._windows, "_operate", operate)
    steps = [dict(app="Notes", op="read", window=n) for n in range(5)]

    async def run():
        assert not (await voice._handle_tool("window_steps", {"steps": steps}))["ok"]
        assert (await voice._handle_tool("window_steps", {"steps": steps[:3]}))["ok"]
        for mode in ("dry-run", "drive"):
            voice.executor.mode = mode
            assert not (await voice._handle_tool("window_steps", {"steps": steps[:1]}))["ok"]

    asyncio.run(run())
    assert calls == [0, 1, 2]


def test_barge_in_blocks_pending_action(voice, monkeypatch):
    started, release = threading.Event(), threading.Event()

    def operate(step, target, check):
        started.set()
        assert release.wait(2)
        check()
        pytest.fail("old action ran")

    monkeypatch.setattr(voice._windows, "_operate", operate)

    async def run():
        task = asyncio.create_task(voice._handle_tool("window_steps", {"steps": [{"op": "read", "app": "A"}]}))
        assert await asyncio.to_thread(started.wait, 2)
        await voice._handle_barge_in()
        release.set()
        assert (await task)["error"] == "interrupted"

    asyncio.run(run())


def test_controls_and_revalidation():
    node = Node("AXTextField", 0, flags=["settable"])
    assert ws._action(node) == "fill"
    assert not ws._action(replace(node, value="existing"))
    assert not ws._action(replace(node, subrole="AXSecureTextField"))
    assert not ws._action(replace(node, flags=["secure", "settable"]))
    assert not ws._action(Node("AXButton", 0, actions=["AXPress"], flags=["disabled"]))
    comp = Mock()
    target = ws.Target(1, 2, "element", node, time.monotonic() + 10)
    comp.inspect_element.return_value = (node, None)
    comp._attr.side_effect = ["wrong", "win", "new content", "win", "", "hello"]
    comp._set.return_value = 0

    def fill():
        return ws.WindowSteps._apply(comp, "win", target, {"op": "fill", "text": "hello"}, lambda: None)

    with pytest.raises(ValueError, match="changed"):
        fill()
    with pytest.raises(ValueError, match="empty"):
        fill()
    comp._set.assert_not_called()
    assert fill()["ok"]
    comp._set.assert_called_once_with("element", "AXValue", "hello")


def test_press_checks_permission_and_expires():
    comp = Mock()
    node = Node("AXButton", 0, label="Next", actions=["AXPress"])
    comp.inspect_element.return_value = (node, None)
    comp._attr.return_value = "win"
    target = ws.Target(1, 2, "element", node, time.monotonic() + 10)
    with pytest.raises(ValueError, match="refused"):
        ws.WindowSteps._apply(comp, "win", target, {"op": "press"}, Mock(side_effect=ValueError("refused")))
    with pytest.raises(ValueError, match="changed"):
        ws.WindowSteps._apply(comp, "win", replace(target, expires=0), {"op": "press"}, lambda: None)
    comp._perform.assert_not_called()


def test_single_click_requires_a_reference(voice):
    calls = []

    async def execute(cmd, frame):
        calls.append(cmd.raw)
        return ExecResult(ok=True, via="test")

    voice.executor.elements = Mock()
    voice.executor.execute = execute

    async def run():
        for line in ("click 1 2", "click #1 right", "click #1 x2"):
            assert not (await voice._quick_step(line))["ok"]
        assert (await voice._quick_step("click #1"))["ok"]

    asyncio.run(run())
    assert calls == ["click #1"]
