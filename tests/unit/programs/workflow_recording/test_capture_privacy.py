"""Privacy guarantees for macOS workflow recording capture."""
from __future__ import annotations

import ast
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from openprogram.programs.applications.workflow_recording import macos as mac_rec
from openprogram.programs.applications.workflow_recording import session
from openprogram.programs.tools.computer_use.computer_use.desktop.cross_platform import protected_bundles
from openprogram.state.user import config as user_config


def _rect(x: float, y: float, w: float, h: float):
    return SimpleNamespace(origin=SimpleNamespace(x=x, y=y), size=SimpleNamespace(width=w, height=h))


def _fake_sc_app(pid: int, bundle: str, name: str):
    return SimpleNamespace(
        processID=lambda: pid,
        bundleIdentifier=lambda: bundle,
        applicationName=lambda: name,
    )


def _make_capture(monkeypatch, tmp_path, *, apps_provider, refused_apps=None, running_apps=None, content_error=None):
    """Create a Capture with fake PyObjC frameworks and an isolated Recording."""
    config_calls = []

    def fake_read_config():
        config_calls.append(1)
        if refused_apps is None:
            return {}
        return {"computer_use": {"refused_apps": list(refused_apps)}}

    monkeypatch.setattr(user_config, "read_config", fake_read_config)

    display = SimpleNamespace(displayID=lambda: 1, frame=lambda: _rect(0.0, 0.0, 1440.0, 900.0))
    filter_calls: list[list] = []
    capture_calls: list[object] = []

    class FakeConfig:
        def __init__(self):
            self._w = 1
            self._h = 1

        def init(self):
            return self

        def setWidth_(self, w):
            self._w = w

        def setHeight_(self, h):
            self._h = h

        def setShowsCursor_(self, _flag):
            pass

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
        content = SimpleNamespace(displays=lambda: [display], applications=apps_provider)
        cb(content, None)

    def capture_image(content_filter, cfg, cb):
        capture_calls.append((content_filter, cfg))
        cb("fake-cg-image", None)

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
        def initWithCGImage_(self, _img):
            return self

        def representationUsingType_properties_(self, _kind, _props):
            return b"\xff\xd8fake-jpeg"

    running_map = running_apps or {}

    def lookup_running(pid: int):
        info = running_map.get(pid)
        if info is None:
            return None
        bundle, name = info
        return SimpleNamespace(bundleIdentifier=lambda: bundle, localizedName=lambda: name)

    fake_appkit = SimpleNamespace(
        NSBitmapImageRep=SimpleNamespace(alloc=lambda: FakeBitmap()),
        NSBitmapImageFileTypeJPEG=1,
        NSImageCompressionFactor="factor",
        NSRunningApplication=SimpleNamespace(runningApplicationWithProcessIdentifier_=lookup_running),
    )
    fake_ax = SimpleNamespace(
        AXIsProcessTrusted=lambda: True,
        AXUIElementCreateSystemWide=lambda: "sys",
    )
    fake_cg = SimpleNamespace(
        CGPreflightListenEventAccess=lambda: True,
        CGPreflightScreenCaptureAccess=lambda: True,
        CGDisplayPixelsWide=lambda _did: 1440,
        CGDisplayBounds=lambda _did: _rect(0.0, 0.0, 1440.0, 900.0),
    )
    monkeypatch.setattr(mac_rec._Frameworks, "get", classmethod(lambda cls: (fake_appkit, fake_ax, fake_cg, fake_sc)))

    rec = session.Recording(tmp_path / "rec001", "workflow", None)
    (rec.directory / "images").mkdir(parents=True, exist_ok=True)
    rec._file = open(rec.directory / "events.jsonl", "a", encoding="utf-8")
    cap = mac_rec.Capture(rec)
    return cap, rec, filter_calls, capture_calls, config_calls


