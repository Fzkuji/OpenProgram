"""Unit tests for macOS helper-process window association, ghost filtering, and owner-PID routing."""
from __future__ import annotations

import asyncio
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from openprogram.programs.applications.live_control import (
    computer_status,
    elements,
    macos_capture,
    window_steps as ws,
)
from openprogram.programs.applications.live_control.commands import parse_line
from openprogram.programs.applications.live_control.elements import WindowTarget
from openprogram.programs.applications.live_control.executor import (
    LiveExecutor,
    _ordinary_windows,
    _select_target_window_row,
)
from openprogram.programs.applications.live_control.frames import Frame
from openprogram.programs.applications.live_control.window_watch import Watch, Watches
from openprogram.programs.tools.computer_use.computer_use.desktop.cross_platform.tree import Node
from openprogram.programs.tools.computer_use.computer_use.desktop.macos import (
    computer as comp_mod,
    frameworks as fw_mod,
    processes,
    screen as screen_mod,
    skylight as sky_mod,
)


def _fake_app(
    pid: int,
    name: str,
    bundle_id: str,
    *,
    policy: int = 0,
    bundle_path: str = "",
    exe_path: str = "",
    terminated: bool = False,
    hidden: bool = False,
    active: bool = False,
    finished: bool = True,
):
    return SimpleNamespace(
        processIdentifier=lambda: pid,
        localizedName=lambda: name,
        bundleIdentifier=lambda: bundle_id,
        activationPolicy=lambda: policy,
        bundleURL=lambda: SimpleNamespace(path=lambda: bundle_path) if bundle_path else None,
        executableURL=lambda: SimpleNamespace(path=lambda: exe_path) if exe_path else None,
        isTerminated=lambda: terminated,
        isHidden=lambda: hidden,
        isActive=lambda: active,
        isFinishedLaunching=lambda: finished,
    )


def _win_row(
    wid: int,
    pid: int,
    *,
    layer: int = 0,
    alpha: float = 1.0,
    x: float = 463.0,
    y: float = 259.0,
    width: float = 700.0,
    height: float = 440.0,
    owner: str = "",
    name: str = "",
    onscreen: bool | None = True,
) -> dict:
    return {
        "kCGWindowNumber": wid,
        "kCGWindowOwnerPID": pid,
        "kCGWindowLayer": layer,
        "kCGWindowAlpha": alpha,
        "kCGWindowOwnerName": owner,
        "kCGWindowName": name,
        "kCGWindowIsOnscreen": onscreen,
        "kCGWindowBounds": {"X": x, "Y": y, "Width": width, "Height": height},
    }


def _steam_fixture():
    steam = _fake_app(
        43812,
        "Steam",
        "com.valvesoftware.steam",
        policy=0,
        bundle_path="/Users/test/Library/Application Support/Steam/Steam.AppBundle/Steam",
        exe_path="/Users/test/Library/Application Support/Steam/Steam.AppBundle/Steam/Contents/MacOS/steam_osx",
    )
    helper = _fake_app(
        46866,
        "Steam Helper",
        "com.valvesoftware.steam.helper",
        policy=1,
        bundle_path="/Users/test/Library/Application Support/Steam/Steam.AppBundle/Steam/Contents/Frameworks/Steam Helper.app",
        exe_path="/Users/test/Library/Application Support/Steam/Steam.AppBundle/Steam/Contents/Frameworks/Steam Helper.app/Contents/MacOS/Steam Helper",
    )
    finder = _fake_app(
        14694,
        "Finder",
        "com.apple.finder",
        policy=0,
        bundle_path="/System/Library/CoreServices/Finder.app",
        exe_path="/System/Library/CoreServices/Finder.app/Contents/MacOS/Finder",
    )
    rows = [
        _win_row(136790, 43812, layer=1, alpha=0.0, x=-15000, y=15981, width=1, height=1, owner="Steam", name=""),
        _win_row(136791, 43812, layer=0, alpha=0.0, x=406, y=244, width=700, height=440, owner="Steam", name="Steam", onscreen=None),
        _win_row(136786, 43812, layer=0, alpha=1.0, x=0, y=0, width=1512, height=37, owner="Steam", name="", onscreen=None),
        _win_row(136795, 46866, layer=0, alpha=1.0, x=463, y=259, width=700, height=440, owner="Steam Helper", name="Sign in to Steam"),
        _win_row(134798, 14694, layer=0, alpha=1.0, x=100, y=38, width=660, height=470, owner="Finder", name="Steam"),
    ]
    return steam, helper, finder, rows


