"""Direct action routing, isolation and interruption in a realtime session."""
import asyncio
from dataclasses import replace
import threading
import time
from unittest.mock import AsyncMock, Mock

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
    assert ws._action(Node("AXSecureTextField", 0, flags=["settable"])) == "fill"
    assert ws._action(replace(node, subrole="AXSecureTextField")) == "fill"
    assert ws._action(replace(node, flags=["secure", "settable"])) == "fill"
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
        assert out["results"][0]["effect"] == "unchanged"
        assert out["results"][0]["input_pixels"] == [(200, 120)]
        comp.click_point.assert_called_once_with(17, 16, (220, 110), button="right", count=1)
        comp._frame.return_value = (1, 2, 320, 160)
        assert not (await voice._handle_tool("window_steps", {"steps": [direct]}))["ok"]
        assert comp.click_point.call_count == 1 and voice.ring.newest() is None

    asyncio.run(run())


@pytest.fixture
def buttons_window(monkeypatch):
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
    return comp, buttons


def test_press_by_label_requires_one_current_match_and_reads_back_state(voice, buttons_window):
    comp, buttons = buttons_window
    steps = [{"op": "press", "app": "Notes", "label": "Go"}]
    ambiguous = asyncio.run(voice._handle_tool("window_steps", {"steps": steps}))
    assert not ambiguous["ok"] and len(ambiguous["results"][0]["controls"]) == 2
    comp._perform.assert_not_called()
    buttons.pop()
    finished = asyncio.run(voice._handle_tool("window_steps", {"steps": steps}))
    assert finished["ok"] and "Done" in finished["results"][0]["control_after"]
    comp._perform.assert_called_once_with(0, "AXPress")


def test_continuous_watches_send_fast_window_while_another_is_busy(voice, monkeypatch):
    from openprogram.programs.applications.live_control.frames import Frame
    from openprogram.programs.applications.live_control.window_watch import Watch

    slow = threading.Event()
    fast = asyncio.Event()
    seen = []

    def operate(step, target, check):
        if target.window == 17:
            slow.wait(1)
        check()
        return {"_frame": Frame(b"new", 160, 120, 1, 1)}

    async def send_frame(frame, **_):
        seen.append(frame.meta["background_window"])
        fast.set()

    async def run():
        voice.backend = Mock(send_frame=send_frame)
        monkeypatch.setattr(voice._windows, "_operate", operate)
        for i in [18, 17]:
            watch = Watch(i, i, f"app{i}", f"org.app{i}")
            watch.delivered = Frame(b"old", 160, 120, 0, 0)
            watch.previous = b"old"
            voice._windows.watches.add(watch)
        task = asyncio.create_task(voice._window_picture())
        try:
            await asyncio.wait_for(fast.wait(), 0.45)
            assert seen == [18]
            voice._windows.interrupt()
        finally:
            slow.set()
            await task
        assert seen == [18] and voice.ring.seq == 0

    asyncio.run(run())


def test_watched_control_readback_takes_precedence_over_static_pixels(voice, buttons_window, monkeypatch):
    from openprogram.programs.applications.live_control.frames import Frame
    from openprogram.programs.applications.live_control.window_watch import Watch

    comp, buttons = buttons_window
    original = Frame(b"static", 640, 300, 0, 1)
    watch = Watch(12, 8, "Notes", "org.demo", delivered=original)
    voice._windows.watches.add(watch)
    voice.backend = Mock(send_frame=AsyncMock())
    monkeypatch.setattr(watch, "capture", Mock(return_value=original))
    locator = AsyncMock(side_effect=AssertionError("no retry by picture"))
    monkeypatch.setattr(voice._windows.locator, "locate", locator)
    args = {"steps": [{"app": "Notes", "op": "input", "window": 8, "line": "click", "target": "Go"}]}

    async def run():
        duplicate = await voice._handle_tool("window_steps", args)
        assert not duplicate["ok"] and "unique" in duplicate["error"]
        comp._perform.assert_not_called()
        buttons.pop()
        result = await voice._handle_tool("window_steps", args)
        row = result["results"][0]
        assert result["ok"] and row["locator"] == "accessibility"
        assert row["effect"] == "control_changed" and "Done" in row["control_after"]
        comp._perform.assert_called_once_with(0, "AXPress")
        locator.assert_not_awaited()

    asyncio.run(run())


