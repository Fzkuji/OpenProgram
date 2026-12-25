"""The WebSocket's file actions answer a key and a paired computer about the files of the projects alone."""
import asyncio
import json
import types
import uuid

import pytest

from openprogram.interfaces.server import rbac, server
from openprogram.interfaces.server.remote_machines import mesh_bridge
from openprogram.interfaces.server.server_runtime.websocket_dispatch import _run_command
from openprogram.interfaces.server.websocket_actions.files import websocket as file_actions
from openprogram.state.store.project import project_store

OWNER = {"speaker_kind": "owner", "authority_tier": "owner", "scopes": ["*"]}
KEY = {"speaker_kind": "api_key", "authority_tier": "paired", "principal_id": "user/script", "scopes": ["*"]}


class Socket:
    def __init__(self, authority):
        self.scope = {"type": "websocket", "state": {"authority": authority}}
        self.sent = []

    async def send_text(self, text):
        self.sent.append(json.loads(text))


@pytest.fixture
def home(tmp_path, monkeypatch):
    """The home folder, which is the home project, with the project ``p1`` in it."""
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "state"))
    folder = tmp_path / "home"
    (folder / "work").mkdir(parents=True)
    (folder / "salary.txt").write_text("1", encoding="utf-8")
    (folder / "work" / "a.txt").write_text("a", encoding="utf-8")
    projects = {
        name: types.SimpleNamespace(id=name, path=str(path), is_default=default, location_state="available", machine_id="")
        for name, path, default in (("default", folder, True), ("p1", folder / "work", False))}
    monkeypatch.setattr(project_store, "get_project", projects.get)
    monkeypatch.setattr(project_store, "list_projects", lambda: list(projects.values()))
    monkeypatch.setattr("openprogram.state.store.project.location.refresh_project_location", lambda _project_id: None)
    monkeypatch.setattr("openprogram.state.store.project.location.bound_execution_state", lambda _project: None)
    return folder


def ask(authority, action, **command):
    socket = Socket(authority)
    asyncio.run(_run_command(socket, {"action": action, "request_id": str(uuid.uuid4()), "path": "", **command}))
    return socket.sent[-1]


def test_every_file_action_is_among_those_that_refuse_the_home_project():
    assert rbac.WS_PROJECT_FILE_ACTIONS == set(file_actions.ACTIONS)


@pytest.mark.parametrize("action", sorted(file_actions.ACTIONS))
def test_a_key_reaches_no_file_of_the_home_project(home, monkeypatch, action):
    monkeypatch.setitem(server.WS_ACTIONS, action, _not_run)
    for project_id in ("default", " default "):
        answer = ask(KEY, action, project_id=project_id, path="salary.txt", idempotency_key=str(uuid.uuid4()))
        assert (answer["type"], answer["error"]) == ("error", "forbidden") and "home project" in answer["detail"]


async def _not_run(_socket, _command):
    raise AssertionError("the action ran")


def test_a_key_reads_the_files_of_a_project_and_nothing_outside_it(home):
    assert ask(KEY, "project_file_read", project_id="p1", path="a.txt")["data"]["content"] == "a"
    assert [row["name"] for row in ask(KEY, "project_file_tree", project_id="p1")["data"]["entries"]] == ["a.txt"]
    for outside in ("../salary.txt", str(home / "salary.txt")):
        answer = ask(KEY, "project_file_read", project_id="p1", path=outside)["data"]
        assert "content" not in answer and answer["error"]
        assert not ask(KEY, "project_file_tree", project_id="p1", path=outside)["data"].get("entries")
    # The person at this computer reads the home project.
    assert ask(OWNER, "project_file_read", project_id="default", path="salary.txt")["data"]["content"] == "1"


def test_a_paired_computer_reads_no_file_of_the_home_project(home):
    [refused] = asyncio.run(mesh_bridge.dispatch_local_ws_action_for_mesh(
        "node-b", "project_file_read", {"action": "project_file_read", "project_id": "default", "path": "salary.txt"},
        ("read_projects",)))
    assert refused["code"] == "forbidden" and "home project" in refused["error"]