# ---------------------------------------------------------------------------
# 1. Helper-process association
# ---------------------------------------------------------------------------


def test_associated_pids_matches_steam_helper_and_rejects_unrelated_apps():
    steam, helper, finder, _ = _steam_fixture()
    unrelated_child = _fake_app(
        99001,
        "python3",
        "",
        policy=2,
        bundle_path="",
        exe_path="/opt/homebrew/bin/python3",
    )
    standalone_same_prefix = _fake_app(
        99002,
        "Steam Standalone",
        "com.valvesoftware.steam.companion",
        policy=0,
        bundle_path="/Applications/Steam Standalone.app",
        exe_path="/Applications/Steam Standalone.app/Contents/MacOS/Steam Standalone",
    )
    own_app = _fake_app(
        99003,
        "OpenProgram",
        "ai.openprogram.desktop",
        policy=0,
        bundle_path="/Applications/OpenProgram.app",
        exe_path="/Applications/OpenProgram.app/Contents/MacOS/OpenProgram",
    )
    dead_helper = _fake_app(
        99004,
        "Steam Helper Old",
        "com.valvesoftware.steam.helper",
        policy=1,
        terminated=True,
    )
    ppids = {46866: 43812, 99001: 43812, 99002: 1, 14694: 1, 43812: 1, 99003: 1}
    result = processes.associated_pids(
        steam,
        [steam, helper, finder, unrelated_child, standalone_same_prefix, own_app, dead_helper],
        ppid_fn=lambda pid: ppids.get(pid, 0),
    )
    assert result == (43812, 46866)


def test_associated_pids_matches_nested_container_and_descendant_prefix():
    root = _fake_app(
        100,
        "Foo",
        "com.example.foo",
        policy=0,
        bundle_path="/Applications/Foo.app",
    )
    nested_other_bid = _fake_app(
        101,
        "Foo CEF",
        "org.cef.renderer",
        policy=1,
        exe_path="/Applications/Foo.app/Contents/Frameworks/CEF.app/Contents/MacOS/CEF",
    )
    regular_descendant_prefix = _fake_app(
        102,
        "Foo UI",
        "com.example.foo.ui",
        policy=0,
        bundle_path="/Library/FooUI.app",
    )
    sibling_dir = _fake_app(
        103,
        "Foo2 Helper",
        "com.example.foo2.helper",
        policy=1,
        bundle_path="/Applications/Foo.app2/Contents/MacOS/Foo2",
    )
    ppids = {101: 1, 102: 100, 103: 1}
    result = processes.associated_pids(
        root,
        [root, nested_other_bid, regular_descendant_prefix, sibling_dir],
        ppid_fn=lambda pid: ppids.get(pid, 0),
    )
    assert result == (100, 101, 102)


# ---------------------------------------------------------------------------
# 2. Ghost / invisible window filtering
# ---------------------------------------------------------------------------


