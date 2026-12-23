"""The skills API writes into the active instance's own folder."""
from __future__ import annotations

import os

import pytest


def test_a_skill_made_in_the_ui_lands_in_this_instance(tmp_path, monkeypatch):
    # The server runs in the home folder; a UI-made skill must go to the
    # active profile's skills folder, not to <cwd>/skills shared by both instances.
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from openprogram.interfaces.server.routes.catalog import skills as skills_route
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("OPENPROGRAM_PROFILE", "dev")
    monkeypatch.chdir(tmp_path)
    app = FastAPI()
    skills_route.register(app)
    response = TestClient(app).post("/api/skills", json={"name": "notes/daily", "description": "d"})
    assert response.status_code == 200
    assert (tmp_path / ".openprogram-dev" / "skills" / "notes" / "daily" / "SKILL.md").is_file()
    assert not (tmp_path / "skills").exists()
    # A name some source already provides is refused, so a new copy is never shadowed.
    again = TestClient(app).post("/api/skills", json={"name": "notes/daily"})
    assert again.status_code == 409


def _client(root, tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from openprogram.extensions.skills import loader
    from openprogram.interfaces.server.routes.catalog import skills as skills_route
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(loader, "user_dir", lambda: root)
    monkeypatch.setattr(loader, "_source_dirs", lambda cwd=None: [("user", root)])
    app = FastAPI()
    skills_route.register(app)
    return TestClient(app)


def test_a_skill_whose_folder_is_called_file_is_found(tmp_path, monkeypatch):
    root = tmp_path / "skills"
    for name in ("notes", "notes/file"):
        (root / name).mkdir(parents=True)
        (root / name / "SKILL.md").write_text(f"---\nname: x\n---\n{name}\n", encoding="utf-8")
    client = _client(root, tmp_path, monkeypatch)
    assert client.get("/api/skills/notes/file").json()["name"] == "notes/file"
    assert client.get("/api/skills/notes%2Ffile").json()["name"] == "notes/file"
    for name in ("notes", "notes/file"):
        reply = client.get(f"/api/skills/{name}/file", params={"path": "SKILL.md"})
        assert reply.json()["content"].endswith(f"\n{name}\n")
    assert client.get("/api/skills/notes/file", params={"path": ""}).status_code == 404
    assert client.get("/api/skills/absent/file").status_code == 404


def test_a_skill_past_max_path_is_created(tmp_path, monkeypatch):
    from pathlib import Path
    root = tmp_path / "skills"
    name = "/".join(["a-long-folder-name-" + letter * 40 for letter in "abcd"])
    client = _client(root, tmp_path, monkeypatch)
    reply = client.post("/api/skills", json={"name": name, "description": "d"})
    assert reply.status_code == 200 and reply.json()["path"] == str(root / Path(name) / "SKILL.md")
    assert client.get(f"/api/skills/{name}").json()["description"] == "d"
    assert client.post("/api/skills", json={"name": name}).status_code == 409


@pytest.mark.skipif(os.name != "nt", reason="names other systems allow")
def test_a_name_windows_does_not_store_is_refused(tmp_path, monkeypatch):
    root = tmp_path / "skills"
    client = _client(root, tmp_path, monkeypatch)
    for name in ("v1.", "a/C:x", "a:b", "why?"):
        assert client.post("/api/skills", json={"name": name}).status_code == 400, name
    assert not root.exists()


def test_a_skill_past_max_path_is_edited_read_and_deleted(tmp_path, monkeypatch):
    from pathlib import Path

    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from openprogram.extensions.skills import loader
    from openprogram.host._platform.filesystem import deep_directory
    from openprogram.interfaces.server.routes.catalog import skills as skills_route
    root = tmp_path / "skills"
    name = "/".join(["a-long-folder-name-" + letter * 40 for letter in "abcd"])
    folder = deep_directory(root) / Path(name)
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text("---\nname: deep\n---\nold\n", encoding="utf-8")
    (folder / "notes.md").write_text("notes", encoding="utf-8")
    (tmp_path / "secret.md").write_text("secret", encoding="utf-8")
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(loader, "_source_dirs", lambda cwd=None: [("user", root)])
    app = FastAPI()
    skills_route.register(app)
    client = TestClient(app)
    url = f"/api/skills/{name}"
    assert client.get(f"{url}/file", params={"path": "notes.md"}).json()["content"] == "notes"
    assert client.get(f"{url}/file", params={"path": "../" * 5 + "secret.md"}).status_code == 400
    assert client.put(url, json={"content": "---\nname: deep\n---\nnew\n"}).status_code == 200
    assert (folder / "SKILL.md").read_text(encoding="utf-8").endswith("new\n")
    assert client.delete(url).status_code == 200
    assert not folder.exists()
