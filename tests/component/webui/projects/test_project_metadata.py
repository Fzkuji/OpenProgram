"""Project editing persists metadata without changing bindings or repository files."""
import asyncio
import json

from openprogram.state.store.project import project_store as store
from openprogram.interfaces.server.websocket_actions import project as actions
from tests.support.conversations import put_in_project, use_state


class WS:
    def __init__(self):
        self.sent = []

    async def send_text(self, message):
        self.sent.append(json.loads(message))


def test_edit_project_round_trip_and_validation(tmp_path, monkeypatch):
    use_state(monkeypatch, tmp_path / "state")
    main = tmp_path / "main"
    extra = tmp_path / "extra"
    main.mkdir()
    extra.mkdir()
    project = store.resolve_project(main)
    put_in_project("existing", project.id)
    ws = WS()
    asyncio.run(actions.ACTIONS["update_project"](ws, {
        "project_id": project.id,
        "patch": {"name": "Renamed", "icon": "🔬", "description": "Research", "source_folders": [str(extra), str(extra)]},
    }))
    result = ws.sent[0]["data"]
    assert result["ok"] is True
    assert result["project"]["name"] == "Renamed"
    assert result["project"]["source_folders"] == [str(extra)]
    saved = store.get_project(project.id)
    assert saved.icon == "🔬" and saved.description == "Research"
    assert saved.path == str(main) and store.conversation_ids(project.id) == ["existing"]
    assert not (main / ".git").exists()
    before = (tmp_path / "state" / "projects" / project.id / "project.json").read_text()
    for patch in ({"name": " "}, {"source_folders": ["relative"]}, {"source_folders": [str(extra / "missing")]}, {"path": str(extra)}, {"icon": "x" * 33}):
        ws = WS()
        asyncio.run(actions.ACTIONS["update_project"](ws, {"project_id": project.id, "patch": patch}))
        assert ws.sent[0]["data"]["ok"] is False
        assert (tmp_path / "state" / "projects" / project.id / "project.json").read_text() == before
    ws = WS()
    asyncio.run(actions.ACTIONS["update_project"](ws, {"project_id": project.id, "patch": {"source_folders": []}}))
    assert ws.sent[0]["data"]["ok"] is True
    assert store.get_project(project.id).source_folders == []


def test_source_folders_are_defaults_not_overrides(tmp_path, monkeypatch):
    from openprogram.runtime.context import session_database
    from openprogram.runtime.conversation.session_settings import session_config
    use_state(monkeypatch, tmp_path / "state")
    project = store.resolve_project(tmp_path)
    store.update_project(project.id, {"source_folders": [str(tmp_path.parent)]})
    put_in_project("chat", project.id)
    row = {"id": "chat", "project_id": project.id}
    class DB:
        conversations_path = tmp_path / "state" / "conversations"
        def get_session(self, _):
            return dict(row)
        def update_session(self, _, **fields):
            row.update(fields)
    monkeypatch.setattr(session_database, "default_db", lambda: DB())
    config = session_config.save_session_run_config("chat", agent_id="agent")
    assert config.additional_working_dirs == [str(tmp_path.parent)]
    config = session_config.save_session_run_config("chat", agent_id="agent", additional_working_dirs=[])
    assert config.additional_working_dirs == []
    assert session_config.save_session_run_config("chat", agent_id="agent").additional_working_dirs == []


def test_explicit_default_project_name_survives_legacy_backfill(tmp_path, monkeypatch):
    use_state(monkeypatch, tmp_path / "state")
    project = store.get_default_project()
    store.update_project(project.id, {"name": "Default"})
    assert store.get_default_project().name == "Default"


def test_rename_project_ws_validation_and_http(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from openprogram.interfaces.server.routes import projects as project_routes

    use_state(monkeypatch, tmp_path / "state")
    folder = tmp_path / "repo"
    folder.mkdir()
    project = store.resolve_project(folder)

    ws = WS()
    asyncio.run(actions.ACTIONS["rename_project"](ws, {"project_id": project.id, "name": "  New Name  "}))
    data = ws.sent[0]["data"]
    assert data["ok"] is True
    assert data["project"]["name"] == "New Name"
    assert store.get_project(project.id).custom_name is True

    for bad_name in ("", "   ", "x" * 201, None, 123):
        ws = WS()
        asyncio.run(actions.ACTIONS["rename_project"](ws, {"project_id": project.id, "name": bad_name}))
        assert ws.sent[0]["data"]["ok"] is False

    monkeypatch.setattr(project_routes, "_require_project_owner", lambda *a, **kw: ({"id": "owner"}, None))
    app = FastAPI()
    project_routes.register(app)
    client = TestClient(app)

    resp = client.post(f"/api/projects/{project.id}/rename", json={"name": "HTTP Name"})
    assert resp.status_code == 200
    assert resp.json()["ok"] is True
    assert resp.json()["project"]["name"] == "HTTP Name"

    bad = client.post(f"/api/projects/{project.id}/rename", json={"name": "   "})
    assert bad.status_code == 400
    assert bad.json()["ok"] is False

    missing = client.post("/api/projects/does-not-exist/rename", json={"name": "Nope"})
    assert missing.status_code == 404


def test_list_projects_includes_updated_at_with_ctime_fallback(tmp_path, monkeypatch):
    import types
    from openprogram.runtime.context import session_database
    from openprogram.runtime.permissions.authority import owner_authority

    p_with_sessions = types.SimpleNamespace(id="p1", name="Active", path="/tmp/a", is_default=False, status="active", created_at=100.0)
    p_empty = types.SimpleNamespace(id="p2", name="Fresh", path="/tmp/b", is_default=False, status="active", created_at=250.0)
    default = types.SimpleNamespace(id="default", name="Default", path="/home/u", is_default=True, status="active", created_at=50.0)
    monkeypatch.setattr(store, "get_default_project", lambda: default)
    monkeypatch.setattr(store, "list_projects", lambda: [default, p_with_sessions, p_empty])
    monkeypatch.setattr(store, "conversations_by_project", lambda _projects=None: {"default": [], "p1": ["s1"], "p2": []})
    monkeypatch.setattr(session_database, "default_db", lambda: types.SimpleNamespace(catalog=types.SimpleNamespace(
        shown=lambda: {"s1"},
        shown_by_project=lambda: [("p1", False, 1)],
        latest_by_project=lambda: {"p1": 500_000, None: 300_000},
    )))

    ws = WS()
    ws.scope = {"state": {"authority": owner_authority("owner/install/0123456789abcdef")}}
    asyncio.run(actions.handle_list_projects(ws, {}))
    by_id = {p["id"]: p for p in ws.sent[0]["data"]["projects"]}
    assert by_id["p1"]["updated_at"] == 500.0
    assert by_id["p2"]["updated_at"] == 250.0
    assert by_id["default"]["updated_at"] == 300.0