def test_repainted_window_rejects_a_pixel_input_before_dispatch(voice, buttons_window, monkeypatch):
    from openprogram.programs.applications.live_control.frames import Frame
    from openprogram.programs.applications.live_control.window_watch import Watch

    comp, _ = buttons_window
    frame = Frame(b"old", 640, 300, 0, 1)
    watch = Watch(12, 8, "Notes", "org.demo", delivered=frame)
    voice._windows.watches.add(watch)
    voice.backend = Mock(send_frame=AsyncMock())
    monkeypatch.setattr(watch, "capture", Mock(return_value=replace(frame, jpeg=b"new")))
    args = {"steps": [{"app": "Notes", "op": "input", "window": 8, "line": "double 5 10"}]}
    result = asyncio.run(voice._handle_tool("window_steps", args))
    assert not result["ok"] and "window target changed" in result["error"]
    comp.click_point.assert_not_called()
    assert watch.delivered.jpeg == b"new"


def test_failed_initial_delivery_is_retried_and_a_late_read_never_overwrites_input(voice, monkeypatch):
    from openprogram.programs.applications.live_control.frames import Frame
    from openprogram.programs.applications.live_control.window_watch import Watch

    watch = Watch(1, 9, "App", "org.demo")
    voice._windows.watches.add(watch)
    frame = Frame(b"fresh", 640, 300, 0, 1)
    held, released = threading.Event(), threading.Event()

    def observe(*args):
        if held.is_set():
            released.wait(1)
        return {"_frame": frame}

    monkeypatch.setattr(voice._windows, "_operate", observe)
    send = AsyncMock(side_effect=[OSError("unavailable"), None])
    voice.backend = Mock(send_frame=send)

    async def run():
        await voice._window_picture()
        assert watch.delivered is None
        await voice._window_picture(periodic=True)
        await asyncio.gather(*voice._window_reads.values())
        assert watch.delivered.jpeg == frame.jpeg
        held.set()
        await voice._window_picture(periodic=True)
        await asyncio.sleep(0)
        watch.revision += 1
        watch.delivered = replace(frame, jpeg=b"post-action")
        released.set()
        await asyncio.gather(*voice._window_reads.values())
        assert send.await_count == 2 and watch.delivered.jpeg == b"post-action"

    asyncio.run(run())


def test_expired_watch_after_ocr_sends_no_image_or_input(voice, monkeypatch):
    from openprogram.programs.applications.live_control import pointing, vision
    from openprogram.programs.applications.live_control.frames import Frame
    from openprogram.programs.applications.live_control.window_watch import Watch

    watch = Watch(42, 8, "Demo", "org.demo", delivered=Frame(b"demo", 800, 400, 0, 7))
    voice._windows.watches.add(watch)
    voice._windows.locator.model = lambda: "example/test"

    def expire(_):
        watch.expires = 0
        return []

    infer = AsyncMock(return_value=[[30, 20]])
    operate = Mock(side_effect=lambda step, target, check: check())
    monkeypatch.setattr(voice._windows, "_operate", operate)
    monkeypatch.setattr(pointing, "_read", expire)
    monkeypatch.setattr(vision, "_infer", infer)
    args = {"steps": [{"app": "Demo", "op": "input", "window": 8, "line": "double", "target": "star"}]}
    result = asyncio.run(voice._handle_tool("window_steps", args))
    assert not result["ok"]
    infer.assert_not_awaited()
    operate.assert_not_called()