def test_ghost_window_filtering_and_selection():
    _steam, _helper, _finder, rows = _steam_fixture()
    assert not processes.is_real_window_row(rows[0])  # layer=1, alpha=0, 1x1
    assert not processes.is_real_window_row(rows[1])  # alpha=0, 700x440
    assert not processes.is_real_window_row(rows[2])  # 1512x37 menu strip
    assert processes.is_real_window_row(rows[3])      # 700x440 Steam Helper

    ordinary = _ordinary_windows(rows, 43812, pids=(43812, 46866))
    assert [r["kCGWindowNumber"] for r in ordinary] == [136795]

    selected = _select_target_window_row(rows, 43812, None, pids=(43812, 46866), require_onscreen=True)
    assert selected is not None
    assert selected["kCGWindowNumber"] == 136795
    assert selected["kCGWindowOwnerPID"] == 46866

    # Without helper PID, ghost windows, offscreen strips, and Finder's "Steam" window must NOT match.
    assert _select_target_window_row(rows, 43812, None, require_onscreen=True) is None
    assert _ordinary_windows(rows, 43812) == []

    # Off-screen ordinary windows (e.g. another Space) remain eligible when require_onscreen=False.
    other_space = [_win_row(200001, 46866, layer=0, alpha=1.0, width=700, height=440, onscreen=None)]
    assert [r["kCGWindowNumber"] for r in _ordinary_windows(other_space, 43812, pids=(43812, 46866))] == [200001]


def test_window_counts_and_app_rows_roll_up_helper_without_ghosts(monkeypatch):
    steam, helper, finder, rows = _steam_fixture()
    comp = comp_mod.MacComputer()
    fake_appkit = SimpleNamespace(NSApplicationActivationPolicyRegular=0)
    monkeypatch.setattr(fw_mod, "_frameworks", lambda: (fake_appkit, None, None, None))
    monkeypatch.setattr(comp, "_window_rows", lambda: rows)
    monkeypatch.setattr(processes, "running_applications", lambda _ak: [steam, helper, finder])
    monkeypatch.setattr(processes, "parent_pid", lambda pid: 43812 if pid == 46866 else 1)

    counts = comp._window_counts()
    assert counts == {46866: 1, 14694: 1}

    app_rows = comp._app_rows()
    by_pid = {r["pid"]: r for r in app_rows}
    assert by_pid[43812]["windows"] == 1
    assert by_pid[14694]["windows"] == 1
    assert 46866 not in by_pid  # policy=1 helper is not listed as a duplicate regular app


def test_candidate_windows_filters_launcher_ghost_and_picks_helper_window(monkeypatch):
    steam, helper, _finder, rows = _steam_fixture()
    ghost_ax = SimpleNamespace(label="ghost")
    real_ax = SimpleNamespace(label="real")
    root_launcher = SimpleNamespace(id="root-43812")
    root_helper = SimpleNamespace(id="root-46866")

    def get_pid(el, _out=None):
        return (0, 43812) if el is root_launcher else (0, 46866)

    fake_ax = SimpleNamespace(
        AXUIElementGetPid=get_pid,
        AXUIElementCreateApplication=lambda pid: root_helper if pid == 46866 else root_launcher,
        AXUIElementSetMessagingTimeout=lambda _el, _t: 0,
    )
    fake_cg = SimpleNamespace(
        kCGWindowListOptionOnScreenOnly=1,
        kCGNullWindowID=0,
        CGWindowListCopyWindowInfo=lambda _opt, _wid: rows,
    )
    monkeypatch.setattr(fw_mod, "_frameworks", lambda: (None, fake_ax, fake_cg, None))

    comp = comp_mod.MacComputer()
    monkeypatch.setattr(comp, "associated_pids", lambda app: (43812, 46866))
    monkeypatch.setattr(comp, "_window_rows", lambda: rows)
    monkeypatch.setattr(comp, "_windows", lambda r: [ghost_ax] if r is root_launcher else [real_ax])
    monkeypatch.setattr(comp, "_ax_window_id", lambda w: 136790 if w is ghost_ax else 136795)
    monkeypatch.setattr(
        comp,
        "_attr",
        lambda w, name: (
            "AXStandardWindow" if name == "AXSubrole" and w is real_ax
            else "AXUnknown" if name == "AXSubrole"
            else "Sign in to Steam" if name == "AXTitle" and w is real_ax
            else None
        ),
    )
    monkeypatch.setattr(comp, "_panel_element", lambda _w: False)
    monkeypatch.setattr(
        comp,
        "_frame",
        lambda w: (-15000.0, 15981.0, 1.0, 1.0) if w is ghost_ax else (463.0, 259.0, 700.0, 440.0),
    )

    picked, owner_pid = comp._pick_window_with_owner(root_launcher, None, app=steam)
    assert picked is real_ax
    assert owner_pid == 46866


