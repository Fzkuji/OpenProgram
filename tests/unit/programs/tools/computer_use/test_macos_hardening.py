"""Focused unit tests for macOS computer_use hardening (SkyLight, security, multi-window keys, Retina, watch teardown)."""
from __future__ import annotations

import ctypes
from types import SimpleNamespace

import pytest

from openprogram.host import machines
from openprogram.programs.tools.computer_use.computer_use import tool as entry
from openprogram.programs.tools.computer_use.computer_use.contract import Call
from openprogram.programs.tools.computer_use.computer_use.desktop.cross_platform import audio, base, keys
from openprogram.programs.tools.computer_use.computer_use.desktop.cross_platform.tree import Node
from openprogram.programs.tools.computer_use.computer_use.desktop.macos import (
    computer as macos,
    frameworks as mac_frameworks,
    keyboard as mac_keyboard,
    screen as mac_screen,
    skylight as mac_skylight,
    window_watch,
)
from openprogram.programs.tools.computer_use.computer_use.providers.screen.step_arguments import Policy
from openprogram.programs.tools.computer_use.computer_use.providers.window import provider as window_provider
from openprogram.programs.tools.computer_use.computer_use.routing import registry
from openprogram.runtime.agent.turns.request import reset_turn_request, set_turn_request
from openprogram.runtime.permissions.refusal import Refused


# ----------------------------------------------------------------- 1. SkyLight & synthetic event tagging


def test_skylight_post_skips_offset_16_checks_pointer_alignment_and_uses_autorelease_pool(monkeypatch):
    sky = mac_skylight.SkyLight.__new__(mac_skylight.SkyLight)
    sky.available = True
    sky.keyboard_auth = True
    sky._auth_class = 0x111
    sky._auth_selector = 0x222

    # Craft a 48-byte buffer representing __CGEvent:
    # offset 16 has a non-zero scalar flag (would trap if dereferenced!),
    # offset 24 has an unaligned value (0x200000003),
    # offset 32 has either 0 (first check) or a valid aligned 64-bit pointer (0x100000008).
    buf = (ctypes.c_uint64 * 6)()
    base_addr = ctypes.addressof(buf)
    buf[2] = 0x100000010  # offset 16: MUST NEVER be probed!
    buf[3] = 0x200000003  # offset 24: unaligned, must be rejected!
    buf[4] = 0            # offset 32: null -> no auth call even though offset 16 is non-zero!

    calls = []
    pools = []

    class _Pool:
        def __enter__(self):
            pools.append("enter")

        def __exit__(self, *exc):
            pools.append("exit")

    fake_objc = SimpleNamespace(pyobjc_id=lambda ev: ev, autorelease_pool=lambda: _Pool())
    monkeypatch.setitem(__import__("sys").modules, "objc", fake_objc)

    sky._factory = lambda cls, sel, rec, pid, ver: calls.append(("factory", rec, pid, ver)) or 0xABCDEF00
    sky.sky = SimpleNamespace(
        SLEventSetAuthenticationMessage=lambda p, msg: calls.append(("auth", p, msg)),
        SLEventPostToPid=lambda pid, p: calls.append(("post", pid, p)),
    )

    sky.post(42, base_addr, keyboard=True)
    assert calls == [("post", 42, base_addr)], "offset 16 scalar flags and unaligned offset 24 must be ignored"
    assert pools == []

    # Now place a valid 8-byte-aligned >4GB pointer at offset 32.
    calls.clear()
    buf[4] = 0x180000020
    sky.post(42, base_addr, keyboard=True)
    assert pools == ["enter", "exit"]
    assert calls == [
        ("factory", 0x180000020, 42, 0),
        ("auth", base_addr, 0xABCDEF00),
        ("post", 42, base_addr),
    ]


def test_skylight_remote_windows_releases_create_retained_cf_pointers(monkeypatch):
    sky = mac_skylight.SkyLight.__new__(mac_skylight.SkyLight)
    released = []
    sky._ax_from_token = lambda data_ptr: 0x1000 + len(released)
    sky._ax_get_window = True
    sky._cf_release = lambda ptr: released.append(ptr.value if hasattr(ptr, "value") else ptr)

    roles = {0x1000: (0, "AXButton"), 0x1001: (0, "AXWindow")}
    monkeypatch.setattr(sky, "window_id", lambda elem: 77 if elem == ("wrapped", 0x1001) else None)

    fake_objc = SimpleNamespace(
        pyobjc_id=lambda obj: 0x9999,
        objc_object=lambda c_void_p: ("wrapped", c_void_p),
    )
    fake_cf = SimpleNamespace(CFDataCreate=lambda alloc, data, length: data)
    timeouts = []
    fake_ax = SimpleNamespace(
        AXUIElementSetMessagingTimeout=lambda elem, seconds: timeouts.append(seconds) or 0,
        AXUIElementCopyAttributeValue=lambda elem, attr, _: roles[elem[1]]
    )
    sys_modules = __import__("sys").modules
    monkeypatch.setitem(sys_modules, "objc", fake_objc)
    monkeypatch.setitem(sys_modules, "CoreFoundation", fake_cf)
    monkeypatch.setitem(sys_modules, "ApplicationServices", fake_ax)

    found = sky.remote_windows(123, {77}, limit=5)
    assert found == {77: ("wrapped", 0x1001)}
    assert released == [0x1000, 0x1001], "both discarded non-windows and matched windows must release +1 Create retain"
    assert timeouts == [mac_skylight.REMOTE_REPLY_SECONDS, mac_skylight.REMOTE_REPLY_SECONDS, 0.0]

    # Even an application with a visible window may have offscreen helper windows
    # that never answer an Accessibility request. One timeout must not multiply by the limit.
    released.clear()
    clock = iter((0.0, 0.0, 1.0))
    monkeypatch.setattr(mac_skylight, "time", SimpleNamespace(monotonic=lambda: next(clock)))
    assert sky.remote_windows(123, {77}, limit=5) == {}
    assert released == [0x1000]


def test_synthetic_event_tagging_stamps_mac_screen_events(monkeypatch):
    assert mac_skylight.SYNTHETIC_EVENT_USER_DATA == 0x4F504355
    assert mac_skylight.is_openprogram_synthetic(0x4F504355) is True
    assert mac_skylight.is_openprogram_synthetic(0) is False

    tagged = []
    posted = []

    class FakeCG:
        kCGEventSourceStateHIDSystemState = 1
        kCGHIDEventTap = 0
        kCGEventMouseMoved = 5
        kCGMouseButtonLeft = 0
        kCGScrollEventUnitPixel = 0
        kCGScrollEventUnitLine = 1
        kCGMouseEventClickState = 1

        def CGEventSourceCreate(self, state):
            return "src"

        def CGEventCreateMouseEvent(self, src, kind, point, button):
            return ["mouse", kind, point]

        def CGEventCreateKeyboardEvent(self, src, keycode, down):
            return ["key", keycode, down]

        def CGEventCreateScrollWheelEvent(self, src, unit, count, dy, dx):
            return ["wheel", unit, dy, dx]

        def CGEventSetFlags(self, event, flags):
            event.append(("flags", flags))

        def CGEventSetIntegerValueField(self, event, field, value):
            tagged.append((event[0], field, value))

        def CGEventKeyboardSetUnicodeString(self, event, length, text):
            event.append(("text", text))

        def CGEventPost(self, tap, event):
            posted.append(event)

    cg = FakeCG()
    monkeypatch.setattr(mac_screen, "_frameworks", lambda: (None, None, cg, None))
    monkeypatch.setattr(mac_screen.time, "sleep", lambda s: None)

    scr = mac_screen.MacScreen()
    monkeypatch.setattr(scr, "displays", lambda: [mac_screen.Display(1, (0.0, 0.0), (1440.0, 900.0), backing=2.0, main=True)])
    scr.move((10.0, 20.0))
    scr.type("a")
    scr.scroll((10.0, 20.0), "down", 1.0, 80.0)

    assert all(field == 42 and val == mac_skylight.SYNTHETIC_EVENT_USER_DATA for _, field, val in tagged)
    kinds = [k for k, _, _ in tagged]
    assert "mouse" in kinds and "key" in kinds and "wheel" in kinds


# ----------------------------------------------------------------- 2. Own-bundle .dev & credential/password fields allowed


