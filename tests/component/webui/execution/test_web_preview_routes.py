"""The routes of the Preview chip."""
from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from openprogram.host import web_preview
from openprogram.interfaces.server.routes.execution import web_preview as routes
from openprogram.state.facts.execution import current_session_id


@pytest.fixture
def client(tmp_path, monkeypatch):
    (tmp_path / "package.json").write_text('{"scripts": {"dev": "vite"}}', encoding="utf-8")
    monkeypatch.setattr(web_preview, "_shell_is_powershell", lambda: False)
    monkeypatch.setattr(web_preview, "listed", lambda _session: [])
    monkeypatch.setattr(routes, "_authorize", lambda *args, **kwargs: None)
    monkeypatch.setattr(routes, "_actor_and_session", lambda _request: (None, None))
    monkeypatch.setattr(routes, "_folder", lambda _session: str(tmp_path))
    app = FastAPI()
    routes.register(app)
    with TestClient(app) as client:
        yield client


def test_the_commands_are_listed_only_when_asked_for(client):
    found = client.get("/api/session/s/web-preview").json()["found"]
    assert [(row["name"], row["command"]) for row in found] == [("dev", "npm run dev")]
    assert "found" not in client.get("/api/session/s/web-preview?find=false").json()


def test_a_start_names_a_found_command_and_runs_for_the_conversation(client, monkeypatch):
    seen = []

    def start(found, *, report_exit):
        seen.append((found.command, report_exit, current_session_id()))
        return {"id": "p"}

    monkeypatch.setattr(web_preview, "start", start)
    assert client.post("/api/session/s/web-preview", json={"name": "dev", "command": "evil"}).json() == {"preview": {"id": "p"}}
    assert seen == [("npm run dev", False, "s")]
    assert client.post("/api/session/s/web-preview", json={"name": "evil"}).status_code == 404


def test_the_reason_a_start_failed_reaches_the_person(client, monkeypatch):
    def refuse(*_args, **_kwargs):
        raise web_preview.NotStarted("Port 4000 is in use")

    monkeypatch.setattr(web_preview, "start", refuse)
    answer = client.post("/api/session/s/web-preview", json={"name": "dev"})
    assert answer.status_code == 409 and answer.json()["error"] == "Port 4000 is in use"


def test_an_api_key_starts_no_command(client, monkeypatch):
    monkeypatch.setattr(routes, "_actor_and_session", lambda _request: ({"speaker_kind": "api_key"}, None))
    assert client.post("/api/session/s/web-preview", json={"name": "dev"}).status_code == 403
