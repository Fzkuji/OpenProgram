"""Claude plan sign-in from the local settings API."""
import time

from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
import pytest

from openprogram.interfaces.server.routes import self_updates
from openprogram.interfaces.server.routes.execution import harnesses
from openprogram.operations.self_update.control.projection import ProjectionAccessError
from openprogram.runtime.harnesses import models
from openprogram.runtime.harnesses.claude_code import client, sign_in

URL = "/api/harnesses/claude-code/sign-in"


@pytest.fixture
def host(monkeypatch, tmp_path):
    def require_owner(request: Request):
        if request.headers.get("x-test-owner") != "yes":
            raise ProjectionAccessError("owner authentication required")

    binary = tmp_path / "claude"
    binary.write_text(
        "#!/bin/sh\n"
        "[ \"$*\" = 'auth login --claudeai' ] || exit 2\n"
        "[ -z \"${CLAUDECODE:-}\" ] || exit 3\n"
        "printf '%s' \"$*\" > \"$CLAUDE_CONFIG_DIR/ran\"\n"
    )
    binary.chmod(0o755)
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
    launched = []

    def launcher(binary):
        launched.append(binary)
        return ["/bin/sh", binary]

    monkeypatch.setattr(client, "command", launcher)
    with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 12345)) as web:
        response = web.post(URL, headers={"x-test-owner": "yes"})
    assert response.status_code == 200
    assert launched == [str(ran.with_name("claude"))]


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
    binary = ran.with_name("claude")
    binary.write_text(
        '#!/bin/sh\n'
        'touch "$CLAUDE_CONFIG_DIR/started"\n'
        '(sleep 4; touch "$CLAUDE_CONFIG_DIR/ran") &\n'
        'wait\n'
    )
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
