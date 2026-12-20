"""Unit tests for Work Order D5: three modes, defaults, needs_drive, and Guide tools."""
from __future__ import annotations

import asyncio

import pytest

from openprogram.programs.applications.live_control import (
    macos_capture,
    planner as planner_mod,
    realtime as realtime_mod,
    service as service_mod,
    session as session_mod,
)
from openprogram.programs.applications.live_control.decider import LocalDecider
from openprogram.programs.applications.live_control.executor import ExecResult, LiveExecutor
from openprogram.programs.applications.live_control.frames import Frame, FrameRing
from openprogram.programs.applications.live_control.killswitch import KillSwitch
from openprogram.programs.applications.live_control.planner import (
    LivePlanner,
    PlannerConfig,
    classify_needs_drive,
    system_prompt_for_mode,
)
from openprogram.programs.applications.live_control.realtime import (
    RealtimeLiveSession,
    realtime_prompt_for_mode,
    realtime_tools_for_mode,
)
from openprogram.programs.applications.live_control.safety import SafetyGate
from openprogram.programs.applications.live_control.service import LiveControlService
from openprogram.programs.applications.live_control.session import LiveControlError, LiveControlSession
from openprogram.state import settings as settings_mod
from openprogram.state.user import config as user_config


def test_live_control_mode_setting_spec_defaults_to_background():
    spec = next((item for item in settings_mod.SETTINGS if item.key == "live_control.mode"), None)
    assert spec is not None
    assert spec.default == "background"
    choices = spec.choices() if callable(spec.choices) else spec.choices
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


def test_background_delivery_failure_returns_needs_drive_without_hid_and_protects_sensitive():
    # Allowed needs_drive cases (only in background mode):
    assert classify_needs_drive("background", "no_target_window") is True
    assert classify_needs_drive("background", "The window is on another Space, where macOS does not deliver keys") is True
    assert classify_needs_drive("background", "This is the system file dialog (Open or Save). call open_file") is True

    # Protected apps and password fields NEVER offer drive takeover:
    assert classify_needs_drive("background", "protected_target_window") is False
    assert classify_needs_drive("background", "protected_front_app") is False
    assert classify_needs_drive("background", "refused: target focused field is AXSecureTextField") is False
    assert classify_needs_drive("background", "password field refused") is False
    assert classify_needs_drive("background", "screen_busy: another agent is operating this") is False

    # Non-background modes never emit needs_drive:
    assert classify_needs_drive("dry-run", "no_target_window") is False
    assert classify_needs_drive("drive", "no_target_window") is False

    # End-to-end planner check: background failure emits needs_drive without switching mode or firing HID.
    hid_calls: list[str] = []
    events: list[tuple[str, dict]] = []
    ring = FrameRing()
    ring.push(jpeg=b"\xff\xd8\xff", width=320, height=200, scale=1.0)
    executor = LiveExecutor(mode="background")

    async def fake_execute(cmd, _frame):
        return ExecResult(ok=False, via="ax+pid", error="no_target_window")

    executor.execute = fake_execute  # type: ignore[method-assign]
    executor._hid_mouse = lambda *a, **kw: hid_calls.append("mouse")  # type: ignore[method-assign]

    async def fake_stream(_model, _sys, _user, _frame, _max_tokens):
        yield "click 100 100\n"
        yield 'done "finished"\n'

    planner = LivePlanner(
        model_ref="test/m",
        ring=ring,
        executor=executor,
        gate=SafetyGate(LocalDecider(), live=True),
        decider=LocalDecider(),
        killswitch=KillSwitch(),
        config=PlannerConfig(max_turns=1, verify_done=False),
        stream_fn=fake_stream,
        on_event=lambda kind, data: events.append((kind, data)),
    )

    asyncio.run(planner.run("click button"))
    assert executor.mode == "background"
    assert hid_calls == []
    executed = [data for kind, data in events if kind == "command.executed"]
    assert executed and executed[0].get("needs_drive") is True
    needs_drive_events = [data for kind, data in events if kind == "mode.needs_drive"]
    assert len(needs_drive_events) == 1


def test_guide_mode_realtime_tools_exclude_act_and_prompts_follow_mode():
    guide_tools = realtime_tools_for_mode("dry-run")
    guide_names = {tool["name"] for tool in guide_tools}
    assert "act" not in guide_names
    assert "annotate" in guide_names
    assert "say" in guide_names
    assert guide_names <= {"annotate", "say", "handoff"}

    # Even when handoff is in the base tools list, guide mode keeps only annotate/say/handoff.
    with_handoff = [*realtime_mod.TOOLS, {"type": "function", "name": "handoff", "parameters": {}}]
    assert {t["name"] for t in realtime_tools_for_mode("dry-run", with_handoff)} == {"annotate", "say", "handoff"}

    bg_names = {tool["name"] for tool in realtime_tools_for_mode("background")}
    assert "act" in bg_names

    # Prompts differ by mode and realtime reuses system_prompt_for_mode rules.
    assert "annotate" in system_prompt_for_mode("dry-run").lower()
    assert "background" in system_prompt_for_mode("background").lower()
    assert "annotate" in realtime_prompt_for_mode("dry-run").lower()
    assert "act(" not in realtime_prompt_for_mode("dry-run")
    assert "without stealing focus" in realtime_prompt_for_mode("background").lower()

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
            gate=SafetyGate(LocalDecider(), live=False),
            decider=LocalDecider(),
            killswitch=KillSwitch(),
        )
        await rt.start()
        await rt.close()

    asyncio.run(run_rt())
    connected_names = {t["name"] for t in captured["tools"]}
    assert "act" not in connected_names
    assert {"annotate", "say"} <= connected_names


