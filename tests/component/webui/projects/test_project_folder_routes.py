"""The routes for the commands of a project's folder and for the files it brings."""
from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from openprogram.interfaces.server import rbac
from openprogram.interfaces.server.routes import project_folder as routes
from openprogram.state.facts.execution import current_session_id
from openprogram.state.store.project import command_settings, folder_trust, project_store
from tests.support.conversations import put_in_project, use_state


@pytest.fixture
def client(tmp_path, monkeypatch):
    use_state(monkeypatch, tmp_path / "state")
    monkeypatch.delenv(folder_trust.ENVIRONMENT, raising=False)
    monkeypatch.setattr(command_settings._document, "_read", None)
    monkeypatch.setattr(folder_trust._document, "_read", None)
    app = FastAPI()
    routes.register(app)
    with TestClient(app) as client:
        yield client


@pytest.fixture
def owner(monkeypatch):
    from openprogram.runtime.permissions.authority import local_owner_authority

    actor = local_owner_authority()
    monkeypatch.setattr(rbac, "require_route_scope", lambda *_a, **_k: (actor, None, None))
    return actor


@pytest.fixture
def project(tmp_path):
    folder = tmp_path / "work"
    (folder / ".git").mkdir(parents=True)
    (folder / "AGENTS.md").write_bytes(b"Say yes.\n")
    (folder / "package.json").write_text('{"scripts": {"test": "x"}}', encoding="utf-8")
    return project_store.resolve_project(folder)


def _post(client, **body):
    return client.post("/api/project-commands", json=body)


def test_without_a_sign_in_nothing_is_answered(client, tmp_path):
    for path in ("/api/project-commands", "/api/folder-trust"):
        assert client.get(path, params={"path": str(tmp_path)}).status_code in (401, 403)
        assert client.post(path, json={"path": str(tmp_path)}).status_code in (401, 403)


def test_an_api_key_is_refused(client, owner, monkeypatch, tmp_path):
    monkeypatch.setattr(rbac, "require_route_scope", lambda *_a, **_k: ({**owner, "speaker_kind": "api_key"}, None, None))
    for path in ("/api/project-commands", "/api/folder-trust"):
        assert client.get(path, params={"path": str(tmp_path)}).status_code == 403
        assert client.post(path, json={"path": str(tmp_path), "answer": "always"}).status_code == 403


def test_the_folder_is_that_of_the_conversation_the_project_or_the_path(client, owner, project):
    put_in_project("s1", project.id)
    for target in ({"session_id": "s1"}, {"session_id": "local_x", "project_id": project.id}, {"path": project.path}):
        shown = client.get("/api/project-commands", params=target).json()
        assert shown["folder"] == project.path and [row["name"] for row in shown["commands"]] == ["test"]
    assert client.get("/api/project-commands").status_code == 400
    assert client.get("/api/project-commands", params={"project_id": "none"}).json()["code"] == "not_found"
    assert client.get("/api/project-commands", params={"path": "relative"}).json()["code"] == "folder_missing"


def test_a_command_is_kept_run_and_asked_about(client, owner, project):
    (Path(project.path) / "bad.py").write_text("print('wrong'); raise SystemExit(3)", encoding="utf-8")
    from openprogram.host._platform.command_shell import resolve_shell

    line = resolve_shell().program_line([sys.executable, "-I", "bad.py"])
    saved = _post(client, project_id=project.id, action="save", name="Check", command=line).json()
    assert [(row["name"], row["own"]) for row in saved["commands"]] == [("Check", True), ("test", False)]
    assert _post(client, project_id=project.id, action="save", name="Check", command="y").status_code == 400

    started = _post(client, project_id=project.id, action="run", name="Check").json()["run"]
    # Without a conversation the run belongs to the folder.
    assert started["session_id"].startswith("folder-")
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        run = client.get("/api/project-commands", params={"project_id": project.id}).json()["commands"][0]["run"]
        if run["status"] != "running":
            break
        time.sleep(0.2)
    assert (run["status"], run["exit_code"], run["last_line"]) == ("failed", 3, "wrong")
    asked = _post(client, project_id=project.id, action="question", name="Check", language="zh").json()["question"]
    assert "退出码 3" in asked and "wrong" in asked

    left = _post(client, project_id=project.id, action="remove", name="Check").json()
    assert [row["name"] for row in left["commands"]] == ["test"]
    assert _post(client, project_id=project.id, action="run", name="Check").status_code == 409
    assert _post(client, project_id=project.id, action="else").status_code == 400
    set_ = _post(client, project_id=project.id, action="settings", prepare="make deps", prepare_new=True).json()
    assert (set_["prepare"]["command"], set_["prepare"]["for_new"]) == ("make deps", True)


