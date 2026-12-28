"""A direct drag and a window-only drag, without touching the real desktop."""
import asyncio
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from openprogram.programs.applications.live_control import host
from openprogram.programs.applications.live_control.commands import parse_line
from openprogram.programs.applications.live_control.elements import WindowTarget
from openprogram.programs.applications.live_control.frames import Frame
from openprogram.programs.applications.live_control.killswitch import PhysicalInputMonitor
from openprogram.programs.applications.live_control.service import LiveControlService
from openprogram.programs.applications.live_control.window_steps import Watch, WindowSteps
from openprogram.programs.tools.computer_use.computer_use.desktop.macos import computer, frameworks, screen
from openprogram.state.user import config

START, END = (251, 287), (595, 294)
LINE = "drag 302 498 990 512"
BOUNDS = (100, 38, 660, 470)


@pytest.fixture
def desk(monkeypatch):
    state = SimpleNamespace(front=8, overlay=[], prefs={}, observed=[], active=True, input=[], cues=[])
    state.app = screen.Owner(8, "org.test.canvas", "Canvas")
    state.win = WindowTarget(8, 12, "Canvas", state.app.bundle, bounds=BOUNDS)
    state.frame = Frame(b"same", 1320, 940, 0, 1, origin=BOUNDS[:2], scale=2, window=state.win)
    win = {"kCGWindowOwnerPID": 8, "kCGWindowNumber": 12, "kCGWindowLayer": 0,
           "kCGWindowBounds": dict(zip(("X", "Y", "Width", "Height"), BOUNDS))}
    state.cover = {**win, "kCGWindowNumber": 13}
    cg = SimpleNamespace(kCGWindowListOptionOnScreenOnly=1, kCGNullWindowID=0,
                         CGWindowListCopyWindowInfo=lambda *_: [*state.overlay, win],
                         CGEventSourceButtonState=lambda *_: False, kCGEventSourceStateCombinedSessionState=0,
                         CGEventSourceFlagsState=lambda *_: 0)
    probe = SimpleNamespace(front=lambda: screen.Owner(state.front), _owner=lambda pid: state.app,
                            owner_at=lambda _: state.app, pointer=lambda: (20, 20))
    comp = Mock()
    comp.background_blocker.return_value = None
    comp.app_key.return_value = "canvas"
    comp._ax_window_id.return_value = 12
    comp._frame.return_value = BOUNDS
    comp.drag_points.side_effect = lambda pid, wid, a, b, **kw: state.input.append(("window", pid, wid, a, b))
    state.comp = comp
    monkeypatch.setattr(config, "read_config", lambda: {"live_control": dict(state.prefs)})
    monkeypatch.setattr(host, "system", lambda: "darwin")
    monkeypatch.setattr(host, "windows", lambda: False)
    monkeypatch.setattr(computer, "backend", lambda: comp)
    monkeypatch.setattr(frameworks, "_frameworks", lambda: (None, None, cg, None))
    monkeypatch.setattr(screen, "backend", lambda: probe)
    monkeypatch.setattr(PhysicalInputMonitor, "is_active", property(lambda _: state.active))
    return state


async def direct(desk, *, mode=None, prepare=None):
    svc = LiveControlService
    sess = await svc.start(mode=mode, planner_model="test/m", start_input_tap=False,
                           start_capture=False, require_access=False)
    try:
        ex = sess.executor
        ex.window_now = lambda _: desk.win
        ex._note_step = lambda *_: None
        ex.programs = Mock()
        ex.programs.allowed.return_value = True
        ex.watched = None
        ex.on_cue = lambda name, pt, verb, placement: desk.cues.append(pt)
        driver = Mock()
        driver.pointer.return_value = (20, 20)
        driver.drag.side_effect = lambda a, b, seconds, **kw: desk.input.append(("system", a, b))
        ex._drive_screen = lambda _: driver
        if prepare:
            prepare(sess, driver)
        return await ex.execute(parse_line(LINE), desk.frame)
    finally:
        await svc.stop(sess.id)


def test_regular_session_never_borrows_the_pointer_even_in_the_front_window(desk):
    result = asyncio.run(direct(desk))
    assert result.ok, result.error
    assert desk.input == [("window", 8, 12, START, END)]
    assert desk.cues == [START, END]
    assert result.via == "ax+pid" and not result.observed.get("drop")


@pytest.mark.parametrize("why", ["background", "setting", "covered", "inactive", "no_monitor"])
def test_never_borrow_the_pointer_for_a_background_gesture(desk, why):
    if why == "setting":
        desk.prefs["mode"] = "background"
    if why == "covered":
        desk.overlay.append(desk.cover)
    if why == "inactive":
        desk.front = 9
    if why == "no_monitor":
        desk.active = False
    result = asyncio.run(direct(desk, mode="background" if why == "background" else None))
    assert result.ok, result.error
    assert desk.input == [("window", 8, 12, START, END)]
    assert desk.cues == [START, END]


