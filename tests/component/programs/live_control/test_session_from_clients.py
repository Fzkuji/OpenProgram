"""What a client sees of a session: the App's page over HTTP, and the command line over a socket."""
from __future__ import annotations

import io
import json
import socket
import threading
import time
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image
import pytest
import uvicorn

from openprogram.interfaces.cli import worker_client
from openprogram.interfaces.cli.commands.capabilities import live_control as command
from openprogram.interfaces.server.routes import self_updates
from openprogram.interfaces.server.routes.execution import live_control as routes
from openprogram.programs._host import services
from openprogram.programs.applications.live_control import host, programs, session as sessions, windows_desktop
from openprogram.programs.applications.live_control.killswitch import PhysicalInputMonitor
from openprogram.programs.applications.live_control.programs import Program


def _picture():
    out = io.BytesIO()
    Image.new("RGB", (320, 200), "gray").save(out, "JPEG")
    return out.getvalue(), 320, 200, 1, (0.0, 0.0), 1.0


@pytest.fixture
def app(monkeypatch):
    """The routes on a simulated Windows computer that is never read or operated."""
    monkeypatch.setattr(host, "system", lambda: "win32")
    monkeypatch.setattr(windows_desktop, "support", lambda: {"available": True, "reason": ""})
    monkeypatch.setattr(windows_desktop, "check_access",
                        lambda: {"available": True, "reason": "", "capability": None, "code": None})
    monkeypatch.setattr(windows_desktop, "screen_held", lambda: "")
    monkeypatch.setattr(windows_desktop, "display_frame", lambda *_args: (0.0, 0.0, 2560.0, 1440.0))
    monkeypatch.setattr(PhysicalInputMonitor, "start", lambda _self: True)
    monkeypatch.setattr(PhysicalInputMonitor, "is_active", property(lambda _self: True))
    services.load_programs()
    service = services.lookup("live_control")
    assert service is not None
    monkeypatch.setattr(self_updates, "require_owner", lambda _request: None)
    started = service.start

    async def start(**options):
        options.update(planner_model="test/model", start_capture=False, capture_fn=_picture)
        return await started(**options)

    monkeypatch.setattr(service, "start", start, raising=False)
    server = FastAPI()
    routes.register(server)
    yield server
    if (active := sessions.active()) is not None:
        active.stop_sync("cleanup")
    sessions._SESSIONS.clear()


def _client(app) -> TestClient:
    return TestClient(app, base_url="http://127.0.0.1:18100", client=("127.0.0.1", 4000))


def test_the_page_answers_about_a_program_for_good(app, monkeypatch):
    kept = []
    monkeypatch.setattr(programs.ProgramApprovals, "rule", staticmethod(lambda program: f"computer_use(window {program.name})"))
    monkeypatch.setattr(programs.ProgramApprovals, "always_allow", lambda self, program: kept.append((self._conversation, program.name)))
    with _client(app) as client:
        sid = client.post("/api/live-control/sessions", json={"origin_session_id": "chat_7"}).json()["id"]
        session = sessions.get(sid)
        monkeypatch.setattr(session, "verify_physical_approval", lambda *, shown_at: None)
        import asyncio
        asked = asyncio.run_coroutine_threadsafe(session._ask_program(Program(1, "Notepad", "1")), session._loop)
        deadline = time.monotonic() + 5
        while not (waiting := client.get(f"/api/live-control/sessions/{sid}").json()["pending_confirmations"]):
            assert time.monotonic() < deadline
            time.sleep(0.01)
        assert waiting[0]["kind"] == "program" and waiting[0]["app"] == "Notepad" and waiting[0]["can_always"] is True
        reply = client.post(f"/api/live-control/sessions/{sid}/confirm/{waiting[0]['id']}", json={"approved": True, "always": True})
        assert reply.json() == {"ok": True, "approved": True}
        assert asked.result(timeout=5) is True
        assert kept == [("chat_7", "Notepad")]


def test_a_window_that_connects_late_is_told_of_the_border(app):
    with _client(app) as client:
        sid = client.post("/api/live-control/sessions", json={}).json()["id"]
        session = sessions.get(sid)
        # The stream of a stopped session ends, so it can be read to its end.
        threading.Timer(0.5, lambda: session.stop_sync("done")).start()
        body = client.get(f"/api/live-control/sessions/{sid}/events").text
    events = [json.loads(line[6:]) for line in body.splitlines() if line.startswith("data: ")]
    shown = next(event["event"]["data"]["control"] for event in events if event.get("type") == "overlay.control")
    assert shown["active"] and shown["border"] and shown["frame"] == [0.0, 0.0, 2560.0, 1440.0]


@pytest.fixture
def worker(app, monkeypatch):
    """The routes behind a real socket, as the command line reaches them."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 20
    while not server.started:
        assert time.monotonic() < deadline
        time.sleep(0.02)
    endpoint = SimpleNamespace(base_url=f"http://127.0.0.1:{port}", host=f"127.0.0.1:{port}", scheme="http",
                               authorization_header="Bearer test")
    monkeypatch.setattr(worker_client, "require_backend_endpoint", lambda: endpoint)
    yield endpoint
    server.should_exit = True
    thread.join(10)


def test_the_command_line_sees_and_stops_a_session(worker, capsys):
    def run(verb, as_json=False):
        code = command.dispatch_live_control(SimpleNamespace(live_control_verb=verb, json=as_json), None)
        out = capsys.readouterr()
        return code, out.out + out.err

    code, text = run("status")
    assert code == 0 and "off" in text and "Start it in the App" in text
    assert run("stop") == (0, "Live Control was not on.\n")
    status, _ = worker_client.request(worker, "POST", "/api/live-control/sessions", {}, direct=True)
    assert status == 200
    code, text = run("status")
    assert code == 0 and "on, waiting for an instruction" in text and "test/model" in text
    assert run("stop") == (0, "Live Control stopped.\n")
    assert sessions.active() is None
    code, text = run("status", as_json=True)
    assert code == 0 and json.loads(text)["active"] is None


def test_a_request_that_came_through_a_proxy_is_refused(worker):
    status, payload = worker_client.request(worker, "POST", "/api/live-control/stop")
    assert status == 403 and "this computer" in payload["error"]


def test_the_command_line_names_what_is_turned_off(worker, monkeypatch, capsys):
    monkeypatch.setattr(routes, "_service", lambda: None)

    async def none():
        return None

    monkeypatch.setattr(routes, "_async_service", none)
    assert command.dispatch_live_control(SimpleNamespace(live_control_verb="status", json=False), None) == 1
    assert "Applications" in capsys.readouterr().err