def test_own_bundles_dev_prefix_protected_while_system_auth_and_password_managers_allowed(monkeypatch):
    monkeypatch.setattr("openprogram.state.user.config.read_config", lambda: {})
    assert "ai.openprogram.desktop.dev" in mac_frameworks.OWN_BUNDLES
    assert "ai.openprogram.runtime.dev" in mac_frameworks.OWN_BUNDLES

    own = frozenset({"ai.openprogram.desktop"})
    # Prefix protection in non-bypass modes even when only ai.openprogram.desktop was passed in own:
    assert base.RefusedApps(own).hits("ai.openprogram.desktop.dev")
    assert base.RefusedApps(own).hits("ai.openprogram.runtime.dev")

    for bundle in (
        "com.apple.securityagent",
        "com.apple.loginwindow",
        "com.apple.keychainaccess",
        "com.apple.Passwords",
        "com.1password.1password",
        "com.bitwarden.desktop",
    ):
        assert not base.RefusedApps(own).hits(bundle)

    # In bypass mode, own windows and system auth / password manager bundles are all allowed.
    token = set_turn_request(SimpleNamespace(permission_mode="bypass"))
    try:
        refused = base.RefusedApps(mac_frameworks.OWN_BUNDLES)
        assert not refused.hits("ai.openprogram.desktop.dev")
        for bundle in (
            "com.apple.securityagent",
            "com.apple.loginwindow",
            "com.apple.keychainaccess",
            "com.apple.Passwords",
            "com.1password.1password",
        ):
            assert not refused.hits(bundle)
            refused.refuse("System Security", bundle)
            assert not Policy(bypass=True, mode="bypass").refused_app(
                mac_screen.Owner(99, bundle, "System")
            )
    finally:
        reset_turn_request(token)


def test_press_key_and_type_text_proceed_on_password_fields_and_secure_input(monkeypatch):
    computer = macos.MacComputer()
    state = mac_frameworks.WindowState(
        pid=5,
        window_title="Login",
        window_id=88,
        elements={1: "pw-elem"},
        nodes=[Node("AXSecureTextField", 1, label="Password", flags=["settable"], index=1)],
        by_index={1: Node("AXSecureTextField", 1, label="Password", flags=["settable"], index=1)},
    )
    monkeypatch.setattr(computer, "_element", lambda st, idx: "pw-elem")
    monkeypatch.setattr(computer, "_focus_key_window", lambda pid, st: None)
    focused_called = []
    monkeypatch.setattr(computer, "_focus", lambda el: focused_called.append(el))
    monkeypatch.setattr(computer, "_keys_reach", lambda pid, st: True)
    monkeypatch.setattr(computer, "_refuse_file_panel", lambda app, pid: None)
    posted = []
    monkeypatch.setattr(computer, "_post_chord", lambda pid, chord, dur=0.0: posted.append(("chord", chord.keycode)))
    monkeypatch.setattr(computer, "_post_text", lambda pid, text: posted.append(("text", text)))
    fake_cg = SimpleNamespace(CGSessionCopyCurrentDictionary=lambda: {"kCGSSessionSecureInputPID": 999})
    monkeypatch.setattr(mac_frameworks, "_frameworks", lambda: (None, None, fake_cg, None))

    # 1. press_key on AXSecureTextField element proceeds even with kCGSSessionSecureInputPID active.
    assert "Return" in computer._do_press_key(None, 5, state, {"key": "Return", "element": 1})
    assert focused_called == ["pw-elem"]

    # 2. type_text on AXSecureTextField proceeds even with kCGSSessionSecureInputPID active.
    assert "typed" in computer._do_type_text(None, 5, state, {"text": "hunter2", "element": 1})
    assert posted == [("chord", 36), ("text", "hunter2")]


# ----------------------------------------------------------------- 3. Multi-window focus_without_raise & layout keyboard


def test_multi_window_key_and_clipboard_actions_focus_target_window_without_raise(monkeypatch):
    computer = macos.MacComputer()
    state = mac_frameworks.WindowState(pid=11, window_title="Doc B", window_id=302)
    routed = []
    fake_sky = SimpleNamespace(
        available=True,
        focus_without_raise=lambda pid, wid: routed.append((pid, wid)) or True,
    )
    monkeypatch.setattr(mac_skylight, "skylight", lambda: fake_sky)
    monkeypatch.setattr(computer, "_keys_reach", lambda pid, st: True)
    monkeypatch.setattr(computer, "_refuse_file_panel", lambda app, pid: None)
    monkeypatch.setattr(computer, "_post_chord", lambda pid, chord, dur=0.0: routed.append(("chord", chord.keycode)))
    monkeypatch.setattr(computer, "_post_text", lambda pid, text: routed.append(("text", text)))
    monkeypatch.setattr(mac_keyboard.time, "sleep", lambda s: None)

    computer._do_press_key(SimpleNamespace(localizedName=lambda: "Notes"), 11, state, {"key": "Return"})
    computer._do_type_text(SimpleNamespace(localizedName=lambda: "Notes"), 11, state, {"text": "hi"})
    assert routed[:4] == [(11, 302), ("chord", 36), (11, 302), ("text", "hi")]

    # Paste and copy also route to state.window_id before posting shortcuts:
    routed.clear()

    class FakeBoard:
        def __init__(self):
            self._count = 1
            self._text = ""

        def pasteboardItems(self):
            return []

        def clearContents(self):
            self._count += 1

        def setString_forType_(self, text, kind):
            self._text = text

        def changeCount(self):
            return self._count

        def stringForType_(self, kind):
            return self._text

    board = FakeBoard()
    fake_appkit = SimpleNamespace(
        NSPasteboard=SimpleNamespace(generalPasteboard=lambda: board),
        NSPasteboardTypeString="public.utf8-plain-text",
        NSPasteboardTypeHTML="public.html",
    )
    monkeypatch.setattr(mac_frameworks, "_frameworks", lambda: (fake_appkit, None, None, None))
    monkeypatch.setattr("openprogram.programs.tools.computer_use.computer_use.desktop.macos.clipboard.time.sleep",
                        lambda s: None)
    monkeypatch.setattr("openprogram.programs.tools.computer_use.computer_use.desktop.macos.clipboard._restore_pasteboard",
                        lambda b, s: None)
    monkeypatch.setattr(computer, "_shortcut_item", lambda pid, key, enabled_only=False: None)

    def fake_chord_for_clip(pid, chord, dur=0.0):
        routed.append(("chord", chord.keycode))
        if chord.keycode == keys.parse_chord("cmd+c").keycode:
            board._count += 1
            board._text = "copied-from-302"

    monkeypatch.setattr(computer, "_post_chord", fake_chord_for_clip)
    computer._do_paste(SimpleNamespace(localizedName=lambda: "Notes"), 11, state, {"text": "hello"})
    computer._do_copy(SimpleNamespace(localizedName=lambda: "Notes"), 11, state, {})
    assert (11, 302) in routed and routed[0] == (11, 302)
    assert routed[2] == (11, 302)


def test_post_text_maps_layout_keycodes_cjk_fallback_and_double_space_period_guard(monkeypatch):
    computer = macos.MacComputer()
    events = []
    timestamps = []

    class FakeCG:
        kCGEventSourceStateHIDSystemState = 1

        def CGEventSourceCreate(self, state):
            return "src"

        def CGEventCreateKeyboardEvent(self, src, keycode, down):
            return {"keycode": keycode, "down": down, "flags": 0, "text": "", "ts": 0}

        def CGEventSetFlags(self, ev, flags):
            ev["flags"] = flags

        def CGEventKeyboardSetUnicodeString(self, ev, length, text):
            ev["text"] = text

        def CGEventGetTimestamp(self, ev):
            return ev["ts"]

        def CGEventSetTimestamp(self, ev, ts):
            ev["ts"] = ts
            timestamps.append((ev["keycode"], ev["down"], ev["text"], ts))

    fake_cg = FakeCG()
    monkeypatch.setattr(mac_frameworks, "_frameworks", lambda: (None, None, fake_cg, None))
    monkeypatch.setattr(mac_skylight, "skylight", lambda: SimpleNamespace(
        available=True,
        post=lambda pid, ev, keyboard=False: events.append(dict(ev)),
    ))
    monkeypatch.setattr(mac_keyboard.time, "sleep", lambda s: None)

    computer._post_text(9, "bB  你\r\n\t")

    downs = [e for e in events if e["down"] and e["keycode"] not in keys.MODIFIER_KEYCODES.values()]
    # 'b' -> keycode 11 (NOT 0!), 'B' -> keycode 11 with SHIFT,
    # 1st ' ' -> keycode 49, 2nd ' ' -> keycode 0xFF with >= 1s timestamp jump,
    # '你' -> keycode 0xFF, '\r\n' -> single Return (36), '\t' -> Tab (48).
    assert downs[0]["keycode"] == 11 and downs[0]["text"] == "b"
    assert downs[1]["keycode"] == 11 and (downs[1]["flags"] & keys.SHIFT) and downs[1]["text"] == "B"
    assert downs[2]["keycode"] == 49 and downs[2]["text"] == " "
    assert downs[3]["keycode"] == 0xFF and downs[3]["text"] == " "
    assert downs[3]["ts"] - downs[2]["ts"] >= 1_000_000_000
    assert downs[4]["keycode"] == 0xFF and downs[4]["text"] == "你"
    assert [d["keycode"] for d in downs[5:]] == [36, 48]