def test_watch_removed_while_resolving_provider_sends_no_image(voice, monkeypatch):
    from types import SimpleNamespace

    from openprogram.models.providers.catalog import models
    from openprogram.models.providers.streaming import stream
    from openprogram.programs.applications.live_control import pointing
    from openprogram.programs.applications.live_control.frames import Frame
    from openprogram.programs.applications.live_control.window_watch import Watch

    watch = Watch(42, 8, "Demo", "org.demo", delivered=Frame(b"demo", 800, 400, 0, 7))
    voice._windows.watches.add(watch)
    voice._windows.locator.model = lambda: "example/test"

    def find_model(_):
        voice._windows.watches.remove(watch.app, watch.window)
        return SimpleNamespace(input=["image"])

    send = AsyncMock(side_effect=ValueError("no network in test"))
    monkeypatch.setattr(pointing, "_read", lambda _: [])
    monkeypatch.setattr(models, "find_model_ref", find_model)
    monkeypatch.setattr(stream, "complete_simple", send)
    args = {"steps": [{"app": "Demo", "op": "input", "window": 8, "line": "double", "target": "star"}]}
    result = asyncio.run(voice._handle_tool("window_steps", args))
    assert not result["ok"]
    send.assert_not_awaited()


@pytest.fixture
def file_window(voice, buttons_window, tmp_path, monkeypatch):
    """Exercise realtime routing with real paths, replacing the desktop and OS calls only."""
    import shutil
    import sys
    from pathlib import Path
    from types import SimpleNamespace

    from openprogram.programs.applications.live_control import file_items as files

    comp, nodes = buttons_window
    comp._attr.return_value = None
    nodes[:] = [Node("AXImage", 0, label=name) for name in ("Note", "Folder")]
    source, folder = tmp_path / "Note", tmp_path / "Folder"
    source.write_bytes(b"original")
    folder.mkdir()

    def item(_comp, _win, index):
        path = (source, folder)[index]
        entry = files.Identity.read(path)
        return files.Item(path.name, entry, files.Identity.read(path.parent), entry if index else None, False)

    monkeypatch.setattr(files, "_item", item)
    monkeypatch.setattr(files, "_folder_handler", lambda app: True)
    manager = Mock()
    manager.copyItemAtURL_toURL_error_.side_effect = lambda src, dst, _: (bool(shutil.copy2(src, dst)), None)
    manager.moveItemAtURL_toURL_error_.side_effect = lambda src, dst, _: (bool(src.rename(dst)), None)
    manager.contentsEqualAtPath_andPath_.side_effect = lambda a, b: Path(a).read_bytes() == Path(b).read_bytes()
    foundation = SimpleNamespace(NSFileManager=SimpleNamespace(defaultManager=lambda: manager),
                                 NSURL=SimpleNamespace(fileURLWithPath_=Path))
    monkeypatch.setitem(sys.modules, "Foundation", foundation)

    def call(op, **args):
        request = {"steps": [{"app": "Notes", "window": 8, "op": op, **args}]}
        return asyncio.run(voice._handle_tool("window_steps", request))["results"][0]

    def read():
        row = call("read")
        assert str(tmp_path) not in str(row)
        a, b = row["file_items"]
        assert a["kind"] == "item" and b["kind"] == "folder"
        return {"ref": a["ref"], "folder_ref": b["ref"]}

    return source, folder / source.name, read, call, manager


@pytest.mark.parametrize("op", ["copy_into", "move_into"])
def test_window_file_delivery_requires_explicit_refs_and_readback(file_window, op):
    source, target, read, call, manager = file_window
    refs = read()
    assert not target.exists()
    result = call(op, **refs)
    assert result["verified"] and result["effect"] == ("copied" if op == "copy_into" else "moved")
    assert source.exists() == (op == "copy_into") and target.read_bytes() == b"original"
    assert not call(op, **refs)["ok"]
    if source.exists():
        target.write_bytes(b"keep")
        assert not call(op, **read())["ok"]
        assert target.read_bytes() == b"keep"
        manager.copyItemAtURL_toURL_error_.assert_called_once()


