"""Tests for GET /api/chat/quick-entry/targets."""
from __future__ import annotations

from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
from tests.support.owner_client import owner_client

from openprogram.interfaces.server.routes import chat as chat_routes


def _client() -> TestClient:
    app = FastAPI()
    chat_routes.register(app)
    return owner_client(app)


def test_quick_entry_targets_lists_projects_and_top_recent_sessions(monkeypatch):
    from openprogram.runtime.context import session_database
    from openprogram.state.store.project import project_store

    proj_default = SimpleNamespace(
        id="default", name="General", path="/Users/u/.openprogram/workspace",
        is_default=True,
    )
    proj_app = SimpleNamespace(
        id="proj-op", name="OpenProgram", path="/Users/u/code/OpenProgram",
        is_default=False,
    )
    proj_z = SimpleNamespace(
        id="proj-alpha", name="Alpha", path="/Users/u/code/Alpha",
        is_default=False,
    )

    monkeypatch.setattr(project_store, "get_default_project", lambda: proj_default)
    monkeypatch.setattr(project_store, "list_projects", lambda: [proj_app, proj_default, proj_z])
    monkeypatch.setattr(project_store, "conversations_by_project",
                        lambda _projects=None: {"default": ["s-old"], "proj-op": ["s-1", "s-2"], "proj-alpha": []})

    fake_rows = [
        {"id": "s-1", "title": "Fix Quick Entry", "updated_at": 300},
        {"id": "s-unclaimed", "title": "", "updated_at": 250},
        {"id": "s-2", "title": "Inspect CoT", "updated_at": 200},
        {"id": "s-old", "title": "Older thread", "updated_at": 100},
        {"id": "s-4", "title": "Fourth", "updated_at": 80},
        {"id": "s-5", "title": "Fifth", "updated_at": 60},
    ]

    class FakeDb:
        def list_sessions(self, *, limit: int = 5, include_archived: bool = False):
            assert include_archived is False
            return fake_rows[:limit]

    monkeypatch.setattr(session_database, "default_db", lambda: FakeDb())

    r = _client().get("/api/chat/quick-entry/targets")
    assert r.status_code == 200
    data = r.json()

    # Default project is ordered first, remaining alphabetically
    assert [p["id"] for p in data["projects"]] == ["default", "proj-alpha", "proj-op"]
    assert data["projects"][0]["is_default"] is True

    # Default limit is 5, unclaimed session falls back to default project, empty title becomes "New chat"
    assert len(data["recent_sessions"]) == 5
    assert data["recent_sessions"][0] == {
        "id": "s-1",
        "title": "Fix Quick Entry",
        "project_id": "proj-op",
        "project_name": "OpenProgram",
        "updated_at": 300,
    }
    assert data["recent_sessions"][1]["title"] == "New chat"
    assert data["recent_sessions"][1]["project_id"] == "default"
