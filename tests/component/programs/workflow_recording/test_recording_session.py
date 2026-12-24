"""A recording's life cycle, typing groups, screenshots and HTTP routes.

The routes and the chat message composition reach the recorder through
the ``workflow_recording`` service; without it they answer as if
recording did not exist.
"""
from __future__ import annotations

import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from openprogram.programs._host import services as _services
from openprogram.programs.applications.workflow_recording import session
from openprogram.programs.applications.workflow_recording.service import SERVICE, WorkflowRecordingService
from openprogram.interfaces.server.routes import self_updates
from openprogram.interfaces.server.routes.execution import recordings as routes


class FakeCapture:
    def __init__(self, rec):
        self.rec = rec
        self.started = self.stopped = False

    def start(self):
        self.started = True

    def stop(self):
        self.stopped = True


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setattr(session, "recordings_root", lambda: tmp_path)
    _services.load_programs()
    assert _services.lookup(SERVICE) is not None
    yield tmp_path
    for live in list(session._recordings.values()):
        live.finish("done")
    session._recordings.clear()


def _events(rec):
    return [json.loads(line) for line in (rec.directory / "events.jsonl").read_text().splitlines()]


ELEMENT = {"role": "text field", "title": "Amount", "value": "4"}


def test_typing_is_grouped_per_element_and_backspace_edits_it(root):
    rec = session.start("workflow", capture_factory=FakeCapture, root=root)
    assert rec._capture.started
    for char in "421":
        rec.add({"type": "type", "app": {"name": "Numbers"}, "element": {**ELEMENT, "value": char}, "char": char})
    rec.add({"type": "type", "app": {"name": "Numbers"}, "element": ELEMENT, "backspace": True})
    rec.set_typing_value(ELEMENT, "42.00")
    rec.add({"type": "key", "keys": "return", "app": {"name": "Numbers"}})
    rec.add({"type": "type", "app": {"name": "Numbers"}, "element": {"role": "text field", "secure": True},
             "secure": True})
    rec.finish("done")
    assert rec._capture.stopped
    typed, key, password = _events(rec)
    assert typed["type"] == "type" and typed["text"] == "42" and typed["value"] == "42.00"
    assert key["keys"] == "return"
    assert password == {**password, "type": "type", "secure": True} and "text" not in password
    meta = json.loads((rec.directory / "session.json").read_text())
    assert meta["end_reason"] == "done" and meta["steps"] == 3


def test_screenshots_follow_clicks_and_respect_the_gap(root, monkeypatch):
    rec = session.start("workflow", capture_factory=FakeCapture, root=root)
    shots = []
    rec.add({"type": "click"}, screenshot=lambda: shots.append(1) or b"one")
    rec.add({"type": "click"}, screenshot=lambda: shots.append(2) or b"two")   # inside the gap
    rec.add({"type": "key", "keys": "cmd+c"}, screenshot=lambda: shots.append(3) or b"three")
    monkeypatch.setattr(rec, "_last_shot", rec._last_shot - session.SCREENSHOT_GAP - 0.1)
    rec.add({"type": "key", "keys": "return"}, screenshot=lambda: shots.append(4) or b"four")
    rec.finish("done")
    assert shots == [1, 4]
    first, second, _, fourth = _events(rec)
    assert first["image"] == "images/0001.jpg" and "image" not in second
    assert fourth["image"] == "images/0002.jpg"
    assert (rec.directory / "images" / "0002.jpg").read_bytes() == b"four"


def test_one_recording_at_a_time_and_discard_deletes_it(root):
    rec = session.start("workflow", capture_factory=FakeCapture, root=root)
    with pytest.raises(session.RecordingError):
        session.start("workflow", capture_factory=FakeCapture, root=root)
    rec.discard()
    assert not rec.directory.exists()
    with pytest.raises(session.RecordingError):
        session.directory_of(rec.id, root=root)
    with pytest.raises(session.RecordingError):
        session.directory_of("../etc", root=root)
    session.start("workflow", capture_factory=FakeCapture, root=root).finish()


def test_narration_after_the_end_is_ignored(root):
    rec = session.start("workflow", capture_factory=FakeCapture, root=root)
    rec.add_narration(1200, "  the  date  changes  ")
    rec.finish()
    rec.add_narration(None, "late")
    assert _events(rec) == [{"t": 1200, "type": "say", "text": "the date changes"}]