def test_watched_window_uses_only_its_own_input(desk):
    for app, bundle in [("Canvas", "org.test.canvas"), ("Finder", "com.apple.finder")]:
        result = WindowSteps._input(desk.comp, 12, Watch(8, 12, app, bundle), desk.frame, parse_line(LINE),
                                    lambda: None, lambda *cue: desk.cues.append(cue[1]))
        assert result["dispatched"] and not result["verified"]
    assert desk.input == [("window", 8, 12, START, END)] * 2
    assert desk.cues == [START, END] * 2


def test_display_capture_routes_the_same_gesture(desk):
    desk.frame = Frame(b"same", 1320, 940, 0, 1, origin=BOUNDS[:2], scale=2)
    result = asyncio.run(direct(desk))
    assert result.ok, result.error
    assert desk.input == [("window", 8, 12, START, END)]


@pytest.mark.parametrize("reason", ["stop", "rule", "moved"])
def test_change_after_the_start_cue_never_sends_or_retries(desk, reason):
    def prepare(sess, driver):
        def change(name, point, verb, placement):
            desk.cues.append(point)
            if reason == "stop":
                sess.executor.release_all()
            elif reason == "rule":
                sess.executor.programs.allowed.return_value = False
            else:
                desk.comp._frame.return_value = (9, 10, 30, 40)
                sess.executor.window_now = lambda _: None

        sess.executor.on_cue = change

    result = asyncio.run(direct(desk, prepare=prepare))
    assert not result.ok
    assert desk.input == [] and desk.cues == [START]


@pytest.mark.parametrize("reason", ["cancel", "interrupt", "interrupt_at_end"])
def test_explicit_system_drag_releases_once_at_last_position(desk, monkeypatch, reason):
    cg = frameworks._frameworks()[2]
    cg.kCGMouseButtonLeft = 0
    # Use the real drive implementation only with an in-memory event sink.
    from openprogram.programs.applications.live_control.executor import LiveExecutor
    driver = LiveExecutor(mode="background")._screen
    driver._cg_provider = lambda: cg
    cg.kCGEventMouseMoved, cg.kCGEventLeftMouseDown, cg.kCGEventLeftMouseDragged, cg.kCGEventLeftMouseUp = range(4)

    def send(module, kind, point, *args, **kwargs):
        desk.input.append((kind, point))
        if kind == 2 and reason == "cancel":
            driver._abort.set()

    def check():
        if reason.startswith("interrupt") and len(desk.input) > 2:
            if reason == "interrupt" or desk.input[-1][1] == END:
                raise InterruptedError

    driver._mouse = send
    monkeypatch.setattr(screen, "time", SimpleNamespace(sleep=lambda _: None))
    if reason == "cancel":
        driver.drag(START, END, 0, check=check)
    else:
        with pytest.raises(InterruptedError):
            driver.drag(START, END, 0, check=check)
    assert [kind for kind, _ in desk.input].count(3) == 1
    assert desk.input[-1] == (3, desk.input[-2][1])
    if reason == "interrupt_at_end":
        assert desk.input[-1] == (3, END)
    else:
        assert END not in [point for _, point in desk.input]
        assert [kind for kind, _ in desk.input] == [0, 1, 2, 3]


def test_window_gesture_releases_at_last_point_on_interruption(desk, monkeypatch):
    from openprogram.programs.tools.computer_use.computer_use.desktop.macos import pointer

    cg = frameworks._frameworks()[2]
    cg.kCGEventLeftMouseDown, cg.kCGEventLeftMouseDragged, cg.kCGEventLeftMouseUp = range(3)
    cg.kCGMouseButtonLeft = 0
    comp = desk.comp
    comp._mouse_event.side_effect = lambda _, kind, *args: kind
    comp._post_mouse.side_effect = lambda *args, **kw: desk.input.append(args[4:6])
    monkeypatch.setattr(pointer, "time", SimpleNamespace(sleep=lambda _: None))

    def check():
        if len(desk.input) >= 2:
            raise InterruptedError

    with pytest.raises(InterruptedError):
        pointer.Pointer._background_drag(comp, SimpleNamespace(window_id=12), 8, START, END, check=check)
    assert [kind for kind, _ in desk.input] == [0, 1, 2]
    assert desk.input[-1][1] == desk.input[-2][1] != END
    comp._restore_order.assert_not_called()
    comp._route.return_value.focus_without_raise.assert_not_called()
