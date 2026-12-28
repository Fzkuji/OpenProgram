"""Unit tests for Work Order D5: three modes, defaults, needs_drive, and Guide tools."""
from __future__ import annotations

import asyncio

import pytest

from openprogram.programs.applications.live_control import (
    macos_capture,
    realtime as realtime_mod,
    service as service_mod,
    session as session_mod,
)
from openprogram.programs.applications.live_control.codex_voice import voice_prompt
from openprogram.programs.applications.live_control.executor import ExecResult, LiveExecutor
from openprogram.programs.applications.live_control.frames import Frame, FrameRing
from openprogram.programs.applications.live_control.killswitch import KillSwitch
from openprogram.programs.applications.live_control.realtime import (
    RealtimeLiveSession,
    realtime_tools_for_mode,
)
from openprogram.programs.applications.live_control.service import LiveControlService
from openprogram.programs.applications.live_control.session import LiveControlError, LiveControlSession
from openprogram.state import settings as settings_mod
from openprogram.state.user import config as user_config


def test_live_control_startup_choices_keep_background_and_exclude_full_drive():
    spec = next((item for item in settings_mod.SETTINGS if item.key == "live_control.mode"), None)
    assert spec is not None
    assert spec.default == "background"
    choices = spec.choices() if callable(spec.choices) else spec.choices
    assert "auto" not in choices
    assert "background" in choices
    assert "dry-run" in choices
    assert "drive" not in choices


def test_mode_persistence_default_background_remembers_guide_never_remembers_drive(monkeypatch):
    stored: dict = {}

    def fake_read():
        return {k: (dict(v) if isinstance(v, dict) else v) for k, v in stored.items()}

    def fake_write(cfg):
        stored.clear()
        stored.update({k: (dict(v) if isinstance(v, dict) else v) for k, v in cfg.items()})

    monkeypatch.setattr(user_config, "read_config", fake_read)
    monkeypatch.setattr(user_config, "write_config", fake_write)
    monkeypatch.setattr(
        macos_capture,
        "check_access",
        lambda: {"available": True, "reason": "", "capability": None},
    )

    async def scenario():
        # 1. First open defaults to "background".
        assert LiveControlService.status()["default_mode"] == "background"
        s1 = await LiveControlService.start(
            planner_model="test/m", start_capture=False, start_input_tap=False, require_access=False
        )
        assert s1.mode == "background"

        # 2. Switching to Guide ("dry-run") is remembered on reopen.
        s1.set_mode("dry-run")
        assert stored.get("live_control", {}).get("mode") == "dry-run"
        await LiveControlService.stop(s1.id)

        assert LiveControlService.status()["default_mode"] == "dry-run"
        s2 = await LiveControlService.start(
            planner_model="test/m", start_capture=False, start_input_tap=False, require_access=False
        )
        assert s2.mode == "dry-run"

        # 3. Switch back to background, then to drive -> drive is NEVER persisted; reopen is background.
        s2.set_mode("background")
        s2.set_mode("drive", drive_consent=True)
        assert s2.mode == "drive"
        assert stored.get("live_control", {}).get("mode") == "background"
        await LiveControlService.stop(s2.id)

        s3 = await LiveControlService.start(
            planner_model="test/m", start_capture=False, start_input_tap=False, require_access=False
        )
        assert s3.mode == "background"
        await LiveControlService.stop(s3.id)

        # 4. Even if config manually contains "drive", it clamps back to "background".
        stored["live_control"] = {"mode": "drive"}
        assert service_mod.saved_default_mode() == "background"

    try:
        asyncio.run(scenario())
    finally:
        session_mod._SESSIONS.clear()


@pytest.mark.parametrize("mode", ["dry-run", "background", "drive"])
@pytest.mark.parametrize(
    ("capability", "reason"),
    [
        ("screen_recording", "OpenProgram needs Screen Recording access."),
        ("accessibility", "OpenProgram needs Accessibility access."),
    ],
)
def test_missing_permissions_block_all_three_modes(monkeypatch, mode, capability, reason):
    monkeypatch.setattr(
        macos_capture,
        "check_access",
        lambda: {"available": False, "reason": reason, "capability": capability},
    )

    async def scenario():
        with pytest.raises(LiveControlError) as exc_info:
            await LiveControlService.start(
                mode=mode,
                drive_consent=(mode == "drive"),
                planner_model="test/m",
                start_capture=False,
                start_input_tap=False,
                require_access=True,
            )
        assert exc_info.value.status_code == 409
        assert exc_info.value.capability == capability

    asyncio.run(scenario())