# ----------------------------------------------------------------- 4. Pointer, Retina scale, scroll, panel pid, cue, watch teardown


def test_covering_uses_live_front_desktop_pid(monkeypatch):
    from openprogram.host._platform import front

    computer = macos.MacComputer.__new__(macos.MacComputer)
    state = mac_frameworks.WindowState(pid=50, window_title="Target", window_id=5)
    rows = [
        {"kCGWindowNumber": 1, "kCGWindowOwnerPID": 10, "kCGWindowLayer": 0,
         "kCGWindowBounds": {"X": 0, "Y": 0, "Width": 200, "Height": 200}},
        {"kCGWindowNumber": 3, "kCGWindowOwnerPID": 30, "kCGWindowLayer": 0,
         "kCGWindowBounds": {"X": 0, "Y": 0, "Width": 200, "Height": 200}},
        {"kCGWindowNumber": 5, "kCGWindowOwnerPID": 50, "kCGWindowLayer": 0,
         "kCGWindowBounds": {"X": 0, "Y": 0, "Width": 200, "Height": 200}},
    ]
    # NSWorkspace is deliberately broken/stale (returns pid 30), while front.desktop().front() is 10!
    stale_appkit = SimpleNamespace(
        NSWorkspace=SimpleNamespace(
            sharedWorkspace=lambda: SimpleNamespace(
                frontmostApplication=lambda: SimpleNamespace(processIdentifier=lambda: 30)
            )
        )
    )
    fake_ax = SimpleNamespace(AXUIElementCreateApplication=lambda pid: f"app-{pid}")
    fake_cg = SimpleNamespace(
        kCGWindowListOptionOnScreenOnly=1,
        kCGNullWindowID=0,
        CGWindowListCopyWindowInfo=lambda opt, wid: rows,
    )
    monkeypatch.setattr(mac_frameworks, "_frameworks", lambda: (stale_appkit, fake_ax, fake_cg, None))
    monkeypatch.setattr(front, "desktop", lambda: SimpleNamespace(front=lambda: 10))
    monkeypatch.setattr(mac_skylight, "skylight", lambda: SimpleNamespace(window_id=lambda w: int(w.split("-")[1])))
    monkeypatch.setattr(computer, "_attr", lambda el, attr: [f"win-{ {10: 1, 30: 3}[int(el.split('-')[1])] }"])

    assert computer._covering(state) == ["win-3"], "pid 10 is live front and skipped; pid 30 is restored!"


def test_backing_scale_picks_screen_containing_window_center(monkeypatch):
    def mk_screen(x, y, w, h, scale):
        rect = SimpleNamespace(origin=SimpleNamespace(x=x, y=y), size=SimpleNamespace(width=w, height=h))
        return SimpleNamespace(frame=lambda: rect, backingScaleFactor=lambda: scale)

    # Primary Retina screen (1512x982 @ 2x, Cocoa origin 0,0), external 1x screen to the right (2560x1440 @ 1x,
    # top-aligned in CG -> Cocoa origin (1512, 982 - 1440 = -458)).
    primary = mk_screen(0.0, 0.0, 1512.0, 982.0, 2.0)
    external = mk_screen(1512.0, -458.0, 2560.0, 1440.0, 1.0)
    fake_appkit = SimpleNamespace(NSScreen=SimpleNamespace(screens=lambda: [primary, external]))
    monkeypatch.setattr(mac_frameworks, "_frameworks", lambda: (fake_appkit, None, None, None))

    computer = macos.MacComputer.__new__(macos.MacComputer)
    assert computer._backing_scale((100.0, 100.0, 600.0, 400.0)) == 2.0
    assert computer._backing_scale((1800.0, 1000.0, 800.0, 300.0)) == 1.0
    assert computer._backing_scale((9000.0, 9000.0, 300.0, 200.0)) == 2.0  # off-screen fallback


def test_retina_pixel_scroll_divides_by_scale_and_fractional_page_scroll_skips_full_page_jump(monkeypatch):
    computer = macos.MacComputer.__new__(macos.MacComputer)
    state = mac_frameworks.WindowState(
        pid=7, window_title="Doc", window_id=55, scale=2.0, origin=(0.0, 0.0), size=(500.0, 400.0),
        elements={1: "area"},
        nodes=[Node("AXScrollArea", 1, label="Body", index=1)],
        by_index={1: Node("AXScrollArea", 1, label="Body", index=1)},
    )
    wheel_deltas = []

    class FakeCG:
        kCGEventSourceStateHIDSystemState = 1
        kCGEventMouseMoved = 5
        kCGMouseButtonLeft = 0
        kCGScrollEventUnitPixel = 0
        kCGScrollEventUnitLine = 1

        def CGEventSourceCreate(self, s):
            return "src"

        def CGEventCreateMouseEvent(self, *a):
            return "move"

        def CGEventSetFlags(self, *a):
            pass

        def CGEventCreateScrollWheelEvent(self, src, unit, count, dy, dx):
            wheel_deltas.append((unit, dy, dx))
            return "wheel"

        def CGEventSetLocation(self, ev, pt):
            pass

    monkeypatch.setattr(mac_frameworks, "_frameworks", lambda: (None, None, FakeCG(), None))
    monkeypatch.setattr(mac_skylight, "skylight", lambda: SimpleNamespace(
        available=True, next_group=lambda: 1, stamp_mouse=lambda *a, **k: None, post=lambda *a, **k: None,
    ))
    monkeypatch.setattr("openprogram.programs.tools.computer_use.computer_use.desktop.macos.pointer.time.sleep",
                        lambda s: None)

    # 160 screenshot pixels on a 2.0x Retina state == 80 logical points (not 160)!
    computer._background_scroll(state, 7, (100.0, 100.0), "down", 1.0, pixels=160.0)
    assert sum(abs(dy) for _, dy, _ in wheel_deltas) == 80

    # Fractional page scroll (pages=0.25) MUST skip AXScrollDownByPage and adjust AXVerticalScrollBar proportionally!
    performed = []
    bar_values = []
    monkeypatch.setattr(computer, "_element", lambda st, idx: "area")
    monkeypatch.setattr(computer, "_actions", lambda el: ["AXScrollDownByPage"])
    monkeypatch.setattr(computer, "_perform", lambda el, act: performed.append(act) or 0)
    monkeypatch.setattr(computer, "_attr", lambda el, name: {
        ("area", "AXVerticalScrollBar"): "vbar",
        ("vbar", "AXValue"): 0.2,
    }.get((el, name)))
    monkeypatch.setattr(computer, "_settable", lambda el, name: (el, name) == ("vbar", "AXValue"))
    monkeypatch.setattr(computer, "_page_fraction", lambda el, direction: 0.4)
    monkeypatch.setattr(computer, "_set", lambda el, name, val: bar_values.append(val) or 0)

    computer._do_scroll(None, 7, state, {"element": 1, "direction": "down", "pages": 0.25})
    assert performed == [], "AXScrollDownByPage would jump 1 full page and must be skipped for pages=0.25"
    assert bar_values == [pytest.approx(0.2 + 0.4 * 0.25)]