def _client(monkeypatch, root):
    monkeypatch.setattr(self_updates, "require_owner", lambda request: None)
    monkeypatch.setattr(WorkflowRecordingService, "start", staticmethod(
        lambda purpose, source="screen": session.start(
            purpose, capture_factory=FakeCapture, root=root, source=source)))
    app = FastAPI()
    routes.register(app)
    return TestClient(app, base_url="http://127.0.0.1:18100", headers={"origin": "http://127.0.0.1:18100"},
                      client=("127.0.0.1", 4000))


def test_routes_start_narrate_stop_and_serve_steps(root, monkeypatch):
    with _client(monkeypatch, root) as client:
        started = client.post("/api/recordings", json={"purpose": "workflow"}).json()
        rid = started["id"]
        assert started["max_seconds"] == session.MAX_SECONDS
        assert client.post("/api/recordings", json={}).status_code == 409
        live = session.get(rid)
        live.add({"type": "click", "app": {"name": "Finder"}, "element": {"role": "button", "title": "Go"}},
                 screenshot=lambda: b"jpeg")
        assert client.post(f"/api/recordings/{rid}/narration", json={"t": 0, "text": "start here"}).json() == \
            {"ok": True}
        assert client.get(f"/api/recordings/{rid}").json()["state"] == "recording"
        summary = client.post(f"/api/recordings/{rid}/stop").json()
        assert summary["steps"] == 1 and summary["images"] == 1
        steps = client.get(f"/api/recordings/{rid}/steps").json()["rows"]
        assert [row["type"] for row in steps] == ["say", "click"]
        assert steps[1]["image"] == "0001.jpg"
        image = client.get(f"/api/recordings/{rid}/images/0001.jpg")
        assert image.status_code == 200 and image.content == b"jpeg"
        assert client.get(f"/api/recordings/{rid}/images/..%2Fsession.json").status_code == 404
        assert client.get("/api/recordings/ffffff").status_code == 404


def test_a_step_typing_begun_and_the_end_are_signalled_by_recording(root):
    from openprogram.host._platform import changes

    with changes.listen(session.TOPIC) as listener:
        rec = session.start("workflow", capture_factory=FakeCapture, root=root)
        assert listener.wait(0) == set(), "starting is not a change of steps"
        rec.add({"type": "click", "app": {"name": "Finder"}})
        assert listener.wait(0) == {f"{session.TOPIC}:{rec.id}"}
        rec.add({"type": "type", "app": {"name": "Notes"}, "element": ELEMENT, "char": "a"})
        assert listener.wait(0) == {f"{session.TOPIC}:{rec.id}"}
        rec.add({"type": "type", "app": {"name": "Notes"}, "element": ELEMENT, "char": "b"})
        assert listener.wait(0) == set(), "more typing into the same field is the same step"
        rec.finish()
        assert listener.wait(0) == {f"{session.TOPIC}:{rec.id}"}


def test_the_status_stream_sends_each_change_and_ends_with_the_recording(root, monkeypatch):
    import asyncio

    monkeypatch.setattr(routes, "_local_owner", lambda request: None)
    _services.load_programs()
    app = FastAPI()
    routes.register(app)
    events = next(route.endpoint for route in app.routes
                  if getattr(route, "path", "") == "/api/recordings/{recording_id}/events")
    rec = session.start("workflow", capture_factory=FakeCapture, root=root)

    async def read(recording_id, between=()):
        response = await events(recording_id, None)
        assert response.media_type == "text/event-stream"
        steps = list(between)
        sent = []
        async for chunk in response.body_iterator:
            sent.append(json.loads(chunk.removeprefix("data: ")))
            if steps:
                steps.pop(0)()
        return sent

    sent = asyncio.run(asyncio.wait_for(read(rec.id, [
        lambda: rec.add({"type": "click", "app": {"name": "Finder"}}),
        rec.finish,
    ]), 10))
    assert [(item["state"], item["steps"]) for item in sent] == [
        ("recording", 0), ("recording", 1), ("finished", 1)], "one status per change, ending with the recording"
    assert asyncio.run(asyncio.wait_for(read("ffffff"), 10)) == [{"state": "missing"}]