def test_mode_switch_waits_for_in_flight_command_to_finish():
    async def scenario():
        sess = LiveControlSession(
            mode="background",
            planner_model="test/m",
            start_capture=False,
            start_input_tap=False,
        )
        # Simulate an in-flight command executing.
        sess._on_planner_event("command.executing", {"active": True})
        sess.set_mode("dry-run")
        # Mode has not switched mid-command yet.
        assert sess.mode == "background"
        assert sess.executor.mode == "background"

        # Once the current command finishes, the deferred mode switch applies.
        sess._on_planner_event("command.executing", {"active": False})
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

        def _refuse_secure_input(self):
            return None

        def _focused_element(self, _pid):
            return object()

        def _attr(self, _el, attr):
            return self.focused_role if attr == "AXRole" else ""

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
        kCGWindowListOptionOnScreenOnly=1,
        kCGNullWindowID=0,
        CGWindowListCopyWindowInfo=lambda *_a: list(cg_rows),
        CGEventPost=lambda *a: hid_posts.append(a),
    )

    monkeypatch.setattr(mac_screen, "backend", lambda: fake_screen)
    monkeypatch.setattr(mac_computer, "backend", lambda: fake_comp)
    monkeypatch.setattr(mac_frameworks, "_frameworks", lambda: (None, None, fake_cg, None))
    monkeypatch.setattr(locks, "held", lambda *_a, **_kw: nullcontext())
    monkeypatch.setattr("openprogram.host._platform.front.kept", lambda _pred: nullcontext())

    ex = LiveExecutor(mode="background")
    frame = Frame(seq=1, ts=1.0, jpeg=b"\xff\xd8\xff\xd9", width=800, height=600, display_id=1, origin=(0.0, 0.0), scale=1.0)

    # 1. Off-screen window -> needs_drive=True, zero HID events.
    cg_rows.clear()
    res_off = asyncio.run(ex.execute(Command("click", {"x": 100, "y": 100, "button": "left", "count": 1}, "click 100 100"), frame))
    assert not res_off.ok and res_off.needs_drive is True and res_off.error == "no_target_window"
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
    assert classify_needs_drive("background", res_keys.error) is True
    assert fake_comp.posted == [] and hid_posts == []

    # 3. System file dialog open (type and click) -> needs_drive=True, zero HID events.
    fake_comp.keys_reach_ok = True
    fake_comp.file_panel = True
    res_dlg_key = asyncio.run(ex.execute(Command("type", {"text": "hello"}, 'type "hello"'), frame))
    assert not res_dlg_key.ok and res_dlg_key.needs_drive is True
    assert "system_file_dialog" in (res_dlg_key.error or "")
    assert classify_needs_drive("background", res_dlg_key.error) is True
    res_dlg_click = asyncio.run(ex.execute(Command("click", {"x": 100, "y": 100, "button": "left", "count": 1}, "click 100 100"), frame))
    assert not res_dlg_click.ok and res_dlg_click.needs_drive is True
    assert "system_file_dialog" in (res_dlg_click.error or "")
    assert hid_posts == []

    # 4. Password field -> strictly refused even if file_panel is True; needs_drive=False!
    fake_comp.focused_role = "AXSecureTextField"
    res_pw = asyncio.run(ex.execute(Command("type", {"text": "pw"}, 'type "pw"'), frame))
    assert not res_pw.ok and res_pw.needs_drive is False
    assert "AXSecureTextField" in (res_pw.error or "")

    # 5. Protected app (1Password) -> strictly refused; needs_drive=False!
    fake_comp.file_panel = False
    fake_comp.focused_role = "AXTextArea"
    fake_screen.owner = SimpleNamespace(
        pid=9999, bundle="com.1password.1password", name="1Password", label="1Password", own=False
    )
    res_prot = asyncio.run(ex.execute(Command("click", {"x": 100, "y": 100, "button": "left", "count": 1}, "click 100 100"), frame))
    assert not res_prot.ok and res_prot.needs_drive is False
    assert "protected" in (res_prot.error or "")


def test_session_dismiss_needs_drive_clears_snapshot_and_emits_event():
    events: list[tuple[str, dict]] = []
    sess = LiveControlSession(
        mode="background",
        planner_model="test/m",
        start_capture=False,
        start_input_tap=False,
    )
    sess._on_planner_event("mode.needs_drive", {"command": "type \"hi\"", "error": "system_file_dialog"})
    assert sess.snapshot()["needs_drive"] is not None

    orig_signal = sess._signal
    sess._signal = lambda kind, **data: (events.append((kind, data)), orig_signal(kind, **data))  # type: ignore[method-assign]
    assert sess.dismiss_needs_drive() is True
    assert sess.snapshot()["needs_drive"] is None
    assert any(kind == "mode.needs_drive_dismissed" for kind, _ in events)
    assert sess.dismiss_needs_drive() is False