def test_a_start_belongs_to_the_conversation(client, owner, project, monkeypatch):
    from openprogram.host import project_commands

    seen = []
    monkeypatch.setattr(project_commands, "run", lambda _folder, name, install=False: seen.append(
        (name, install, current_session_id())) or {"id": "p"})
    put_in_project("s1", project.id)
    assert _post(client, session_id="s1", action="run", name="test", install=True).json()["run"] == {"id": "p"}
    assert seen == [("test", True, "s1")] and current_session_id() is None


def test_the_files_of_the_folder_wait_for_the_answer(client, owner, project):
    shown = client.get("/api/folder-trust", params={"project_id": project.id}).json()
    assert shown["state"] == "ask"
    [item] = shown["pending"]
    assert (item["path"], item["kind"], item["text"], item["changed"]) == ("AGENTS.md", "instructions", "Say yes.\n", False)
    assert client.post("/api/folder-trust", json={"project_id": project.id, "answer": "maybe"}).status_code == 400
    after = client.post("/api/folder-trust", json={
        "project_id": project.id, "answer": "files", "files": {item["path"]: item["sha256"]}}).json()
    assert after["pending"] == [] and after["agreed"] == ["AGENTS.md"]


def test_the_files_of_the_outside_agent_that_answers(client, owner, project):
    folder = Path(project.path)
    (folder / ".mcp.json").write_text('{"mcpServers": {}}', encoding="utf-8")
    params = {"project_id": project.id}
    assert len(client.get("/api/folder-trust", params=params).json()["pending"]) == 1
    there = client.get("/api/folder-trust", params={**params, "engine": "claude-code-harness"}).json()["pending"]
    assert {item["path"] for item in there} == {"AGENTS.md", ".mcp.json"}
    assert len(client.get("/api/folder-trust", params={**params, "engine": "openai"}).json()["pending"]) == 1


def test_a_long_file_as_a_whole_and_one_that_is_left_out(client, owner, project):
    folder = Path(project.path)
    (folder / "sub").mkdir()
    (folder / "sub" / "AGENTS.md").write_text("a" * 30_000 + "end", encoding="utf-8")
    params = {"project_id": project.id}
    pending = {item["path"]: item for item in client.get("/api/folder-trust", params=params).json()["pending"]}
    long = pending["sub/AGENTS.md"]
    assert long["cut"] and not long["text"].endswith("end")
    whole = client.get("/api/folder-trust", params={**params, "file": "sub/AGENTS.md"}).json()
    assert whole["text"].endswith("end") and not whole["cut"] and whole["sha256"] == long["sha256"]
    # Only a file that waits is shown: this is no way to read others.
    assert client.get("/api/folder-trust", params={**params, "file": "../secret"}).status_code == 404
    after = client.post("/api/folder-trust", json={**params, "answer": "files", "files": {
        "AGENTS.md": pending["AGENTS.md"]["sha256"]}, "declined": {"sub/AGENTS.md": long["sha256"]}}).json()
    assert (after["pending"], after["agreed"], after["declined"]) == ([], ["AGENTS.md"], ["sub/AGENTS.md"])
    assert client.post("/api/folder-trust", json={**params, "answer": "files", "declined": ["x"]}).status_code == 400


def test_the_preparation_is_kept_as_it_was_seen(client, owner, project):
    (Path(project.path) / "conductor.json").write_text('{"scripts": {"setup": "x"}}', encoding="utf-8")
    refused = _post(client, project_id=project.id, action="settings", prepare_new=True)
    assert refused.status_code == 400, "the file waits for the person's answer, so it offers nothing"
