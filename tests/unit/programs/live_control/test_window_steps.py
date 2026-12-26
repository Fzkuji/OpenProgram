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


def test_same_app_order_and_modes(voice, monkeypatch):
    calls = []

    def operate(step, target, check):
        check()
        calls.append(step["window"])
        return {"ok": True}

    monkeypatch.setattr(voice._windows, "_operate", operate)
    steps = [dict(app="Notes", op="read", window=n) for n in range(5)]

    async def run():
        assert (await voice._handle_tool("window_steps", {"steps": steps}))["ok"]
        for mode in ("dry-run", "drive"):
            voice.executor.mode = mode
            assert not (await voice._handle_tool("window_steps", {"steps": steps[:1]}))["ok"]

    asyncio.run(run())
    assert calls == [0, 1, 2, 3, 4]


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
        for line in ("click 1 2", "click -2 300"):
            assert not (await voice._quick_step(line))["ok"]
        for line in ("click #1", "click #1 right", "click #1 x2"):
            assert (await voice._quick_step(line))["ok"]

    asyncio.run(run())
    assert calls == ["click #1", "click #1 right", "click #1 x2"]


def test_window_images_are_change_gated_and_never_become_desktop_input(voice, monkeypatch):
    from openprogram.programs.applications.live_control.frames import Frame
    from openprogram.programs.applications.live_control.window_watch import Watch

    sent = []

    async def send_frame(frame, *, note):
        sent.append((frame.jpeg, note))

    voice.backend = Mock(send_frame=send_frame)
    windows = voice._windows

    def operate(step, target, check):
        check()
        if target is None:
            return {"ok": True, "_watch": Watch(42, 71, "Demo", "org.demo", time.monotonic() + 20)}
        assert step == {"app": "pid:42", "window": 71}
        return {"_frame": Frame(jpeg=b"isolated", width=50, height=50, ts=1, seq=1)}

    monkeypatch.setattr(windows, "_operate", operate)

    async def run():
        assert (await windows.run([{"app": "Demo", "op": "watch"}], lambda: False))["ok"]
        await voice._window_picture()
        await voice._window_picture()
        assert len(sent) == 1 and "71" in sent[0][1]
        assert voice.ring.newest() is None
        assert not (await voice._quick_step("scroll 10 10 0 20"))["ok"]
        assert (await windows.run([{"app": "Demo", "op": "unwatch"}], lambda: False))["ok"]
        assert not windows.watches
        assert not (await voice._quick_step("scroll 10 10 0 20"))["ok"], "no fresh desktop image yet"

    asyncio.run(run())


def test_interruption_while_capturing_a_window_drops_the_image(voice, monkeypatch):
    from openprogram.programs.applications.live_control.window_watch import Watch

    windows = voice._windows
    windows.watches.add(Watch(1, 2, "A", "bundle", time.monotonic() + 20))
    started, release = threading.Event(), threading.Event()

    def capture(*_):
        started.set()
        assert release.wait(2)
        return {"_frame": Mock(jpeg=b"late")}

    monkeypatch.setattr(windows, "_operate", capture)

    async def run():
        task = asyncio.create_task(windows.next_picture(lambda: False))
        assert await asyncio.to_thread(started.wait, 2)
        windows.interrupt()
        release.set()
        assert await task is None
        assert not windows.watches

    asyncio.run(run())


def test_direct_typing_needs_a_target_and_hides_its_text(voice):
    sent, events = [], []
    voice._on_event = lambda _, data: events.append(data)

    async def execute(cmd, frame):
        sent.append(cmd.raw)
        return ExecResult(ok=True, via="test")

    voice.executor.execute = execute

    async def run():
        assert not (await voice._quick_step('type "private"'))["ok"]
        voice.executor.target_app = "Notes"
        assert (await voice._quick_step('type "private"'))["ok"]
        assert (await voice._quick_step("press tab"))["ok"]
        assert (await voice._quick_step("press return"))["ok"]
        assert (await voice._quick_step("press cmd+shift+s"))["ok"]
        assert (await voice._quick_step(r'type "private\n"'))["ok"]
        voice.executor.pages = Mock(_tab="tab1")
        assert (await voice._quick_step("page click e1"))["ok"]
        assert (await voice._quick_step('page type e1 "private" submit'))["ok"]

    asyncio.run(run())
    assert sent == ['type "private"', "press tab", "press return", "press cmd+shift+s", r'type "private\n"',
                    "page click e1", 'page type e1 "private" submit']
    assert "private" not in str(events)