def test_window_file_transfer_rejects_changed_or_interrupted_selection(file_window, voice):
    source, target, read, call, manager = file_window
    left, right = read(), read()
    assert not call("move_into", ref=left["ref"], folder_ref=right["folder_ref"])["ok"]
    source.write_bytes(b"replacement")
    assert not call("move_into", **left)["ok"]
    current = read()
    voice._windows.interrupt(keep_windows=True)
    assert not call("move_into", **current)["ok"]
    manager.moveItemAtURL_toURL_error_.assert_not_called()
    assert source.exists() and not target.exists()


def test_pointer_delivery_and_file_verification_are_distinct(file_window):
    from openprogram.programs.applications.live_control import file_items, pointing

    source, target, read, call, manager = file_window
    drop = file_items.Drop(source.name, file_items.Identity.read(target.parent), False)
    evidence = pointing.drag_evidence({"effect": "changed"}, drop.observed())
    assert evidence["destination_state"] == "absent" and not evidence["verified"]
    assert "copy_into" in evidence["status"] and not target.exists()
    manager.copyItemAtURL_toURL_error_.side_effect = lambda _src, dst, _: (bool(dst.write_bytes(b"modified")), None)
    failed = call("copy_into", **read())
    assert not failed["ok"] and "verify" in failed["error"]
    assert drop.observed() == "appeared"
    assert not pointing.drag_evidence({}, drop.observed())["verified"]


def test_window_file_transfer_rechecks_directory_after_input_claim(file_window, voice, monkeypatch):
    source, target, read, call, manager = file_window
    refs = read()
    previous = target.parent.with_name("Previous")

    def replace_folder(_program):
        target.parent.rename(previous)
        target.parent.mkdir()

    monkeypatch.setattr(voice.executor, "claim_input", replace_folder)
    assert not call("copy_into", **refs)["ok"]
    assert previous.is_dir() and not (previous / source.name).exists() and not target.exists()
    manager.copyItemAtURL_toURL_error_.assert_not_called()


def test_background_typing_and_shortcuts_overlap_across_processes(monkeypatch):
    from openprogram.programs.tools.computer_use.computer_use.desktop.macos import computer, skylight

    monkeypatch.setattr(
        skylight,
        "skylight",
        lambda: Mock(available=True, focus_without_raise=Mock(return_value=True)),
    )
    barrier = threading.Barrier(2, timeout=1)
    sent = []

    class Receiver(computer.MacComputer):
        def __init__(self):
            self._lock = threading.RLock()

        def _insert(self, pid, text):
            barrier.wait()
            sent.append((pid, text))
            return True

        def _post_chord(self, pid, chord):
            barrier.wait()
            sent.append((pid, "key"))

    comp = Receiver()

    async def run():
        await asyncio.gather(asyncio.to_thread(comp.type_into, 1, "alpha", window_id=11),
                             asyncio.to_thread(comp.type_into, 2, "beta", window_id=22))
        await asyncio.gather(asyncio.to_thread(comp.press_in, 1, "a", window_id=11),
                             asyncio.to_thread(comp.press_in, 2, "b", window_id=22))

    asyncio.run(run())
    assert sorted(sent) == [(1, "alpha"), (1, "key"), (2, "beta"), (2, "key")]


def test_group_steps_serializes_same_app_or_window_and_keeps_other_apps_parallel():
    steps = [
        {"app": "Google Chrome", "op": "watch", "window": 100},
        {"app": "Notes", "op": "read", "window": 200},
        {"app": "Chrome", "op": "input", "window": 100},
        {"app": "google chrome", "op": "read"},
    ]
    groups = ws._group_steps(steps)
    assert [[idx for idx, _ in group] for group in groups] == [[0, 2, 3], [1]]


