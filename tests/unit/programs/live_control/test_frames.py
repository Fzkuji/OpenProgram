"""Unit tests for in-memory FrameRing and change-gated diff_box."""
from __future__ import annotations

import asyncio

import pytest

from openprogram.programs.applications.live_control.frames import FrameRing, diff_box

AppKit = pytest.importorskip("AppKit")
Quartz = pytest.importorskip("Quartz")


def _jpeg(color: tuple[float, float, float], *, rect: tuple[int, int, int, int] | None = None) -> bytes:
    w, h = 320, 200
    cs = Quartz.CGColorSpaceCreateDeviceRGB()
    ctx = Quartz.CGBitmapContextCreate(None, w, h, 8, w * 4, cs, Quartz.kCGImageAlphaPremultipliedLast)
    Quartz.CGContextSetRGBFillColor(ctx, color[0], color[1], color[2], 1.0)
    Quartz.CGContextFillRect(ctx, Quartz.CGRectMake(0, 0, w, h))
    if rect is not None:
        x0, y0, x1, y1 = rect
        Quartz.CGContextSetRGBFillColor(ctx, 1.0, 0.1, 0.1, 1.0)
        # CoreGraphics origin is bottom-left; flip y for top-left test rects.
        Quartz.CGContextFillRect(ctx, Quartz.CGRectMake(x0, h - y1, x1 - x0, y1 - y0))
    cg_img = Quartz.CGBitmapContextCreateImage(ctx)
    rep = AppKit.NSBitmapImageRep.alloc().initWithCGImage_(cg_img)
    data = rep.representationUsingType_properties_(
        AppKit.NSBitmapImageFileTypeJPEG,
        {AppKit.NSImageCompressionFactor: 0.9},
    )
    return bytes(data)


def test_diff_box_detects_identical_and_changed_frames():
    base = _jpeg((0.1, 0.15, 0.2))
    frac0, box0 = diff_box(None, base)
    assert frac0 == 1.0 and box0 == (0, 0, 320, 200)

    frac_same, box_same = diff_box(base, base)
    assert frac_same == 0.0 and box_same is None

    changed = _jpeg((0.1, 0.15, 0.2), rect=(80, 50, 160, 110))
    frac_diff, box_diff = diff_box(base, changed)
    assert 0.0 < frac_diff < 0.5
    assert box_diff is not None
    assert box_diff[0] <= 85 and box_diff[2] >= 155


def test_diff_box_cell_fraction_on_opposite_corners_and_pure_python_fallback(monkeypatch):
    import openprogram.programs.applications.live_control.frames as frames_mod

    w, h = 320, 180
    cs = Quartz.CGColorSpaceCreateDeviceRGB()

    def make_corners(with_dots: bool) -> bytes:
        ctx = Quartz.CGBitmapContextCreate(None, w, h, 8, w * 4, cs, Quartz.kCGImageAlphaPremultipliedLast)
        Quartz.CGContextSetRGBFillColor(ctx, 0.05, 0.05, 0.05, 1.0)
        Quartz.CGContextFillRect(ctx, Quartz.CGRectMake(0, 0, w, h))
        if with_dots:
            Quartz.CGContextSetRGBFillColor(ctx, 1.0, 1.0, 1.0, 1.0)
            Quartz.CGContextFillRect(ctx, Quartz.CGRectMake(0, h - 6, 6, 6))
            Quartz.CGContextFillRect(ctx, Quartz.CGRectMake(w - 6, 0, 6, 6))
        cg_img = Quartz.CGBitmapContextCreateImage(ctx)
        rep = AppKit.NSBitmapImageRep.alloc().initWithCGImage_(cg_img)
        return bytes(rep.representationUsingType_properties_(AppKit.NSBitmapImageFileTypeJPEG, {AppKit.NSImageCompressionFactor: 0.95}))

    img_a = make_corners(False)
    img_b = make_corners(True)

    frac, box = diff_box(img_a, img_b)
    assert box is not None
    assert box[0] <= 10 and box[1] <= 10 and box[2] >= 310 and box[3] >= 170
    # Two small corner patches must report small cell fraction, NOT 1.0 bounding-box area!
    assert 0.0 < frac < 0.05

    # Pure-Python memoryview fallback when numpy is unavailable
    monkeypatch.setattr(frames_mod, "_NUMPY_DISABLED", True, raising=False)
    frac_py, box_py = diff_box(img_a, img_b)
    assert box_py == box
    assert abs(frac_py - frac) < 1e-6

    # Static re-encoded frame stays 0.0 under pure-Python fallback
    img_a_re = make_corners(False)
    frac_static, box_static = diff_box(img_a, img_a_re)
    assert frac_static == 0.0 and box_static is None