def test_guide_mode_realtime_tools_operate_nothing_and_prompts_follow_mode():
    guide = {"annotate", "overlay", "remain_silent"}
    assert {tool["name"] for tool in realtime_tools_for_mode("dry-run")} == guide
    from openprogram.programs.applications.live_control import host
    expected = guide | {"run_task", "quick_step", "computer_status", "manage_tasks", "use_tool"}
    if host.system() == "darwin":
        expected.update({"show_app", "app_action"})
    assert {t["name"] for t in realtime_tools_for_mode("drive")} == expected
    if host.system() == "darwin":
        expected.update({"window_steps", "act_batch", "observe"})
    assert {t["name"] for t in realtime_tools_for_mode("background")} == expected
    assert "annotate" in voice_prompt("dry-run") and "run_task" not in voice_prompt("dry-run")
    assert "run_task" in voice_prompt("background") and "Guide mode" not in voice_prompt("background")

    for mode in ("drive", "background"):
        assert ("show_app" in voice_prompt(mode)) == (host.system() == "darwin")
        assert ("window_steps" in voice_prompt(mode)) == (mode == "background" and "window_steps" in expected)
    # RealtimeLiveSession connects with mode-scoped tools & prompt.
    captured: dict[str, object] = {}

    class CaptureBackend:
        max_fps = 1.0
        resume_handle = None

        async def connect(self, sys_prompt, tools):
            captured["prompt"] = sys_prompt
            captured["tools"] = tools

        async def send_audio(self, pcm, sample_rate=24000):
            pass

        async def send_frame(self, frame, *, note=""):
            pass

        async def send_tool_result(self, call_id, output, *, respond=True):
            pass

        async def events(self):
            if False:
                yield None

        async def close(self):
            pass

    async def run_rt():
        rt = RealtimeLiveSession(
            backend=CaptureBackend(),
            ring=FrameRing(),
            executor=LiveExecutor(mode="dry-run"),
            killswitch=KillSwitch(),
        )
        await rt.start()
        await rt.close()

    asyncio.run(run_rt())
    connected_names = {t["name"] for t in captured["tools"]}
    assert connected_names == guide


def test_mode_switch_waits_for_in_flight_command_to_finish():
    async def scenario():
        sess = LiveControlSession(
            mode="background",
            planner_model="test/m",
            start_capture=False,
            start_input_tap=False,
        )
        # Simulate an in-flight command executing.
        sess._on_voice_event("command.executing", {"active": True})
        sess.set_mode("dry-run")
        # Mode has not switched mid-command yet.
        assert sess.mode == "background"
        assert sess.executor.mode == "background"

        # Once the current command finishes, the deferred mode switch applies.
        sess._on_voice_event("command.executing", {"active": False})
        assert sess.mode == "dry-run"
        assert sess.executor.mode == "dry-run"
        await sess.stop()

    asyncio.run(scenario())


