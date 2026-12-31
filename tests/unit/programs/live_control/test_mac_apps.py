"""Mac app commands go to the user-selected instance, independently of an app's window tree."""
import asyncio
from contextlib import contextmanager, nullcontext
from unittest.mock import Mock

import pytest

from openprogram.programs.applications.live_control import host, mac_apps
from openprogram.programs.applications.live_control.executor import LiveExecutor
from openprogram.programs.applications.live_control.frames import FrameRing
from openprogram.programs.applications.live_control.realtime import RealtimeLiveSession
from openprogram.programs.tools.computer_use.computer_use.desktop.macos import computer, frameworks


@pytest.fixture
def desktop(monkeypatch):
    monkeypatch.setattr(host, "system", lambda: "darwin")
    monkeypatch.setattr(frameworks, "_screen_locked", lambda: False)
    monkeypatch.setattr(frameworks, "_frameworks", lambda: (None, Mock(), None, None))
    monkeypatch.setattr(mac_apps.locks, "held", lambda *_args, **_kw: nullcontext())
    running = {45, 46}
    monkeypatch.setattr(mac_apps, "process_alive", running.__contains__)

    def instance(pid, name):
        app = Mock()
        app.processIdentifier.return_value = pid
        app.localizedName.return_value = name
        app.bundleIdentifier.return_value = "org." + name
        app.isTerminated.return_value = False  # cached until AppKit runs on the main thread
        return app

    target, dock = instance(45, "Demo"), instance(46, "Dock")
    comp = Mock()
    comp._running_match.side_effect = {"Demo": target, "com.apple.dock": dock}.get
    monkeypatch.setattr(computer, "backend", lambda: comp)
    executor = LiveExecutor(mode="background", refused=frozenset())
    executor.programs = Mock()
    executor.programs.allowed.return_value = True
    voice = RealtimeLiveSession(backend=object(), ring=FrameRing(), executor=executor)

    def act(action, app="Demo", **more):
        names = " ".join(f'"{name}"' for name in (app, *more.values()))
        return asyncio.run(voice._handle_tool("act", {"lines": [f"{action} {names}"]}))

    return act, executor, comp, target, running


def test_exit_checks_the_process_not_just_the_request_or_cached_status(desktop):
    act, _, _, app, running = desktop
    app.terminate.return_value = False
    refused = act("quit")
    assert not refused["ok"] and refused["running"] and not refused["dispatched"]
    app.terminate.assert_called_once_with()
    app.forceTerminate.assert_not_called()
    app.forceTerminate.side_effect = lambda: running.remove(45) or True
    exited = act("force_quit")
    assert exited["ok"] and not exited["running"]
    app.forceTerminate.assert_called_once_with()


def test_replacement_process_is_not_killed_or_reported_gone(desktop):
    act, _, comp, app, running = desktop
    other = Mock()
    other.processIdentifier.return_value = 46
    comp._running_match.side_effect = [app, other]
    app.terminate.side_effect = lambda: running.remove(45) or True
    result = act("quit")
    assert not result["ok"] and result["running"]
    other.terminate.assert_not_called()
    other.forceTerminate.assert_not_called()


def test_stopped_or_refused_input_never_touches_the_application(desktop, monkeypatch):
    act, executor, comp, app, _ = desktop
    assert not act("force_quit", app="pid:45")["ok"]
    assert not act("quit", item="Exit")["ok"]
    comp._running_match.assert_not_called()
    executor.programs.allowed.return_value = False
    assert not act("quit")["ok"]
    executor.programs.allowed.return_value = True

    @contextmanager
    def held(*_args, **_kw):
        executor.interrupt_pending()
        yield

    monkeypatch.setattr(mac_apps.locks, "held", held)
    assert not act("force_quit")["ok"]
    app.terminate.assert_not_called()
    app.forceTerminate.assert_not_called()


def test_dock_actions_inspect_the_current_menu_and_never_guess(desktop, monkeypatch):
    act, executor, comp, app, _ = desktop
    assert not act("dock_menu")["ok"]
    comp.press.assert_not_called()
    executor.set_mode("drive", drive_consent=True)
    monkeypatch.setattr(mac_apps, "_dock_item", lambda *_args: "icon")
    attrs = {("menu", "AXRole"): "AXMenu", ("icon", "AXChildren"): [],
             ("menu", "AXChildren"): ["option"], ("option", "AXEnabled"): True,
             ("option", "AXTitle"): "Force Quit"}
    comp._attr.side_effect = lambda key, prop: attrs.get((key, prop))

    def press(item, menu=False):
        if menu:
            assert item == "icon"
            attrs["icon", "AXChildren"] = ["menu"]
        return True

    comp.press.side_effect = press
    assert act("dock_menu")["items"] == ["Force Quit"]
    attrs["option", "AXTitle"] = "Show"
    assert not act("dock_select", item="Force Quit")["ok"]
    comp.press.assert_called_once_with("icon", menu=True)
    assert act("dock_select", item="Show")["ok"]
    comp.press.assert_called_with("option")
    app.forceTerminate.assert_not_called()