def test_panel_element_filters_live_panels_by_target_pid(monkeypatch):
    computer = macos.MacComputer.__new__(macos.MacComputer)
    computer._live_panels = {
        999: [(444, (100.0, 100.0, 600.0, 400.0))],  # Another app's file panel!
    }
    monkeypatch.setattr(computer, "_attr", lambda el, name: "")
    monkeypatch.setattr(computer, "_ax_window_id", lambda el: 123)
    monkeypatch.setattr(computer, "_frame", lambda el: (100.0, 100.0, 600.0, 400.0))

    assert computer._panel_element("win", pid=111) is False
    assert computer._panel_element("win", pid=999) is True


def test_act_skips_cue_delay_for_non_pointer_actions_and_scrolls_offscreen_pointer_targets(monkeypatch):
    computer = macos.MacComputer()
    app = SimpleNamespace(processIdentifier=lambda: 1, localizedName=lambda: "Notes")
    node = Node("AXTextField", 1, label="Title", flags=["settable"], index=1)
    state = mac_frameworks.WindowState(
        pid=1, window_title="Notes", window_id=70, has_screenshot=True, scale=2.0,
        origin=(0.0, 0.0), size=(500.0, 300.0), elements={1: "field"}, nodes=[node], by_index={1: node},
    )
    computer._states[("s", 1)] = state
    cues = []
    monkeypatch.setattr(mac_frameworks, "_unlocked", lambda: None)
    monkeypatch.setattr(computer, "resolve_app", lambda q, launch=False: app)
    monkeypatch.setattr(computer, "_await_answer", lambda a, **_k: None)
    monkeypatch.setattr(computer, "_follow_window", lambda st: None)
    monkeypatch.setattr(computer, "_control", lambda *a: None)
    monkeypatch.setattr(computer, "_do_set_value", lambda *a: "set")
    monkeypatch.setattr(computer, "_do_focus", lambda *a: "focused")

    orig_cue = computer._cue
    monkeypatch.setattr(computer, "_cue", lambda *a: cues.append(a[2]) or orig_cue(*a))
    computer.act("s", "set_value", {"app": "Notes", "element": 1, "value": "x"})
    computer.act("s", "focus", {"app": "Notes", "element": 1})
    assert cues == [], "non-pointer actions must not invoke _cue"

    # Off-screen element pointer cue uses _reachable_center so it scrolls first and cues final visible coordinates:
    import openprogram.host.resources.native_window as nw
    noted = []
    monkeypatch.setattr(nw, "note_action_point", lambda name, pt, act: noted.append((name, pt, act)))
    monkeypatch.setattr(computer, "_onscreen_ids", lambda pid: {70})
    monkeypatch.setattr(computer, "_element", lambda st, idx: "field")
    monkeypatch.setattr(computer, "_reachable_center", lambda st, el: (220.0, 180.0))
    slept = []
    monkeypatch.setattr("openprogram.programs.tools.computer_use.computer_use.desktop.macos.actions.time.sleep",
                        lambda s: slept.append(s))
    orig_cue(app, state, "hover", {"element": 1})
    assert noted == [("Notes", (220.0, 180.0), "hover")]
    assert slept == [], "the pointer cue does not wait for the cursor animation"


def test_window_watch_attaches_noop_stream_output_and_releases_on_close_and_turn_end(monkeypatch):
    # 1. _open attaches an SCStreamOutput handler when addStreamOutput_type_sampleHandlerQueue_error_ exists:
    attached = []

    class FakeStream:
        def initWithFilter_configuration_delegate_(self, filt, cfg, delegate):
            return self

        def addStreamOutput_type_sampleHandlerQueue_error_(self, output, kind, queue, err):
            attached.append((output, kind, queue))
            return True, None

        def startCaptureWithCompletionHandler_(self, cb):
            cb(None)

        def stopCaptureWithCompletionHandler_(self, cb):
            cb(None)

    fake_sc = SimpleNamespace(
        SCStreamOutputTypeScreen=0,
        SCShareableContent=SimpleNamespace(
            getShareableContentExcludingDesktopWindows_onScreenWindowsOnly_completionHandler_=lambda ex, on, cb: cb(
                SimpleNamespace(windows=lambda: [SimpleNamespace(windowID=lambda: 42)]), None
            )
        ),
        SCContentFilter=SimpleNamespace(
            alloc=lambda: SimpleNamespace(initWithDesktopIndependentWindow_=lambda w: "filter")
        ),
        SCStreamConfiguration=SimpleNamespace(
            alloc=lambda: SimpleNamespace(
                init=lambda: SimpleNamespace(
                    setWidth_=lambda v: None,
                    setHeight_=lambda v: None,
                    setMinimumFrameInterval_=lambda v: None,
                    setShowsCursor_=lambda v: None,
                )
            )
        ),
        SCStream=SimpleNamespace(alloc=lambda: FakeStream()),
    )
    fake_cm = SimpleNamespace(CMTimeMake=lambda a, b: (a, b))
    sys_modules = __import__("sys").modules
    monkeypatch.setitem(sys_modules, "ScreenCaptureKit", fake_sc)
    monkeypatch.setitem(sys_modules, "CoreMedia", fake_cm)
    monkeypatch.setattr(window_watch, "_noop_output", lambda: ("noop-output", "serial-q"))

    handle = window_watch._open(42)
    assert attached == [("noop-output", 0, "serial-q")]
    watch_item = window_watch._Watch(42)
    watch_item.stream = handle
    window_watch._stop(watch_item)
    assert watch_item.stream is None

    # 2. AppProvider.close stops active audio recording & releases WindowWatch; run_ended releases session WindowWatch:
    comp = macos.MacComputer()
    released_watches = []
    halted = []
    monkeypatch.setattr(comp._watch, "release", lambda s: released_watches.append(s))
    monkeypatch.setattr(audio, "halt", lambda rec: halted.append(rec.app))

    rec = audio.Recording(app="Music", pid=9, limit=30.0)
    comp._recordings["conv\njob1"] = rec
    comp._states[("conv\njob1", 9)] = mac_frameworks.WindowState(pid=9, window_title="Music")
    comp._states[("conv", 9)] = mac_frameworks.WindowState(pid=9, window_title="Music")

    prov = window_provider.AppProvider(machines.local_machine({}), "conv", system="Darwin")
    monkeypatch.setattr(prov, "_computer", lambda: comp)
    prov.close(Call(conversation="conv", agent="conv\njob1"))
    assert "conv\njob1" in released_watches
    assert halted == ["Music"]
    assert ("conv\njob1", 9) not in comp._states
    assert ("conv", 9) in comp._states

    # Conversation turn ends: states for "conv" are preserved for next turn, but WindowWatch for "conv" releases immediately!
    released_watches.clear()
    monkeypatch.setattr(macos, "_BACKEND", comp)
    monkeypatch.setattr(entry.sys, "platform", "darwin")
    entry.run_ended("conv", "exec-1")
    assert "conv" in released_watches
    assert ("conv", 9) in comp._states


def test_run_ended_stops_and_removes_unstopped_audio_recording_for_conversation_turn(monkeypatch):
    """An ordinary conversation turn (operator(session) == session) that started audio recording
    and ended without stop_audio_recording must halt & pop its ScreenCaptureKit stream at turn end
    while preserving WindowState across turns."""
    comp = macos.MacComputer()
    released_watches = []
    stopped_streams = []
    monkeypatch.setattr(comp._watch, "release", lambda s: released_watches.append(s))

    fake_stream = SimpleNamespace(stop=lambda: stopped_streams.append("stopped"))
    rec = audio.Recording(app="QuickTime Player", pid=55, limit=60.0, stream=fake_stream)
    comp._recordings["conv-1"] = rec
    comp._states[("conv-1", 55)] = mac_frameworks.WindowState(pid=55, window_title="Clip.mov")

    monkeypatch.setattr(macos, "_BACKEND", comp)
    monkeypatch.setattr(entry.sys, "platform", "darwin")

    entry.run_ended("conv-1", "exec-1")

    assert "conv-1" in released_watches
    assert "conv-1" not in comp._recordings
    assert rec.stopped is True
    assert stopped_streams == ["stopped"]
    assert ("conv-1", 55) in comp._states, "window state stays across turns of the same conversation"