def test_executor_background_blocker_sets_needs_drive_only_for_allowed_cases(monkeypatch):
    from contextlib import nullcontext
    import threading
    from types import SimpleNamespace

    from openprogram.programs.applications.live_control.commands import Command
    from openprogram.programs.tools.computer_use.computer_use.desktop.macos import (
        computer as mac_computer,
        frameworks as mac_frameworks,
        screen as mac_screen,
        skylight as mac_skylight,
    )
    from openprogram.programs.tools.computer_use.computer_use.routing import locks

    hid_posts: list[tuple] = []

    class FakeScreen:
        _lock = threading.Lock()

        def __init__(self):
            self.owner = SimpleNamespace(
                pid=4242, bundle="com.apple.TextEdit", name="TextEdit", label="TextEdit", own=False
            )

        def owner_at(self, _pt):
            return self.owner

        def front(self):
            return self.owner

        def _owner(self, _pid):
            return self.owner

        def secure_input(self):
            return False

        def focus_is_password(self):
            return False

    class FakeComp(mac_computer.MacComputer):
        def __init__(self):
            self._lock = threading.RLock()
            self.keys_reach_ok = True
            self.file_panel = False
            self.focused_role = "AXTextArea"
            self.posted: list[str] = []

        def app_key(self, _q):
            return "com.apple.textedit"

        def _focused_element(self, _pid):
            return object()

        def _attr(self, _el, attr):
            return self.focused_role if attr == "AXRole" else ""

        def press_at(self, _pid, _point, *, menu=False):
            return False

        def window_ids(self, _pid):
            return {row["kCGWindowNumber"] for row in cg_rows}

        def windows_elsewhere(self, _pid):
            return []

        def _has_file_panel(self, _pid):
            return self.file_panel

        def _keys_reach(self, _pid, _state):
            return self.keys_reach_ok

        def _insert(self, _pid, _text):
            return False

        def _post_text(self, _pid, text):
            self.posted.append(text)

    fake_screen = FakeScreen()
    fake_comp = FakeComp()
    cg_rows: list[dict] = []

    fake_cg = SimpleNamespace(
        kCGWindowListOptionAll=0, kCGWindowListOptionOnScreenOnly=1,
        kCGNullWindowID=0,
        CGWindowListCopyWindowInfo=lambda *_a: list(cg_rows),
        CGEventPost=lambda *a: hid_posts.append(a),
    )

    monkeypatch.setattr(mac_screen, "backend", lambda: fake_screen)
    monkeypatch.setattr(mac_computer, "backend", lambda: fake_comp)
    monkeypatch.setattr(mac_frameworks, "_frameworks", lambda: (None, None, fake_cg, None))
    monkeypatch.setattr(mac_skylight, "skylight", lambda: SimpleNamespace(available=True, focus_without_raise=lambda _p, _w: True))
    monkeypatch.setattr(locks, "held", lambda *_a, **_kw: nullcontext())
    monkeypatch.setattr("openprogram.host._platform.front.kept", lambda _pred: nullcontext())

    ex = LiveExecutor(mode="background")
    frame = Frame(seq=1, ts=1.0, jpeg=b"\xff\xd8\xff\xd9", width=800, height=600, display_id=1, origin=(0.0, 0.0), scale=1.0)

    # 1. Off-screen window -> needs_drive=True, zero HID events.
    cg_rows.clear()
    res_off = asyncio.run(ex.execute(Command("click", {"x": 100, "y": 100, "button": "left", "count": 1}, "click 100 100"), frame))
    assert not res_off.ok and res_off.needs_drive is True and res_off.error.startswith("not_pressed")
    assert hid_posts == []

    cg_rows.append({
        "kCGWindowOwnerPID": 4242,
        "kCGWindowLayer": 0,
        "kCGWindowAlpha": 1.0,
        "kCGWindowNumber": 77,
        "kCGWindowName": "Doc",
        "kCGWindowBounds": {"X": 0, "Y": 0, "Width": 800, "Height": 600},
    })

    # 2. Unreachable background keys (e.g., another Space) -> needs_drive=True, zero HID events.
    fake_comp.keys_reach_ok = False
    res_keys = asyncio.run(ex.execute(Command("type", {"text": "hello"}, 'type "hello"'), frame))
    assert not res_keys.ok and res_keys.needs_drive is True
    assert "background_keys_unreachable" in (res_keys.error or "")
    assert fake_comp.posted == [] and hid_posts == []

    # 3. System file dialog open (type and click) -> needs_drive=True, zero HID events.
    fake_comp.keys_reach_ok = True
    fake_comp.file_panel = True
    res_dlg_key = asyncio.run(ex.execute(Command("type", {"text": "hello"}, 'type "hello"'), frame))
    assert not res_dlg_key.ok and res_dlg_key.needs_drive is True
    assert "system_file_dialog" in (res_dlg_key.error or "")
    res_dlg_click = asyncio.run(ex.execute(Command("click", {"x": 100, "y": 100, "button": "left", "count": 1}, "click 100 100"), frame))
    assert not res_dlg_click.ok and res_dlg_click.needs_drive is True
    assert "system_file_dialog" in (res_dlg_click.error or "")
    assert hid_posts == []

    # 4. Password field -> allowed when no file dialog blocks; file_panel still returns needs_drive=True.
    fake_comp.focused_role = "AXSecureTextField"
    res_pw_dlg = asyncio.run(ex.execute(Command("type", {"text": "pw"}, 'type "pw"'), frame))
    assert not res_pw_dlg.ok and res_pw_dlg.needs_drive is True
    fake_comp.file_panel = False
    res_pw = asyncio.run(ex.execute(Command("type", {"text": "pw"}, 'type "pw"'), frame))
    assert res_pw.ok and "pw" in fake_comp.posted

    # 5. Password manager (1Password) -> allowed by default; user-configured refused_apps -> refused with needs_drive=False.
    fake_comp.focused_role = "AXTextArea"
    fake_screen.owner = SimpleNamespace(
        pid=9999, bundle="com.1password.1password", name="1Password", label="1Password", own=False
    )
    res_pw_mgr = asyncio.run(ex.execute(Command("type", {"text": "ok"}, 'type "ok"'), frame))
    assert res_pw_mgr.ok

    ex_refused = LiveExecutor(mode="background", refused=frozenset({"com.example.secret"}))
    fake_screen.owner = SimpleNamespace(
        pid=9998, bundle="com.example.secret", name="SecretApp", label="SecretApp", own=False
    )
    res_prot = asyncio.run(ex_refused.execute(Command("click", {"x": 100, "y": 100, "button": "left", "count": 1}, "click 100 100"), frame))
    assert not res_prot.ok and res_prot.needs_drive is False
    assert "protected" in (res_prot.error or "")