def test_events_sharing_a_millisecond_read_back_narration_first_then_in_write_order(tmp_path):
    from openprogram.programs.applications.workflow_recording import describe

    lines = [
        {"t": 5, "type": "click"},
        {"t": 0, "type": "click", "n": 1},
        {"t": 0, "type": "say", "text": "here"},
        {"t": 0, "type": "key", "n": 2},
    ]
    (tmp_path / "events.jsonl").write_text("\n".join(json.dumps(line) for line in lines))
    assert [(e["type"], e.get("n")) for e in describe.read_events(tmp_path)] == [
        ("say", None), ("click", 1), ("key", 2), ("click", None),
    ]


def test_routes_refuse_remote_callers(root, monkeypatch):
    monkeypatch.setattr(self_updates, "require_owner", lambda request: None)
    app = FastAPI()
    routes.register(app)
    with TestClient(app, base_url="https://remote.example", client=("203.0.113.4", 4000)) as client:
        assert client.post("/api/recordings", json={}).status_code == 403


def test_a_missing_grant_names_the_capability(root, monkeypatch):
    monkeypatch.setattr(self_updates, "require_owner", lambda request: None)

    def refuse(purpose, source):
        raise session.RecordingError("no screen recording", "screen_recording")

    monkeypatch.setattr(WorkflowRecordingService, "start", staticmethod(refuse))
    app = FastAPI()
    routes.register(app)
    with TestClient(app, base_url="http://127.0.0.1:18100", client=("127.0.0.1", 4000)) as client:
        response = client.post("/api/recordings", json={})
    assert response.status_code == 409
    assert response.json() == {"error": "no screen recording", "capability": "screen_recording"}


def test_chat_appends_the_recording_and_its_images(root):
    from openprogram.interfaces.server.websocket_actions.chat import _title_from_text, _with_recording
    rec = session.start("workflow", capture_factory=FakeCapture, root=root)
    rec.add({"type": "click", "app": {"name": "Finder"}}, screenshot=lambda: b"jpeg")
    placeholder = f'<recorded-demonstration id="{rec.id}" steps="1"></recorded-demonstration>'
    text, meta, images = _with_recording(f"every Monday\n\n{placeholder}", rec.id)
    assert rec.state == "finished"           # sending finishes a recording still running
    assert text.startswith("every Monday\n\n<recorded-demonstration")
    assert text.count("<recorded-demonstration") == 1
    assert meta == {"id": rec.id, "purpose": "workflow", "steps": 1, "duration_ms": meta["duration_ms"],
                    "images": 1}
    assert len(images) == 1 and images[0]["media_type"] == "image/jpeg"
    assert _title_from_text(text) == "every Monday"
    assert _title_from_text(text.split("\n\n", 1)[1]) == "Recorded demonstration"
    with pytest.raises(ValueError):
        _with_recording("hi", "ffffff")


@pytest.fixture
def disabled(root, monkeypatch):
    """The application disabled: its service withdrawn."""
    monkeypatch.delitem(_services._provided, SERVICE)
    assert _services.lookup(SERVICE) is None


def test_without_the_application_the_routes_are_absent(disabled, monkeypatch):
    monkeypatch.setattr(self_updates, "require_owner", lambda request: None)
    app = FastAPI()
    routes.register(app)
    with TestClient(app, base_url="http://127.0.0.1:18100", client=("127.0.0.1", 4000)) as client:
        for method, path in (("post", "/api/recordings"), ("get", "/api/recordings/abc123"),
                             ("post", "/api/recordings/abc123/stop"),
                             ("get", "/api/recordings/abc123/images/0001.jpg")):
            response = getattr(client, method)(path)
            assert response.status_code == 404
            assert response.json()["reason_code"] == "workflow_recording_not_enabled"


def test_without_the_application_a_message_with_a_recording_is_refused(disabled):
    from openprogram.interfaces.server.websocket_actions.chat import _title_from_text, _with_recording
    with pytest.raises(ValueError, match="not enabled"):
        _with_recording("hi", "abc123")
    assert _title_from_text("hello") == "hello"


def test_disabling_the_application_withdraws_the_service_and_stops_a_recording(root, monkeypatch):
    from openprogram.programs._host import registry
    from openprogram.programs._host.ui import catalog

    rec = session.start("workflow", capture_factory=FakeCapture, root=root)
    try:
        with monkeypatch.context() as off:
            off.setattr(catalog, "builtin_enabled", lambda name: name != "workflow_recording")
            assert registry.sync_builtin_application("workflow_recording") is None
            assert _services.lookup(SERVICE) is None
            assert rec.state == "finished" and rec.end_reason == "disabled"
    finally:
        assert registry.sync_builtin_application("workflow_recording") is not None
    assert _services.lookup(SERVICE) is not None