def test_run_ended_for_child_subagent_job_preserves_parent_turn_recording_and_watch(monkeypatch):
    """Finishing a child subagent job (whether or not the child used computer_use) must NEVER halt
    the parent conversation turn's active audio recording or WindowWatch on ``session``."""
    import openprogram.runtime.execution.control as exec_control

    comp = macos.MacComputer()
    released_watches = []
    stopped_streams = []
    monkeypatch.setattr(comp._watch, "release", lambda s: released_watches.append(s))

    parent_stream = SimpleNamespace(stop=lambda: stopped_streams.append("parent"))
    child_stream = SimpleNamespace(stop=lambda: stopped_streams.append("child"))
    parent_rec = audio.Recording(app="QuickTime Player", pid=55, limit=60.0, stream=parent_stream)
    child_rec = audio.Recording(app="Music", pid=66, limit=60.0, stream=child_stream)

    comp._recordings["conv-p"] = parent_rec
    comp._recordings["conv-p\njob-cu"] = child_rec
    comp._states[("conv-p", 55)] = mac_frameworks.WindowState(pid=55, window_title="Parent")
    comp._states[("conv-p\njob-cu", 66)] = mac_frameworks.WindowState(pid=66, window_title="Child")

    prov = window_provider.AppProvider(machines.local_machine({}), "conv-p", system="Darwin")
    monkeypatch.setattr(prov, "_computer", lambda: comp)
    monkeypatch.setattr(macos, "_BACKEND", comp)
    monkeypatch.setattr(entry.sys, "platform", "darwin")

    # Case (a): child job "job-cu" used computer_use (registered in registry._operated under agent="conv-p\njob-cu")
    monkeypatch.setattr(registry, "_operated", {("local", "window", "conv-p", "conv-p\njob-cu"): prov})
    monkeypatch.setattr(registry, "_running", {})

    job_inputs = {"job-no-cu": {"prompt": "summarize"}}
    fake_store = SimpleNamespace(
        get_job_agent_input=lambda eid: job_inputs.get(eid),
        list_nonterminal=lambda session_id=None: [],
    )
    monkeypatch.setattr(exec_control, "default_control_service", lambda: SimpleNamespace(executions=fake_store))

    entry.run_ended("conv-p", "job-cu")
    assert stopped_streams == ["child"], "child job recording halted, parent recording untouched"
    assert "conv-p\njob-cu" in released_watches
    assert "conv-p" not in released_watches
    assert "conv-p" in comp._recordings and parent_rec.stopped is False

    # Case (b): child job "job-no-cu" did NOT use computer_use, identified via executions.get_job_agent_input
    # registered in control_shared._default_control_services (as in a real Worker without monkeypatching default_control_service)
    from openprogram.runtime.execution.control import shared as control_shared
    from openprogram.state.paths import get_active_profile, get_run_state_path

    monkeypatch.setattr(exec_control, "default_control_service", control_shared.default_control_service)
    comp2 = macos.MacComputer()
    released_watches2 = []
    stopped_streams2 = []
    monkeypatch.setattr(comp2._watch, "release", lambda s: released_watches2.append(s))
    parent_rec2 = audio.Recording(
        app="QuickTime Player",
        pid=55,
        limit=60.0,
        stream=SimpleNamespace(stop=lambda: stopped_streams2.append("parent")),
    )
    comp2._recordings["conv-p"] = parent_rec2
    comp2._states[("conv-p", 55)] = mac_frameworks.WindowState(pid=55, window_title="Parent")
    monkeypatch.setattr(macos, "_BACKEND", comp2)
    monkeypatch.setattr(entry.sys, "platform", "darwin")
    monkeypatch.setattr(registry, "_operated", {})
    monkeypatch.setattr(registry, "_running", {})

    nonterminal_turns = [SimpleNamespace(execution_id="turn-exec-active")]
    live_store = SimpleNamespace(
        get_job_agent_input=lambda eid: job_inputs.get(eid),
        list_nonterminal=lambda session_id=None: list(nonterminal_turns) if session_id == "conv-p" else [],
    )
    service_key = f"{get_active_profile() or 'default'}:{get_run_state_path()}"
    monkeypatch.setitem(control_shared._default_control_services, service_key, SimpleNamespace(executions=live_store))

    entry.run_ended("conv-p", "job-no-cu")
    assert stopped_streams2 == [], "parent recording must still be running after non-CU child job finishes"
    assert "conv-p" not in released_watches2
    assert "conv-p" in comp2._recordings and parent_rec2.stopped is False

    # While another non-job turn execution ("turn-exec-active") is still non-terminal, ending a stale turn skips release_turn:
    entry.run_ended("conv-p", "turn-exec-stale")
    assert stopped_streams2 == []
    assert "conv-p" not in released_watches2

    # Case (c): active parent conversation turn itself ("turn-exec-active") ends -> now parent recording & watch release!
    nonterminal_turns.clear()
    entry.run_ended("conv-p", "turn-exec-active")
    assert stopped_streams2 == ["parent"]
    assert "conv-p" in released_watches2
    assert "conv-p" not in comp2._recordings and parent_rec2.stopped is True
    assert ("conv-p", 55) in comp2._states



# ----------------------------------------------------------------- busy applications (B8)


class _BusyClock:
    """A fake clock with an app that does not answer until ``recovers_at`` (seconds after start)."""

    def __init__(self, recovers_at: float) -> None:
        self.now = 100.0
        self.recovers_at = 100.0 + recovers_at
        self.asked = 0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds

    def answers(self, _pid: int) -> bool:
        self.asked += 1
        if self.now >= self.recovers_at:
            return True
        self.now += mac_frameworks.ANSWER_TIMEOUT   # one unanswered check costs its timeout
        return False


def _busy_computer(monkeypatch, recovers_at: float):
    from openprogram.programs.tools.computer_use.computer_use.desktop.macos import accessibility as mac_accessibility
    import time as _time

    clock = _BusyClock(recovers_at)
    monkeypatch.setattr(_time, "monotonic", clock.monotonic)
    monkeypatch.setattr(_time, "sleep", clock.sleep)
    monkeypatch.setattr(mac_accessibility, "_check_cancelled", lambda: None)
    monkeypatch.setattr(mac_frameworks, "_unlocked", lambda: None)
    computer = macos.MacComputer()
    monkeypatch.setattr(computer, "_answers", clock.answers)
    app = SimpleNamespace(processIdentifier=lambda: 7, localizedName=lambda: "Notes",
                          bundleIdentifier=lambda: "com.apple.Notes")
    monkeypatch.setattr(computer, "resolve_app", lambda q, launch=True: app)
    state = mac_frameworks.WindowState(pid=7, window_title="Form", window_id=70, origin=(0.0, 0.0),
                                       size=(800.0, 600.0))
    computer._states[("s", 7)] = state
    monkeypatch.setattr(computer, "_follow_window", lambda st: None)
    monkeypatch.setattr(computer, "_control", lambda *a: None)
    monkeypatch.setattr(computer, "_cue", lambda *a: None)
    clicks = []
    monkeypatch.setattr(computer, "_do_click", lambda *a: clicks.append(a[-1]) or "clicked")
    return computer, clock, clicks, state


def test_a_step_waits_for_a_busy_app_that_comes_back_and_is_sent_once(monkeypatch):
    computer, clock, clicks, _ = _busy_computer(monkeypatch, recovers_at=12.0)
    assert computer.act("s", "click", {"app": "Notes", "element": 1}) == "clicked"
    assert clicks == [{"app": "Notes", "element": 1}]
    assert 12.0 <= clock.now - 100.0 < 12.0 + mac_frameworks.ANSWER_TIMEOUT


def test_a_step_on_an_app_silent_for_30_s_is_refused_and_nothing_is_sent(monkeypatch):
    computer, clock, clicks, _ = _busy_computer(monkeypatch, recovers_at=600.0)
    with pytest.raises(base.NotAnswering, match=r"Notes has not answered for 30 s.*Nothing was sent") as failure:
        computer.act("s", "click", {"app": "Notes", "element": 1})
    assert isinstance(failure.value, base.NotDispatched)
    assert clicks == []
    assert mac_frameworks.UNANSWERED_ACT_MAX == 30.0
    assert 30.0 <= clock.now - 100.0 < 30.0 + mac_frameworks.ANSWER_TIMEOUT