@pytest.fixture
def restart(desktop, monkeypatch):
    act, executor, comp, old, running = desktop
    old.bundleURL.return_value = None  # E.g. an updater whose executable is outside the installed .app.
    comp._installed_match.return_value = {"bundle_id": "org.Demo", "display_name": "Demo",
                                         "path": "/Applications/Demo.app"}
    old.terminate.side_effect = lambda: running.remove(45) or True
    new = Mock()
    new.processIdentifier.return_value = 70
    new.bundleIdentifier.return_value = "org.Demo"
    new.isFinishedLaunching.return_value = True
    comp._running_matches.side_effect = lambda _: [old, new] if 70 in running else [old]
    launch = Mock(side_effect=lambda *a, **kw: running.add(70))
    monkeypatch.setattr(mac_apps, "_launch", launch)
    return act, executor, comp, old, running, launch, new


def test_restart_cannot_quit_an_app_without_a_matching_launcher(restart):
    act, _, comp, old, _, launch, _ = restart
    comp._installed_match.return_value["bundle_id"] = "org.Other"
    assert not act("restart")["ok"]
    old.terminate.assert_not_called()
    launch.assert_not_called()


def test_declined_or_unfinished_exit_never_becomes_open_or_force(restart, monkeypatch):
    act, _, _, old, _, launch, _ = restart
    monkeypatch.setattr(mac_apps, "EXIT_SECONDS", 0)
    old.terminate.side_effect = [False, True]
    declined = act("restart")
    assert not declined["ok"] and not declined["dispatched"] and "not accepted" in declined["error"]
    delayed = act("restart")
    assert not delayed["ok"] and delayed["dispatched"] and "pending" in delayed["error"]
    assert old.terminate.call_count == 2
    old.forceTerminate.assert_not_called()
    launch.assert_not_called()


def test_restart_stops_before_relaunch_if_interrupted_or_rules_change(restart):
    act, executor, _, old, running, launch, _ = restart

    def interrupt():
        running.remove(45)
        executor.interrupt_pending()
        return True

    old.terminate.side_effect = interrupt
    result = act("restart")
    assert not result["ok"] and "exited" in result["error"] and "interrupted" in result["error"]
    running.add(45)

    def deny():
        running.remove(45)
        executor.programs.allowed.side_effect = lambda program: program.query != "Demo"
        return True

    old.terminate.side_effect = deny
    assert not act("restart")["ok"]
    launch.assert_not_called()


def test_self_restarting_app_is_neither_killed_twice_nor_reopened(restart):
    act, _, _, old, running, launch, new = restart
    old.forceTerminate.side_effect = lambda: running.remove(45) or running.add(70) or True
    result = act("force_restart")
    assert result["ok"] and result["previous_pid"] == 45 and result["pid"] == 70
    launch.assert_not_called()
    old.terminate.assert_not_called()
    old.forceTerminate.assert_called_once_with()
    new.terminate.assert_not_called()
    new.forceTerminate.assert_not_called()


def test_installed_alias_finds_the_original_process_by_bundle_before_restart(restart):
    act, _, comp, old, _, launch, _ = restart
    old.localizedName.return_value = "Localized Demo"
    comp._running_match.side_effect = {"org.Demo": old}.get
    result = act("restart", app="Installed alias")
    assert result["ok"] and result["previous_pid"] == 45 and result["pid"] == 70
    old.terminate.assert_called_once_with()
    launch.assert_called_once_with("/Applications/Demo.app", "org.Demo", background=True)


def test_installed_alias_with_multiple_instances_never_quits_either(restart):
    act, _, _, old, running, launch, new = restart
    running.add(70)
    assert not act("restart", app="Installed alias")["ok"]
    old.terminate.assert_not_called()
    new.terminate.assert_not_called()
    launch.assert_not_called()


def test_instance_appearing_before_cold_launch_is_not_evidence_of_a_restart(restart):
    act, _, comp, old, _, launch, _ = restart
    comp._running_matches.side_effect = [[], [old], [old], [old]]
    result = act("restart", app="Installed alias")
    assert not result["ok"] and "before launch" in result["error"]
    old.terminate.assert_not_called()
    launch.assert_not_called()


def test_already_closed_app_opens_once_and_is_not_reported_as_restarted(restart):
    act, _, comp, old, running, launch, _ = restart
    comp._running_match.side_effect = None
    comp._running_match.return_value = None
    running.remove(45)
    result = act("restart")
    assert result["ok"] and result["previous_pid"] is None and result["pid"] == 70
    assert "already closed" in result["status"]
    old.terminate.assert_not_called()
    launch.assert_called_once_with("/Applications/Demo.app", "org.Demo", background=True)


def test_launch_request_without_finished_new_process_is_not_success(restart, monkeypatch):
    act, _, _, old, _, launch, new = restart
    new.isFinishedLaunching.return_value = False
    monkeypatch.setattr(mac_apps, "START_SECONDS", 0.03)
    result = act("restart")
    assert not result["ok"] and "original process exited" in result["error"]
    assert "did not finish launching" in result["error"]
    old.terminate.assert_called_once_with()
    launch.assert_called_once()
