"""Working while the screen is locked: who may unlock, the one armed attempt, the unlock rule, and the lock check."""
from __future__ import annotations

import sys
import time

import pytest

from openprogram.programs.tools.computer_use.computer_use.desktop.macos import locked_use
from openprogram.programs.tools.computer_use.computer_use.desktop.macos.locked_use import plugin


@pytest.fixture
def state(monkeypatch):
    monkeypatch.setattr(locked_use, "_state", locked_use._State())
    return locked_use._state


def test_an_armed_attempt_is_answered_once_and_never_while_paused(state):
    assert locked_use._take_attempt() is False
    state.armed_until = time.monotonic() + 5
    assert locked_use._take_attempt() is True
    assert locked_use._take_attempt() is False
    state.armed_until, state.paused = time.monotonic() + 5, True
    assert locked_use._take_attempt() is False


def test_only_an_attended_turn_the_owner_wrote_unlocks(state, monkeypatch):
    from openprogram.runtime.agent.turns import request as turn_request
    from openprogram.runtime.permissions import identity
    monkeypatch.setattr(locked_use, "enabled", lambda: True)
    monkeypatch.setattr(locked_use, "_conversation", lambda: "chat")
    monkeypatch.setattr(turn_request, "get_turn_request", lambda: object())
    monkeypatch.setattr(identity, "unattended", lambda request: True)
    monkeypatch.setattr(identity, "outside_text", lambda request: False)
    assert "nobody attends" in locked_use.unlock()
    monkeypatch.setattr(identity, "unattended", lambda request: False)
    monkeypatch.setattr(identity, "outside_text", lambda request: True)
    assert "did not write" in locked_use.unlock()
    monkeypatch.setattr(identity, "outside_text", lambda request: False)
    state.paused = True
    assert "paused" in locked_use.unlock()
    state.paused = False
    monkeypatch.setattr(plugin, "installed", lambda: False)
    assert "not installed" in locked_use.unlock()


def test_off_by_default_says_where_to_turn_it_on(state, monkeypatch):
    monkeypatch.setattr(locked_use, "enabled", lambda: False)
    assert "Work while the screen is locked" in locked_use.unlock()


def test_the_unlock_rule_puts_ours_first_and_gives_back_what_was_there():
    codex = {"class": "rule", "rule": ["com.openai.sky.CUAService.AuthorizationPlugin.remote", "use-login-window-ui"],
             "k-of-n": 1, "comment": "kept", "created": 1.0}
    ours = plugin._with_ours(codex)
    assert ours["rule"] == [plugin.RIGHT, *codex["rule"]] and ours["k-of-n"] == 1 and ours["comment"] == "kept"
    assert "created" not in ours
    assert plugin._without_ours(ours)["rule"] == codex["rule"]
    plain = plugin._with_ours({"class": "rule", "rule": "use-login-window-ui"})
    assert plain["rule"] == [plugin.RIGHT, "use-login-window-ui"]
    assert plugin._without_ours(plain) == {"class": "rule", "rule": ["use-login-window-ui"]}


def test_a_lease_ends_with_its_run_and_the_last_one_locks(state, monkeypatch):
    locked = []
    monkeypatch.setattr("openprogram.programs.tools.computer_use.computer_use.desktop.macos.locked_use.shield.lock_now",
                        lambda: locked.append(True))
    state.ours, state.leases = True, {"run-a": time.monotonic(), "run-b": time.monotonic()}
    locked_use.release("run-a")
    assert state.ours and locked == []
    locked_use.release("run-b")
    assert not state.ours and locked == [True]


@pytest.mark.skipif(sys.platform != "darwin", reason="the macOS lock check")
def test_a_locked_screen_says_why_it_stays_locked(monkeypatch):
    from openprogram.programs.tools.computer_use.computer_use.desktop.macos import frameworks
    monkeypatch.setattr(frameworks, "_screen_locked", lambda: True)
    monkeypatch.setattr(locked_use, "unlock", lambda: "automatic unlock could not unlock it")
    with pytest.raises(Exception) as raised:
        frameworks._unlocked()
    assert "It stays locked: automatic unlock could not unlock it." in str(raised.value)
    touched = []
    monkeypatch.setattr(frameworks, "_screen_locked", lambda: False)
    monkeypatch.setattr(locked_use, "touch", lambda: touched.append(True))
    frameworks._unlocked()
    assert touched == [True]