def test_discarded_page_read_cannot_select_or_cache_another_tab(voice, monkeypatch):
    from openprogram.programs.applications.live_control.pages import MAX_TEXT, Pages

    voice.executor.pages = Pages("chat")
    reading, finish = threading.Event(), threading.Event()
    sent = []

    def call(_pages, action, args):
        tab = args["tab"]
        if action == "get_state" and tab == "t2":
            reading.set()
            assert finish.wait(2)
            return True, "b" * (MAX_TEXT + 1), {"tab": "t2"}
        if action == "press_key":
            sent.append(tab)
        return True, "First", {"tab": tab}

    monkeypatch.setattr(Pages, "_call", call)

    async def scenario():
        assert (await voice._quick_step("page read t1"))["ok"]
        task = asyncio.create_task(voice._quick_step("page read t2"))
        assert await asyncio.to_thread(reading.wait, 2)
        await voice._handle_barge_in("next")
        finish.set()
        assert (await task)["error"] == "interrupted"
        assert not (await voice._quick_step("page more"))["ok"]
        assert (await voice._quick_step("page press tab"))["ok"]
        assert sent == ["t1"]

    asyncio.run(scenario())


def test_parallel_watches_have_their_own_delivered_pixels_and_refresh_after_input(voice, monkeypatch):
    from openprogram.programs.applications.live_control.frames import Frame
    from openprogram.programs.applications.live_control.window_watch import Watch

    sent, comp = [], Mock()
    comp.background_blocker.return_value = None
    comp._frame.return_value = (120, 50, 320, 160)
    comp._ax_window_id.side_effect = lambda window: window
    numbers = {"Mail": 12, "Notes": 16}

    async def send(frame, **_options):
        sent.append(frame.meta["background_window"])

    def operate(step, target, check):
        check()
        if target is None:
            wid = numbers[step["app"]]
            watch = Watch(wid + 1, wid, step["app"], "org.test", time.monotonic() + 20)
            return {"ok": True, "app": watch.app, "window": wid, "_watch": watch, "status": "watch requested"}
        if step.get("op") == "input":
            return ws.WindowSteps._input(comp, target.window, target, step["_picture"], step["_input"], check)
        return {"_frame": Frame(b"isolated", 640, 320, 0, 1, origin=(120, 50), logical_size=(320, 160))}

    voice.backend = Mock(send_frame=send)
    monkeypatch.setattr(voice._windows, "_operate", operate)

    async def run():
        out = await voice._handle_tool("window_steps", {"steps": [{"app": a, "op": "watch"} for a in numbers]})
        assert all(r["view_sent"] for r in out["results"]) and sorted(sent) == [12, 16]
        direct = {"app": "Notes", "op": "input", "line": "click 200 120 right"}
        assert not (await voice._handle_tool("window_steps", {"steps": [direct]}))["ok"]
        direct["window"] = 16
        out = await voice._handle_tool("window_steps", {"steps": [direct]})
        assert out["ok"] and out["results"][0]["view_sent"] and sent.count(16) == 2
        comp.click_point.assert_called_once_with(17, 16, (220, 110), button="right", count=1)
        comp._frame.return_value = (1, 2, 320, 160)
        assert not (await voice._handle_tool("window_steps", {"steps": [direct]}))["ok"]
        assert comp.click_point.call_count == 1 and voice.ring.newest() is None

    asyncio.run(run())


def test_press_by_label_requires_one_current_match_and_reads_back_state(voice, monkeypatch):
    from contextlib import nullcontext

    from openprogram.programs.tools.computer_use.computer_use.desktop.macos import computer, frameworks

    comp = Mock()
    monkeypatch.setattr(computer, "backend", lambda: comp)
    monkeypatch.setattr(frameworks, "_frameworks", lambda: (None, Mock(), None, None))
    monkeypatch.setattr(frameworks, "_screen_locked", lambda: False)
    monkeypatch.setattr(ws.locks, "held", lambda *_args, **_kw: nullcontext())
    app = comp.resolve_app.return_value
    app.processIdentifier.return_value = 12
    app.localizedName.return_value = "Notes"
    app.bundleIdentifier.return_value = "org.demo"
    app.isTerminated.return_value = False
    comp._windows.return_value = ["window"]
    comp._ax_window_id.return_value = 8
    comp._attr.return_value = "window"
    button = Node("AXButton", 0, label="Go", actions=["AXPress"])
    buttons = [button, button]

    def walk(_roots, nodes, handles, _budget):
        nodes.extend(buttons)
        handles.extend(range(len(buttons)))
        return True

    comp._walk.side_effect = walk
    comp._perform.return_value = 0
    comp.inspect_element.side_effect = [(button, None), (replace(button, label="Done"), None)]
    steps = [{"op": "press", "app": "Notes", "label": "Go"}]
    ambiguous = asyncio.run(voice._handle_tool("window_steps", {"steps": steps}))
    assert not ambiguous["ok"] and len(ambiguous["results"][0]["controls"]) == 2
    comp._perform.assert_not_called()
    buttons.pop()
    finished = asyncio.run(voice._handle_tool("window_steps", {"steps": steps}))
    assert finished["ok"] and "Done" in finished["results"][0]["control_after"]
    comp._perform.assert_called_once_with(0, "AXPress")
