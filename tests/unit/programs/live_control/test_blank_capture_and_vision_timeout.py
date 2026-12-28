"""Tests for solid-black occluded capture detection, auto-unocclude recovery, and vision timeout."""
from __future__ import annotations

import asyncio
import io
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from PIL import Image, ImageDraw
import pytest

from openprogram.programs.applications.live_control import (
    host,
    macos_capture,
    pointing,
    vision,
    window_steps as ws,
)
from openprogram.programs.applications.live_control.commands import Command, Rejected
from openprogram.programs.applications.live_control.executor import LiveExecutor
from openprogram.programs.applications.live_control.frames import Frame, FrameRing
from openprogram.programs.applications.live_control.realtime import RealtimeLiveSession
from openprogram.programs.applications.live_control.window_watch import Watch, Watches


def _png(size: tuple[int, int] = (1400, 880), color: tuple[int, int, int] = (0, 0, 0)) -> bytes:
    out = io.BytesIO()
    Image.new("RGBA", size, (*color, 255)).save(out, format="PNG")
    return out.getvalue()


def _jpeg(size: tuple[int, int] = (1400, 880), color: tuple[int, int, int] = (0, 0, 0)) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", size, color).save(out, format="JPEG", quality=80)
    return out.getvalue()


def _ui_png(size: tuple[int, int] = (1400, 880)) -> bytes:
    img = Image.new("RGBA", size, (23, 26, 33, 255))
    draw = ImageDraw.Draw(img)
    w, h = size
    draw.rectangle((w // 4, h // 4, (w * 3) // 4, (h * 3) // 4), fill=(26, 159, 255, 255))
    out = io.BytesIO()
    img.save(out, format="PNG")
    return out.getvalue()


def _ui_jpeg(size: tuple[int, int] = (1400, 880)) -> bytes:
    img = Image.new("RGB", size, (23, 26, 33))
    draw = ImageDraw.Draw(img)
    w, h = size
    draw.rectangle((w // 4, h // 4, (w * 3) // 4, (h * 3) // 4), fill=(26, 159, 255))
    out = io.BytesIO()
    img.save(out, format="JPEG", quality=80)
    return out.getvalue()


def _row(wid: int, x: float, y: float, w: float, h: float, *, layer: int = 0, alpha: float = 1.0) -> dict:
    return {
        "kCGWindowNumber": wid,
        "kCGWindowLayer": layer,
        "kCGWindowAlpha": alpha,
        "kCGWindowBounds": {"X": x, "Y": y, "Width": w, "Height": h},
    }


def test_is_blank_frame_detects_uniform_and_preserves_real_content():
    assert macos_capture.is_blank_frame(_png((1400, 880), (0, 0, 0))) is True
    assert macos_capture.is_blank_frame(_png((1400, 880), (255, 255, 255))) is True
    assert macos_capture.is_blank_frame(_jpeg((1400, 880), (0, 0, 0))) is True
    assert macos_capture.is_blank_frame(_ui_png((1400, 880))) is False
    assert macos_capture.is_blank_frame(_ui_jpeg((1400, 880))) is False

    single_pixel = Image.new("RGBA", (1400, 880), (0, 0, 0, 255))
    single_pixel.putpixel((700, 440), (255, 255, 255, 255))
    buf = io.BytesIO()
    single_pixel.save(buf, format="PNG")
    assert macos_capture.is_blank_frame(buf.getvalue()) is False

    assert macos_capture.is_blank_frame(b"") is False
    assert macos_capture.is_blank_frame(b"not-an-image") is False


def test_window_is_occluded_checks_layer_zero_overlap():
    bounds = (100.0, 100.0, 1400.0, 880.0)
    assert macos_capture.window_is_occluded(
        136795, bounds, rows=[_row(99, 200, 200, 800, 600), _row(136795, *bounds)]
    ) is True
    assert macos_capture.window_is_occluded(
        136795, bounds, rows=[_row(99, 1600, 100, 400, 400), _row(136795, *bounds)]
    ) is False
    assert macos_capture.window_is_occluded(
        136795, bounds, rows=[_row(99, 200, 200, 800, 600, layer=25), _row(136795, *bounds)]
    ) is False
    assert macos_capture.window_is_occluded(
        136795, bounds, rows=[_row(99, 200, 200, 800, 600, alpha=0.0), _row(136795, *bounds)]
    ) is False
    assert macos_capture.window_is_occluded(
        136795, bounds, rows=[_row(136795, *bounds), _row(99, 200, 200, 800, 600)]
    ) is False


def test_unocclude_tries_axraise_first_without_activating():
    black = _png((64, 48), (0, 0, 0))
    painted = _ui_png((64, 48))
    comp = Mock()
    desk = Mock()
    png, scale, activated = macos_capture.unocclude_blank_window(
        capture=lambda: (painted, 1.0),
        window_id=136795,
        pid=46866,
        bounds=(0.0, 0.0, 64.0, 48.0),
        win=object(),
        comp=comp,
        launcher_pids=(46000,),
        sleep=lambda _: None,
        occluded_fn=lambda *_: True,
        desktop_fn=lambda: desk,
    )
    assert png == painted and scale == 1.0 and activated is False
    comp._perform.assert_called_once()
    assert comp._perform.call_args.args[1] == "AXRaise"
    desk.activate.assert_not_called()
    assert macos_capture.is_blank_frame(black) is True


def test_unocclude_activates_owner_then_launcher_when_still_blank():
    black = _png((64, 48), (0, 0, 0))
    painted = _ui_png((64, 48))
    frames = iter([(black, 1.0), (black, 1.0), (black, 1.0), (painted, 1.0)])
    desk = Mock()
    desk.activate.return_value = True
    png, scale, activated = macos_capture.unocclude_blank_window(
        capture=lambda: next(frames),
        window_id=136795,
        pid=46866,
        bounds=(0.0, 0.0, 64.0, 48.0),
        launcher_pids=(46000,),
        sleep=lambda _: None,
        occluded_fn=lambda *_: True,
        desktop_fn=lambda: desk,
        activate_timeout_s=1.0,
        poll_s=0.0,
    )
    assert png == painted and scale == 1.0 and activated is True
    assert [c.args[0] for c in desk.activate.call_args_list] == [46866, 46000]


def test_unocclude_raises_clear_error_when_still_blank_after_surface():
    black = _png((64, 48), (0, 0, 0))
    desk = Mock()
    desk.activate.return_value = True
    with pytest.raises(macos_capture.BlankCaptureError, match="even after raising and activating"):
        macos_capture.unocclude_blank_window(
            capture=lambda: (black, 1.0),
            window_id=136795,
            pid=46866,
            bounds=(0.0, 0.0, 64.0, 48.0),
            launcher_pids=(46000,),
            sleep=lambda _: None,
            occluded_fn=lambda *_: True,
            desktop_fn=lambda: desk,
            activate_timeout_s=0.0,
            poll_s=0.0,
        )


def test_unocclude_does_not_activate_when_not_occluded():
    black = _png((64, 48), (0, 0, 0))
    desk = Mock()
    with pytest.raises(macos_capture.BlankCaptureError, match="rendered blank/black"):
        macos_capture.unocclude_blank_window(
            capture=lambda: (black, 1.0),
            window_id=136795,
            pid=46866,
            bounds=(0.0, 0.0, 64.0, 48.0),
            sleep=lambda _: None,
            occluded_fn=lambda *_: False,
            desktop_fn=lambda: desk,
        )
    desk.activate.assert_not_called()


def test_watch_capture_recovers_blank_occluded_steam_helper_and_respects_cooldown(monkeypatch):
    black = _png((64, 48), (0, 0, 0))
    painted = _ui_png((64, 48))
    painted_jpg = _ui_jpeg((64, 48))
    comp = Mock()
    comp._ax_window_id.return_value = 136795
    comp._attr.return_value = None
    comp._frame.return_value = (10.0, 20.0, 1400.0, 880.0)
    comp.capture_window.side_effect = [(black, 1.0), (painted, 1.0), (black, 1.0)]
    monkeypatch.setattr(macos_capture, "hidden_from_capture", lambda *a, **kw: False)
    monkeypatch.setattr(macos_capture, "read_refused_apps", lambda: frozenset())
    monkeypatch.setattr(macos_capture, "_png_to_jpeg", lambda _png: (painted_jpg, 64, 48))
    monkeypatch.setattr(macos_capture, "window_is_occluded", lambda *a, **kw: True)
    unocclude = Mock(return_value=(painted, 1.0, True))
    monkeypatch.setattr(macos_capture, "unocclude_blank_window", unocclude)

    watch = Watch(
        46866,
        136795,
        "Steam Helper",
        "com.valvesoftware.steam.helper",
        time.monotonic() + 30,
        aliases=("Steam", "com.valvesoftware.steam", "pid:46000"),
    )
    assert watch.launcher_pids == (46000,)
    frame = watch.capture(comp, object(), lambda: None)
    assert frame.jpeg == painted_jpg
    assert unocclude.call_args.kwargs["launcher_pids"] == (46000,)

    # Second blank capture within cooldown raises immediately without spamming activate.
    comp.capture_window.side_effect = [(black, 1.0)]
    with pytest.raises(macos_capture.BlankCaptureError, match="covered by other windows"):
        watch.capture(comp, object(), lambda: None)
    assert unocclude.call_count == 1


def test_deliver_window_and_observe_never_send_blank_frame(monkeypatch):
    monkeypatch.setattr(host, "system", lambda: "darwin")
    monkeypatch.setattr(ws, "_prepare", lambda: None)
    backend = SimpleNamespace(send_frame=AsyncMock())
    ex = LiveExecutor(mode="background", refused=frozenset())
    ex.programs = Mock()
    voice = RealtimeLiveSession(backend=backend, ring=FrameRing(), executor=ex)
    told: list[dict] = []
    voice.tell = lambda payload: told.append(payload)

    watch = Watch(46866, 136795, "Steam Helper", "com.valvesoftware.steam.helper", time.monotonic() + 30)
    voice._windows.watches.add(watch)
    blank_frame = Frame(jpeg=_jpeg((64, 48), (0, 0, 0)), width=64, height=48, ts=1.0, seq=0)

    async def scenario():
        await voice._deliver_window(watch, blank_frame, lambda: False)
        backend.send_frame.assert_not_awaited()
        assert watch.delivered is None
        assert told and "blank/black" in str(told[-1])

        # next_picture BlankCaptureError is recorded and surfaced by _observe_or_operate.
        watches = Watches()
        w2 = Watch(46866, 999, "Steam Helper", "com.valvesoftware.steam.helper", time.monotonic() + 30)
        watches.add(w2)

        def fail_blank(_step, _watch, _check):
            raise macos_capture.BlankCaptureError("background window rendered blank/black while covered by other windows")

        assert await watches.next_picture(fail_blank, lambda: False, w2) is None
        assert not watches.current(w2)
        assert "blank/black" in (watches.blank_error(999) or "")

    asyncio.run(scenario())


def test_observe_or_operate_reports_blank_error_for_watch(monkeypatch):
    monkeypatch.setattr(host, "system", lambda: "darwin")
    monkeypatch.setattr(ws, "_prepare", lambda: None)
    ex = LiveExecutor(mode="background", refused=frozenset())
    ex.programs = Mock()
    voice = RealtimeLiveSession(backend=object(), ring=FrameRing(), executor=ex)
    watch = Watch(46866, 136795, "Steam Helper", "com.valvesoftware.steam.helper", time.monotonic() + 30)

    def operate(step, _target, _check):
        if step.get("op") == "watch":
            return {"ok": True, "app": "Steam", "window": 136795, "status": "watch requested", "_watch": watch}
        raise macos_capture.BlankCaptureError("background window rendered blank/black while covered by other windows")

    monkeypatch.setattr(voice._windows, "_operate", operate)
    out = asyncio.run(voice._handle_tool("window_steps", {"steps": [{"app": "Steam", "op": "watch"}]}))
    assert out["ok"] is False
    assert "blank/black" in out["error"]
    assert out["results"][0]["ok"] is False
    assert out["results"][0]["view_sent"] is False


def test_screen_stream_ignores_blank_occluded_window_picture(monkeypatch):
    stream = macos_capture.ScreenStream(
        FrameRing(),
        capture_fn=lambda: (_ui_jpeg((64, 48)), 64, 48, 1, (0.0, 0.0), 1.0),
        target_window=lambda: SimpleNamespace(window_id=136795, covered=True, bounds=(0, 0, 64, 48)),
    )
    monkeypatch.setattr(
        macos_capture,
        "_window_picture",
        lambda *_a, **_kw: ((_jpeg((64, 48), (0, 0, 0)), 64, 48, 1, (0.0, 0.0), 1.0), (0, 0, 64, 48)),
    )
    captured, window, _area = stream._picture()
    assert window is None
    assert macos_capture.is_blank_frame(captured[0]) is False


def test_vision_timeout_is_20s_and_interrupt_cancels_immediately(monkeypatch):
    assert vision.LOCATE_TIMEOUT_S == 20.0
    frame = Frame(b"synthetic", 800, 400, 0, 1)
    monkeypatch.setattr(pointing, "_read", lambda _: [])

    recorded_timeouts: list[float] = []
    real_timeout = asyncio.timeout

    def spy_timeout(delay):
        recorded_timeouts.append(delay)
        return real_timeout(delay)

    monkeypatch.setattr(vision.asyncio, "timeout", spy_timeout)
    monkeypatch.setattr(vision, "_infer", AsyncMock(return_value=[[100, 100]]))
    locator = vision.Locator(lambda: "example/test")
    found = asyncio.run(locator.locate({"line": "click", "target": "Sign in"}, frame))
    assert not isinstance(found, Rejected)
    assert recorded_timeouts == [20.0]

    async def slow_interrupt():
        started = asyncio.Event()

        async def hang(*_args):
            started.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(vision, "_infer", hang)
        task = asyncio.create_task(locator.locate({"line": "click", "target": "Sign in"}, frame))
        await started.wait()
        t0 = time.monotonic()
        locator.interrupt()
        res = await task
        assert time.monotonic() - t0 < 1.0
        assert isinstance(res, Rejected) and "Interrupted" in res.reason

    asyncio.run(slow_interrupt())


def test_executor_maybe_unocclude_blank_handles_steam_helper(monkeypatch):
    from openprogram.programs.tools.computer_use.computer_use.desktop.macos import frameworks

    black = _png((64, 48), (0, 0, 0))
    painted = _ui_png((64, 48))
    rows = [_row(99, 0, 0, 800, 600), _row(136795, 10, 20, 800, 600)]
    fake_cg = SimpleNamespace(
        kCGWindowListOptionOnScreenOnly=1,
        kCGNullWindowID=0,
        CGWindowListCopyWindowInfo=lambda *_a: rows,
    )
    monkeypatch.setattr(frameworks, "_frameworks", lambda: (None, None, fake_cg, None))

    # Non-blank window is never raised/activated.
    comp = Mock()
    comp.capture_window.return_value = (painted, 1.0)
    unocclude = Mock(return_value=(painted, 1.0, True))
    monkeypatch.setattr(macos_capture, "unocclude_blank_window", unocclude)
    ex = LiveExecutor(mode="background")
    observed: dict = {"active": False}
    ex._maybe_unocclude_blank(comp, 46000, 46866, 136795, (46000, 46866), lambda: None, observed)
    unocclude.assert_not_called()
    assert observed["active"] is False

    # Blank occluded window triggers auto-unocclude with launcher PID.
    comp.capture_window.return_value = (black, 1.0)
    ex._maybe_unocclude_blank(comp, 46000, 46866, 136795, (46000, 46866), lambda: None, observed)
    unocclude.assert_called_once()
    assert unocclude.call_args.kwargs["launcher_pids"] == (46000,)
    assert observed["unoccluded_for_paint"] is True
    assert observed["active"] is True
