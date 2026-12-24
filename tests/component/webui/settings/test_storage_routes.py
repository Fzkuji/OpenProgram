"""Settings > Storage over HTTP: measured in a process of its own, cleared, and for the owner alone."""
from __future__ import annotations

import time
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from openprogram.interfaces.server.routes.settings import storage as routes
from openprogram.operations.storage import report
from openprogram.operations.utility_host import service


@pytest.fixture
def state(tmp_path, monkeypatch) -> Path:
    home = tmp_path / "home"
    state = home / ".openprogram"
    (state / "logs").mkdir(parents=True)
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(home))
    monkeypatch.setenv("APPDATA", str(home / "roaming"))
    monkeypatch.delenv("OPENPROGRAM_PROFILE", raising=False)
    monkeypatch.delenv("OPENPROGRAM_DATA_DIR", raising=False)
    monkeypatch.setattr(report, "_unwritten", None)
    monkeypatch.setattr(report, "_failed", None)
    (state / "logs" / "runtime.log").write_bytes(b"x" * 9000)
    return state


def _client() -> TestClient:
    app = FastAPI()
    routes.register(app)
    return TestClient(app)


@pytest.fixture
def client(state, monkeypatch) -> TestClient:
    monkeypatch.setattr(routes, "require_owner", lambda _request: None)
    return _client()


def _measured(client) -> dict:
    deadline = time.monotonic() + 40
    while time.monotonic() < deadline:
        view = client.get("/api/storage").json()
        if view["running"] is None:
            return view
        time.sleep(0.05)
    raise AssertionError("still measuring")


def test_it_is_measured_by_a_process_of_its_own(client, monkeypatch):
    monkeypatch.setenv(service.SWITCH, "on")
    started, start = [], service._Child.__init__

    def counted(self, command, *args):
        start(self, command, *args)
        started.append(command[-1])

    monkeypatch.setattr(service._Child, "__init__", counted)
    assert client.get("/api/storage").json()["measured_at"] is None

    assert client.post("/api/storage/measure").json() == {"started": True}
    view = _measured(client)

    assert started == ["storage"] and view["failed"] is None and not view["old"]
    logs = next(row for row in view["categories"] if row["id"] == "logs")
    assert logs["bytes"] >= 9000 and logs["clearable"] == logs["bytes"] and logs["loses_zh"]


def test_a_measurement_can_be_ended_and_one_that_fails_says_why(client, monkeypatch):
    entered = []

    class Host:
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def progress(self, _name):
            return {"category": "logs", "bytes": 5, "files": 1}

        def begin_stop(self):
            entered.append("stopped")

        def call(self, name, _args):
            deadline = time.monotonic() + 20
            while not entered and time.monotonic() < deadline:
                time.sleep(0.01)
            raise service.JobFailed(name, "stopping" if entered == ["stopped"] else "crashed")

    monkeypatch.setattr(service, "own_process", lambda _process: Host())
    client.post("/api/storage/measure")
    assert client.post("/api/storage/measure").json() == {"started": False}
    deadline = time.monotonic() + 20
    while (client.get("/api/storage").json()["running"] or {}).get("files") != 1 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert client.post("/api/storage/measure/cancel").json() == {"cancelled": True}
    assert _measured(client)["failed"] is None, "nobody has to be told of what they did themselves"

    entered[:] = ["crashed"]
    client.post("/api/storage/measure")
    assert _measured(client)["failed"]["code"] == "crashed"


def test_clearing_answers_what_was_freed(client, state):
    assert client.post("/api/storage/logs/clear").json()["freed"] >= 9000
    assert (state / "logs" / "runtime.log").stat().st_size == 0
    refused = client.post("/api/storage/conversations/clear")
    assert refused.status_code == 404 and refused.json()["code"] == "not_clearable"
    assert client.get("/api/storage/disk").json()["level"] in ("ok", "low", "full")
    assert client.get("/api/storage/conversations").json() == {"rows": [], "next": None, "total": 0}


def test_only_the_owner_reaches_the_routes(state):
    client = _client()
    for method, path in (
        ("GET", "/api/storage"), ("GET", "/api/storage/disk"), ("POST", "/api/storage/measure"),
        ("POST", "/api/storage/measure/cancel"), ("GET", "/api/storage/conversations"), ("POST", "/api/storage/logs/clear"),
        ("GET", "/api/storage/recordings"), ("POST", "/api/storage/recordings/abc/delete"),
    ):
        assert client.request(method, path).status_code == 403, path
