"""What a user can ask while another voice task is still running."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from openprogram.programs.applications.live_control import computer_status as status
from openprogram.programs.applications.live_control.executor import ExecResult, LiveExecutor
from openprogram.programs.applications.live_control.frames import FrameRing
from openprogram.programs.applications.live_control.realtime import RealtimeLiveSession


def _voice():
    executor = LiveExecutor(mode="background", refused=frozenset())
    executor.programs = Mock()
    return RealtimeLiveSession(backend=object(), ring=FrameRing(), executor=executor, job_running=lambda: True)


def test_memory_and_disk_do_not_wait_for_or_steer_a_running_turn(monkeypatch):
    voice = _voice()
    monkeypatch.setattr(status, "space_of", lambda path: SimpleNamespace(free=42_000_000_000, total=900_000_000_000))
    monkeypatch.setattr(status, "_memory", lambda: {"pressure": "normal"})
    monkeypatch.setattr(status, "_app", lambda executor, query: {"running": query == "Calendar"})
    result = asyncio.run(voice._handle_tool("computer_status", {"checks": ["memory", "disk"], "apps": ["Calendar"]}))
    assert result == {"ok": True, "results": [
        {"check": "memory", "ok": True, "pressure": "normal"},
        {"check": "disk", "ok": True, "volume": "home", "total_gb": 900.0, "available_gb": 42.0},
        {"check": "Calendar", "ok": True, "running": True}]}


def test_refused_app_exposes_no_window_data_and_does_not_hide_another_result(monkeypatch):
    from openprogram.programs.tools.computer_use.computer_use.desktop.macos import computer, frameworks

    voice = _voice()
    voice.executor.programs.allowed.return_value = False
    comp = Mock()
    app = comp._running_match.return_value
    app.processIdentifier.return_value = 9
    app.localizedName.return_value = "Secret"
    app.bundleIdentifier.return_value = "bundle.Secret"
    monkeypatch.setattr(computer, "backend", lambda: comp)
    monkeypatch.setattr(frameworks, "_screen_locked", lambda: False)
    monkeypatch.setattr(status, "_disk", lambda: {"available_gb": 11})
    result = asyncio.run(voice._handle_tool("computer_status", {"checks": ["disk"], "apps": ["Secret"]}))
    assert not result["ok"] and result["results"][0]["available_gb"] == 11
    assert result["results"][1] == {"check": "Secret", "ok": False, "error": "unavailable or refused"}
    comp._running_match.return_value = None
    comp._installed_match.return_value = {"display_name": "Secret", "bundle_id": "bundle.Secret"}
    missing = asyncio.run(voice._handle_tool("computer_status", {"checks": ["disk"], "apps": ["Secret"]}))
    assert missing == result
    comp._refuse.assert_called_with("bundle.Secret", "Secret")
    comp._window_counts.assert_not_called()
    comp._attr.assert_not_called()


def test_status_validates_inputs_and_discards_interrupted_data(monkeypatch):
    voice = _voice()
    read = Mock(side_effect=lambda: (voice._windows.interrupt(), {"available_gb": 123})[1])
    monkeypatch.setattr(status, "_disk", read)

    async def run():
        for args in ({"checks": ["disk"], "path": "/"}, {"checks": ["shell"]}, {"apps": ["/tmp/a"]}, {}):
            assert not (await voice._handle_tool("computer_status", args))["ok"]
        voice.executor.mode = "dry-run"
        assert not (await voice._handle_tool("computer_status", {"checks": ["disk"]}))["ok"]
        read.assert_not_called()
        voice.executor.mode = "background"
        assert await voice._handle_tool("computer_status", {"checks": ["disk"]}) == {"ok": False, "error": "interrupted"}

    asyncio.run(run())


def test_read_pages_in_full_while_a_task_runs_without_navigating():
    voice = _voice()
    part = "x" * 4000 + "end"
    execute = voice.executor.execute = AsyncMock(return_value=ExecResult(ok=True, via="page", observed={"page": part}))

    async def run():
        for line in ("page tabs", "page read t1", 'page find "item"', "page more"):
            result = await voice._handle_tool("act", {"lines": [line]})
            assert result["ok"] and result["page"] == part
        for line in ("page back", "page reload", 'page open "https://example.test"', "page click e1"):
            assert not (await voice._handle_tool("act", {"lines": [line]}))["ok"]
        assert execute.await_count == 4

    asyncio.run(run())


def test_late_page_read_cannot_release_a_hold_for_a_new_utterance():
    voice = _voice()
    events = []
    voice._on_event = lambda kind, data: events.append(kind)

    async def scenario():
        entered, finish = asyncio.Event(), asyncio.Event()

        async def read(cmd, frame):
            entered.set()
            await finish.wait()
            return ExecResult(ok=True, via="page", observed={"page": "old content"})

        voice.executor.execute = read
        task = asyncio.create_task(voice._handle_tool("act", {"lines": ["page read"]}))
        await entered.wait()
        voice._undecided = True
        await voice._handle_barge_in("new")
        voice._user_speaking = False
        finish.set()
        result = await task
        assert not result["ok"] and result["error"] == "interrupted" and "page" not in result
        assert "realtime.dealt_with" not in events

    asyncio.run(scenario())


def test_inactive_app_window_can_be_on_this_desktop(monkeypatch):
    from openprogram.programs.tools.computer_use.computer_use.desktop.macos import computer, frameworks

    voice = _voice()
    comp = Mock()
    app = comp._running_match.return_value
    app.processIdentifier.return_value = 42
    app.localizedName.return_value = "Steam"
    app.bundleIdentifier.return_value = "example.Steam"
    app.isTerminated.return_value = app.isHidden.return_value = app.isActive.return_value = False
    comp._window_counts.return_value = {42: 1}
    monkeypatch.setattr(computer, "backend", lambda: comp)
    monkeypatch.setattr(frameworks, "_screen_locked", lambda: False)
    monkeypatch.setattr(frameworks, "_frameworks", lambda: (None, Mock(), None, None))
    windows = Mock(side_effect=[[31], []])
    monkeypatch.setattr(voice.executor, "_windows_of", windows)
    monkeypatch.setattr(voice.executor, "_is_protected", lambda *_: False)
    for here in (True, False):
        data = asyncio.run(voice._handle_tool("computer_status", {"apps": ["Steam"]}))
        row, = data["results"]
        assert row["ok"] and row["windows"] == 1 and not row["active"]
        assert row["current_desktop_window"] is here and "pid" not in row
        windows.assert_called_with(42)
    comp.windows_elsewhere.assert_not_called()


def test_show_uses_the_executor_and_reports_only_observed_outcomes(monkeypatch):
    monkeypatch.setattr(status.host, "system", lambda: "darwin")
    executor = LiveExecutor(mode="background")
    voice = RealtimeLiveSession(backend=object(), ring=FrameRing(), executor=executor)
    executor.execute = AsyncMock(side_effect=[
        ExecResult(ok=True, via="ax+pid", observed={"pid": 42, "app": "Chrome", "active": True, "visible": True}),
        ExecResult(ok=False, via="ax+pid", error="application unavailable or refused"),
        ExecResult(ok=True, via="ax+pid", observed={"active": True, "visible": False}),
        ExecResult(ok=True, via="ax+pid", observed={"pid": 42, "app": "Notes", "active": False}),
    ])

    async def scenario():
        for line in ("show", 'show ""', 'show "pid:4"', 'show "/tmp/test.app"'):
            assert not (await voice._handle_tool("act", {"lines": [line]}))["ok"]
        executor.mode = "dry-run"
        assert not (await voice._handle_tool("act", {"lines": ['show "Steam"']}))["ok"]
        executor.mode = "background"
        monkeypatch.setattr(status.host, "system", lambda: "linux")
        assert not (await voice._handle_tool("act", {"lines": ['show "Steam"']}))["ok"]
        executor.execute.assert_not_awaited()
        monkeypatch.setattr(status.host, "system", lambda: "darwin")
        shown = await voice._handle_tool("act", {"lines": ['show "Google Chrome"']})
        assert shown["ok"] and shown["active"] and shown["visible"]
        assert executor.execute.await_args.args[0].args == {"app": "Google Chrome", "foreground": True}
        executor.set_mode("drive", drive_consent=True)
        refused = await voice._handle_tool("act", {"lines": ['show "Steam"']})
        assert not refused["ok"] and refused["error"] == "application unavailable or refused"
        hidden = await voice._handle_tool("act", {"lines": ['show "Notes"']})
        assert not hidden["ok"] and "visible foreground" in hidden["error"]
        executor.set_mode("background")
        opened = await voice._handle_tool("act", {"lines": ['open "Notes"']})
        assert opened["ok"] and not opened["active"]
        assert not executor.execute.await_args.args[0].args.get("foreground")
        voice.pause()
        assert not (await voice._handle_tool("act", {"lines": ['show "Steam"']}))["ok"]
        assert executor.execute.await_count == 4

    asyncio.run(scenario())
