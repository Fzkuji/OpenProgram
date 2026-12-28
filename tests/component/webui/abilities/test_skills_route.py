"""The skills API writes into the active instance's own folder, and shows a
project's skills until the person trusts them."""
from __future__ import annotations

import os
from types import SimpleNamespace

import pytest

from tests.support.conversations import put_in_project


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


@pytest.fixture
def site(tmp_path, monkeypatch):
    """The routes, asked by the owner or an API key, and one project with a skill."""
    import json
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    import openprogram.state.paths as paths
    from openprogram.extensions.skills import loader
    from openprogram.interfaces.server.routes.catalog import commands as commands_route
    from openprogram.interfaces.server.routes.catalog import skills as skills_route
    from openprogram.runtime.permissions.authority import owner_authority
    from openprogram.state.safeguards import extension_supply_chain as pins
    from openprogram.state.store.project import folder_trust, project_store
    from openprogram.state.user import config as user_config

    for module in (paths, pins):
        monkeypatch.setattr(module, "get_state_dir", lambda: tmp_path / "state")
    monkeypatch.delenv(folder_trust.ENVIRONMENT, raising=False)
    monkeypatch.setattr(folder_trust._document, "_read", None)
    (tmp_path / "state").mkdir(parents=True, exist_ok=True)
    (tmp_path / "state" / "config.json").write_text(
        json.dumps({"tools": {"review_new_folders": True}}), encoding="utf-8",
    )
    monkeypatch.setattr(user_config, "_config_cache", None)
    monkeypatch.setattr(loader, "_PLUGIN_SKILL_DIRS", {})
    monkeypatch.setattr(loader, "BUILTIN_DIR", tmp_path / "builtin")
    folder = (tmp_path / "work").resolve()
    skill = folder / "skills" / "deploy" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("---\nname: deploy\ndescription: Ships it\nallowed-tools: bash\n---\n\nrun it\n", encoding="utf-8")
    (skill.parent / "notes.txt").write_text("a note", encoding="utf-8")
    project = project_store.resolve_project(folder)
    put_in_project("s1", project.id)
    app = FastAPI()
    skills_route.register(app)
    commands_route.register(app)
    who = {"authority": owner_authority("owner/install/0123456789abcdef")}

    async def asked_by(scope, receive, send):
        scope.setdefault("state", {}).update(who)
        await app(scope, receive, send)

    return SimpleNamespace(client=TestClient(asked_by), project=project, skill=skill, who=who)


def test_a_projects_skill_is_shown_and_trusted_by_the_text_the_person_read(site):
    client, scope = site.client, {"project_id": site.project.id}
    assert client.get("/api/skills").json() == []
    (row,) = client.get("/api/skills", params=scope).json()
    assert (row["name"], row["source"], row["trusted"]) == ("deploy", "project", False)
    assert client.get("/api/skills", params={"session_id": "s1"}).json() == [row]
    menu = client.get("/api/commands", params={"session_id": "s1"}).json()
    assert "deploy" not in {c["name"] for c in menu["commands"]}
    assert [s["name"] for s in menu["untrusted_skills"]] == ["deploy"]

    detail = client.get("/api/skills/deploy", params=scope).json()
    assert detail["text"] == site.skill.read_text(encoding="utf-8"), "the front matter is shown too"
    note = client.get("/api/skills/deploy/file", params={**scope, "path": "notes.txt"})
    assert note.json()["content"] == "a note"

    # It changes while the person reads: what they read is not what is there.
    site.skill.write_text(site.skill.read_text(encoding="utf-8") + "and more\n", encoding="utf-8")
    refused = client.post("/api/skills/deploy/trust", json={**scope, "sha256": detail["sha256"]})
    assert refused.status_code == 409 and refused.json()["code"] == "skill_changed"
    assert client.post("/api/skills/deploy/trust", json=scope).status_code == 409, "no text named, none trusted"
    fresh = client.get("/api/skills/deploy", params=scope).json()
    assert client.post("/api/skills/deploy/trust", json={**scope, "sha256": fresh["sha256"]}).status_code == 200
    assert client.get("/api/skills", params=scope).json()[0]["trusted"] is True
    menu = client.get("/api/commands", params=scope).json()
    assert "deploy" in {c["name"] for c in menu["commands"]} and menu["untrusted_skills"] == []
    drafted = client.post("/api/commands/invoke", json={"text": "/deploy", "session_id": "draft", **scope}).json()
    assert drafted["ok"] and "run it" in drafted["rendered"]

    # The person's own edit of a trusted skill stays trusted; trust can be taken back.
    text = fresh["text"].replace("run it", "run this") if "text" in fresh else ""
    edited = client.put("/api/skills/deploy", params=scope, json={"content": text.replace("\n", "\r\n")})
    assert edited.status_code == 200
    assert client.get("/api/skills", params=scope).json()[0]["trusted"] is True
    assert client.post("/api/skills/deploy/trust", json={**scope, "trusted": False}).status_code == 200
    assert client.get("/api/skills", params=scope).json()[0]["trusted"] is False