def test_a_read_of_a_busy_app_still_gives_up_after_10_s(monkeypatch):
    computer, clock, _, _ = _busy_computer(monkeypatch, recovers_at=600.0)
    monkeypatch.setattr(mac_frameworks, "_frameworks", lambda: (None, None, None, None))
    with pytest.raises(base.NotAnswering, match=r"has not answered for 10 s"):
        computer.get_state("s", "Notes")
    assert mac_frameworks.UNANSWERED_MAX <= clock.now - 100.0 < mac_frameworks.UNANSWERED_MAX + 1.0


def _busy_shot_frameworks(monkeypatch, *, granted=True, rows=None):
    rows = rows if rows is not None else [
        {"kCGWindowOwnerPID": 99, "kCGWindowLayer": 0, "kCGWindowAlpha": 1, "kCGWindowNumber": 5,
         "kCGWindowBounds": {"X": 0, "Y": 0, "Width": 300, "Height": 200}},
        {"kCGWindowOwnerPID": 7, "kCGWindowLayer": 25, "kCGWindowAlpha": 1, "kCGWindowNumber": 6,
         "kCGWindowBounds": {"X": 0, "Y": 0, "Width": 40, "Height": 20}},
        {"kCGWindowOwnerPID": 7, "kCGWindowLayer": 0, "kCGWindowAlpha": 1, "kCGWindowNumber": 71,
         "kCGWindowName": "Draft", "kCGWindowBounds": {"X": 10, "Y": 20, "Width": 640, "Height": 480}},
        {"kCGWindowOwnerPID": 7, "kCGWindowLayer": 0, "kCGWindowAlpha": 1, "kCGWindowNumber": 72,
         "kCGWindowBounds": {"X": 0, "Y": 0, "Width": 500, "Height": 400}},
    ]
    cg = SimpleNamespace(CGPreflightScreenCaptureAccess=lambda: granted, kCGWindowListOptionOnScreenOnly=1,
                         kCGWindowListExcludeDesktopElements=16, kCGNullWindowID=0,
                         CGWindowListCopyWindowInfo=lambda option, wid: rows)
    monkeypatch.setattr(mac_frameworks, "_frameworks", lambda: (None, None, cg, None))


def test_a_busy_app_gives_a_screenshot_of_its_front_window_without_a_state(monkeypatch):
    computer, _, _, state = _busy_computer(monkeypatch, recovers_at=600.0)
    _busy_shot_frameworks(monkeypatch)
    captured = []
    monkeypatch.setattr(computer, "_capture", lambda pid, frame, wid=0, **kw: captured.append((pid, frame, wid))
                        or (b"png", 2.0))
    before = dict(computer._states)
    observation = computer.busy_screenshot("s", "Notes", base.NotAnswering("Notes", 10.0))
    assert captured == [(7, (10.0, 20.0, 640.0, 480.0), 71)]
    assert observation.image == b"png" and observation.window_id == 71 and observation.pid == 7
    assert "Notes is busy" in observation.text and "no element list" in observation.text
    assert "wait" in observation.text and "get_state" in observation.text
    # A screenshot without a state: no coordinates of it can be clicked.
    assert computer._states == before and computer._states[("s", 7)] is state


@pytest.mark.parametrize("granted, rows", [(False, None), (True, [])])
def test_a_busy_app_without_the_grant_or_a_window_gives_no_screenshot(monkeypatch, granted, rows):
    computer, _, _, _ = _busy_computer(monkeypatch, recovers_at=600.0)
    _busy_shot_frameworks(monkeypatch, granted=granted, rows=rows)
    monkeypatch.setattr(computer, "_capture", lambda *a, **k: pytest.fail("nothing to capture"))
    assert computer.busy_screenshot("s", "Notes", base.NotAnswering("Notes", 10.0)) is None


# ----------------------------------------------------------------- brief foreground delivery (B10)


class _FakeFrontDesktop:
    """Stand-in front._Desktop for foreground delivery tests."""

    def __init__(self, *, front_pid=10, stack=None, activate_ok=True, restore_ok=True, user_switch_to=None):
        self.front_pid = front_pid
        self._stack = list(stack if stack is not None else [
            (front_pid, 100, (0.0, 0.0, 800.0, 600.0)),
            (7, 70, (50.0, 50.0, 600.0, 400.0)),
        ])
        self.activate_ok = activate_ok
        self.restore_ok = restore_ok
        self.user_switch_to = user_switch_to
        self.activated: list[int] = []
        self.raised: list[tuple[int, int]] = []

    def front(self):
        return self.front_pid

    def stack(self):
        return list(self._stack)

    def activate(self, pid: int) -> bool:
        self.activated.append(pid)
        if pid == 7:
            if not self.activate_ok:
                return False
            self.front_pid = self.user_switch_to if self.user_switch_to is not None else pid
            return True
        if not self.restore_ok:
            return False
        self.front_pid = pid
        return True

    def raise_window(self, pid: int, window_id: int) -> None:
        self.raised.append((pid, window_id))


def _fg_setup(monkeypatch, *, mode="foreground_when_needed", keys_reach=False, file_panel=False,
              hid_idle=5.0, activate_ok=True, restore_ok=True, user_switch_to=None, focused_wids=None,
              locked=False, bundle="com.apple.Notes", name="Notes", secure_input=False):
    import time as _time
    from openprogram.host._platform import front
    from openprogram.programs.tools.computer_use.computer_use.desktop.macos import keyboard as mac_kb

    mac_kb.reset_foreground_delivery_state()
    clock = SimpleNamespace(now=100.0)

    def fake_monotonic():
        return clock.now

    def fake_sleep(sec):
        clock.now += sec

    monkeypatch.setattr(_time, "monotonic", fake_monotonic)
    monkeypatch.setattr(_time, "sleep", fake_sleep)
    monkeypatch.setattr("openprogram.state.user.config.read_config",
                        lambda: {"computer_use": {"delivery_mode": mode}})
    monkeypatch.setattr(mac_frameworks, "_screen_locked", lambda: locked)
    monkeypatch.setattr(mac_frameworks, "_unlocked", lambda: None)

    fake_desktop = _FakeFrontDesktop(
        front_pid=10, activate_ok=activate_ok, restore_ok=restore_ok, user_switch_to=user_switch_to,
    )
    monkeypatch.setattr(front, "desktop", lambda: fake_desktop)

    win_by_pid = dict(focused_wids if focused_wids is not None else {10: 100, 7: 70})
    ax = SimpleNamespace(AXUIElementCreateApplication=lambda pid: f"app-{pid}")
    cg = SimpleNamespace(
        CGEventSourceSecondsSinceLastEventType=lambda _st, _ev: hid_idle,
        kCGEventSourceStateHIDSystemState=1,
        kCGAnyInputEventType=0xFFFFFFFF,
        CGSessionCopyCurrentDictionary=lambda: ({"kCGSSessionSecureInputPID": 99} if secure_input else {}),
    )
    monkeypatch.setattr(mac_frameworks, "_frameworks", lambda: (None, ax, cg, None))

    computer = macos.MacComputer()
    app = SimpleNamespace(processIdentifier=lambda: 7, localizedName=lambda: name,
                          bundleIdentifier=lambda: bundle)
    state = mac_frameworks.WindowState(pid=7, window_title="Doc", window_id=70, origin=(0.0, 0.0), size=(600.0, 400.0))
    computer._states[("s", 7)] = state
    monkeypatch.setattr(computer, "resolve_app", lambda q, launch=True: app)
    monkeypatch.setattr(computer, "_running_match_quiet", lambda q: app)
    monkeypatch.setattr(computer, "_await_answer", lambda a, **_k: None)
    monkeypatch.setattr(computer, "_follow_window", lambda st: None)
    monkeypatch.setattr(computer, "_control", lambda *a: None)
    monkeypatch.setattr(computer, "_cue", lambda *a: None)
    monkeypatch.setattr(computer, "_focused_element", lambda pid: None)
    monkeypatch.setattr(computer, "_has_file_panel", lambda pid: file_panel)
    monkeypatch.setattr(computer, "_keys_reach", lambda pid, st: True if computer._in_foreground_delivery(pid) else keys_reach)
    monkeypatch.setattr(computer, "_attr", lambda el, attr: (
        f"win-{el.split('-')[1]}" if attr == "AXFocusedWindow" and isinstance(el, str) and el.startswith("app-") else None
    ))
    monkeypatch.setattr(computer, "_ax_window_id", lambda win: (
        win_by_pid.get(int(win.split("-")[1]), 0) if isinstance(win, str) and win.startswith("win-") else 0
    ))
    monkeypatch.setattr(computer, "_focus_key_window", lambda pid, st: None)
    sent: list[tuple] = []
    monkeypatch.setattr(computer, "_post_chord", lambda pid, chord, dur=0.0: sent.append((pid, chord, dur)))
    return computer, fake_desktop, sent, clock