def test_protected_bundles_uses_only_stdlib_and_matches_rules():
    path = Path(protected_bundles.__file__)
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    assert imported <= sys.stdlib_module_names

    assert protected_bundles.OWN_PREFIX == "ai.openprogram."
    assert {
        "ai.openprogram.desktop",
        "ai.openprogram.runtime",
        "com.apple.securityagent",
        "com.apple.loginwindow",
        "com.apple.keychainaccess",
        "com.apple.passwords",
        "com.1password.1password",
        "com.bitwarden.desktop",
        "org.keepassxc.keepassxc",
    } <= protected_bundles.SENSITIVE_BUNDLES

    assert protected_bundles.hidden_from_capture("ai.openprogram.desktop.dev", "OpenProgram Dev")
    assert protected_bundles.hidden_from_capture(" COM.1PASSWORD.1PASSWORD ", "1Password")
    assert protected_bundles.hidden_from_capture("com.apple.keychainaccess", "Keychain Access")
    assert protected_bundles.hidden_from_capture("com.example.Vault", "Vault", refused=frozenset({"com.example.vault"}))
    assert protected_bundles.hidden_from_capture("com.example.chat", "Signal", refused=frozenset({"signal"}))
    assert not protected_bundles.hidden_from_capture("com.apple.Safari", "Safari", refused=frozenset({"signal"}))
    assert not protected_bundles.hidden_from_capture("", "", refused=frozenset({""}))


def test_screenshot_excludes_sensitive_own_and_refused_applications(monkeypatch, tmp_path):
    safari = _fake_sc_app(101, "com.apple.Safari", "Safari")
    onepassword = _fake_sc_app(102, "com.1password.1password", "1Password")
    keychain = _fake_sc_app(103, "com.apple.keychainaccess", "Keychain Access")
    own_dev = _fake_sc_app(104, "ai.openprogram.desktop.dev", "OpenProgram Dev")
    refused_app = _fake_sc_app(105, "com.example.Vault", "Vault")

    cap, rec, filter_calls, capture_calls, config_calls = _make_capture(
        monkeypatch,
        tmp_path,
        apps_provider=lambda: [safari, onepassword, keychain, own_dev, refused_app],
        refused_apps=["com.example.Vault"],
    )
    try:
        data = cap._screenshot(100.0, 200.0, marker=False)
    finally:
        rec._file.close()

    assert data == b"\xff\xd8fake-jpeg"
    assert len(capture_calls) == 1
    assert len(filter_calls) == 1
    assert filter_calls[0] == [onepassword, keychain, own_dev, refused_app]
    assert len(config_calls) == 1


def test_screenshot_re_enumerates_mid_recording_and_snapshots_refused_apps(monkeypatch, tmp_path):
    safari = _fake_sc_app(101, "com.apple.Safari", "Safari")
    bitwarden = _fake_sc_app(202, "com.bitwarden.desktop", "Bitwarden")
    signal = _fake_sc_app(203, "org.whispersystems.signal-desktop", "Signal")
    later_app = _fake_sc_app(204, "com.example.Later", "Later")

    current_apps = [safari, signal, later_app]
    cap, rec, filter_calls, _capture_calls, config_calls = _make_capture(
        monkeypatch,
        tmp_path,
        apps_provider=lambda: list(current_apps),
        refused_apps=["Signal"],
    )
    try:
        # Changing config mid-recording must not affect an active Capture.
        monkeypatch.setattr(user_config, "read_config", lambda: {"computer_use": {"refused_apps": ["Signal", "Later"]}})

        assert cap._screenshot(10.0, 10.0, marker=False) == b"\xff\xd8fake-jpeg"
        assert filter_calls[-1] == [signal]

        # Launching a password manager mid-recording must exclude it on the next shot.
        current_apps.append(bitwarden)
        assert cap._screenshot(10.0, 10.0, marker=False) == b"\xff\xd8fake-jpeg"
        assert filter_calls[-1] == [signal, bitwarden]
        assert len(config_calls) == 1
    finally:
        rec._file.close()