# ---------------------------------------------------------------------------
# 3. Display selection, element grounding, computer_status, open & routing
# ---------------------------------------------------------------------------


def test_select_display_uses_helper_window_and_ignores_finder_same_title(monkeypatch):
    steam, _helper, _finder, rows = _steam_fixture()
    main_disp = screen_mod.Display(id=1, origin=(0.0, 0.0), size=(1512.0, 982.0), backing=2.0, main=True)
    ext_disp = screen_mod.Display(id=2, origin=(1512.0, 0.0), size=(1920.0, 1080.0), backing=1.0, main=False)
    # Put the real Steam Helper window on display 2, while Finder "Steam" stays on display 1.
    rows[3]["kCGWindowBounds"] = {"X": 1700.0, "Y": 100.0, "Width": 700.0, "Height": 440.0}

    fake_comp = SimpleNamespace(
        resolve_app=lambda _q, launch=False: steam,
        associated_pids=lambda _a: (43812, 46866),
    )
    monkeypatch.setattr(comp_mod, "backend", lambda: fake_comp)
    monkeypatch.setattr(macos_capture, "_window_rows", lambda: rows)

    assert macos_capture._select_display([main_disp, ext_disp], target_app="Steam") is ext_disp


def test_default_active_window_binds_helper_owner_pid(monkeypatch):
    steam, helper, _finder, rows = _steam_fixture()
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setattr(elements.sys, "platform", "darwin")
    fake_comp = SimpleNamespace(
        resolve_app=lambda _q, launch=False: steam,
        associated_pids=lambda _a: (43812, 46866),
    )
    fake_screen = SimpleNamespace(
        _owner=lambda pid: screen_mod.Owner(pid, "com.valvesoftware.steam.helper", "Steam Helper")
        if pid == 46866
        else screen_mod.Owner(pid, "com.valvesoftware.steam", "Steam"),
    )
    fake_cg = SimpleNamespace(
        kCGWindowListOptionOnScreenOnly=1,
        kCGNullWindowID=0,
        CGWindowListCopyWindowInfo=lambda _opt, _wid: rows,
    )
    monkeypatch.setattr(comp_mod, "backend", lambda: fake_comp)
    monkeypatch.setattr(screen_mod, "backend", lambda: fake_screen)
    monkeypatch.setattr(fw_mod, "_frameworks", lambda: (None, None, fake_cg, None))

    wt = elements._default_active_window(None, "Steam")
    assert wt is not None
    assert wt.pid == 46866
    assert wt.window_id == 136795
    assert wt.bounds == (463.0, 259.0, 700.0, 440.0)


def test_computer_status_counts_helper_windows_and_checks_helper_ax(monkeypatch):
    steam, _helper, _finder, _rows = _steam_fixture()
    ex = LiveExecutor(mode="background", refused=frozenset())
    ex.programs = Mock()
    ex.programs.allowed.return_value = True

    checked_pids: list[int] = []
    comp = Mock()
    comp._running_match.return_value = steam
    comp.associated_pids.return_value = (43812, 46866)
    comp._window_counts.return_value = {46866: 1}
    comp._attr.side_effect = lambda root, _attr: "AXApplication" if root == 46866 else None
    fake_ax = SimpleNamespace(
        AXUIElementCreateApplication=lambda pid: (checked_pids.append(pid), pid)[1],
        AXUIElementSetMessagingTimeout=lambda _r, _t: 0,
    )
    monkeypatch.setattr(comp_mod, "backend", lambda: comp)
    monkeypatch.setattr(fw_mod, "_screen_locked", lambda: False)
    monkeypatch.setattr(fw_mod, "_frameworks", lambda: (None, fake_ax, None, None))
    monkeypatch.setattr(ex, "_windows_of", lambda pid: [136795] if pid == 43812 else [])
    monkeypatch.setattr(ex, "_is_protected", lambda *_: False)

    row = computer_status._app(ex, "Steam")
    assert row["running"] is True
    assert row["windows"] == 1
    assert row["current_desktop_window"] is True
    assert row["accessibility_reply"] == "received"
    assert checked_pids == [43812, 46866]