def test_watch_delivers_frame_before_following_same_app_input_in_one_batch(voice, monkeypatch):
    from openprogram.programs.applications.live_control.frames import Frame
    from openprogram.programs.applications.live_control.window_watch import Watch

    order, sent = [], []
    comp = Mock()
    comp.background_blocker.return_value = None
    comp._frame.return_value = (120, 50, 320, 160)
    comp._ax_window_id.side_effect = lambda window: window

    async def send(frame, **_options):
        order.append(("deliver", frame.meta["background_window"]))
        sent.append(frame.meta["background_window"])

    def operate(step, target, check):
        check()
        if step.get("op") == "watch":
            order.append(("watch", step["app"]))
            watch = Watch(51, 125738, "Google Chrome", "com.google.Chrome", time.monotonic() + 20)
            return {"ok": True, "app": watch.app, "window": 125738, "_watch": watch, "status": "watch requested"}
        if step.get("op") == "input":
            order.append(("input", target.window))
            return ws.WindowSteps._input(comp, target.window, target, step["_picture"], step["_input"], check)
        return {"_frame": Frame(b"chrome", 640, 320, 0, 1, origin=(120, 50), logical_size=(320, 160))}

    voice.backend = Mock(send_frame=send)
    monkeypatch.setattr(voice._windows, "_operate", operate)

    async def run():
        out = await voice._handle_tool("window_steps", {"steps": [
            {"app": "Google Chrome", "op": "watch", "window": 125738},
            {"app": "Google Chrome", "op": "input", "window": 125738, "line": "click 100 100"},
        ]})
        assert out["ok"], out
        assert [r["ok"] for r in out["results"]] == [True, True]
        assert out["results"][0]["status"] == "watching"
        assert all(r["view_sent"] for r in out["results"])
        assert order == [("watch", "Google Chrome"), ("deliver", 125738), ("input", 125738), ("deliver", 125738)]
        assert comp.click_point.call_count == 1

    asyncio.run(run())


def test_watch_removed_when_deliver_watch_fails(monkeypatch):
    from types import SimpleNamespace
    from openprogram.programs.applications.live_control.window_watch import Watch

    ex = SimpleNamespace(_epoch=1, mode="background", target_app=None, programs=object(), watched=None, _should_stop=lambda: False)
    steps = ws.WindowSteps(ex)
    watch = Watch(51, 125738, "Google Chrome", "com.google.Chrome", time.monotonic() + 20)

    def operate(step, target, check):
        return {"ok": True, "app": watch.app, "window": watch.window, "_watch": watch, "status": "watch requested"}

    async def boom(w):
        raise RuntimeError("delivery failed")

    monkeypatch.setattr(steps, "_operate", operate)
    monkeypatch.setattr(ws.host, "system", lambda: "darwin")

    res = asyncio.run(steps.run([{"app": "Google Chrome", "op": "watch"}], lambda: False, deliver_watch=boom))
    assert res["ok"] is False
    assert watch.key not in steps.watches.items