def test_runtime_app_resolves_thin_stable_launcher_via_current_runtime(monkeypatch, tmp_path):
    from types import SimpleNamespace

    # Thin Stable layout: sys.executable resolves to bases/<base>/python/bin/python3 (not inside .app),
    # while current_runtime().layout.launcher() points to identity/OpenProgram.app/Contents/MacOS/OpenProgram.
    base_py = tmp_path / "bases" / "py3.12-0123456789abcdef" / "python" / "bin" / "python3"
    base_py.parent.mkdir(parents=True)
    base_py.write_text("")
    identity_app = tmp_path / "identity" / "OpenProgram.app"
    launcher = identity_app / "Contents" / "MacOS" / "OpenProgram"
    launcher.parent.mkdir(parents=True)
    launcher.write_text("")
    (identity_app / "Contents" / "Info.plist").write_text("<plist/>")

    monkeypatch.setattr(plugin.sys, "executable", str(base_py))
    monkeypatch.setattr(
        "openprogram.host._platform.runtime_layout.current_runtime",
        lambda: SimpleNamespace(layout=SimpleNamespace(launcher=lambda: launcher)),
    )
    assert plugin.runtime_app() == identity_app


def test_unlock_fails_closed_when_shield_fails_holds_sleep_assertion_and_catches_socket_runtime_error(state, monkeypatch):
    from openprogram.programs.tools.computer_use.computer_use.desktop.macos.locked_use import shield
    from openprogram.runtime.agent.turns import request as turn_request
    from openprogram.runtime.permissions import identity

    monkeypatch.setattr(locked_use, "enabled", lambda: True)
    monkeypatch.setattr(locked_use, "_conversation", lambda: "chat")
    monkeypatch.setattr(locked_use, "_run", lambda: "run-1")
    monkeypatch.setattr(turn_request, "get_turn_request", lambda: object())
    monkeypatch.setattr(identity, "unattended", lambda r: False)
    monkeypatch.setattr(identity, "outside_text", lambda r: False)
    monkeypatch.setattr(plugin, "installed", lambda: True)

    # 1. RuntimeError from _serve() (e.g. socket directory owned by another user) is caught cleanly:
    monkeypatch.setattr(locked_use, "screen_locked", lambda: True)
    monkeypatch.setattr(locked_use, "_serve", lambda: (_ for _ in ()).throw(RuntimeError("belongs to someone else")))
    reason = locked_use.unlock()
    assert "unlock socket could not open" in reason and "belongs to someone else" in reason

    # 2. If _start_shield() returns None (or exits immediately), unlock() fails closed and calls lock_now():
    locked_calls = []
    assertions = []
    monkeypatch.setattr(shield, "lock_now", lambda: locked_calls.append("lock"))
    monkeypatch.setattr(locked_use, "screen_locked", lambda: False)
    monkeypatch.setattr(locked_use, "_start_shield", lambda: None)
    monkeypatch.setattr(locked_use, "_hold_display_awake", lambda: assertions.append("hold") or 4242)
    monkeypatch.setattr(locked_use, "_release_display_awake", lambda aid: assertions.append(("release", aid)))

    err = locked_use.unlock()
    assert err != "" and "shield" in err.lower()
    assert locked_calls == ["lock"]
    assert not state.ours

    # 3. Healthy shield holds PreventUserIdleDisplaySleep assertion and releases it on _relock():
    class LiveShield:
        returncode = None

        class _Stdin:
            def write(self, data):
                pass

            def flush(self):
                pass

            def close(self):
                pass

        stdin = _Stdin()

        def poll(self):
            return None

        def wait(self, timeout=None):
            return 0

    locked_calls.clear()
    assertions.clear()
    monkeypatch.setattr(locked_use, "_start_shield", lambda: LiveShield())
    monkeypatch.setattr(locked_use, "_watch", lambda: None)
    assert locked_use.unlock() == ""
    assert state.ours and assertions == ["hold"]
    locked_use.release("run-1")
    assert not state.ours and ("release", 4242) in assertions and locked_calls == ["lock"]


