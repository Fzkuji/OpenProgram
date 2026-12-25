"""Claude plan sign-in from the local settings API."""
import os
import time

from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
import pytest

from openprogram.interfaces.server.routes import self_updates
from openprogram.interfaces.server.routes.execution import harnesses
from openprogram.operations.self_update.control.projection import ProjectionAccessError
from openprogram.runtime.harnesses import models
from openprogram.runtime.harnesses.claude_code import client, sign_in
from tests.support.started_command import python_command

URL = "/api/harnesses/claude-code/sign-in"


@pytest.fixture
def host(monkeypatch, tmp_path):
    def require_owner(request: Request):
        if request.headers.get("x-test-owner") != "yes":
            raise ProjectionAccessError("owner authentication required")

    binary = python_command(tmp_path, "claude", (
        "import os, pathlib, sys\n"
        "said = ' '.join(sys.argv[1:])\n"
        "if said != 'auth login --claudeai': sys.exit(2)\n"
        "if os.environ.get('CLAUDECODE'): sys.exit(3)\n"
        "pathlib.Path(os.environ['CLAUDE_CONFIG_DIR'], 'ran').write_text(said)\n"))
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("OPENPROGRAM_CLAUDE_BINARY", str(binary))
    monkeypatch.setattr(self_updates, "require_owner", require_owner)
    frames = []
    monkeypatch.setattr(harnesses, "emit_ws_frame", frames.append)
    monkeypatch.setattr(models, "read_harness", lambda name, *, refresh: (
        frames.append((name, refresh))
    ))
    app = FastAPI()
    harnesses.register(app)
    return app, tmp_path / "ran", frames


def test_owner_signs_in_using_the_installed_cli(host):
    app, ran, frames = host
    with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 12345)) as web:
        response = web.post(URL, headers={"x-test-owner": "yes", "origin": "http://localhost"})
    assert response.status_code == 200
    assert response.json() == {"ok": True}
    assert ran.read_text() == "auth login --claudeai"
    assert frames == [("claude-code", True), {"type": "agent_settings_changed", "data": {}}]


def test_sign_in_uses_the_harness_command_launcher(host, monkeypatch):
    app, ran, _frames = host
    launched, command = [], client.command

    def launcher(binary):
        launched.append(binary)
        return command(binary)

    monkeypatch.setattr(client, "command", launcher)
    with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 12345)) as web:
        response = web.post(URL, headers={"x-test-owner": "yes"})
    assert response.status_code == 200
    assert launched == [os.environ["OPENPROGRAM_CLAUDE_BINARY"]]


@pytest.mark.parametrize(("address", "headers"), [
    ("127.0.0.1", {}),
    ("192.0.2.1", {"x-test-owner": "yes"}),
    ("127.0.0.1", {"x-test-owner": "yes", "origin": "http://localhost:9999"}),
    ("127.0.0.1", {"x-test-owner": "yes", "x-forwarded-for": "192.0.2.1"}),
])
def test_sign_in_only_runs_for_the_local_owner(host, address, headers):
    app, ran, frames = host
    with TestClient(app, base_url="http://localhost", client=(address, 12345)) as web:
        response = web.post(URL, headers=headers)
    assert response.status_code == 403
    assert not ran.exists()
    assert not frames


def test_missing_cli_is_reported(host, monkeypatch):
    app, ran, frames = host
    monkeypatch.setattr(client, "binary_path", lambda: None)
    with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 12345)) as web:
        response = web.post(URL, headers={"x-test-owner": "yes"})
    assert response.status_code == 409
    assert response.json()["code"] == "not_installed"
    assert not ran.exists()
    assert not frames


def test_timed_out_login_stops_the_cli_child(host, monkeypatch):
    app, ran, frames = host
    late = "import pathlib, sys, time; time.sleep(4); pathlib.Path(sys.argv[1], 'ran').touch()"
    python_command(ran.parent, "claude", (
        "import os, pathlib, subprocess, sys\n"
        "folder = os.environ['CLAUDE_CONFIG_DIR']\n"
        "pathlib.Path(folder, 'started').touch()\n"
        f"subprocess.run([sys.executable, '-c', {late!r}, folder])\n"))
    # generous against a loaded machine: the shell must start inside the
    # timeout, and the child it left must be gone before it would write
    monkeypatch.setattr(sign_in, "SIGN_IN_TIMEOUT_SECONDS", 2.5)
    with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 12345)) as web:
        response = web.post(URL, headers={"x-test-owner": "yes"})
    assert response.json()["code"] == "sign_in_timeout"
    assert ran.with_name("started").exists()
    time.sleep(2.0)
    assert not ran.exists()
    assert not frames
