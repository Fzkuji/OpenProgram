"""``same_as`` in the project list, the action that stores a choice, and the mesh's fingerprint."""
from __future__ import annotations

import asyncio
import json
import os
import subprocess

import pytest

from openprogram.interfaces.server.remote_machines import links, mesh_bridge
from openprogram.interfaces.server.websocket_actions import project as ws_project
from openprogram.state.mesh_state import MeshStateStore
from openprogram.state.store.project import project_store as store, registry


class WS:
    def __init__(self):
        self.sent = []

    async def send_text(self, message):
        self.sent.append(json.loads(message))


@pytest.fixture
def work(tmp_path, monkeypatch):
    state = tmp_path / "state"
    state.mkdir()
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: state)
    monkeypatch.setattr(ws_project, "_alive_session_ids", lambda: set())
    return tmp_path / "work"


def repository(folder, name):
    (folder / ".git").mkdir(parents=True)
    (folder / ".git/config").write_text(f'[remote "origin"]\n\turl = git@github.com:owner/{name}.git\n')
    return folder


def rows():
    return {row["id"]: row for row in ws_project._projects_snapshot(None)["projects"]}


def test_listing_150_projects_starts_no_process_and_reads_no_folder(work, monkeypatch):
    with registry.changing():
        for index in range(150):
            folder = repository(work / f"p{index}", f"n{index}")
            registry.save(store.Project(id=f"id{index}", name="same", path=str(folder)).to_dict())
    store.refresh_repositories()
    touched = []

    def recording(real):
        def call(path, *args, **kwargs):
            touched.append(str(path))
            return real(path, *args, **kwargs)
        return call

    def no_process(*args, **kwargs):
        raise AssertionError("a process was started")

    monkeypatch.setattr(subprocess, "Popen", no_process)
    for name in ("stat", "lstat", "scandir", "listdir", "open"):
        monkeypatch.setattr(os, name, recording(getattr(os, name)))
    monkeypatch.setattr("builtins.open", recording(open))
    found = rows()
    assert not [path for path in touched if path.startswith(str(work))]
    assert found["id149"]["same_as"] == "git:github.com/owner/n149"
    assert found["default"]["same_as"] == "home"
    assert len({row["same_as"] for row in found.values()}) == 151


def test_the_choice_is_stored_by_update_project_and_told_to_every_page(work, monkeypatch):
    told = []
    monkeypatch.setattr(ws_project, "_projects_changed", lambda project_id=None: told.append(project_id))
    project = store.resolve_project(repository(work / "a", "name"))

    def choose(choice):
        ws = WS()
        asyncio.run(ws_project.ACTIONS["update_project"](
            ws, {"project_id": project.id, "patch": {"same_as_choice": choice}}))
        return ws.sent[0]["data"]

    separate = choose("separate")
    assert (separate["project"]["same_as"], separate["project"]["same_as_choice"]) == ("", "separate")
    assert choose("chosen:5f1c")["project"]["same_as"] == "chosen:5f1c"
    assert choose("")["project"]["same_as"] == "git:github.com/owner/name"
    assert told == [project.id] * 3
    assert choose("https://user:secret@github.com/o/n")["ok"] is False
    assert len(told) == 3


def test_the_check_behind_the_list_tells_pages_of_a_new_origin(work, monkeypatch):
    told = []
    monkeypatch.setattr(ws_project, "_projects_changed", lambda project_id=None: told.append(project_id))
    folder = work / "a"
    folder.mkdir(parents=True)
    project = store.resolve_project(folder)
    ws_project._reconcile_projects()
    assert told == []
    repository(folder, "name")
    ws_project._reconcile_projects()
    assert told == [None] and rows()[project.id]["same_as"] == "git:github.com/owner/name"


def test_a_linked_computer_keeps_its_value(work, monkeypatch):
    monkeypatch.setattr(links, "_projects", {
        "m": [{"id": "x", "session_ids": [], "same_as": "home", "is_default": True}, {"id": "old", "session_ids": []}]})
    found = rows()
    assert found["@m/x"]["same_as"] == "home"
    assert "same_as" not in found["@m/old"]  # an older OpenProgram: never merged


def test_the_mesh_fingerprint_is_the_same_value(work, tmp_path, monkeypatch):
    mesh = MeshStateStore(tmp_path / "mesh.db")
    try:
        node = mesh.get_identity().node_id
        project = store.resolve_project(repository(work / "a", "name"))
        given = [{"project_id": project.id, "name": "a", "repo_fingerprint": "made-up"},
                 {"project_id": "elsewhere", "name": "b", "repo_fingerprint": "git:b"}]
        mesh.upsert_projects(node, mesh_bridge.with_repo_fingerprints(given))

        def fingerprints():
            return {row["project_id"]: row["repo_fingerprint"] for row in mesh.list_unified_projects()}

        assert fingerprints() == {project.id: "git:github.com/owner/name", "elsewhere": "git:b"}
        monkeypatch.setattr(mesh_bridge, "active_mesh_store", lambda: mesh)
        store.update_project(project.id, {"same_as_choice": "separate"})
        mesh_bridge.refresh_repo_fingerprints()
        assert fingerprints() == {project.id: None, "elsewhere": "git:b"}
        assert mesh.refresh_local_repo_fingerprints(store.same_as_by_project()) == 0
        # The other computer hears that there is none, instead of keeping the last one.
        peer = mesh.export_delta_snapshot()["projects"]
        assert {row["project_id"]: row["repo_fingerprint"] for row in peer} == {project.id: "", "elsewhere": "git:b"}
    finally:
        mesh.close()