def test_exec_open_and_background_keys_route_to_helper_owner_pid(monkeypatch, tmp_path):
    from openprogram.programs.tools.computer_use.computer_use.routing import locks

    monkeypatch.setattr(locks, "_root", lambda: tmp_path / "locks")
    steam, _helper, _finder, rows = _steam_fixture()
    posted: list[tuple] = []

    fake_cg = SimpleNamespace(
        CGSessionCopyCurrentDictionary=lambda: {},
        kCGWindowListOptionOnScreenOnly=1,
        kCGWindowListOptionAll=0,
        kCGNullWindowID=0,
        CGWindowListCopyWindowInfo=lambda _opt, _wid: rows,
    )
    monkeypatch.setattr(fw_mod, "_frameworks", lambda: (None, None, fake_cg, None))
    monkeypatch.setattr(fw_mod, "_screen_locked", lambda: False)
    monkeypatch.setattr(
        sky_mod,
        "skylight",
        lambda: SimpleNamespace(available=True, next_group=lambda: 1, focus_without_raise=lambda p, w: True),
    )
    fake_screen = SimpleNamespace(
        front=lambda: screen_mod.Owner(14694, "com.apple.finder", "Finder"),
        owner_at=lambda _pt: screen_mod.Owner(46866, "com.valvesoftware.steam.helper", "Steam Helper"),
        _owner=lambda pid, name="": (
            screen_mod.Owner(46866, "com.valvesoftware.steam.helper", "Steam Helper")
            if pid == 46866
            else screen_mod.Owner(pid, "com.valvesoftware.steam", name or "Steam")
        ),
    )
    monkeypatch.setattr(screen_mod, "backend", lambda: fake_screen)

    class FakeComp:
        def app_info(self, _name):
            return {"name": "Steam", "bundle_id": "com.valvesoftware.steam", "installed": True, "running": True, "refused": False}

        def app_key(self, q):
            return "com.valvesoftware.steam.helper" if q == "pid:46866" else "com.valvesoftware.steam"

        def resolve_app(self, _q, launch=False):
            return steam

        def associated_pids(self, _app):
            return (43812, 46866)

        def windows_elsewhere(self, _pid):
            return []

        def window_ids(self, pid):
            return {136795} if pid == 46866 else set()

        def background_blocker(self, _pid, *, window_id=0, needs_keyboard=False):
            return None

        def type_into(self, pid, text, *, window_id=0):
            posted.append(("type_into", pid, window_id, text))

        def press_in(self, pid, chord, *, window_id=0, flags=0):
            posted.append(("press_in", pid, window_id, chord))

        def click_point(self, pid, wid, pt, **kw):
            posted.append(("click_point", pid, wid, pt))

    monkeypatch.setattr(comp_mod, "backend", lambda: FakeComp())
    monkeypatch.setattr(processes, "associated_pids_for_pid", lambda pid: (43812, 46866) if pid == 43812 else (pid,))

    ex = LiveExecutor(mode="background", target_app="Steam", refused=frozenset())
    ex.programs = Mock()
    ex.programs.allowed.return_value = True
    monkeypatch.setattr(ex, "window_now", lambda w: WindowTarget(w.pid, w.window_id) if (w.pid, w.window_id) == (46866, 136795) else None)

    res_open = asyncio.run(ex.execute(parse_line('open "Steam"'), None))
    assert res_open.ok is True
    assert res_open.observed["pid"] == 46866
    assert res_open.observed["current_desktop_window"] is True
    assert ex._key_window == (46866, 136795)

    frame = Frame(jpeg=b"x", width=1512, height=982, ts=1.0, seq=1, scale=1.0, origin=(0.0, 0.0))
    res_type = asyncio.run(ex.execute(parse_line('type "hello"'), frame))
    assert res_type.ok is True
    assert posted[-1] == ("type_into", 46866, 136795, "hello")

    res_key = asyncio.run(ex.execute(parse_line("press return"), frame))
    assert res_key.ok is True
    assert posted[-1] == ("press_in", 46866, 136795, "Return")

    # Click inside the helper's visible window routes to owner PID 46866 and wid 136795.
    res_click = asyncio.run(ex.execute(parse_line("click 600 400"), frame))
    assert res_click.ok is True
    assert posted[-1] == ("click_point", 46866, 136795, (600.0, 400.0))


