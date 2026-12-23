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