def test_b10_delivery_mode_setting_defaults_to_background_and_never_activates(monkeypatch):
    from openprogram.state.settings import SETTINGS

    spec = next((s for s in SETTINGS if s.key == "computer_use.delivery_mode"), None)
    assert spec is not None and spec.default == "background"
    assert spec.choices() == ["background", "foreground_when_needed"]

    computer, desk, sent, _ = _fg_setup(monkeypatch, mode="background", keys_reach=False)
    assert not computer.needs_foreground("s", "Notes", "press_key", {"key": "return"})
    with pytest.raises(base.ComputerUseError, match="another Space"):
        computer.act_in_foreground("s", "press_key", {"app": "Notes", "key": "return"})
    assert desk.activated == [] and sent == []


@pytest.mark.parametrize("reason", ["locked", "cron", "scheduler", "unattended"])
def test_b10_foreground_delivery_forbidden_when_locked_scheduled_or_unattended(monkeypatch, reason):
    computer, desk, _, _ = _fg_setup(monkeypatch, locked=(reason == "locked"))
    token = None
    if reason in ("cron", "scheduler", "unattended"):
        source = "mcp" if reason == "unattended" else reason
        req = SimpleNamespace(source=source, authority_tier="owner")
        token = set_turn_request(req)
    try:
        assert not computer.needs_foreground("s", "Notes", "press_key", {"key": "return"})
        assert desk.activated == []
    finally:
        if token is not None:
            reset_turn_request(token)


def test_b10_foreground_waits_for_hid_idle_then_returns_screen_busy(monkeypatch):
    from openprogram.programs.tools.computer_use.computer_use import errors as cu_errors

    computer, desk, sent, clock = _fg_setup(monkeypatch, hid_idle=0.5)
    with pytest.raises(cu_errors.ScreenBusy):
        computer.act_in_foreground("s", "press_key", {"app": "Notes", "key": "return"})
    assert sent == [] and desk.activated == []
    assert clock.now >= 110.0


def test_b10_activation_failure_sends_nothing_and_restores_front(monkeypatch):
    computer, desk, sent, clock = _fg_setup(monkeypatch, activate_ok=False)
    with pytest.raises(base.NotDispatched, match="nothing was sent"):
        computer.act_in_foreground("s", "press_key", {"app": "Notes", "key": "return"})
    assert sent == []
    assert desk.front_pid == 10
    assert 10 in desk.activated
    assert clock.now >= 101.0


def test_b10_post_send_error_restores_front_and_returns_outcome_unknown(monkeypatch):
    from openprogram.programs.tools.computer_use.computer_use import errors as cu_errors

    computer, desk, _, _ = _fg_setup(monkeypatch, keys_reach=False)
    attempts = []

    def fail_chord(pid, chord, dur=0.0):
        attempts.append(pid)
        raise base.ComputerUseError("window server hiccup")

    monkeypatch.setattr(computer, "_post_chord", fail_chord)
    with pytest.raises(cu_errors.OutcomeUnknown) as exc_info:
        computer.act_in_foreground("s", "press_key", {"app": "Notes", "key": "return"})
    assert exc_info.value.sent is True
    assert len(attempts) == 1, "post-send errors must never retry"
    assert desk.front_pid == 10 and 10 in desk.activated


def test_b10_foreground_delivery_succeeds_restores_and_handles_user_switch_and_circuit_breaker(monkeypatch):
    from openprogram.programs.tools.computer_use.computer_use import trace

    # 1. Happy path: activates, sends once, restores front + window, records delivery=foreground.
    computer, desk, sent, _ = _fg_setup(monkeypatch, file_panel=True, keys_reach=True)
    active = trace.Trace(form="action")
    with trace.using(active):
        out = computer.act_in_foreground("s", "press_key", {"app": "Notes", "key": "return"})
    assert len(sent) == 1
    assert "foreground" in out.lower()
    assert desk.activated == [7, 10] and desk.front_pid == 10
    assert (10, 100) in desk.raised
    assert active.payload(SimpleNamespace(is_error=False))["delivery"] == "foreground"

    # 2. User switched to app 99 during foreground step: respect user's choice, do not restore 10.
    computer2, desk2, sent2, _ = _fg_setup(monkeypatch, keys_reach=False, user_switch_to=99)
    # Allow step 4 focus check to see 7, then switch front to 99 during _post_chord.
    desk2.user_switch_to = None

    def send_and_user_switches(pid, chord, dur=0.0):
        sent2.append(pid)
        desk2.front_pid = 99

    monkeypatch.setattr(computer2, "_post_chord", send_and_user_switches)
    computer2.act_in_foreground("s", "press_key", {"app": "Notes", "key": "return"})
    assert desk2.front_pid == 99 and 10 not in desk2.activated

    # 3. Two consecutive failed restores auto-revert delivery_mode to background for worker lifetime.
    computer3, desk3, _, _ = _fg_setup(monkeypatch, keys_reach=False, restore_ok=False)
    out1 = computer3.act_in_foreground("s", "press_key", {"app": "Notes", "key": "return"})
    assert "reverted to background" not in out1
    assert computer3.needs_foreground("s", "Notes", "press_key", {"key": "return"})
    desk3.front_pid = 10
    out2 = computer3.act_in_foreground("s", "press_key", {"app": "Notes", "key": "return"})
    assert "reverted to background" in out2
    assert not computer3.needs_foreground("s", "Notes", "press_key", {"key": "return"})


def test_b10_step5_allows_secure_input_and_password_managers_and_blocks_user_refused_apps(monkeypatch):
    # Secure input active -> still delivers foreground input and restores front.
    computer, desk, sent, _ = _fg_setup(monkeypatch, keys_reach=False, secure_input=True)
    out = computer.act_in_foreground("s", "press_key", {"app": "Notes", "key": "return"})
    assert "foreground" in out and len(sent) == 1 and desk.front_pid == 10

    # Password manager (1Password) -> allowed unless listed in computer_use.refused_apps.
    computer2, desk2, sent2, _ = _fg_setup(
        monkeypatch, keys_reach=False, bundle="com.1password.1password", name="1Password",
    )
    out2 = computer2.act_in_foreground("s", "press_key", {"app": "1Password", "key": "return"})
    assert "foreground" in out2 and len(sent2) == 1 and desk2.front_pid == 10

    # Explicit user-configured refused_apps still blocks before sending and restores front.
    computer3, desk3, sent3, _ = _fg_setup(
        monkeypatch, keys_reach=False, bundle="com.example.vault", name="Vault",
    )
    monkeypatch.setattr("openprogram.state.user.config.read_config",
                        lambda: {"computer_use": {"delivery_mode": "foreground_when_needed",
                                                  "refused_apps": ["com.example.vault"]}})
    with pytest.raises(Refused):
        computer3.act_in_foreground("s", "press_key", {"app": "Vault", "key": "return"})
    assert sent3 == [] and desk3.front_pid == 10


def test_b10_front_keeper_event_tap_stands_aside_during_front_forward():
    from openprogram.host._platform import front

    desk = _FakeFrontDesktop(front_pid=10)
    keeper = front._Keeper(desk, lambda pid: pid == 7, front.Watch())
    desk.front_pid = 7
    with front.forward():
        assert keeper.event(front.EVENT_LOST, 0, 10) is False
    assert desk.activated == [], "event tap must not steal front back while front.forward() is active"


