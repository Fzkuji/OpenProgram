"""The routes of the Preview chip."""
from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from openprogram.host import web_preview
from openprogram.interfaces.server.routes.execution import processes, web_preview as routes
from openprogram.state.facts.execution import current_session_id


@pytest.fixture
def client(tmp_path, monkeypatch):
    (tmp_path / "package.json").write_text('{"scripts": {"dev": "vite"}}', encoding="utf-8")
    monkeypatch.setattr(web_preview, "_shell_is_powershell", lambda: False)
    monkeypatch.setattr(web_preview, "listed", lambda _session: [])
    monkeypatch.setattr(processes, "_authorize", lambda *args, **kwargs: None)
    monkeypatch.setattr(routes, "_actor_and_session", lambda _request: (None, None))
    monkeypatch.setattr(routes, "_folder", lambda _session, project="": str(tmp_path / project) if project else str(tmp_path))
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

    def start(found, *, report_exit, install):
        seen.append((found.command, report_exit, current_session_id(), install))
        return {"id": "p"}

    monkeypatch.setattr(web_preview, "start", start)
    assert client.post("/api/session/s/web-preview", json={"name": "dev", "command": "evil"}).json() == {"preview": {"id": "p"}}
    assert client.post("/api/session/s/web-preview", json={"name": "dev", "install": True}).status_code == 200
    assert seen == [("npm run dev", False, "s", False), ("npm run dev", False, "s", True)]
    assert client.post("/api/session/s/web-preview", json={"name": "evil"}).status_code == 404


def test_the_reason_a_start_failed_reaches_the_person(client, monkeypatch):
    def refuse(*_args, **_kwargs):
        raise web_preview.NotStarted("Port 4000 is in use", "port_taken", "4000")

    monkeypatch.setattr(web_preview, "start", refuse)
    answer = client.post("/api/session/s/web-preview", json={"name": "dev"})
    assert answer.status_code == 409
    assert answer.json() == {"error": "Port 4000 is in use", "code": "port_taken", "detail": "4000"}


def test_an_api_key_starts_no_command(client, monkeypatch):
    monkeypatch.setattr(routes, "_actor_and_session", lambda _request: ({"speaker_kind": "api_key"}, None))
    assert client.post("/api/session/s/web-preview", json={"name": "dev"}).status_code == 403


def test_a_chat_that_was_not_sent_yet_names_its_project(client, tmp_path, monkeypatch):
    from openprogram.runtime.permissions.authority import local_owner_authority

    site = tmp_path / "p1"
    site.mkdir()
    (site / "index.html").write_text("x", encoding="utf-8")
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path / "state")
    owner = local_owner_authority()
    monkeypatch.setattr(routes, "_actor_and_session", lambda _request: (owner, None))
    found = client.get("/api/session/local_a/web-preview?project_id=p1").json()["found"]
    assert [row["name"] for row in found] == ["static pages"]
    monkeypatch.setattr(routes, "_actor_and_session", lambda _request: ({**owner, "project_ids": ["p2"]}, None))
    assert client.get("/api/session/local_a/web-preview?project_id=p1").status_code == 404
    # A conversation that exists names its project itself.
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db",
                        lambda: type("Db", (), {"is_created": lambda _self, _session: True})())
    assert [row["name"] for row in client.get("/api/session/s/web-preview?project_id=p1").json()["found"]] == ["dev"]


def test_discarding_an_unsent_chat_stops_its_previews(client, monkeypatch):
    monkeypatch.setattr(web_preview, "stop", lambda session: [session])
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db",
                        lambda: type("Db", (), {"is_created": lambda _self, session: session == "local_sent"})())
    assert client.delete("/api/session/local_a/web-preview?unsent=true").json() == {"stopped": ["local_a"]}
    assert client.delete("/api/session/local_sent/web-preview?unsent=true").json() == {"stopped": []}
    assert client.delete("/api/session/local_sent/web-preview").json() == {"stopped": ["local_sent"]}