def test_shield_physical_input_algebra_and_crash_relock_on_stdin_eof(monkeypatch):
    from openprogram.programs.tools.computer_use.computer_use.desktop.macos.locked_use import shield

    # Boundary-accurate fallback physical input algebra:
    assert shield.has_physical_input_since_grace(0.5, 0.1, grace=1.0) is False
    # Event from t=0.2 (during unlock grace): at elapsed=3.0, since=2.8 -> elapsed-since = 0.2 < 1.0 -> False!
    assert shield.has_physical_input_since_grace(3.0, 2.8, grace=1.0) is False
    # Event right at t=1.0 (end of grace): at elapsed=1.5, since=0.5 -> elapsed-since = 1.0 >= 1.0 -> True!
    assert shield.has_physical_input_since_grace(1.5, 0.5, grace=1.0) is True

    # Crash-relock: when parent dies with SIGKILL (stdin hits EOF with empty bytes), shield MUST lock_now()!
    locked = []
    monkeypatch.setattr(shield, "lock_now", lambda: locked.append(True))
    action = shield._handle_parent_pipe_bytes(b"")
    assert action == "exit" and locked == [True]

    # Graceful nolock stop (screen already locked externally) exits without redundant lock_now:
    locked.clear()
    action2 = shield._handle_parent_pipe_bytes(b"nolock\n")
    assert action2 == "exit" and locked == []


def test_local_screen_integrates_locked_use_unlock_and_touch_on_darwin(monkeypatch):
    from openprogram.host.machines import Machine
    from openprogram.programs.tools.computer_use.computer_use.contract import Call
    from openprogram.programs.tools.computer_use.computer_use.providers.screen.local import LocalScreen
    from openprogram.programs.tools.computer_use.computer_use.providers.screen.step_arguments import Policy

    events = []

    class LockedMacDriver:
        system = "macOS"

        def __init__(self):
            self._locked = True

        def grants(self):
            return {"screen_recording": True, "accessibility": True}

        def locked(self):
            return self._locked

        def displays(self):
            from openprogram.programs.tools.computer_use.computer_use.desktop.macos.screen import Display
            return [Display(1, (0.0, 0.0), (800.0, 600.0), backing=2.0, main=True)]

        def capture(self, display, scale, *, region=None, hidden=lambda o: False):
            return b"png"

        def front(self):
            return None

    drv = LockedMacDriver()
    monkeypatch.setattr(locked_use, "unlock", lambda: (events.append("unlock"), setattr(drv, "_locked", False))[1] or "")
    monkeypatch.setattr(locked_use, "touch", lambda: events.append("touch"))

    scr = LocalScreen(Machine("local", "This computer"), "conv", driver=lambda: drv, policy=lambda: Policy())
    res1 = scr.get_state({}, {}, Call(conversation="conv", agent="conv", images=True))
    assert not res1.is_error and events == ["unlock"]
    res2 = scr.get_state({}, {}, Call(conversation="conv", agent="conv", images=True))
    assert not res2.is_error and events == ["unlock", "touch"]


def test_shield_tap_ignores_synthetic_events_and_screen_signature_detects_hotplug(monkeypatch):
    import ctypes
    import threading
    from types import SimpleNamespace
    from openprogram.programs.tools.computer_use.computer_use.desktop.macos.locked_use import shield
    from openprogram.programs.tools.computer_use.computer_use.desktop.macos import skylight as mac_sky

    # 1. _screen_signature detects hot-plugged display changes:
    def mk_screen(num, x, y, w, h):
        f = SimpleNamespace(origin=SimpleNamespace(x=x, y=y), size=SimpleNamespace(width=w, height=h))
        return SimpleNamespace(frame=lambda: f, deviceDescription=lambda: {"NSScreenNumber": num})

    screens = [mk_screen(1, 0, 0, 1512, 982)]
    fake_appkit = SimpleNamespace(NSScreen=SimpleNamespace(screens=lambda: list(screens)))
    sig1 = shield._screen_signature(fake_appkit)
    screens.append(mk_screen(2, 1512, 0, 2560, 1440))
    sig2 = shield._screen_signature(fake_appkit)
    assert sig1 != sig2 and len(sig2) == 2

    # 2. _install_physical_input_tap callback ignores SYNTHETIC_EVENT_USER_DATA and flags real input:
    captured_cb = []
    user_data_box = {"val": mac_sky.SYNTHETIC_EVENT_USER_DATA}

    fake_cg = SimpleNamespace(
        CGEventTapCreate=lambda loc, place, opts, mask, cb, ref: captured_cb.append(cb) or 0x1234,
        CGEventTapEnable=lambda port, en: None,
        CGEventGetIntegerValueField=lambda ev, field: user_data_box["val"],
    )
    fake_cf = SimpleNamespace(
        kCFRunLoopCommonModes=ctypes.c_void_p(0x1),
        CFMachPortCreateRunLoopSource=lambda alloc, port, order: 0x5678,
        CFRunLoopGetCurrent=lambda: 0x9999,
        CFRunLoopAddSource=lambda loop, src, mode: None,
    )
    monkeypatch.setattr(shield.ctypes, "CDLL", lambda path: fake_cg if "CoreGraphics" in path else fake_cf)
    monkeypatch.setattr(shield.ctypes, "CFUNCTYPE", lambda *sig: lambda fn: fn)
    monkeypatch.setattr(ctypes.c_void_p, "in_dll", staticmethod(lambda dll, name: getattr(dll, name)))

    detected = threading.Event()
    handle = shield._install_physical_input_tap(time.monotonic() - 5.0, detected)
    assert handle is not None and len(captured_cb) == 1
    cb = captured_cb[0]

    # Synthetic OpenProgram event -> ignored!
    cb(None, 1, 0xAAAA, None)
    assert not detected.is_set()

    # Genuine physical user event (user_data == 0) -> triggers relock!
    user_data_box["val"] = 0
    cb(None, 1, 0xBBBB, None)
    assert detected.is_set()