def test_discard_evicts_from_memory_so_status_route_returns_404_and_finished_cache_is_capped(root, monkeypatch):
    with _client(monkeypatch, root) as client:
        started = client.post("/api/recordings", json={"purpose": "workflow"}).json()
        rid = started["id"]
        assert client.get(f"/api/recordings/{rid}").status_code == 200
        assert client.post(f"/api/recordings/{rid}/discard").status_code == 200
        assert session.get(rid) is None
        assert client.get(f"/api/recordings/{rid}").status_code == 404
        assert client.post(f"/api/recordings/{rid}/discard").status_code == 404

        # One that ended before the Worker started again is only on the disk.
        rid = client.post("/api/recordings", json={"purpose": "workflow"}).json()["id"]
        client.post(f"/api/recordings/{rid}/stop")
        directory = session.directory_of(rid)
        session._recordings.pop(rid)
        assert client.post(f"/api/recordings/{rid}/discard").status_code == 200 and not directory.exists()

    for _ in range(40):
        r = session.start("workflow", capture_factory=FakeCapture, root=root)
        r.finish("done")
    assert len(session._recordings) <= 32


def test_macos_recording_checks_input_monitoring_drains_queue_on_stop_and_avoids_nsscreen_off_main(root, monkeypatch):
    from types import SimpleNamespace
    from openprogram.programs.applications.workflow_recording import macos as mac_rec

    fake_ax = SimpleNamespace(
        AXIsProcessTrusted=lambda: True,
        AXUIElementCreateSystemWide=lambda: "sys",
        AXUIElementCreateApplication=lambda pid: "app",
        AXUIElementCopyElementAtPosition=lambda sys_el, x, y, _o: (0, "btn"),
        AXUIElementGetPid=lambda el, _o: (0, 222),
        AXUIElementCopyAttributeValue=lambda el, attr, _o: (0, "Window Title" if attr == "AXTitle" else None),
        AXUIElementCopyMultipleAttributeValues=lambda el, names, _f, _o: (0, ["AXButton", "", "OK", "", "", "", "", ""]),
    )
    fake_cg = SimpleNamespace(
        CGPreflightListenEventAccess=lambda: False,
        CGPreflightScreenCaptureAccess=lambda: True,
        CGDisplayPixelsWide=lambda did: 3024 if did == 7 else 0,
        CGDisplayBounds=lambda did: SimpleNamespace(size=SimpleNamespace(width=1512.0)),
    )
    fake_appkit = SimpleNamespace(
        NSScreen=SimpleNamespace(screens=lambda: (_ for _ in ()).throw(AssertionError("NSScreen.screens called off main thread"))),
        NSRunningApplication=SimpleNamespace(
            runningApplicationWithProcessIdentifier_=lambda pid: SimpleNamespace(
                bundleIdentifier=lambda: "com.apple.Calculator",
                localizedName=lambda: "Calculator",
            ),
        ),
    )
    monkeypatch.setattr(mac_rec._Frameworks, "get", classmethod(lambda cls: (fake_appkit, fake_ax, fake_cg, SimpleNamespace())))

    with pytest.raises(session.RecordingError) as exc_info:
        mac_rec.check_access()
    assert exc_info.value.capability == "input_monitoring"

    fake_cg.CGPreflightListenEventAccess = lambda: True
    rec = session.Recording(root / "abcdef123456", "workflow", None)
    (rec.directory / "images").mkdir(parents=True)
    rec._file = open(rec.directory / "events.jsonl", "a", encoding="utf-8")
    cap = mac_rec.Capture(rec)
    try:
        display = SimpleNamespace(displayID=lambda: 7)
        assert cap._display_backing_scale(display, 1512.0) == 2.0

        # Enqueue an event right before stopping; _run_work must drain it before exiting.
        cap.queue.put({"kind": mac_rec._LEFT_DOWN, "t": 12, "point": (100.0, 200.0), "flags": 0, "count": 1})
        cap.stopping.set()
        cap._run_work()
    finally:
        rec._file.close()
        rec._file = None
    events = _events(rec)
    assert len(events) == 1 and events[0]["type"] == "click"