def test_crop_jpeg_and_ring_clear():
    from openprogram.programs.applications.live_control.frames import crop_jpeg

    src = _jpeg((0.1, 0.1, 0.1), rect=(40, 30, 140, 110))
    cropped = crop_jpeg(src, (40, 30, 100, 80))
    assert cropped is not None and len(cropped) > 50
    nsdata = AppKit.NSData.dataWithBytes_length_(cropped, len(cropped))
    rep = AppKit.NSBitmapImageRep.imageRepWithData_(nsdata)
    assert rep is not None
    assert int(rep.pixelsWide()) == 100 and int(rep.pixelsHigh()) == 80

    ring = FrameRing(maxlen=4)
    ring.push(jpeg=src, width=320, height=200)
    assert ring.newest() is not None
    ring.clear()
    assert ring.newest() is None and ring.seq == 1


def test_a_frame_that_comes_later_is_waited_for():
    async def scenario():
        ring = FrameRing(maxlen=4)
        img1 = _jpeg((0.05, 0.05, 0.05))
        img2 = _jpeg((0.05, 0.05, 0.05), rect=(10, 10, 80, 80))
        got_first = asyncio.Event()

        async def producer():
            await asyncio.sleep(0)
            ring.push(jpeg=img1, width=320, height=200, scale=2.0, origin=(100.0, 50.0))
            await asyncio.wait_for(got_first.wait(), timeout=1.0)
            ring.push(jpeg=img2, width=320, height=200, scale=2.0, origin=(100.0, 50.0), changed=True)

        task = asyncio.create_task(producer())
        first = await ring.wait_for(lambda _frame: True, timeout=1.0)
        assert first is not None and first.seq == 1
        assert first.to_screen_point(40, 20) == (120.0, 60.0)
        got_first.set()

        nxt = await ring.wait_for(lambda frame: frame.seq > first.seq and frame.changed, timeout=1.0)
        assert nxt is not None and nxt.seq == 2
        await task

    asyncio.run(scenario())


def test_quick_step_never_reuses_a_vanished_target_but_ignores_a_ticking_clock(monkeypatch):
    from openprogram.programs.applications.live_control.executor import ExecResult, LiveExecutor
    from openprogram.programs.applications.live_control.realtime import RealtimeLiveSession
    from openprogram.programs.tools.computer_use.computer_use.desktop.cross_platform import ocr

    rt = RealtimeLiveSession(backend=object(), ring=FrameRing(), executor=LiveExecutor(mode="background"))
    sent = []
    monkeypatch.setattr(ocr, "recognize", lambda *_: [ocr.TextBox("Open", 20, 10, 20, 20)])

    def show(rect):
        frame = rt.ring.push(jpeg=_jpeg((0.1, 0.15, 0.2), rect=rect), width=320, height=200)
        rt._last_screen = frame
        return frame

    async def execute(cmd, frame):
        sent.append(cmd.raw)
        return ExecResult(ok=True, via="test", cursor=(90.0, 80.0))

    async def fresh(*args):
        show((240, 0, 248, 6))
        return True

    async def run():
        rt.executor.execute = execute
        rt._fresh_view = fresh
        show((234, 0, 242, 6))
        result = await rt._handle_tool("quick_step", {"line": "double 90 80"})
        assert result["effect"] == "unchanged" and result["nearby"][0]["label"] == "Open"
        show((234, 0, 242, 6))
        result = await rt._handle_tool("quick_step", {"line": "double #1"})
        assert result["effect"] == "unchanged"
        show((80, 65, 110, 95))
        rt.ring.push(jpeg=_jpeg((0.1, 0.15, 0.2)), width=320, height=200)
        assert not (await rt._handle_tool("quick_step", {"line": "double 90 80"}))["ok"]
        # A third frame can arrive while the first two are being compared off the event loop.
        from openprogram.programs.applications.live_control import pointing
        compare = pointing.target_changed
        old = show((80, 65, 110, 95))
        rt.ring.push(jpeg=_jpeg((0.1, 0.15, 0.2), rect=(80, 65, 110, 95)), width=320, height=200)
        gone = _jpeg((0.1, 0.15, 0.2))

        def during_comparison(*args):
            rt.ring.push(jpeg=gone, width=old.width, height=old.height)
            return compare(*args)

        monkeypatch.setattr(pointing, "target_changed", during_comparison)
        assert not (await rt._handle_tool("quick_step", {"line": "double 90 80"}))["ok"]
        assert sent == ["double 90 80", "double #1"]

    asyncio.run(run())


