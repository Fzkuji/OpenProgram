"""Unit tests for the single shared macOS display capture module (C2)."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from openprogram.programs.applications.live_control import macos_capture
from openprogram.programs.applications.live_control.frames import FrameRing
from openprogram.programs.applications.workflow_recording import macos as mac_rec
from openprogram.programs.applications.workflow_recording import session as rec_session
from openprogram.programs.tools.computer_use.computer_use.desktop.cross_platform.base import (
    ComputerUseError,
    NotDispatched,
)
from openprogram.programs.tools.computer_use.computer_use.desktop.cross_platform.protected_bundles import (
    hidden_from_capture,
)
from openprogram.programs.tools.computer_use.computer_use.desktop.macos import (
    capture as mac_capture,
    frameworks as mac_fw,
    screen as screen_mod,
)
from openprogram.state.user import config as user_config

REPO_ROOT = Path(__file__).resolve().parents[5]


def _rect(x: float, y: float, w: float, h: float):
    return SimpleNamespace(origin=SimpleNamespace(x=x, y=y), size=SimpleNamespace(width=w, height=h))


def _fake_sc_app(pid: int, bundle: str, name: str):
    return SimpleNamespace(
        processID=lambda: pid,
        bundleIdentifier=lambda: bundle,
        applicationName=lambda: name,
    )


def _install_fake_frameworks(
    monkeypatch,
    *,
    displays,
    apps_provider,
    content_error=None,
    image_result="fake-cg-image",
    windows=(),
    encode_returns=None,
):
    filter_calls: list[list] = []
    capture_calls: list[dict] = []
    encode_calls: list[tuple[object, object, dict]] = []

    class FakeConfig:
        def __init__(self):
            self._w = 0
            self._h = 0
            self._cursor = None
            self._source_rect = None

        def init(self):
            return self

        def setWidth_(self, w):
            self._w = w

        def setHeight_(self, h):
            self._h = h

        def setShowsCursor_(self, flag):
            self._cursor = flag

        def setSourceRect_(self, rect):
            self._source_rect = rect

        def width(self):
            return self._w

        def height(self):
            return self._h

    class FakeFilter:
        def initWithDisplay_excludingApplications_exceptingWindows_(self, disp, excluded, excepted):
            filter_calls.append(list(excluded))
            return SimpleNamespace(display=disp, excluded=list(excluded), excepted=list(excepted))

    def get_shareable(_excl, _on_screen, cb):
        if content_error is not None:
            cb(None, content_error)
            return
        cb(SimpleNamespace(displays=lambda: list(displays), applications=apps_provider,
                           windows=lambda: list(windows)), None)

    def capture_image(content_filter, cfg, cb):
        capture_calls.append({
            "filter": content_filter,
            "width": cfg._w,
            "height": cfg._h,
            "cursor": cfg._cursor,
            "source_rect": cfg._source_rect,
        })
        cb(image_result, None)

    fake_sc = SimpleNamespace(
        SCShareableContent=SimpleNamespace(
            getShareableContentExcludingDesktopWindows_onScreenWindowsOnly_completionHandler_=get_shareable,
        ),
        SCStreamConfiguration=SimpleNamespace(alloc=lambda: FakeConfig()),
        SCContentFilter=SimpleNamespace(alloc=lambda: FakeFilter()),
        SCScreenshotManager=SimpleNamespace(
            captureImageWithFilter_configuration_completionHandler_=capture_image,
        ),
    )

    class FakeBitmap:
        def initWithCGImage_(self, img):
            self._img = img
            return self

        def pixelsWide(self):
            return 1440

        def pixelsHigh(self):
            return 900

        def representationUsingType_properties_(self, kind, props):
            encode_calls.append((self._img, kind, dict(props)))
            if encode_returns is not None:
                return encode_returns(kind, props)
            return b"\x89PNG-fake" if kind == "PNG" else b"\xff\xd8-fake-jpeg"

    fake_appkit = SimpleNamespace(
        NSBitmapImageRep=SimpleNamespace(alloc=lambda: FakeBitmap()),
        NSBitmapImageFileTypePNG="PNG",
        NSBitmapImageFileTypeJPEG="JPEG",
        NSImageCompressionFactor="compression",
    )
    fake_ax = SimpleNamespace(
        AXIsProcessTrusted=lambda: True,
        AXUIElementCreateSystemWide=lambda: "sys",
    )
    fake_cg = SimpleNamespace(
        CGPreflightScreenCaptureAccess=lambda: True,
        CGPreflightListenEventAccess=lambda: True,
        CGDisplayPixelsWide=lambda _did: 1440,
        CGDisplayBounds=lambda _did: _rect(0.0, 0.0, 1440.0, 900.0),
    )

    monkeypatch.setattr(mac_fw._Frameworks, "get", classmethod(lambda cls: (fake_appkit, fake_ax, fake_cg, fake_sc)))
    monkeypatch.setattr(mac_fw, "support", lambda: {"available": True, "reason": ""})
    return filter_calls, capture_calls, encode_calls


def test_display_image_requires_hidden_keyword_argument():
    with pytest.raises(TypeError):
        mac_capture.display_image(1, (1440.0, 900.0), 1.0)  # type: ignore[call-arg]


def test_png_and_jpeg_encoding_and_error_handling(monkeypatch):
    disp = SimpleNamespace(displayID=lambda: 1, frame=lambda: _rect(0.0, 0.0, 1440.0, 900.0))
    _filters, capture_calls, encode_calls = _install_fake_frameworks(
        monkeypatch,
        displays=[disp],
        apps_provider=lambda: [],
    )

    image = mac_capture.display_image(
        1,
        (1440.0, 900.0),
        0.5,
        hidden=lambda _owner: False,
        region=(10.0, 20.0, 300.0, 150.0),
        cursor=True,
    )
    assert image == "fake-cg-image"
    assert capture_calls[-1]["width"] == 150
    assert capture_calls[-1]["height"] == 75
    assert capture_calls[-1]["cursor"] is True
    assert capture_calls[-1]["source_rect"] == ((10.0, 20.0), (300.0, 150.0))

    assert mac_capture.png(image) == b"\x89PNG-fake"
    assert encode_calls[-1] == ("fake-cg-image", "PNG", {})

    assert mac_capture.jpeg(image, quality=0.7) == b"\xff\xd8-fake-jpeg"
    assert encode_calls[-1] == ("fake-cg-image", "JPEG", {"compression": 0.7})

    data, w, h = mac_capture.jpeg_with_size(image, quality=0.8)
    assert (data, w, h) == (b"\xff\xd8-fake-jpeg", 1440, 900)
    assert encode_calls[-1] == ("fake-cg-image", "JPEG", {"compression": 0.8})

    # Encoding returning None must raise ComputerUseError.
    _install_fake_frameworks(
        monkeypatch,
        displays=[disp],
        apps_provider=lambda: [],
        encode_returns=lambda _k, _p: None,
    )
    with pytest.raises(ComputerUseError, match="encoded"):
        mac_capture.png(image)
    with pytest.raises(ComputerUseError, match="encoded"):
        mac_capture.jpeg(image)


def test_display_image_fails_closed_without_unexcluded_fallback(monkeypatch):
    disp = SimpleNamespace(displayID=lambda: 1, frame=lambda: _rect(0.0, 0.0, 1440.0, 900.0))

    # applications() returning None must raise and never capture.
    filters, captures, _ = _install_fake_frameworks(monkeypatch, displays=[disp], apps_provider=lambda: None)
    with pytest.raises(ComputerUseError):
        mac_capture.display_image(1, (1440.0, 900.0), 1.0, hidden=lambda _o: False)
    assert filters == [] and captures == []

    # applications() raising must propagate and never capture.
    def boom():
        raise RuntimeError("app list failed")

    filters2, captures2, _ = _install_fake_frameworks(monkeypatch, displays=[disp], apps_provider=boom)
    with pytest.raises(RuntimeError, match="app list failed"):
        mac_capture.display_image(1, (1440.0, 900.0), 1.0, hidden=lambda _o: False)
    assert filters2 == [] and captures2 == []

    # Disconnected display raises NotDispatched.
    filters3, captures3, _ = _install_fake_frameworks(monkeypatch, displays=[disp], apps_provider=lambda: [])
    with pytest.raises(NotDispatched, match="no longer connected"):
        mac_capture.display_image(99, (1440.0, 900.0), 1.0, hidden=lambda _o: False)
    assert filters3 == [] and captures3 == []


def test_all_three_callers_exclude_identical_applications_and_recording_marks_before_jpeg(monkeypatch, tmp_path):
    safari = _fake_sc_app(101, "com.apple.Safari", "Safari")
    onepassword = _fake_sc_app(102, "com.1password.1password", "1Password")
    keychain = _fake_sc_app(103, "com.apple.keychainaccess", "Keychain Access")
    own_dev = _fake_sc_app(104, "ai.openprogram.desktop.dev", "OpenProgram Dev")
    vault = _fake_sc_app(105, "com.example.Vault", "Vault")
    signal = _fake_sc_app(106, "org.whispersystems.signal-desktop", "Signal")
    all_apps = [safari, onepassword, keychain, own_dev, vault, signal]
    expected_computer_use_excluded = [own_dev, vault, signal]
    expected_recording_excluded = [onepassword, keychain, own_dev, vault, signal]

    disp = SimpleNamespace(displayID=lambda: 1, frame=lambda: _rect(0.0, 0.0, 1440.0, 900.0))
    filter_calls, capture_calls, encode_calls = _install_fake_frameworks(
        monkeypatch,
        displays=[disp],
        apps_provider=lambda: list(all_apps),
        windows=[SimpleNamespace(name=name, owningApplication=lambda app=app: app, windowLayer=lambda level=level: level)
                 for name, app, level in (("bar", own_dev, 3), ("main", own_dev, 0), ("vault", vault, 0))],
    )

    refused_list = ["com.example.Vault", "Signal"]
    refused_set = frozenset(item.lower() for item in refused_list)
    monkeypatch.setattr(user_config, "read_config", lambda: {"computer_use": {"refused_apps": refused_list}})

    # 1. MacScreen.capture: hides own + user-refused only (password managers and Keychain are visible)
    mac_screen = screen_mod.MacScreen()
    display_obj = screen_mod.Display(id=1, origin=(0.0, 0.0), size=(1440.0, 900.0), backing=1.0, main=True)
    png_bytes = mac_screen.capture(
        display_obj,
        1.0,
        hidden=lambda owner: owner.own or hidden_from_capture(owner.bundle, owner.name, refused=refused_set),
    )
    assert png_bytes == b"\x89PNG-fake"
    assert filter_calls[-1] == expected_computer_use_excluded
    assert capture_calls[-1]["cursor"] is False

    # 2. Live Control _default_capture (via real MacScreen type -> mac_capture.display_image)
    monkeypatch.setattr(mac_screen, "displays", lambda: [display_obj])
    monkeypatch.setattr(screen_mod, "backend", lambda: mac_screen)
    lc_result = macos_capture._default_capture(display_id=1, refused=refused_set)
    assert lc_result is not None
    assert lc_result[0] == b"\xff\xd8-fake-jpeg"
    assert (lc_result[1], lc_result[2]) == (1440, 900)
    assert filter_calls[-1] == expected_computer_use_excluded
    # Live Control sees OpenProgram's main window and not its bar; the two other pictures show neither.
    assert [[window.name for window in call["filter"].excepted] for call in capture_calls] == [[], ["main"]]
    assert capture_calls[-1]["cursor"] is False

    # 3. Workflow recording Capture._screenshot keeps its own drop list and marks CGImage before JPEG encoding
    rec = rec_session.Recording(tmp_path / "rec001", "workflow", None)
    (rec.directory / "images").mkdir(parents=True, exist_ok=True)
    rec._file = open(rec.directory / "events.jsonl", "a", encoding="utf-8")
    try:
        cap = mac_rec.Capture(rec)
        marked_calls: list[tuple[object, float, float]] = []

        def fake_mark(img, px, py):
            marked_calls.append((img, px, py))
            return "marked-cg-image"

        monkeypatch.setattr(cap, "_mark", fake_mark)
        rec_jpeg = cap._screenshot(144.0, 90.0, marker=True)
    finally:
        rec._file.close()

    assert rec_jpeg == b"\xff\xd8-fake-jpeg"
    assert filter_calls[-1] == expected_recording_excluded
    assert capture_calls[-1]["cursor"] is True
    assert len(marked_calls) == 1 and marked_calls[0][0] == "fake-cg-image"
    # Encoded image MUST be the marked CGImage with quality 0.7.
    assert encode_calls[-1] == ("marked-cg-image", "JPEG", {"compression": 0.7})
    assert filter_calls[0] == filter_calls[1] == expected_computer_use_excluded
    assert filter_calls[2] == expected_recording_excluded


def test_live_control_screen_stream_frame_ring_luma_diff_through_shared_capture(monkeypatch):
    AppKit = pytest.importorskip("AppKit")
    Quartz = pytest.importorskip("Quartz")
    _ = AppKit

    def make_cg_image(w: int, h: int, *, bright_rect: tuple[int, int, int, int] | None = None):
        cs = Quartz.CGColorSpaceCreateDeviceRGB()
        ctx = Quartz.CGBitmapContextCreate(None, w, h, 8, w * 4, cs, Quartz.kCGImageAlphaPremultipliedLast)
        Quartz.CGContextSetRGBFillColor(ctx, 0.05, 0.05, 0.05, 1.0)
        Quartz.CGContextFillRect(ctx, Quartz.CGRectMake(0, 0, w, h))
        if bright_rect is not None:
            x, y, rw, rh = bright_rect
            Quartz.CGContextSetRGBFillColor(ctx, 0.95, 0.95, 0.95, 1.0)
            Quartz.CGContextFillRect(ctx, Quartz.CGRectMake(x, y, rw, rh))
        return Quartz.CGBitmapContextCreateImage(ctx)

    frames_seq = iter([
        make_cg_image(320, 180),
        make_cg_image(320, 180),
        make_cg_image(320, 180, bright_rect=(160, 0, 160, 90)),
    ])
    disp = screen_mod.Display(id=1, origin=(0.0, 0.0), size=(320.0, 180.0), backing=1.0, main=True)
    mac_screen = screen_mod.MacScreen()
    monkeypatch.setattr(mac_screen, "displays", lambda: [disp])
    monkeypatch.setattr(screen_mod, "backend", lambda: mac_screen)
    monkeypatch.setattr(mac_capture, "display_image", lambda *a, **k: next(frames_seq))

    ring = FrameRing()
    stream = macos_capture.ScreenStream(ring, display_id=1, refused=frozenset())

    first = stream.step_once()
    assert first is not None and first.changed is True and first.changed_fraction == 1.0
    assert (first.width, first.height) == (320, 180)

    # Identical frame is change-gated out.
    second = stream.step_once()
    assert second is None
    assert ring.seq == 1

    # Distinct luma region triggers change-gated push with localized changed_rect.
    third = stream.step_once()
    assert third is not None and third.changed is True
    assert 0.05 < third.changed_fraction < 0.95
    assert third.changed_rect is not None
    assert ring.seq == 2


def test_only_capture_py_calls_sckit_screenshot_manager():
    checked = [
        "openprogram/programs/tools/computer_use/computer_use/desktop/macos/capture.py",
        "openprogram/programs/tools/computer_use/computer_use/desktop/macos/screen.py",
        "openprogram/programs/applications/live_control/macos_capture.py",
        "openprogram/programs/applications/workflow_recording/macos.py",
    ]
    hits = [
        rel
        for rel in checked
        if "SCScreenshotManager" in (REPO_ROOT / rel).read_text(encoding="utf-8")
    ]
    assert hits == ["openprogram/programs/tools/computer_use/computer_use/desktop/macos/capture.py"]