def test_mac_computer_actions_route_to_helper_owner_pid(monkeypatch):
    steam, _helper, _finder, _rows = _steam_fixture()
    comp = comp_mod.MacComputer()
    monkeypatch.setattr(comp, "resolve_app", lambda _q, launch=False: steam)
    monkeypatch.setattr(comp, "_await_answer", lambda _app, seconds=0: None)
    monkeypatch.setattr(comp, "_follow_window", lambda _state: None)
    monkeypatch.setattr(comp, "_control", lambda *a, **kw: None)
    monkeypatch.setattr(comp, "_cue", lambda *a, **kw: None)
    monkeypatch.setattr(fw_mod, "_screen_locked", lambda: False)

    seen_pids: list[tuple[str, int]] = []
    monkeypatch.setattr(comp, "_do_click", lambda app, pid, state, args: (seen_pids.append(("click", pid)), "clicked")[1])
    monkeypatch.setattr(comp, "_do_type_text", lambda app, pid, state, args: (seen_pids.append(("type_text", pid)), "typed")[1])

    from openprogram.programs.tools.computer_use.computer_use.desktop.macos.frameworks import WindowState

    # State is keyed under the logical launcher PID (43812), while state.pid is the window owner PID (46866).
    comp._states[("s1", 43812)] = WindowState(pid=46866, window_title="Sign in to Steam", window_id=136795)

    comp.act("s1", "click", {"app": "Steam", "x": 100, "y": 100})
    comp.act("s1", "type_text", {"app": "Steam", "text": "abc"})
    assert seen_pids == [("click", 46866), ("type_text", 46866)]


def test_keyboard_needs_foreground_checks_window_owner_pid(monkeypatch):
    steam, _helper, _finder, _rows = _steam_fixture()
    comp = comp_mod.MacComputer()
    monkeypatch.setattr(comp, "_running_match_quiet", lambda _q: steam)
    monkeypatch.setattr(comp, "associated_pids", lambda _a: (43812, 46866))
    monkeypatch.setattr(
        "openprogram.programs.tools.computer_use.computer_use.desktop.macos.keyboard.foreground_delivery_allowed",
        lambda: True,
    )
    checked: list[int] = []
    monkeypatch.setattr(comp, "_keys_reach", lambda pid, _state: (checked.append(pid), True)[1])
    monkeypatch.setattr(comp, "_has_file_panel", lambda pid: False)

    from openprogram.programs.tools.computer_use.computer_use.desktop.macos.frameworks import WindowState

    comp._states[("s1", 43812)] = WindowState(pid=46866, window_title="Sign in to Steam", window_id=136795)
    assert comp.needs_foreground("s1", "Steam", "type_text", {"text": "x"}) is False
    assert checked == [46866]


def test_watch_aliases_match_parent_app_name_while_targeting_helper_pid():
    watches = Watches()
    watch = Watch(
        pid=46866,
        window=136795,
        app="Steam Helper",
        bundle="com.valvesoftware.steam.helper",
        delivered=Frame(jpeg=b"img", width=700, height=440, ts=1.0, seq=1),
        aliases=("Steam", "com.valvesoftware.steam", "pid:43812"),
    )
    watches.add(watch)
    assert watches.select("Steam", 136795) is watch
    assert watches.select("Steam Helper", 136795) is watch
    assert watches.remove("Steam", 136795) is True
    assert not watches