def test_screenshot_fails_closed_when_enumeration_errors(monkeypatch, tmp_path):
    def boom():
        raise RuntimeError("SCShareableContent applications failed")

    cap, rec, filter_calls, capture_calls, _ = _make_capture(
        monkeypatch,
        tmp_path,
        apps_provider=boom,
    )
    try:
        assert cap._screenshot(10.0, 10.0, marker=False) is None
        assert filter_calls == []
        assert capture_calls == []

        # Recording keeps the event without writing an image when enumeration fails.
        rec.add(
            {"t": 100, "type": "click", "app": {"name": "Safari", "bundle": "com.apple.Safari"}},
            screenshot=lambda: cap._screenshot(10.0, 10.0, marker=False),
        )
    finally:
        rec._file.close()

    assert capture_calls == []
    assert list((rec.directory / "images").iterdir()) == []
    events = [json.loads(line) for line in (rec.directory / "events.jsonl").read_text(encoding="utf-8").splitlines()]
    assert len(events) == 1
    assert events[0]["type"] == "click"
    assert "image" not in events[0]


def test_screenshot_fails_closed_when_applications_none_or_shareable_content_errors(monkeypatch, tmp_path):
    cap_none, rec_none, filter_none, capture_none, _ = _make_capture(
        monkeypatch,
        tmp_path / "none",
        apps_provider=lambda: None,
    )
    try:
        assert cap_none._screenshot(10.0, 10.0, marker=False) is None
    finally:
        rec_none._file.close()
    assert filter_none == []
    assert capture_none == []

    cap_err, rec_err, filter_err, capture_err, _ = _make_capture(
        monkeypatch,
        tmp_path / "err",
        apps_provider=lambda: [],
        content_error="ScreenCaptureKit denied",
    )
    try:
        assert cap_err._screenshot(10.0, 10.0, marker=False) is None
    finally:
        rec_err._file.close()
    assert filter_err == []
    assert capture_err == []


def test_app_event_dropping_uses_same_rules_as_screenshots(monkeypatch, tmp_path):
    running = {
        101: ("com.apple.Safari", "Safari"),
        102: ("com.1password.1password", "1Password"),
        103: ("com.apple.keychainaccess", "Keychain Access"),
        104: ("ai.openprogram.desktop.dev", "OpenProgram Dev"),
        105: ("com.example.Vault", "Vault"),
        106: ("org.whispersystems.signal-desktop", "Signal"),
    }
    cap, rec, _, _, _ = _make_capture(
        monkeypatch,
        tmp_path,
        apps_provider=lambda: [],
        refused_apps=["com.example.Vault", "Signal"],
        running_apps=running,
    )
    try:
        assert cap._app(101) == {"name": "Safari", "bundle": "com.apple.Safari"}
        assert cap._app(102) is None
        assert cap._app(103) is None
        assert cap._app(104) is None
        assert cap._app(105) is None
        assert cap._app(106) is None
    finally:
        rec._file.close()


def test_recording_copy_drops_openprogram_synthetic_events(monkeypatch, tmp_path):
    from openprogram.programs.tools.computer_use.computer_use.desktop.macos.skylight import (
        FIELD_EVENT_SOURCE_USER_DATA,
        LIVE_CONTROL_EVENT_USER_DATA,
        SYNTHETIC_EVENT_USER_DATA,
    )

    cap, rec, _, _, _ = _make_capture(monkeypatch, tmp_path, apps_provider=lambda: [])
    try:
        cap.cg.CGEventGetLocation = lambda _ev: SimpleNamespace(x=42.0, y=84.0)
        cap.cg.CGEventGetFlags = lambda _ev: 0
        cap.cg.CGEventGetIntegerValueField = lambda ev, field: ev.get(field, 0)
        cap.cg.CGEventKeyboardGetUnicodeString = lambda _ev, _n, _a, _b: (1, "a")

        assert cap._copy(mac_rec._LEFT_DOWN, {FIELD_EVENT_SOURCE_USER_DATA: SYNTHETIC_EVENT_USER_DATA, 1: 1}) is None
        assert cap._copy(mac_rec._KEY_DOWN, {FIELD_EVENT_SOURCE_USER_DATA: LIVE_CONTROL_EVENT_USER_DATA, 9: 0}) is None

        real_row = cap._copy(mac_rec._LEFT_DOWN, {FIELD_EVENT_SOURCE_USER_DATA: 0, 1: 2})
        assert real_row is not None
        assert real_row["kind"] == mac_rec._LEFT_DOWN
        assert real_row["count"] == 2
        assert real_row["point"] == (42.0, 84.0)
    finally:
        rec._file.close()


