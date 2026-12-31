"""``/api/diagnostics`` reads the state backend of this data folder, and the cache-health command calls its route."""
from __future__ import annotations

from fastapi import FastAPI
import pytest

from openprogram.interfaces.cli.commands.conversations import execution as cli_exec
from openprogram.interfaces.cli.parser import build_parser
from openprogram.interfaces.server.routes.settings import system as system_routes
from tests.support.owner_client import owner_client
from tests.support.state_backend import own_state_backend  # noqa: F401


@pytest.mark.usefixtures("own_state_backend")
def test_diagnostics_names_the_state_backend_and_otel(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "state"))
    app = FastAPI()
    system_routes.register(app)

    diag = owner_client(app).get("/api/diagnostics")
    assert diag.status_code == 200
    body = diag.json()
    assert body["state_backend"]["ok"] is True, body["state_backend"]
    assert body["state_backend"]["path"] == str(tmp_path / "state" / "state_adapter.db")
    assert "otel" in body


def test_the_cache_health_command(monkeypatch):
    parsed = build_parser().parse_args(["execution", "cache-health", "--workspace-id", "ws-1"])
    assert parsed.execution_verb == "cache-health"

    asked: list[tuple[str, str]] = []
    monkeypatch.setattr(cli_exec, "_worker_request", lambda m, p, b=None: (asked.append((m, p)) or (200, {"ok": True})))
    assert cli_exec._cmd_execution_cache_health(workspace_id="ws-1") == 0
    assert asked == [("GET", "/api/usage/cache-health?workspace_id=ws-1")]
