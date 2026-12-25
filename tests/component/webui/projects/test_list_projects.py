"""list_projects wire contract — ``session_ids`` must be alive-filtered
and ``session_count`` must agree with it."""
from __future__ import annotations

import asyncio
import json
import types

import pytest

from openprogram.runtime.context import session_database
from openprogram.runtime.permissions.authority import owner_authority
from openprogram.state.store.project import project_store
from openprogram.interfaces.server.websocket_actions import project as ws_project
from tests.support.conversations import put_in_project, save_projects, use_state


class _FakeWS:
    def __init__(self):
        self.sent = []
        self.scope = {
            "state": {
                "authority": owner_authority("owner/install/0123456789abcdef"),
            },
        }

    async def send_text(self, text):
        self.sent.append(json.loads(text))


@pytest.fixture
def fake_registry(tmp_path, monkeypatch: pytest.MonkeyPatch):
    p1 = types.SimpleNamespace(id="p1", name="Alpha", path="/tmp/alpha", is_default=False, status="ready")
    default = types.SimpleNamespace(id="default", name="Default", path="/home/u", is_default=True, status="ready")
    monkeypatch.setattr(project_store, "get_default_project", lambda: default)
    monkeypatch.setattr(project_store, "list_projects", lambda: [default, p1])
    monkeypatch.setattr(project_store, "conversations_by_project",
                        lambda _projects=None: {"default": [], "p1": ["s-live", "s-dead", "s-live2"]})
    monkeypatch.setattr(session_database, "default_db", lambda: types.SimpleNamespace(catalog=types.SimpleNamespace(
        shown=lambda: {"s-live", "s-live2"}, shown_by_project=lambda: [("p1", False, 1), ("p1", True, 1)])))
    return p1


def test_the_conversations_of_projects_that_were_just_listed_need_no_second_look(monkeypatch):
    from openprogram.state.store.project import registry

    monkeypatch.setattr(project_store, "_catalog", lambda: types.SimpleNamespace(
        owners=lambda: {"a": "p1", "b": "gone", "c": None}))
    listed = [types.SimpleNamespace(id="default"), types.SimpleNamespace(id="p1")]
    monkeypatch.setattr(registry, "rows", lambda: pytest.fail("the projects were read again"))
    assert project_store.conversations_by_project(listed) == {"default": ["b", "c"], "p1": ["a"]}
    monkeypatch.setattr(registry, "rows", lambda: {"default": {}, "p1": {}})
    assert project_store.conversations_by_project() == {"default": ["b", "c"], "p1": ["a"]}


def test_projects_list_session_ids_alive_filtered(fake_registry):
    ws = _FakeWS()
    asyncio.run(ws_project.handle_list_projects(ws, {}))
    frame = ws.sent[0]
    assert frame["type"] == "projects_list"
    by_id = {p["id"]: p for p in frame["data"]["projects"]}
    p1 = by_id["p1"]
    assert p1["session_ids"] == ["s-live", "s-live2"]  # s-dead dropped
    assert p1["session_count"] == 2                    # count == len(ids)
    assert p1["unarchived_session_count"] == 1
    assert by_id["default"]["session_ids"] == []
    assert by_id["default"]["is_default"] is True


def test_projects_list_registry_error_is_not_authoritative_empty(monkeypatch):
    monkeypatch.setattr(
        project_store, "get_default_project",
        lambda: (_ for _ in ()).throw(RuntimeError("registry unavailable")),
    )
    ws = _FakeWS()

    asyncio.run(ws_project.handle_list_projects(ws, {"session_id": "s1"}))

    data = ws.sent[0]["data"]
    assert data["status"] == "error"
    assert data["error_code"] == "PROJECT_REGISTRY_UNAVAILABLE"
    assert data["session_id"] == "s1"
    assert data["projects"] is None


def test_remove_project_action_hides_entry_and_preserves_registry(
    tmp_path, monkeypatch: pytest.MonkeyPatch,
):
    from openprogram.interfaces.server import server

    use_state(monkeypatch, tmp_path)
    before = {"proj_keep": {"id": "proj_keep", "name": "Keep"}, "proj_remove": {"id": "proj_remove", "name": "Preserve"}}
    save_projects(*before.values())
    put_in_project("s1", "proj_remove")

    ws = _FakeWS()
    asyncio.run(server._handle_ws_command(ws, {
        "action": "remove_project",
        "project_id": "proj_remove",
    }))

    assert [f["type"] for f in ws.sent] == ["remove_project_result"]
    assert ws.sent[0]["data"]["ok"] is True
    after = {id: json.loads((tmp_path / "projects" / id / "project.json").read_text(encoding="utf-8")) for id in before}
    assert after["proj_keep"] == before["proj_keep"]
    assert (after["proj_remove"]["name"], after["proj_remove"]["hidden"]) == ("Preserve", True)
    assert project_store.conversation_ids("proj_remove") == ["s1"]
    assert "remove_project" in ws_project.ACTIONS
    assert "remove_project" in server.WS_ACTIONS
