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
        frame = client.get("/api/session/conv/native-window/frame?window_id=7")
        assert client.get("/api/session/conv/native-window/frame?window_id=7&v=2").status_code == 404
        stale = client.get("/api/session/conv/native-window/frame?window_id=9")
        other = client.get("/api/session/other/native-window/frame?window_id=7")
        state = client.get("/api/session/conv/native-window")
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


@pytest.mark.parametrize("change", [{"pid": 99}, {"app_name": "Terminal"}])
def test_reused_window_id_does_not_inherit_picture_or_title(tmp_path, change):
    step = _step(tmp_path)
    step["window"]["window_title"] = "Previous"
    nw.note_operated_window(step)
    nw.note_operated_window({"window": {"window_id": 7, "pid": 42, "app_name": "WeChat", **change}})
    current = nw.latest_window("conv")
    assert current["frame"] is None
    assert not current.get("window_title")