def test_window_steps_discovers_helper_window_and_binds_owner_pid(monkeypatch, tmp_path):
    from openprogram.programs.tools.computer_use.computer_use.routing import locks

    monkeypatch.setattr(locks, "_root", lambda: tmp_path / "locks")
    steam, helper, _finder, rows = _steam_fixture()
    ghost_ax = object()
    real_ax = object()
    root_43812 = object()
    root_46866 = object()
    ex = LiveExecutor(mode="background", refused=frozenset())
    ex.programs = Mock()
    ex.programs.allowed.return_value = True
    steps = ws.WindowSteps(ex)

    comp = Mock()
    comp.resolve_app.side_effect = lambda q, launch=False: helper if q == "pid:46866" else steam
    comp.associated_pids.return_value = (43812, 46866)
    comp._window_rows.return_value = rows
    comp._windows.side_effect = lambda r: [ghost_ax] if r is root_43812 else [real_ax]
    comp._ax_window_id.side_effect = lambda w: 136790 if w is ghost_ax else 136795
    comp._attr.return_value = "Sign in to Steam"
    ex._is_protected = lambda *_: False
    ex._app_lock_key = lambda *_: "com.valvesoftware.steam"

    fake_ax = SimpleNamespace(
        AXUIElementCreateApplication=lambda pid: root_46866 if pid == 46866 else root_43812,
        AXUIElementSetMessagingTimeout=lambda _r, _t: 0,
    )
    monkeypatch.setattr(comp_mod, "backend", lambda: comp)
    monkeypatch.setattr(fw_mod, "_frameworks", lambda: (None, fake_ax, None, None))
    monkeypatch.setattr(fw_mod, "_screen_locked", lambda: False)
    monkeypatch.setattr(ws.locks, "held", lambda *_a, **_kw: nullcontext())
    monkeypatch.setattr(
        "openprogram.programs.applications.live_control.macos_capture.hidden_from_capture",
        lambda *_a, **_kw: False,
    )

    result = steps._operate({"app": "Steam", "op": "watch"}, None, lambda: None)
    assert result["ok"] is True
    assert result["window"] == 136795
    watch = result["_watch"]
    assert watch.pid == 46866
    assert watch.window == 136795
    assert watch.matches_app("Steam")
    assert watch.matches_app("pid:43812")


def test_window_steps_read_then_press_ref_on_helper_window(monkeypatch, tmp_path):
    import time

    from openprogram.programs.tools.computer_use.computer_use.routing import locks

    monkeypatch.setattr(locks, "_root", lambda: tmp_path / "locks")
    steam, helper, _finder, rows = _steam_fixture()
    ghost_ax, real_ax, btn_ax = object(), object(), object()
    root_43812, root_46866 = object(), object()
    ex = LiveExecutor(mode="background", refused=frozenset())
    ex.programs = Mock()
    ex.programs.allowed.return_value = True
    steps = ws.WindowSteps(ex)

    button = Node("AXButton", 0, label="Sign in", actions=["AXPress"])
    comp = Mock()
    comp.resolve_app.side_effect = lambda q, launch=False: helper if q == "pid:46866" else steam
    comp.associated_pids.return_value = (43812, 46866)
    comp._window_rows.return_value = rows
    comp._windows.side_effect = lambda r: [ghost_ax] if r is root_43812 else [real_ax]
    comp._ax_window_id.side_effect = lambda w: 136790 if w is ghost_ax else 136795
    comp._attr.side_effect = lambda el, attr: real_ax if attr == "AXWindow" else "Sign in to Steam"
    comp._walk.side_effect = lambda _roots, nodes, handles, _budget: (nodes.append(button), handles.append(btn_ax), True)[2]
    comp.inspect_element.return_value = (button, None)
    comp._perform.return_value = 0
    ex._is_protected = lambda *_: False
    ex._app_lock_key = lambda *_: "com.valvesoftware.steam"

    fake_ax = SimpleNamespace(
        AXUIElementCreateApplication=lambda pid: root_46866 if pid == 46866 else root_43812,
        AXUIElementSetMessagingTimeout=lambda _r, _t: 0,
    )
    monkeypatch.setattr(comp_mod, "backend", lambda: comp)
    monkeypatch.setattr(fw_mod, "_frameworks", lambda: (None, fake_ax, None, None))
    monkeypatch.setattr(fw_mod, "_screen_locked", lambda: False)
    monkeypatch.setattr(ws.locks, "held", lambda *_a, **_kw: nullcontext())

    read_res = steps._operate({"app": "Steam", "op": "read"}, None, lambda: None)
    assert read_res["ok"] is True
    assert read_res["window"] == 136795
    ref, target = next(iter(read_res["_refs"].items()))
    assert target.pid == 46866 and target.window == 136795

    press_res = steps._operate({"app": "Steam", "op": "press", "ref": ref}, target, lambda: None)
    assert press_res["ok"] is True
    assert press_res["window"] == 136795
    comp._perform.assert_called_once_with(btn_ax, "AXPress")

    # An unrelated PID must still be rejected as application changed.
    foreign = ws.Target(99999, 136795, btn_ax, button, time.monotonic() + 30)
    with pytest.raises(ValueError, match="application changed"):
        steps._operate({"app": "Steam", "op": "press", "ref": ref}, foreign, lambda: None)