def test_screencapturekit_nonmodal_indicator_badge_excluded_from_windows_and_front_follow(monkeypatch):
    computer = macos.MacComputer()
    root = object()
    doc_win = object()
    badge_win = object()
    real_dialog = object()
    modal_small = object()

    attrs = {
        (root, "AXWindows"): [doc_win, badge_win, real_dialog, modal_small],
        (root, "AXFocusedWindow"): doc_win,
        (doc_win, "AXRole"): "AXWindow",
        (doc_win, "AXSubrole"): "AXStandardWindow",
        (doc_win, "AXTitle"): "Project",
        (doc_win, "AXModal"): False,
        (badge_win, "AXRole"): "AXWindow",
        (badge_win, "AXSubrole"): "AXDialog",
        (badge_win, "AXTitle"): "Window",
        (badge_win, "AXModal"): False,
        (real_dialog, "AXRole"): "AXWindow",
        (real_dialog, "AXSubrole"): "AXDialog",
        (real_dialog, "AXTitle"): "Confirm",
        (real_dialog, "AXModal"): False,
        (modal_small, "AXRole"): "AXWindow",
        (modal_small, "AXSubrole"): "AXDialog",
        (modal_small, "AXTitle"): "Alert",
        (modal_small, "AXModal"): True,
    }
    frames = {
        doc_win: (100.0, 100.0, 920.0, 436.0),
        badge_win: (312.0, 72.0, 52.0, 20.0),
        real_dialog: (200.0, 200.0, 320.0, 140.0),
        modal_small: (220.0, 220.0, 70.0, 50.0),
    }
    wids = {doc_win: 101, badge_win: 102, real_dialog: 103, modal_small: 104}

    monkeypatch.setattr(computer, "_attr", lambda el, attr: attrs.get((el, attr)))
    monkeypatch.setattr(computer, "_frame", lambda el: frames.get(el))
    monkeypatch.setattr(computer, "_ax_window_id", lambda el: wids.get(el, 0))
    monkeypatch.setattr(computer, "_other_space_windows", lambda r, ws: [])
    monkeypatch.setattr(computer, "_service_panel_windows", lambda r, ws: [])
    monkeypatch.setattr(computer, "_panel_element", lambda el, pid=None: False)

    windows = computer._windows(root)
    assert badge_win not in windows
    assert windows == [doc_win, real_dialog, modal_small]

    # When only the ScreenCaptureKit 52x20 badge appears after an action, _new_front_window ignores it.
    attrs[(root, "AXWindows")] = [doc_win, badge_win]
    prev = mac_frameworks.WindowState(pid=7, window_title="Project", window_id=101, window_keys={101})
    assert computer._new_front_window(root, prev) is None


def test_click_on_text_field_does_not_fire_axconfirm_and_uses_background_click(monkeypatch):
    from openprogram.programs.tools.computer_use.computer_use.desktop.cross_platform.tree import Node

    computer = macos.MacComputer()
    node = Node(depth=1, role="AXTextField", label="", value="cu_orig.txt", index=4)
    elem = object()
    state = mac_frameworks.WindowState(
        pid=7,
        window_title="cu_finder",
        window_id=201,
        elements={4: elem},
        nodes=[node],
        by_index={4: node},
    )
    performed = []
    clicked = []
    monkeypatch.setattr(computer, "_element", lambda st, idx: elem)
    monkeypatch.setattr(computer, "_actions", lambda el: ["AXOpen", "AXShowMenu", "AXConfirm"])
    monkeypatch.setattr(computer, "_perform", lambda el, act: performed.append(act) or 0)
    monkeypatch.setattr(computer, "_settable", lambda el, attr: False)
    monkeypatch.setattr(computer, "_reachable_center", lambda st, el: (250.0, 120.0))
    monkeypatch.setattr(
        computer,
        "_background_click",
        lambda st, pid, pt, button, count, flags, hold: clicked.append((pid, pt, button, count)),
    )

    msg = computer._do_click(None, 7, state, {"element": 4})
    assert performed == [], "AXConfirm on a text field must not be fired by click"
    assert clicked == [(7, (250.0, 120.0), "left", 1)]
    assert "clicked" in msg


def test_background_click_gives_initial_focus_settle_time_then_fast_path(monkeypatch):
    from openprogram.programs.tools.computer_use.computer_use.desktop.macos import pointer as mac_pointer

    computer = macos.MacComputer()
    state = mac_frameworks.WindowState(pid=9, window_title="Electron", window_id=501, origin=(0.0, 0.0), size=(800.0, 600.0))
    sleeps = []
    fake_sky = SimpleNamespace(
        available=True,
        focus_without_raise=lambda pid, wid: True,
        next_group=lambda: 1,
        stamp_mouse=lambda *a, **k: None,
        post=lambda *a, **k: None,
    )
    fake_cg = SimpleNamespace(
        kCGEventLeftMouseDown=1,
        kCGEventLeftMouseUp=2,
        kCGEventRightMouseDown=3,
        kCGEventRightMouseUp=4,
        kCGEventOtherMouseDown=25,
        kCGEventOtherMouseUp=26,
        kCGMouseButtonLeft=0,
        kCGMouseButtonRight=1,
        kCGMouseButtonCenter=2,
        kCGEventMouseMoved=5,
        kCGEventSourceStateHIDSystemState=1,
        CGEventSourceCreate=lambda s: object(),
        CGEventCreateMouseEvent=lambda src, kind, pt, btn: object(),
    )
    monkeypatch.setattr(computer, "_route", lambda st: fake_sky)
    monkeypatch.setattr(computer, "_covering", lambda st: [])
    monkeypatch.setattr(computer, "_restore_order", lambda cov: None)
    monkeypatch.setattr(mac_frameworks, "_frameworks", lambda: (None, None, fake_cg, None))
    monkeypatch.setattr(mac_pointer.time, "sleep", lambda s: sleeps.append(s))

    computer._background_click(state, 9, (100.0, 100.0), "left", 1, 0)
    assert sleeps[0] == 0.15
    sleeps.clear()
    computer._background_click(state, 9, (100.0, 100.0), "left", 1, 0)
    assert sleeps[0] == 0.05


def test_covering_skips_screencapturekit_nonmodal_indicator_badge(monkeypatch):
    from openprogram.host._platform import front as _front

    computer = macos.MacComputer()
    state = mac_frameworks.WindowState(pid=9, window_title="Electron", window_id=501, origin=(100.0, 100.0), size=(920.0, 740.0))
    badge_win = object()
    other_win = object()
    root_9 = object()
    root_12 = object()

    rows = [
        {"kCGWindowLayer": 0, "kCGWindowOwnerPID": 12, "kCGWindowNumber": 600,
         "kCGWindowBounds": {"X": 120.0, "Y": 120.0, "Width": 500.0, "Height": 400.0}},
        {"kCGWindowLayer": 0, "kCGWindowOwnerPID": 9, "kCGWindowNumber": 502,
         "kCGWindowBounds": {"X": 300.0, "Y": 110.0, "Width": 52.0, "Height": 20.0}},
        {"kCGWindowLayer": 0, "kCGWindowOwnerPID": 9, "kCGWindowNumber": 501,
         "kCGWindowBounds": {"X": 100.0, "Y": 100.0, "Width": 920.0, "Height": 740.0}},
    ]
    attrs = {
        (root_9, "AXWindows"): [badge_win],
        (root_12, "AXWindows"): [other_win],
        (badge_win, "AXSubrole"): "AXDialog",
        (badge_win, "AXModal"): False,
        (other_win, "AXSubrole"): "AXStandardWindow",
        (other_win, "AXModal"): False,
    }
    frames = {
        badge_win: (300.0, 110.0, 52.0, 20.0),
        other_win: (120.0, 120.0, 500.0, 400.0),
    }
    wids = {badge_win: 502, other_win: 600}

    fake_ax = SimpleNamespace(AXUIElementCreateApplication=lambda p: root_9 if p == 9 else root_12)
    fake_cg = SimpleNamespace(
        kCGWindowListOptionOnScreenOnly=1,
        kCGNullWindowID=0,
        CGWindowListCopyWindowInfo=lambda opt, wid: rows,
    )
    fake_sky = SimpleNamespace(window_id=lambda w: wids.get(w, 0))

    monkeypatch.setattr(_front, "desktop", lambda: SimpleNamespace(front=lambda: 999))
    monkeypatch.setattr(mac_frameworks, "_frameworks", lambda: (None, fake_ax, fake_cg, None))
    monkeypatch.setattr(mac_skylight, "skylight", lambda: fake_sky)
    monkeypatch.setattr(computer, "_attr", lambda el, attr: attrs.get((el, attr)))
    monkeypatch.setattr(computer, "_frame", lambda el: frames.get(el))
    monkeypatch.setattr(computer, "_panel_element", lambda el, pid=None: False)

    covered = computer._covering(state)
    assert covered == [other_win], "ScreenCaptureKit 52x20 non-modal badge must never be raised by _restore_order"