def test_timed_out_input_keeps_watch_busy_until_worker_exits(monkeypatch):
    from types import SimpleNamespace
    from openprogram.programs.applications.live_control.frames import Frame
    from openprogram.programs.applications.live_control.window_watch import Watch

    ex = SimpleNamespace(_epoch=1, mode="background", target_app=None, programs=object(), watched=None, _should_stop=lambda: False)
    steps = ws.WindowSteps(ex)
    watch = Watch(51, 125738, "Google Chrome", "com.google.Chrome", time.monotonic() + 20)
    frame = Frame(b"img", 320, 200, 0, 7, origin=(0, 0), logical_size=(320, 200))
    watch.delivered = frame
    steps.watches.add(watch)

    entered = threading.Event()
    release = threading.Event()

    def slow_operate(step, target, check):
        entered.set()
        release.wait(timeout=5)
        return {"ok": True, "app": watch.app, "window": watch.window}

    orig_wait_for = asyncio.wait_for

    async def fast_timeout(coro, timeout=None):
        return await orig_wait_for(coro, timeout=0.05)

    monkeypatch.setattr(steps, "_operate", slow_operate)
    monkeypatch.setattr(ws.host, "system", lambda: "darwin")

    async def run():
        monkeypatch.setattr(ws.asyncio, "wait_for", fast_timeout)
        try:
            r1 = await steps.run(
                [{"app": "Google Chrome", "op": "input", "window": watch.window, "line": "click 10 10"}],
                lambda: False,
            )
            assert r1["ok"] is False and "timed out" in r1["error"]
            assert entered.is_set()
            assert watch.busy is True
            assert steps._has_in_flight(watch.key) is True

            # Deliver a fresh frame; input must still be rejected while timed-out worker runs.
            watch.delivered = Frame(b"img2", 320, 200, 1, 8, origin=(0, 0), logical_size=(320, 200))
            r2 = await steps.run(
                [{"app": "Google Chrome", "op": "input", "window": watch.window, "line": "click 10 10"}],
                lambda: False,
            )
            assert r2["ok"] is False and "nothing sent" in r2["error"]

            # Once the worker exits, watch.busy and in-flight tracking clear cleanly.
            with steps._worker_lock:
                worker_events = list(steps._in_flight_workers.get(watch.key, ()))
            release.set()
            for ev in worker_events:
                assert await asyncio.to_thread(ev.wait, 2.0)
            # Wait briefly for the finally block after ev.set() to release the dict entry.
            deadline = time.monotonic() + 2.0
            while steps._has_in_flight(watch.key) and time.monotonic() < deadline:
                await asyncio.sleep(0)
            assert steps._has_in_flight(watch.key) is False
            assert watch.busy is False
        finally:
            release.set()
            monkeypatch.setattr(ws.asyncio, "wait_for", orig_wait_for)

    asyncio.run(run())


def test_select_distinguishes_unwatched_from_pending_frame():
    from openprogram.programs.applications.live_control.window_watch import Watch, Watches

    watches = Watches()
    with pytest.raises(ValueError, match="watch that exact window"):
        watches.select("Google Chrome", 125738)
    watches.add(Watch(51, 125738, "Google Chrome", "com.google.Chrome", time.monotonic() + 20))
    with pytest.raises(ValueError, match="pending or changed"):
        watches.select("Google Chrome", 125738)


def test_watch_and_other_app_steps_still_run_in_parallel(voice, monkeypatch):
    from openprogram.programs.applications.live_control.frames import Frame
    from openprogram.programs.applications.live_control.window_watch import Watch

    barrier = threading.Barrier(2, timeout=2)

    async def send(frame, **_options):
        return None

    def operate(step, target, check):
        check()
        if step.get("op") in ("watch", "read"):
            barrier.wait()
            if step.get("op") == "watch":
                watch = Watch(10, 101, "Google Chrome", "com.google.Chrome", time.monotonic() + 20)
                return {"ok": True, "app": watch.app, "window": 101, "_watch": watch, "status": "watch requested"}
            return {"ok": True, "app": step["app"]}
        return {"_frame": Frame(b"frame", 320, 200, 0, 1, origin=(0, 0), logical_size=(320, 200))}

    voice.backend = Mock(send_frame=send)
    monkeypatch.setattr(voice._windows, "_operate", operate)

    async def run():
        out = await voice._handle_tool("window_steps", {"steps": [
            {"app": "Google Chrome", "op": "watch"},
            {"app": "Notes", "op": "read"},
        ]})
        assert out["ok"], out
        assert out["results"][0]["status"] == "watching" and out["results"][0]["view_sent"]
        assert out["results"][1] == {"ok": True, "app": "Notes"}

    asyncio.run(run())