def test_exec_background_cold_target_app_keys_rechecks_helper_protection(monkeypatch, tmp_path):
    from openprogram.programs.tools.computer_use.computer_use.routing import locks

    monkeypatch.setattr(locks, "_root", lambda: tmp_path / "locks")
    steam, _helper, _finder, rows = _steam_fixture()
    posted: list[tuple] = []

    fake_cg = SimpleNamespace(
        CGSessionCopyCurrentDictionary=lambda: {},
        kCGWindowListOptionOnScreenOnly=1,
        kCGWindowListOptionAll=0,
        kCGNullWindowID=0,
        CGWindowListCopyWindowInfo=lambda _opt, _wid: rows,
    )
    monkeypatch.setattr(fw_mod, "_frameworks", lambda: (None, None, fake_cg, None))
    monkeypatch.setattr(fw_mod, "_screen_locked", lambda: False)
    fake_screen = SimpleNamespace(
        front=lambda: screen_mod.Owner(14694, "com.apple.finder", "Finder"),
        _owner=lambda pid, name="": (
            screen_mod.Owner(46866, "com.valvesoftware.steam.helper", "Steam Helper")
            if pid == 46866
            else screen_mod.Owner(pid, "com.valvesoftware.steam", name or "Steam")
        ),
    )
    monkeypatch.setattr(screen_mod, "backend", lambda: fake_screen)

    class FakeComp:
        def app_key(self, q):
            return "com.valvesoftware.steam.helper" if q == "pid:46866" else "com.valvesoftware.steam"

        def resolve_app(self, _q, launch=False):
            return steam

        def associated_pids(self, _app):
            return (43812, 46866)

        def window_ids(self, pid):
            return {136795} if pid == 46866 else set()

        def background_blocker(self, _pid, *, window_id=0, needs_keyboard=False):
            return None

        def type_into(self, pid, text, *, window_id=0):
            posted.append((pid, window_id, text))

    monkeypatch.setattr(comp_mod, "backend", lambda: FakeComp())
    monkeypatch.setattr(processes, "associated_pids_for_pid", lambda pid: (43812, 46866) if pid == 43812 else (pid,))

    ex = LiveExecutor(mode="background", target_app="Steam", refused=frozenset({"com.valvesoftware.steam.helper"}))
    ex.programs = Mock()
    ex.programs.allowed.return_value = True
    frame = Frame(jpeg=b"x", width=1512, height=982, ts=1.0, seq=1, scale=1.0, origin=(0.0, 0.0))
    res = asyncio.run(ex.execute(parse_line('type "secret"'), frame))
    assert res.ok is False and "protected" in (res.error or "")
    assert posted == []