def test_a_capture_keeps_its_start_time_for_input_verification():
    import time
    from openprogram.programs.applications.live_control.macos_capture import ScreenStream
    from openprogram.programs.applications.live_control.frames import FrameRing

    points = []

    def capture():
        points.append(time.monotonic())
        return b"pixels", 400, 300, 1, (0, 0), 1.0

    stream = ScreenStream(FrameRing(), capture_fn=capture, refused=frozenset())
    frame = stream.step_once()
    assert frame.ts <= points[0]


def test_unrelated_change_does_not_confirm_a_click(monkeypatch):
    from openprogram.programs.applications.live_control.executor import ExecResult, LiveExecutor
    from openprogram.programs.applications.live_control.realtime import RealtimeLiveSession

    rt = RealtimeLiveSession(backend=object(), ring=FrameRing(), executor=LiveExecutor(mode="background"))
    sent = []

    def show(rect=None):
        rt._last_screen = rt.ring.push(jpeg=_jpeg((0.1, 0.15, 0.2), rect=rect), width=320, height=200)

    async def execute(cmd, frame):
        sent.append(cmd.raw)
        return ExecResult(ok=True, via="test", cursor=(90.0, 80.0))

    async def fresh(*args):
        show(changes.pop(0))
        return True

    changes = [(212, 78, 305, 150), (66, 58, 108, 95)]
    monkeypatch.setattr(rt.executor, "execute", execute)
    monkeypatch.setattr(rt, "_fresh_view", fresh)

    async def run():
        show()
        result = await rt._handle_tool("quick_step", {"line": "click 90 80"})
        assert result["ok"] and result["effect"] == "changed_elsewhere"
        assert "do not repeat" in result["status"].lower()
        show()
        result = await rt._handle_tool("quick_step", {"line": "click 90 80"})
        assert result["effect"] == "changed"
        assert len(sent) == 2

    asyncio.run(run())


def test_drag_result_locates_both_ends_and_distinguishes_the_drop(monkeypatch):
    from openprogram.programs.applications.live_control.executor import ExecResult, LiveExecutor
    from openprogram.programs.applications.live_control.realtime import RealtimeLiveSession

    rt = RealtimeLiveSession(backend=object(), ring=FrameRing(), executor=LiveExecutor(mode="background"))
    calls = []

    def show(x):
        img = _jpeg((0.1, 0.15, 0.2), rect=(x - 15, 75, x + 15, 105))
        rt._last_screen = rt.ring.push(jpeg=img, width=320, height=200)

    async def execute(cmd, frame):
        calls.append(cmd.verb)
        return ExecResult(ok=True, via="test", cursor=(260.0, 90.0))

    async def fresh(*args):
        show(260 if len(calls) == 1 else 160)
        return True

    monkeypatch.setattr(rt.executor, "execute", execute)
    monkeypatch.setattr(rt, "_fresh_view", fresh)

    async def run():
        for at_drop in (True, False):
            show(60)
            result = await rt._handle_tool("quick_step", {"line": "drag 60 90 260 90"})
            assert result["input_pixels"] == [(60, 90), (260, 90)]
            assert result["changed_near_input"] == [True, at_drop]
        assert calls == ["drag", "drag"]

    asyncio.run(run())
