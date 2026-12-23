"""The chat preview learns which native app window the Agent operates."""
import json

import pytest

import openprogram.host.resources.native_window as nw


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    nw._latest.clear()
    nw.forward_to_parent(None)
    sent = []
    from openprogram.interfaces.server import server as _s
    monkeypatch.setattr(_s, "_broadcast", lambda payload: sent.append(json.loads(payload)), raising=False)
    monkeypatch.setattr(nw, "_owner", lambda: ("conv", "exec-1"))
    yield sent
    nw._latest.clear()
    nw.forward_to_parent(None)


def _step(tmp_path, window_id=7, frame=b"\x89PNG one"):
    shot = tmp_path / f"shot-{window_id}.png"
    shot.write_bytes(frame)
    return {
        "status": "applied",
        "window": {"window_id": window_id, "pid": 42, "app_name": "WeChat", "launch_time": "t"},
        "step": {"observation": {"screenshot_artifact": str(shot)}},
    }


def test_a_step_on_a_window_announces_it_with_its_frame(tmp_path, _clean):
    nw.note_operated_window(_step(tmp_path))

    assert _clean == [{"type": "native.window", "data": {
        "session_id": "conv", "execution_id": "exec-1", "window_id": 7, "pid": 42,
        "app_name": "WeChat", "sequence": 1, "at": _clean[0]["data"]["at"], "has_frame": True,
        "frame_id": nw.latest_window("conv")["frame_id"],
    }}]
    assert nw.latest_window("conv")["frame"] == b"\x89PNG one"


def test_a_step_without_a_capture_keeps_the_frame_of_the_same_window(tmp_path, _clean):
    nw.note_operated_window(_step(tmp_path))
    nw.note_operated_window({"window": {"window_id": 7, "pid": 42, "app_name": "WeChat"}})
    assert nw.latest_window("conv")["frame"] == b"\x89PNG one"
    assert nw.latest_window("conv")["sequence"] == 2

    nw.note_operated_window({"window": {"window_id": 9, "pid": 42, "app_name": "WeChat"}})
    assert nw.latest_window("conv")["frame"] is None, "another window's frame is never shown"


@pytest.mark.parametrize("output", [
    None, "text", {"window": None}, {"window": {"window_id": "7", "pid": 42, "app_name": "x"}},
    {"window": {"window_id": 7, "pid": 42}},
    # device and type are the address a computer-use call writes, never a window.
    {"device": "lab", "type": "screen"}, {"type": {"window_id": 7, "pid": 42, "app_name": "x"}},
])
def test_results_that_name_no_window_are_ignored(output, _clean):
    nw.note_operated_window(output)
    assert _clean == []
    assert nw.latest_window("conv") is None


def test_a_subprocess_hands_the_window_to_its_parent(tmp_path, _clean):
    forwarded = []
    nw.forward_to_parent(forwarded.append)

    nw.note_operated_window(_step(tmp_path))

    assert _clean == [] and nw.latest_window("conv") is None
    assert forwarded[0]["frame"] == b"\x89PNG one"
    # The parent names the conversation, whatever the child believed.
    nw.record_operated_window(forwarded[0], session_id="parent-conv", execution_id="exec-p")
    entry = nw.latest_window("parent-conv")
    assert (entry["window_id"], entry["execution_id"], entry["frame"]) == (7, "exec-p", b"\x89PNG one")