def test_window_input_macro_runs_sequence_and_hides_typed_text(voice, monkeypatch):
    from openprogram.programs.applications.live_control.frames import Frame
    from openprogram.programs.applications.live_control.window_watch import Watch

    props = ws.TOOL["parameters"]["properties"]["steps"]["items"]["properties"]
    assert props["lines"]["type"] == "array"
    assert props["lines"]["maxItems"] == ws.MAX_MACRO_STEPS

    comp = Mock()
    comp.background_blocker.return_value = None
    comp._frame.return_value = (120, 50, 320, 160)
    comp._ax_window_id.side_effect = lambda window: window
    events = []

    comp.click_point.side_effect = lambda *a, **kw: events.append(("click", a, kw))
    comp.press_in.side_effect = lambda *a, **kw: events.append(("press", a, kw))
    comp.type_into.side_effect = lambda *a, **kw: events.append(("type", a, kw))

    def operate(step, target, check):
        check()
        if target is None:
            watch = Watch(17, 16, "Notes", "org.test", time.monotonic() + 20)
            return {"ok": True, "app": watch.app, "window": 16, "_watch": watch, "status": "watch requested"}
        if step.get("op") == "input":
            assert step["_skip_target_changed"] in (True, False)
            return ws.WindowSteps._input(comp, target.window, target, step["_picture"], step["_input"], check)
        return {"_frame": Frame(b"isolated", 640, 320, 0, 1, origin=(120, 50), logical_size=(320, 160))}

    async def send(_frame, **_kw):
        return None

    voice.backend = Mock(send_frame=send)
    monkeypatch.setattr(voice._windows, "_operate", operate)

    async def run():
        assert (await voice._handle_tool("window_steps", {"steps": [{"app": "Notes", "op": "watch"}]}))["ok"]
        out = await voice._handle_tool("window_steps", {"steps": [{
            "app": "Notes",
            "window": 16,
            "op": "input",
            "lines": ["click 200 120", "wait 10", "press cmd+a", 'type "secret-token"', "press return"],
        }]})
        assert out["ok"], out
        row = out["results"][0]
        assert row["completed_steps"] == 5
        assert row["dispatched_steps"] == 4
        assert row["total_steps"] == 5
        assert [s["verb"] for s in row["step_results"]] == ["click", "wait", "press", "type", "press"]
        assert all(s["ok"] for s in row["step_results"])
        assert row["input_pixels"] == [(200, 120)]
        assert "secret-token" not in str(out)
        assert [e[0] for e in events] == ["click", "press", "type", "press"]
        assert events[2][1][1] == "secret-token"

    asyncio.run(run())


def test_window_input_macro_prevalidates_before_dispatch(voice, monkeypatch):
    from openprogram.programs.applications.live_control.frames import Frame
    from openprogram.programs.applications.live_control.window_watch import Watch

    dispatched = []

    def operate(step, target, check):
        check()
        if target is None:
            watch = Watch(17, 16, "Notes", "org.test", time.monotonic() + 20)
            return {"ok": True, "app": watch.app, "window": 16, "_watch": watch, "status": "watch requested"}
        if step.get("op") == "input":
            dispatched.append(step["_input"].verb)
            return {"ok": True, "app": "Notes", "window": 16}
        return {"_frame": Frame(b"isolated", 640, 320, 0, 1, origin=(120, 50), logical_size=(320, 160))}

    async def send(_frame, **_kw):
        return None

    voice.backend = Mock(send_frame=send)
    monkeypatch.setattr(voice._windows, "_operate", operate)

    async def run():
        assert (await voice._handle_tool("window_steps", {"steps": [{"app": "Notes", "op": "watch"}]}))["ok"]
        invalid_steps = [
            {"app": "Notes", "window": 16, "op": "input", "line": "click 10 10", "lines": ["click 10 10"]},
            {"app": "Notes", "window": 16, "op": "input", "lines": []},
            {"app": "Notes", "window": 16, "op": "input", "lines": ["click 10 10"] * (ws.MAX_MACRO_STEPS + 1)},
            {"app": "Notes", "window": 16, "op": "input", "lines": ["click 10 10", "drag 1 1 2 2"]},
            {"app": "Notes", "window": 16, "op": "input", "lines": ["click #1"]},
            {"app": "Notes", "window": 16, "op": "input", "lines": ["click 10 10", 'open "Mail"']},
            {"app": "Notes", "window": 16, "op": "input", "lines": ['type "a\nb"']},
            {"app": "Notes", "window": 16, "op": "input", "lines": ["wait 600", "wait 500"]},
        ]
        for bad in invalid_steps:
            out = await voice._handle_tool("window_steps", {"steps": [bad]})
            assert not out["ok"], bad
        assert dispatched == []

    asyncio.run(run())