@pytest.mark.parametrize("already_locked", [True, False])
def test_unlock_honors_shield_physical_input_exit_before_watcher_polls(state, monkeypatch, already_locked):
    """If shield exited with PHYSICAL_INPUT (3) and a step calls unlock() within the 500ms window
    before _watch() polls, unlock() must immediately set state.paused = True, relock, and refuse
    without respawning _start_shield() or re-unlocking."""
    from openprogram.programs.tools.computer_use.computer_use.desktop.macos.locked_use import shield
    from openprogram.runtime.agent.turns import request as turn_request
    from openprogram.runtime.permissions import identity

    monkeypatch.setattr(locked_use, "enabled", lambda: True)
    monkeypatch.setattr(locked_use, "_conversation", lambda: "chat")
    monkeypatch.setattr(locked_use, "_run", lambda: "run-1")
    monkeypatch.setattr(turn_request, "get_turn_request", lambda: object())
    monkeypatch.setattr(identity, "unattended", lambda r: False)
    monkeypatch.setattr(identity, "outside_text", lambda r: False)
    monkeypatch.setattr(plugin, "installed", lambda: True)
    monkeypatch.setattr(locked_use, "screen_locked", lambda: already_locked)

    class ExitedPhysicalShield:
        returncode = shield.PHYSICAL_INPUT
        stdin = None

        def poll(self):
            return shield.PHYSICAL_INPUT

    state.ours = True
    state.paused = False
    state.leases = {"run-1": time.monotonic()}
    state.shield = ExitedPhysicalShield()
    state.sleep_assertion = 7777

    locked_calls = []
    released_assertions = []
    monkeypatch.setattr(shield, "lock_now", lambda: locked_calls.append("lock"))
    monkeypatch.setattr(locked_use, "_release_display_awake", lambda aid: released_assertions.append(aid))
    monkeypatch.setattr(locked_use, "_start_shield", lambda: pytest.fail("must not respawn shield after PHYSICAL_INPUT"))
    monkeypatch.setattr(locked_use, "_serve", lambda: pytest.fail("must not arm unlock after PHYSICAL_INPUT"))

    reason = locked_use.unlock()
    assert "paused" in reason
    assert state.paused is True
    assert state.ours is False
    assert state.shield is None
    assert locked_calls == ["lock"]
    assert released_assertions == [7777]

    # Direct _opened() and touch() paths also honor PHYSICAL_INPUT before _watch() polls:
    for action in ("opened", "touch"):
        locked_calls.clear()
        released_assertions.clear()
        state.ours = True
        state.paused = False
        state.leases = {"run-1": 1.0}
        state.shield = ExitedPhysicalShield()
        state.sleep_assertion = 8888
        if action == "opened":
            assert "paused" in locked_use._opened()
        else:
            locked_use.touch()
        assert state.paused is True
        assert state.ours is False
        assert state.leases == {}
        assert locked_calls == ["lock"]
        assert released_assertions == [8888]