def test_the_frame_route_serves_only_the_current_window_of_an_allowed_session(tmp_path, _clean, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from openprogram.interfaces.server.routes.execution import processes

    monkeypatch.setattr(processes, "_actor_and_session", lambda request: ({}, "conv"))
    monkeypatch.setattr(processes, "_authorize", lambda request, sid, record=None, stop=False: (
        None if sid == "conv" else (_ for _ in ()).throw(KeyError(sid))))
    nw.note_operated_window(_step(tmp_path))
    app = FastAPI()
    processes.register(app)
    with TestClient(app) as client:
        state = client.get("/api/session/conv/native-window")
        version = state.json()["window"]["frame_id"]
        frame = client.get(f"/api/session/conv/native-window/frame?window_id=7&v={version}")
        assert client.get("/api/session/conv/native-window/frame?window_id=7&v=2").status_code == 404
        stale = client.get(f"/api/session/conv/native-window/frame?window_id=9&v={version}")
        other = client.get(f"/api/session/other/native-window/frame?window_id=7&v={version}")
    assert frame.status_code == 200 and frame.content == b"\x89PNG one"
    assert frame.headers["content-type"] == "image/png"
    assert stale.status_code == 404
    assert other.status_code == 404
    assert state.json()["window"]["app_name"] == "WeChat"
    assert "frame" not in state.json()["window"]


def test_a_step_point_is_announced_for_the_agent_cursor(_clean):
    nw.note_action_point("Calculator", (412.5, 300.0), "click")
    nw.note_action_point("Calculator", (420.0, 310.0), "click")

    frames = [frame for frame in _clean if frame["type"] == "native.action"]
    assert [(f["data"]["x"], f["data"]["y"], f["data"]["app_name"]) for f in frames] == [
        (412.5, 300.0, "Calculator"), (420.0, 310.0, "Calculator")]
    assert all(f["data"]["session_id"] == "conv" for f in frames)
    assert frames[1]["data"]["sequence"] > frames[0]["data"]["sequence"]


def test_a_subprocess_hands_its_step_point_to_the_worker(_clean):
    forwarded = []
    nw.forward_to_parent(forwarded.append)
    nw.note_action_point("Notes", (1.0, 2.0), "hover")
    assert _clean == []
    assert forwarded[0]["kind"] == "action" and (forwarded[0]["x"], forwarded[0]["y"]) == (1.0, 2.0)

    nw.record_action_point(forwarded[0], session_id="parent-conv")
    assert _clean[0]["type"] == "native.action" and _clean[0]["data"]["session_id"] == "parent-conv"


def test_a_controlled_window_place_is_announced_for_the_control_overlay(_clean):
    place = {"window_id": 7, "app_name": "Calculator", "active": True, "frame": [100, 200, 400, 300],
             "buttons": [8, 6, 52, 14], "occluders": [[1, 2, 3, 4], ["bad"]]}
    nw.note_control(place, owner=("conv", "run"))
    nw.note_control({**place, "active": False, "frame": None}, owner=("conv", "run"))
    frames = [frame["data"] for frame in _clean if frame["type"] == "native.control"]
    assert frames[0]["session_id"] == "conv" and frames[0]["active"] is True
    assert frames[0]["frame"] == [100.0, 200.0, 400.0, 300.0] and frames[0]["occluders"] == [[1.0, 2.0, 3.0, 4.0]]
    assert frames[1]["active"] is False and frames[1]["frame"] is None


def test_a_subprocess_hands_its_controlled_window_to_the_worker(_clean):
    forwarded = []
    nw.forward_to_parent(forwarded.append)
    nw.note_control({"window_id": 7, "active": True, "frame": [0, 0, 10, 10]}, owner=("child", None))
    assert _clean == [] and forwarded[0]["kind"] == "control"
    nw.record_control(forwarded[0], session_id="parent-conv")
    assert _clean[0]["type"] == "native.control" and _clean[0]["data"]["session_id"] == "parent-conv"


def test_a_used_application_is_announced_with_a_rising_sequence(_clean):
    nw._application_sequences.clear()
    nw.note_used_application("notes", "inst-1", "Notes")
    nw.note_used_application("notes", "inst-2", "Notes")
    frames = [frame["data"] for frame in _clean if frame["type"] == "application.used"]
    assert frames[0] == {"session_id": "conv", "execution_id": "exec-1", "application_id": "notes",
                         "instance_id": "inst-1", "title": "Notes", "sequence": 1, "at": frames[0]["at"]}
    assert frames[1]["instance_id"] == "inst-2" and frames[1]["sequence"] == 2
    nw.note_used_application("notes", "", "Notes")
    assert len([f for f in _clean if f["type"] == "application.used"]) == 2, "no instance, nothing to follow"


def test_a_subprocess_hands_its_used_application_to_the_worker(_clean):
    forwarded = []
    nw.forward_to_parent(forwarded.append)
    nw.note_used_application("notes", "inst-1", "Notes")
    assert _clean == [] and forwarded[0]["kind"] == "application"
    nw.record_used_application(forwarded[0], session_id="parent-conv", execution_id="exec-p")
    data = _clean[0]["data"]
    assert _clean[0]["type"] == "application.used"
    assert (data["session_id"], data["execution_id"], data["instance_id"]) == ("parent-conv", "exec-p", "inst-1")


def test_an_announcement_that_fails_never_fails_the_step(_clean):
    def broken(_observed):
        raise RuntimeError("pipe closed")
    nw.forward_to_parent(broken)
    nw.note_used_application("notes", "inst-1", "Notes")


def test_the_application_provider_announces_the_instance_it_used(monkeypatch, _clean):
    from openprogram.programs._authoring import application_client
    from openprogram.programs._host.framework import authority
    from openprogram.programs._host.ui.resource_provider import application_provider
    import openprogram.host.processes as processes

    used = []
    monkeypatch.setattr(nw, "note_used_application", lambda *args: used.append(args))
    monkeypatch.setattr(authority, "require_owner", lambda: None)
    monkeypatch.setattr(processes, "current_owner", lambda: ("conv", "exec-1", None))
    monkeypatch.setattr(application_client, "request",
                        lambda path, method="GET", body=None: {"instance_id": "inst-9", "path": path})
    provider = application_provider({"id": "notes", "title": "Notes", "digest": "d", "operations": {},
                                     "capabilities": []})
    provider.invoke("open", {})
    provider.invoke("observe", {"instance_id": "inst-3", "digest": "d"})
    provider.invoke("status", {"instance_id": "inst-3", "digest": "d", "run_id": "r"})
    assert used == [("notes", "inst-9", "Notes"), ("notes", "inst-3", "Notes")]

    def broken(*_args):
        raise RuntimeError("no App")
    monkeypatch.setattr(nw, "note_used_application", broken)
    assert provider.invoke("observe", {"instance_id": "inst-3", "digest": "d"})["instance_id"] == "inst-9"


def test_computer_use_window_provider_announces_window_in_process_subprocess_and_code_mode(monkeypatch, _clean):
    from types import SimpleNamespace
    from openprogram.host import machines
    from openprogram.programs.tools.computer_use.computer_use.contract import Call
    from openprogram.programs.tools.computer_use.computer_use.desktop.cross_platform.base import Observation
    from openprogram.programs.tools.computer_use.computer_use.providers.window import provider as window_provider
    from openprogram.programs.tools.computer_use.computer_use.code_mode.sandbox.broker import (
        GuiBroker, SubprocessGuiSteps,
    )

    png_one = b"\x89PNG\r\n\x1a\none"
    png_two = b"\x89PNG\r\n\x1a\ntwo"

    class FakeComputer:
        def __init__(self):
            self._states = {}
            self.current_image = png_one

        def app_key(self, app):
            return "com.apple.calculator"

        def app_name(self, app):
            return "Calculator"

        def get_state(self, session, query, *, window=None, window_id=None, full=False,
                      as_diff=True, include="all", claim=None):
            img = None if include == "tree" else self.current_image
            obs = Observation(
                text='App: Calculator\nWindow: "Scientific", window_id 404',
                image=img,
                app="Calculator",
            )
            obs.window_id = 404
            obs.pid = 88
            obs.window_title = "Scientific"
            self._states[(session, 88)] = SimpleNamespace(
                pid=88, window_id=404, window_title="Scientific",
            )
            return obs

        def act(self, session, action, args):
            self.current_image = png_two
            return f"ran {action}"

        def settle(self, session, query):
            return 0.0

    fake = FakeComputer()
    provider = window_provider.AppProvider(machines.local_machine({}), "conv", system="Darwin")
    monkeypatch.setattr(provider, "_computer", lambda: fake)
    monkeypatch.setattr(provider, "_kept", lambda app: __import__("contextlib").nullcontext())

    # 1. In-process get_state + act
    call = Call(conversation="conv", agent="conv", images=True)
    provider.get_state({"app": "Calculator"}, {}, call)
    frames = [f for f in _clean if f["type"] == "native.window"]
    assert len(frames) == 1
    assert frames[0]["data"]["window_id"] == 404
    assert frames[0]["data"]["app_name"] == "Calculator"
    assert frames[0]["data"]["window_title"] == "Scientific"
    assert frames[0]["data"]["has_frame"] is True
    assert nw.latest_window("conv")["frame"] == png_one

    provider.act({"app": "Calculator"}, [("click", {"element": 1})], call)
    frames = [f for f in _clean if f["type"] == "native.window"]
    assert len(frames) == 2
    assert nw.latest_window("conv")["frame"] == png_two

    # 2. code_mode via GuiBroker (even when owner context has no ambient session, call.conversation resolves it)
    monkeypatch.setattr(nw, "_owner", lambda: (None, "exec-code"))
    broker = GuiBroker(
        effects=SubprocessGuiSteps(),
        execution_id="exec-code",
        attempt_id="att-1",
        generation=1,
        invocation_id="inv-1",
    )
    try:
        code_call = Call(conversation="conv-code", agent="conv-code", images=False)
        handle = broker.register(
            target="window",
            methods={"get_state": lambda args, _obs, _ctx: provider.get_state({"app": "Calculator"}, args, code_call)},
            validate=lambda *_a: None,
            reads=lambda *_a: True,
        )
        fut = broker.submit(
            {"resource": handle, "method": "get_state", "arguments": {"include": "tree"}, "observation": None},
            deadline=__import__("time").monotonic() + 5.0,
        )
        fut.result(timeout=5.0)
    finally:
        broker.revoke()
    assert nw.latest_window("conv-code")["window_id"] == 404

    # 3. Agentic subprocess forwarding via forward_to_parent -> record_operated_window
    forwarded = []
    nw.forward_to_parent(forwarded.append)
    sub_call = Call(conversation="child-conv", agent="child-conv", images=True)
    provider.get_state({"app": "Calculator"}, {}, sub_call)
    assert len(forwarded) == 1 and forwarded[0]["window_id"] == 404 and forwarded[0]["frame"] == png_two
    nw.record_operated_window(forwarded[0], session_id="parent-conv", execution_id="exec-sub")
    assert nw.latest_window("parent-conv")["frame"] == png_two


def test_subprocess_teardown_ends_unclosed_native_control(monkeypatch, _clean, tmp_path):
    import queue as qmod
    from types import SimpleNamespace
    from openprogram.runtime.conversation import process_runner

    class FakeProc:
        pid = 98765
        exitcode = -9

        def start(self):
            return None

        def is_alive(self):
            return False

        def join(self, timeout=None):
            return None

    fake_proc = FakeProc()
    queues = []

    class FakeQueue:
        def __init__(self):
            self._items = qmod.Queue()
            if not queues:
                self._items.put({
                    "__op_native_window__": True,
                    "data": {"kind": "control", "window_id": 55, "app_name": "Calculator",
                             "active": True, "frame": [10, 20, 300, 200]},
                })
            queues.append(self)

        def get(self, timeout=None):
            return self._items.get(timeout=timeout)

        def put(self, item, block=True):
            self._items.put(item, block=block)

    fake_ctx = SimpleNamespace(
        Queue=FakeQueue,
        Process=lambda **kwargs: fake_proc,
    )
    monkeypatch.setattr(process_runner.mp, "get_context", lambda mode: fake_ctx)
    monkeypatch.setattr(process_runner, "_close_records_left_open", lambda *_a, **_k: None)

    out = process_runner.run_agent_method_in_subprocess(
        tool_name="demo_tool",
        kwargs={},
        session_id="conv-kill",
        anchor_msg_id="msg-1",
        on_event=None,
        execution_id="exec-kill",
    )
    assert out.get("killed") is True
    controls = [f["data"] for f in _clean if f["type"] == "native.control"]
    assert len(controls) == 2
    assert controls[0]["session_id"] == "conv-kill" and controls[0]["window_id"] == 55 and controls[0]["active"] is True
    assert controls[1]["session_id"] == "conv-kill" and controls[1]["window_id"] == 55 and controls[1]["active"] is False


@pytest.mark.parametrize("change", [{"pid": 99}, {"app_name": "Terminal"}, {"launch_time": "new"}])
def test_reused_window_id_does_not_inherit_picture_or_title(tmp_path, change):
    step = _step(tmp_path)
    step["window"]["window_title"] = "Previous"
    nw.note_operated_window(step)
    nw.note_operated_window({"window": {"window_id": 7, "pid": 42, "app_name": "WeChat", **change}})
    current = nw.latest_window("conv")
    assert current["frame"] is None
    assert not current.get("window_title")


@pytest.fixture
def window_reader(monkeypatch):
    """Real window provider, cache and search, with only synthetic desktop data."""
    from contextlib import nullcontext
    from importlib import import_module
    from threading import RLock
    from types import SimpleNamespace
    from openprogram.programs.tools.computer_use.computer_use.contract import Call
    from openprogram.programs.tools.computer_use.computer_use.desktop.cross_platform.tree import Node
    from openprogram.programs.tools.computer_use.computer_use.providers.window.provider import AppProvider

    def reader(platform="macos", reader_type=None):
        backend = import_module(f"openprogram.programs.tools.computer_use.computer_use.desktop.{platform}.state")
        computer = (reader_type or backend.WindowReading)()
        computer._lock = RLock()
        app = SimpleNamespace(pid=11, processIdentifier=lambda: 11, name="zoom.us", localizedName=lambda: "zoom.us",
                              state_key=(11,))
        computer.resolve_app = lambda query, launch: app
        computer.app_key = lambda app: app
        computer._capture = lambda *_a, **_kw: pytest.fail("no real capture")
        computer._states = {
            ("agent", 11): backend.WindowState(pid=11, window_id=101, window_title="Meeting",
                                               nodes=[Node("button", 0, label="Search Meeting", index=1)]),
            ("agent", 22): backend.WindowState(pid=22, window_id=202, window_title="Shell"),
            ("another", 33): backend.WindowState(pid=33, window_id=303, window_title="Another"),
        }
        machine = SimpleNamespace(id="local", instance=lambda conversation: conversation)
        provider = AppProvider(machine, "conv", system=platform)
        monkeypatch.setattr(provider, "_computer", lambda: computer)
        monkeypatch.setattr(provider, "_kept", lambda app: nullcontext())
        return computer, provider, Call(conversation="conv", agent="agent")
    return reader


@pytest.mark.parametrize("platform", ["macos", "windows", "linux"])
@pytest.mark.parametrize("search", ["Meeting", "absent"])
def test_window_identity_find_refers_to_the_observed_window_even_if_the_cache_changes(window_reader, _clean, platform, search):
    computer, provider, call = window_reader(platform)
    nw.note_operated_window({"window": {"pid": 11, "window_id": 101, "app_name": "zoom.us"}, "frame": b"Meeting"})
    find = computer.find

    def interleaved(*args):
        result = find(*args)
        # The same app acquires a different active window before the provider publishes.
        state = computer._states[("agent", 11)]
        state.window_id, state.window_title = 102, "Preferences"
        return result

    computer.find = interleaved
    result = provider.act({"app": "zoom.us"}, [("find", {"text": search})], call)
    assert ("Search Meeting" in result.text) == (search == "Meeting")
    assert len(_clean) == 2
    event = _clean[-1]["data"]
    assert (event["app_name"], event["pid"], event["window_id"], event["window_title"]) == (
        "zoom.us", 11, 101, "Meeting")
    assert event["has_frame"] and nw.latest_window("conv")["frame"] == b"Meeting"


@pytest.mark.parametrize("missing", ["window_id", "pid", "app", "unverified"])
def test_window_identity_never_fills_missing_fields_from_another_cached_window(window_reader, _clean, missing):
    from openprogram.programs.tools.computer_use.computer_use.desktop.cross_platform.base import Observation

    computer, provider, call = window_reader()
    nw.record_operated_window({"pid": 22, "window_id": 202, "app_name": "Terminal", "frame": b"Shell"},
                              session_id="conv")
    if missing == "unverified":
        computer.find = lambda *_: "report without identity"
        provider.act({"app": "zoom.us"}, [("find", {"text": "Meeting"})], call)
    else:
        result = Observation("read", b"unverified", "zoom.us", window_id=101, pid=11)
        setattr(result, missing, "" if missing == "app" else 0)
        computer.get_state = lambda *a, **kw: result
        provider.get_state({"app": "zoom.us"}, {}, call)
    assert len(_clean) == 1
    assert nw.latest_window("conv")["frame"] == b"Shell"


def test_window_identity_zoom_keeps_the_matching_whole_picture(window_reader, monkeypatch, _clean):
    from openprogram.programs.tools.computer_use.computer_use.desktop.macos import state

    computer, provider, call = window_reader()
    held = computer._states[("agent", 11)]
    held.size, held.scale, held.has_screenshot = (100, 100), 1, True
    monkeypatch.setattr(state, "_unlocked", lambda: None)
    computer._capture = lambda *_a, **_kw: (b"detail", 1)
    nw.note_operated_window({"window": {"pid": 11, "window_id": 101, "app_name": "zoom.us"}, "frame": b"whole"})
    result = provider.act({"app": "zoom.us"}, [("zoom", {"x": 0, "y": 0, "width": 12, "height": 12})], call)
    assert "Zoomed region" in result.text
    assert len(_clean) == 2 and _clean[-1]["data"]["window_id"] == 101
    assert nw.latest_window("conv")["frame"] == b"whole"


def test_window_identity_ambiguous_macos_geometry_does_not_choose_a_window():
    from openprogram.programs.tools.computer_use.computer_use.desktop.macos.app_windows import AppWindows

    windows = AppWindows()
    windows._ax_window_id = lambda _: 0
    bounds = {"X": 10, "Y": 20, "Width": 100, "Height": 90}
    row = {"kCGWindowOwnerPID": 11, "kCGWindowLayer": 0, "kCGWindowBounds": bounds, "kCGWindowNumber": 101}
    rows = [row, {**row, "kCGWindowOwnerPID": 22, "kCGWindowNumber": 202}]
    windows._window_rows = lambda: rows
    frame = (10, 20, 100, 90)
    assert windows._window_id(None, 11, frame) == 101
    rows.insert(0, {**row, "kCGWindowNumber": 0})
    assert windows._window_id(None, 11, frame) == 0
    rows.pop(0)
    rows.append({**row, "kCGWindowNumber": 102})
    assert windows._window_id(None, 11, frame) == 0
    windows._ax_window_id = lambda _: 102
    assert windows._window_id(None, 11, frame) == 102


def test_window_identity_macos_capture_requires_exact_pid_and_window_or_unique_geometry(monkeypatch):
    from types import SimpleNamespace as NS
    from openprogram.programs.tools.computer_use.computer_use.desktop.macos import state

    def window(pid, wid):
        return NS(owningApplication=lambda: NS(processID=lambda: pid), windowID=lambda: wid, windowLayer=lambda: 0,
                  frame=lambda: NS(origin=NS(x=10, y=20), size=NS(width=100, height=90)))

    # Fail before invoking any capture API. Reaching the filter tells which synthetic target was selected.
    class Selected(Exception):
        pass

    def selected(target):
        raise Selected(target.windowID())

    config = NS(setWidth_=lambda _: None, setHeight_=lambda _: None, setShowsCursor_=lambda _: None)
    sc = NS(SCStreamConfiguration=NS(alloc=lambda: NS(init=lambda: config)),
            SCContentFilter=NS(alloc=lambda: NS(initWithDesktopIndependentWindow_=selected)))
    rows = [window(22, 101), window(11, 102)]
    monkeypatch.setattr(state.frameworks, "_frameworks", lambda: (None, None, None, sc))
    monkeypatch.setattr(state, "_await", lambda _cb: NS(windows=lambda: rows))
    reader = state.WindowReading()
    reader._backing_scale = lambda _frame: 1
    frame = (10, 20, 100, 90)
    assert reader._capture(11, frame, 101) == (None, 1.0)
    with pytest.raises(Selected, match="102"):
        reader.capture_window(11, frame)
    rows.append(window(11, 101))
    assert reader.capture_window(11, frame) == (None, 1.0)
    with pytest.raises(Selected, match="101"):
        reader._capture(11, frame, 101)


@pytest.mark.parametrize("current", [0, 102, 101])
def test_window_identity_macos_explicit_selection_survives_the_frame_read(window_reader, monkeypatch, _clean, current):
    from types import SimpleNamespace as NS
    from openprogram.programs.tools.computer_use.computer_use.desktop.macos import state
    from openprogram.programs.tools.computer_use.computer_use.desktop.macos.app_windows import AppWindows

    class Reader(state.WindowReading, AppWindows):
        pass

    computer, provider, call = window_reader(reader_type=Reader)
    app = computer.resolve_app("zoom.us", False)
    app.bundleIdentifier, app.isActive, app.isHidden = lambda: "zoom", lambda: True, lambda: False
    ax = NS(AXUIElementCreateApplication=lambda pid: None, AXUIElementSetMessagingTimeout=lambda *_: None)
    monkeypatch.setattr(state.frameworks, "_frameworks", lambda: (None, ax, None, None))
    monkeypatch.setattr(state, "_unlocked", lambda: None)
    computer._await_answer = lambda _: None
    computer._windows = lambda _: ["Meeting"]
    computer._attr = lambda _, key: "Meeting" if key == "AXTitle" else None
    computer._file_panel = lambda *_: False
    computer._read_tree = lambda *_: ([], [], True)
    computer._read_text = computer._read_shapes = lambda *_: []
    # Selection saw 101. While reading the frame, it may disappear or be replaced.
    seen, controlled, captured = [], [], []

    def frame(window):
        seen.append(window)
        return 10, 20, 100, 90

    def capture(pid, frame, wid):
        captured.append(wid)
        return (b"meeting" if wid == 101 else b"other"), 1

    computer._ax_window_id = lambda _: current if seen else 101
    computer._frame = frame
    computer._window_rows = lambda: [{"kCGWindowOwnerPID": 11, "kCGWindowLayer": 0, "kCGWindowNumber": 102,
                                      "kCGWindowBounds": {"X": 10, "Y": 20, "Width": 100, "Height": 90}}]
    computer._control = lambda *args: controlled.append(args[-1])
    computer._capture = capture
    previous = computer._states[("agent", 11)]
    result = provider.get_state({"app": "zoom.us", "window_id": "101"}, {"include": "screenshot"}, call)
    assert seen == ["Meeting"]
    if current != 101:
        assert result.is_error and "101" in result.text
        assert result.json_data == {"action_dispatched": False}
        assert not result.images and not controlled and not captured
        assert computer._states[("agent", 11)] is previous
        assert not _clean and nw.latest_window("conv") is None
    else:
        assert not result.is_error and result.images == [b"meeting"]
        assert controlled == captured == [101]
        assert _clean[-1]["data"]["window_id"] == 101
        assert nw.latest_window("conv")["frame"] == b"meeting"


@pytest.mark.parametrize("selector", [{"window_id": 101}, {"window": "Meeting"}, {"window": 0}, {}])
def test_window_identity_busy_app_front_window_is_only_for_unscoped_reads(window_reader, _clean, selector):
    from openprogram.programs.tools.computer_use.computer_use.desktop.cross_platform.base import NotAnswering, Observation

    computer, provider, call = window_reader()
    requested = []

    def busy(*args, **kwargs):
        raise NotAnswering("zoom.us", 10)

    def front(*args):
        requested.append(True)
        return Observation("front", b"other", "zoom.us", window_id=102, pid=11)

    computer.get_state, computer.busy_screenshot = busy, front
    result = provider.get_state({"app": "zoom.us", **selector}, {"include": "screenshot"}, call)
    if selector:
        assert result.is_error and not result.images and not requested and not _clean
    else:
        assert not result.is_error and result.images == [b"other"] and requested == [True]
        assert _clean[-1]["data"]["window_id"] == 102


@pytest.mark.parametrize(("before", "after"), [("old", "new"), ("", "new"), ("old", ""), ("", "")])
def test_new_execution_cannot_inherit_the_previous_windows_picture(_clean, before, after):
    window = {"window_id": 7, "pid": 1, "app_name": "Notes"}
    nw.record_operated_window({**window, "window_title": "old task", "frame": b"old"},
                              session_id="conv", execution_id=before)
    nw.record_operated_window(window, session_id="conv", execution_id=after)
    entry = nw.latest_window("conv")
    assert entry["frame"] is None
    assert "frame_id" not in nw.public_window(entry)
    assert "window_title" not in nw.public_window(entry)


def test_frame_identity_survives_no_capture_and_changes_on_restart(_clean, monkeypatch):
    from types import SimpleNamespace
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from openprogram.interfaces.server.routes.execution import processes

    monkeypatch.setattr(nw, "time", SimpleNamespace(time=lambda: 123.0))
    monkeypatch.setattr(processes, "_authorize", lambda request, sid: None)
    window = {"window_id": 7, "pid": 1, "app_name": "Notes"}

    def record(frame=None):
        nw.record_operated_window({**window, "frame": frame}, session_id="conv", execution_id="task")
        return _clean[-1]["data"]

    app = FastAPI()
    processes.register(app)
    path = "/api/session/conv/native-window/frame?window_id=7"
    with TestClient(app) as client:
        first = record(b"first")
        old = f"{path}&v={first['frame_id']}"
        assert client.get(old).content == b"first"
        assert record()["frame_id"] == first["frame_id"]
        assert client.get(old).content == b"first"
        nw._latest.clear()  # new Worker, same clock, execution, window and sequence
        after = record(b"second")
        assert after["at"] == first["at"] and after["sequence"] == first["sequence"] == 1
        assert after["frame_id"] != first["frame_id"]
        assert client.get(old).status_code == 404
        assert client.get(f"{path}&v=1").status_code == 404
        assert client.get(path).status_code == 404
        current = f"{path}&v={after['frame_id']}"
        assert client.get(current).content == b"second"
        assert client.get(current).headers["cache-control"] == "no-store"
        assert record(b"third")["frame_id"] != after["frame_id"]
        assert client.get(current).status_code == 404