def test_an_edit_does_not_make_a_skill_trusted(site):
    scope = {"project_id": site.project.id}
    assert site.client.put("/api/skills/deploy", params=scope, json={"content": "---\nname: deploy\n---\nx"}).status_code == 200
    assert site.client.get("/api/skills", params=scope).json()[0]["trusted"] is False


def test_an_api_key_cannot_trust_or_change_a_skill(site):
    from openprogram.interfaces.server.rbac import get_api_key_store, reset_api_key_store

    reset_api_key_store()
    try:
        key, _record = get_api_key_store().issue_key(name="reader", scopes=["chat:read", "projects:read", "projects:write"])
        site.who["authority"] = get_api_key_store().authenticate(key)
        sha = "0" * 64
        scope = {"project_id": site.project.id}
        assert site.client.post("/api/skills/deploy/trust", json={**scope, "sha256": sha}).status_code == 403
        assert site.client.put("/api/skills/deploy", params=scope, json={"content": "x"}).status_code == 403
        assert site.client.delete("/api/skills/deploy", params=scope).status_code == 403
        assert site.client.post("/api/skills/deploy/toggle", json={"enabled": False}).status_code == 403
        assert site.client.post("/api/skills", json={"name": "mine"}).status_code == 403
    finally:
        reset_api_key_store()
    assert site.skill.is_file()


def test_slash_skill_names_the_reason_for_a_skill_that_is_not_trusted(site):
    from openprogram.extensions.skills import loader, trust
    from openprogram.interfaces.server.websocket_actions.chat.turn_request import _ChatRequest
    from openprogram.interfaces.server.websocket_actions.chat.turn_skill import _expand_skill_command

    def ask():
        request = _ChatRequest(
            cmd={}, text="/skill deploy now", session_id="s1", agent_id="main", thinking_effort=None,
            tools_flag=None, web_search_flag=None, permission_mode=None, sandbox_flag=None,
            surface_ref=None, service_tier=None, response_format=None, attachments=None)
        return _expand_skill_command(request), request

    refusal, request = ask()
    assert refusal[0] == "skill_untrusted" and request.skill_activation is None
    trust.trust(next(s for s in loader.all_skills(site.project.path) if s.name == "deploy"))
    refusal, request = ask()
    assert refusal is None and "run it" in request.skill_activation
    loader.set_disabled_names({"deploy"})
    assert ask()[0][0] == "skill_blocked"


def test_deleting_a_skill_leaves_the_others_beside_it(site):
    root = site.skill.parents[1]
    (root / "SKILL.md").write_text("---\nname: whole\n---\nx", encoding="utf-8")
    inner = site.skill.parent / "canary" / "SKILL.md"
    inner.parent.mkdir()
    inner.write_text("---\nname: canary\n---\nx", encoding="utf-8")

    def delete(name):
        assert site.client.delete(f"/api/skills/{name}", params={"project_id": site.project.id}).status_code == 200

    delete("whole")
    assert not (root / "SKILL.md").exists() and site.skill.is_file()
    delete("deploy")
    assert not site.skill.exists() and inner.is_file()
    delete("deploy/canary")
    assert not inner.parent.exists()


def test_switches_and_pins_made_at_once_all_count(site):
    from concurrent.futures import ThreadPoolExecutor

    from openprogram.extensions.skills import loader
    from openprogram.state.safeguards.extension_supply_chain import ExtensionSupplyChainStore

    path = site.skill.parents[3] / "state" / "extension-pins.json"

    def switch(i):
        return site.client.post(f"/api/skills/s{i}/toggle", json={"enabled": False}).status_code

    def pin(i):
        # Each store stands for a process: only the lock on the file is shared.
        ExtensionSupplyChainStore(path).record_pin("skill", f"p{i}", "a" * 64)

    with ThreadPoolExecutor(8) as pool:
        assert set(pool.map(switch, range(40))) == {200}
        list(pool.map(pin, range(40)))
    assert loader.disabled_names() == {f"s{i}" for i in range(40)}
    store = ExtensionSupplyChainStore(path)
    assert all(store.get_pin("skill", f"p{i}") for i in range(40))


def _client(root, tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from openprogram.extensions.skills import loader
    from openprogram.interfaces.server.routes.catalog import skills as skills_route
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(loader, "user_dir", lambda: root)
    monkeypatch.setattr(loader, "_source_dirs", lambda project=None: [("user", root)])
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
    monkeypatch.setattr(loader, "_source_dirs", lambda project=None: [("user", root)])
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