def test_window_input_macro_fail_fast_on_interrupt_and_window_change(voice, monkeypatch):
    from openprogram.programs.applications.live_control.frames import Frame
    from openprogram.programs.applications.live_control.window_watch import Watch

    comp = Mock()
    comp.background_blocker.return_value = None
    comp._frame.return_value = (120, 50, 320, 160)
    comp._ax_window_id.side_effect = lambda window: window
    dispatched = []
    skip_flags = []
    scenario = {"mode": "interrupt"}

    def operate(step, target, check):
        check()
        if target is None:
            watch = Watch(17, 16, "Notes", "org.test", time.monotonic() + 20)
            return {"ok": True, "app": watch.app, "window": 16, "_watch": watch, "status": "watch requested"}
        if step.get("op") == "input":
            cmd = step["_input"]
            skip_flags.append(bool(step.get("_skip_target_changed")))
            if scenario["mode"] == "interrupt" and len(dispatched) == 1:
                voice._windows.interrupt(keep_windows=True)
                check()
            elif scenario["mode"] == "window_move" and len(dispatched) == 1:
                comp._frame.return_value = (999, 50, 320, 160)
            res = ws.WindowSteps._input(comp, target.window, target, step["_picture"], cmd, check)
            dispatched.append(cmd.verb)
            return res
        return {"_frame": Frame(b"isolated", 640, 320, 0, 1, origin=(120, 50), logical_size=(320, 160))}

    async def send(_frame, **_kw):
        return None

    voice.backend = Mock(send_frame=send)
    monkeypatch.setattr(voice._windows, "_operate", operate)

    async def run():
        assert (await voice._handle_tool("window_steps", {"steps": [{"app": "Notes", "op": "watch"}]}))["ok"]
        # Interrupt after step 0: steps 1 and 2 are skipped, never dispatched.
        out = await voice._handle_tool("window_steps", {"steps": [{
            "app": "Notes",
            "window": 16,
            "op": "input",
            "lines": ["click 100 80", 'type "hello"', "press return"],
        }]})
        assert not out["ok"]
        row = out["results"][0]
        assert row["failed_step"] == 1
        assert row["dispatched_steps"] == 1
        assert row["completed_steps"] == 1
        assert row["step_results"][0]["ok"] is True
        assert row["step_results"][1]["ok"] is False and "interrupted" in row["step_results"][1]["error"]
        assert row["step_results"][2].get("skipped") is True
        assert dispatched == ["click"]
        assert "inspect" in row["status"]

        # Refresh frame, test window move before step 2 (click): skips pixel diff after mutation
        # but STILL rejects because window geometry changed.
        dispatched.clear()
        skip_flags.clear()
        scenario["mode"] = "window_move"
        await voice._window_picture()
        out2 = await voice._handle_tool("window_steps", {"steps": [{
            "app": "Notes",
            "window": 16,
            "op": "input",
            "lines": ["click 100 80", "click 120 90", "press return"],
        }]})
        assert not out2["ok"]
        row2 = out2["results"][0]
        assert row2["failed_step"] == 1
        assert row2["dispatched_steps"] == 1
        assert row2["step_results"][2].get("skipped") is True
        assert skip_flags == [False, True]
        assert comp.click_point.call_count == 2  # only step 0 of each macro dispatched

    asyncio.run(run())