def test_recording_and_live_control_share_event_hub_without_synthetic_leak(monkeypatch, tmp_path):
    from openprogram.programs.applications.live_control.killswitch import KillSwitch, PhysicalInputMonitor
    from openprogram.programs.tools.computer_use.computer_use.desktop.macos import event_hub
    from openprogram.programs.tools.computer_use.computer_use.desktop.macos.skylight import (
        LIVE_CONTROL_EVENT_USER_DATA,
        SYNTHETIC_EVENT_USER_DATA,
    )

    monkeypatch.setattr(sys, "platform", "darwin")

    cap, rec, _, _, _ = _make_capture(monkeypatch, tmp_path, apps_provider=lambda: [])
    # Keep work loop from doing real AX lookups while testing hub -> queue delivery.
    handled: list[dict] = []
    handled_event = __import__("threading").Event()
    monkeypatch.setattr(cap, "_poll_focus", lambda initial=False: None)

    def record_handle(row: dict) -> None:
        handled.append(row)
        if len(handled) >= 2:
            handled_event.set()

    monkeypatch.setattr(cap, "_handle", record_handle)

    taps: list[object] = []

    class FakeTap:
        def __init__(self, kinds, on_event, on_disabled):
            self.kinds = kinds
            self.on_event = on_event
            self.on_disabled = on_disabled
            self.stop_ev = __import__("threading").Event()
            self.closed = False

        def run(self):
            self.stop_ev.wait(timeout=5.0)

        def wake(self):
            self.stop_ev.set()

        def reenable(self):
            pass

        def close(self):
            self.closed = True
            self.stop_ev.set()

    class FakeDriver:
        def open_tap(self, kinds, on_event, on_disabled):
            t = FakeTap(kinds, on_event, on_disabled)
            taps.append(t)
            return t

    hub = event_hub.EventHub(driver=FakeDriver())
    monkeypatch.setattr(event_hub, "subscribe", hub.subscribe)

    ks = KillSwitch()
    takeovers: list[str] = []
    monitor = PhysicalInputMonitor(ks, on_takeover=takeovers.append, watch_takeover=lambda: True)

    try:
        cap.start()
        assert monitor.start() is True
        active_tap = taps[-1]

        # Synthetic events (both OPCU and OPLC) reach neither recording nor live control.
        click_ev = event_hub.InputEvent(
            kind=event_hub.LEFT_MOUSE_DOWN, point=(100.0, 200.0), flags=0, time=1.0, clicks=1
        )
        scroll_ev = event_hub.InputEvent(
            kind=event_hub.SCROLL_WHEEL, point=(100.0, 200.0), flags=0, time=1.1, dy=-4, dx=0
        )
        active_tap.on_event(click_ev, SYNTHETIC_EVENT_USER_DATA)
        active_tap.on_event(scroll_ev, LIVE_CONTROL_EVENT_USER_DATA)
        assert takeovers == []
        assert handled == []

        # Real user events fan out to BOTH subscribers through the single hub tap.
        active_tap.on_event(click_ev, 0)
        active_tap.on_event(scroll_ev, 0)
        assert handled_event.wait(timeout=2.0) is True
        assert [row["kind"] for row in handled] == [mac_rec._LEFT_DOWN, mac_rec._SCROLL]
        assert handled[0]["count"] == 1
        assert handled[1]["dy"] == -4
        assert takeovers == ["physical_input", "physical_input"]
    finally:
        monitor.stop()
        cap.stop()
        rec._file.close()

    assert hub.is_running is False

