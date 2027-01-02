"""Tests for blank/solid-black occluded capture recovery in macOS computer_use."""
from __future__ import annotations

import io
from types import SimpleNamespace
from unittest.mock import Mock

from PIL import Image, ImageDraw
import pytest

from openprogram.host._platform import front
from openprogram.programs.tools.computer_use.computer_use.desktop.macos import (
    blank_capture,
    frameworks as mac_frameworks,
)
from openprogram.programs.tools.computer_use.computer_use.desktop.macos.computer import MacComputer
from openprogram.programs.tools.computer_use.computer_use.desktop.macos.frameworks import WindowState


def _png(size: tuple[int, int] = (120, 80), color: tuple[int, int, int] = (0, 0, 0)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGBA", size, (*color, 255)).save(buf, format="PNG")
    return buf.getvalue()


def _painted_png(size: tuple[int, int] = (120, 80)) -> bytes:
    img = Image.new("RGBA", size, (23, 26, 33, 255))
    draw = ImageDraw.Draw(img)
    w, h = size
    draw.rectangle((w // 4, h // 4, (w * 3) // 4, (h * 3) // 4), fill=(26, 159, 255, 255))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _make_app(pid: int, name: str = "Steam", bundle: str = "com.valvesoftware.steam"):
    return SimpleNamespace(
        processIdentifier=lambda: pid,
        localizedName=lambda: name,
        bundleIdentifier=lambda: bundle,
        isActive=lambda: False,
        isHidden=lambda: False,
    )


def _setup_state_computer(monkeypatch, *, app_pid: int = 900, window_pid: int = 905, wid: int = 136795):
    comp = MacComputer()
    app = _make_app(app_pid)
    target = object()
    fake_ax = SimpleNamespace(
        AXUIElementCreateApplication=lambda pid: ("app", pid),
        AXUIElementSetMessagingTimeout=lambda *_a: None,
    )
    fake_cg = SimpleNamespace(
        CGPreflightScreenCaptureAccess=lambda: True,
        kCGWindowListOptionOnScreenOnly=1,
        kCGWindowListExcludeDesktopElements=16,
        kCGNullWindowID=0,
        CGWindowListCopyWindowInfo=lambda *_a: [
            {
                "kCGWindowNumber": wid,
                "kCGWindowOwnerPID": window_pid,
                "kCGWindowName": "Steam",
                "kCGWindowLayer": 0,
                "kCGWindowAlpha": 1.0,
                "kCGWindowBounds": {"X": 10.0, "Y": 20.0, "Width": 1400.0, "Height": 880.0},
            }
        ],
    )
    monkeypatch.setattr(mac_frameworks, "_frameworks", lambda: (None, fake_ax, fake_cg, None))
    monkeypatch.setattr(mac_frameworks, "_unlocked", lambda: None)
    monkeypatch.setattr(comp, "resolve_app", lambda query, launch=True: app)
    # The window belongs to a helper process of the app, as Steam's does.
    monkeypatch.setattr(comp, "associated_pids", lambda _app: (app_pid, window_pid))
    monkeypatch.setattr(comp, "_await_answer", lambda *_a, **_kw: None)
    monkeypatch.setattr(comp, "_candidate_windows", lambda _app, _root: [(target, window_pid)])
    monkeypatch.setattr(comp, "_pick_window_with_owner", lambda *_a, **_kw: (target, window_pid))
    monkeypatch.setattr(comp, "_frame", lambda _w: (10.0, 20.0, 1400.0, 880.0))
    monkeypatch.setattr(comp, "_attr", lambda _w, attr: "Steam" if attr == "AXTitle" else False)
    monkeypatch.setattr(comp, "_ax_window_id", lambda _w: wid)
    monkeypatch.setattr(comp, "_window_id", lambda *_a: wid)
    monkeypatch.setattr(comp, "_control", lambda *_a: None)
    monkeypatch.setattr(comp, "_file_panel", lambda *_a: False)
    monkeypatch.setattr(comp, "_window_key", lambda _w: wid)
    monkeypatch.setattr(comp, "_read_tree", lambda *_a: ([], [], True))
    monkeypatch.setattr(comp, "_read_text", lambda *_a: [])
    monkeypatch.setattr(comp, "_read_shapes", lambda *_a: [])
    monkeypatch.setattr(comp, "_new_front_window", lambda *_a: None)
    return comp, target


def test_unocclude_holds_front_forward_and_restores_front_when_requested():
    black = _png()
    painted = _painted_png()
    forward_during_raise: list[bool] = []
    forward_during_poll: list[bool] = []

    comp = Mock()
    comp._perform.side_effect = lambda *_a: forward_during_raise.append(front._standing["forward"] > 0)

    class Desk:
        def __init__(self) -> None:
            self.actions: list[tuple[str, object]] = []

        def front(self) -> int:
            return 100

        def stack(self) -> list[tuple[int, int, tuple[float, float, float, float]]]:
            return [
                (100, 1, (0.0, 0.0, 1400.0, 900.0)),
                (905, 136795, (10.0, 20.0, 1400.0, 880.0)),
            ]

        def activate(self, pid: int) -> bool:
            self.actions.append(("activate", pid))
            return True

        def raise_window(self, pid: int, wid: int) -> None:
            self.actions.append(("raise", (pid, wid)))

    desk = Desk()
    frames = iter([(black, 1.0), (black, 1.0), (painted, 1.0)])

    def capture() -> tuple[bytes, float]:
        forward_during_poll.append(front._standing["forward"] > 0)
        return next(frames)

    png, scale, activated = blank_capture.unocclude_blank_window(
        capture=capture,
        window_id=136795,
        pid=905,
        bounds=(10.0, 20.0, 1400.0, 880.0),
        win=object(),
        comp=comp,
        launcher_pids=(900,),
        sleep=lambda _: None,
        occluded_fn=lambda *_: True,
        desktop_fn=lambda: desk,
        activate_timeout_s=1.0,
        poll_s=0.0,
        restore_front=True,
    )
    assert png == painted and scale == 1.0 and activated is True
    assert forward_during_raise == [True, True]
    assert all(forward_during_poll) and len(forward_during_poll) == 3
    assert front._standing["forward"] == 0
    assert desk.actions == [
        ("activate", 905),
        ("raise", (100, 1)),
        ("activate", 100),
    ]


def test_get_state_auto_unoccludes_blank_occluded_window_and_respects_cooldown(monkeypatch):
    black = _png()
    painted = _painted_png()
    comp, target = _setup_state_computer(monkeypatch)
    monkeypatch.setattr(comp, "_capture", lambda *_a, **_kw: (black, 1.0))
    monkeypatch.setattr(blank_capture, "window_is_occluded", lambda *a, **kw: True)
    unocclude = Mock(return_value=(painted, 2.0, True))
    monkeypatch.setattr(blank_capture, "unocclude_blank_window", unocclude)

    obs = comp.get_state("s1", "Steam")
    assert obs.image == painted
    assert "un-occluded briefly" in obs.text
    unocclude.assert_called_once()
    kwargs = unocclude.call_args.kwargs
    assert kwargs["window_id"] == 136795
    assert kwargs["pid"] == 905
    assert kwargs["launcher_pids"] == (900,)
    assert kwargs["win"] is target
    assert kwargs["restore_front"] is True

    # Repeated blank read within cooldown must not spam raise/activate.
    obs2 = comp.get_state("s1", "Steam")
    assert obs2.image == black
    assert unocclude.call_count == 1


def test_get_state_skips_unocclude_for_non_blank_non_occluded_and_opt_out(monkeypatch):
    black = _png()
    painted = _painted_png()
    comp, _ = _setup_state_computer(monkeypatch)
    occluded = Mock(return_value=True)
    unocclude = Mock(side_effect=AssertionError("must not unocclude"))
    monkeypatch.setattr(blank_capture, "window_is_occluded", occluded)
    monkeypatch.setattr(blank_capture, "unocclude_blank_window", unocclude)

    # Non-blank window (e.g. 1Password/Chrome/TextEdit): zero occlusion checks, zero focus change.
    monkeypatch.setattr(comp, "_capture", lambda *_a, **_kw: (painted, 1.0))
    obs = comp.get_state("s1", "Steam")
    assert obs.image == painted
    occluded.assert_not_called()
    unocclude.assert_not_called()

    # Blank but NOT occluded: leave untouched.
    occluded.return_value = False
    monkeypatch.setattr(comp, "_capture", lambda *_a, **_kw: (black, 1.0))
    obs2 = comp.get_state("s1", "Steam")
    assert obs2.image == black
    occluded.assert_called_once()
    unocclude.assert_not_called()

    # Explicit opt-out guard.
    occluded.reset_mock()
    occluded.return_value = True
    img, sc, note = comp._recover_blank_capture(
        black, 1.0, pid=905, frame=(10.0, 20.0, 1400.0, 880.0), window_id=136795, allow_unocclude=False
    )
    assert img == black and sc == 1.0 and note == ""
    occluded.assert_not_called()
    unocclude.assert_not_called()


def test_get_state_notes_blank_capture_error_and_include_screenshot(monkeypatch):
    black = _png()
    painted = _painted_png()
    comp, _ = _setup_state_computer(monkeypatch)
    comp._states[("s1", 900)] = WindowState(
        pid=905, window_title="Steam", window_id=136795, origin=(10.0, 20.0), size=(1400.0, 880.0), scale=1.0
    )
    monkeypatch.setattr(comp, "_capture", lambda *_a, **_kw: (black, 1.0))
    monkeypatch.setattr(blank_capture, "window_is_occluded", lambda *a, **kw: True)
    monkeypatch.setattr(
        blank_capture,
        "unocclude_blank_window",
        Mock(side_effect=blank_capture.BlankCaptureError("background window rendered blank/black")),
    )
    obs = comp.get_state("s1", "Steam", include="screenshot")
    assert obs.image == black
    assert "blank/black" in obs.text

    # When recovery succeeds on include="screenshot", state gets recovered image & scale.
    comp._blank_unocclude_at.clear()
    monkeypatch.setattr(blank_capture, "unocclude_blank_window", Mock(return_value=(painted, 2.0, True)))
    obs2 = comp.get_state("s1", "Steam", include="screenshot")
    assert obs2.image == painted
    assert comp._states[("s1", 900)].scale == 2.0


def test_busy_screenshot_recovers_blank_and_capture_window_stays_pure(monkeypatch):
    black = _png()
    painted = _painted_png()
    comp, _ = _setup_state_computer(monkeypatch)
    monkeypatch.setattr(comp, "_capture", lambda *_a, **_kw: (black, 1.0))
    monkeypatch.setattr(blank_capture, "window_is_occluded", lambda *a, **kw: True)
    unocclude = Mock(return_value=(painted, 1.0, True))
    monkeypatch.setattr(blank_capture, "unocclude_blank_window", unocclude)

    # capture_window must NOT auto-unocclude (live_control owns its own cooldown/error path).
    raw, _scale = comp.capture_window(905, (10.0, 20.0, 1400.0, 880.0), window_id=136795)
    assert raw == black
    unocclude.assert_not_called()

    # busy_screenshot recovers blank occluded window.
    obs = comp.busy_screenshot("s1", "Steam", SimpleNamespace(seconds=5.0))
    assert obs is not None and obs.image == painted
    unocclude.assert_called_once()
