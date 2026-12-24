"""The rule files other agents have in a project: listed, chosen, and part of that project's prompt only."""
from __future__ import annotations

from types import SimpleNamespace

from fastapi import FastAPI
import pytest
from starlette.testclient import TestClient

from openprogram.interfaces.server.routes import projects as routes
from openprogram.runtime.context.prompt_assembly import agents_md, project_rules
from openprogram.runtime.execution import run_control
from tests.support.conversations import put_in_project


@pytest.fixture
def project(tmp_path, monkeypatch):
    import openprogram.state.paths as paths
    from openprogram.state.store.project import project_store

    monkeypatch.setattr(paths, "get_state_dir", lambda: tmp_path / "state")
    folder = tmp_path / "work"

    def write(name, text):
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).write_text(text, encoding="utf-8")

    write("AGENTS.md", "Agents say.\n")
    write("CLAUDE.md", "@AGENTS.md\n")
    write(".claude/rules/api.md", "---\npaths:\n  - src/api/**/*.{ts,tsx}\n---\nValidate input.\n")
    write(".cursorrules", "Always tabs.\n")
    write(".cursor/rules/db.mdc", "---\ndescription: Database work\nalwaysApply: false\n---\nUse migrations.\n")
    write(".cursor/rules/all.mdc", "---\nglobs: *.md\nalwaysApply: true\n---\nNo emojis.\n")
    write(".github/instructions/py.instructions.md", '---\napplyTo: "**/*.py"\n---\nType hints.\n')
    write("src/api/a.ts", "x")
    write("src/b.py", "x")
    made = project_store.resolve_project(folder)
    put_in_project("s-work", made.id)
    (tmp_path / "other").mkdir()
    put_in_project("s-other", project_store.resolve_project(tmp_path / "other").id)
    return SimpleNamespace(id=made.id, folder=folder.resolve())


def _in(session, run):
    token = run_control.set_current_session_id(session)
    try:
        return run()
    finally:
        run_control.reset_current_session_id(token)


def test_what_there_is_and_when_each_applies(project):
    found = {rule.path: rule for rule in project_rules.available(project.folder)}
    # CLAUDE.md only points at AGENTS.md, which is read anyway.
    assert set(found) == {".claude/rules/api.md", ".cursorrules", ".cursor/rules/db.mdc", ".cursor/rules/all.mdc",
                          ".github/instructions/py.instructions.md"}
    assert {path: rule.applies for path, rule in found.items()} == {
        ".claude/rules/api.md": "files", ".cursorrules": "always", ".cursor/rules/db.mdc": "described",
        ".cursor/rules/all.mdc": "always", ".github/instructions/py.instructions.md": "files"}
    api = found[".claude/rules/api.md"]
    assert project_rules.matches(api, "src/api/a.ts") and project_rules.matches(api, "src/api/x/b.tsx")
    assert not project_rules.matches(api, "src/b.ts") and not project_rules.matches(api, "src/api/a.js")
    assert project_rules.matches(found[".github/instructions/py.instructions.md"], "deep/er/b.py")


@pytest.mark.parametrize("path, head, applies", [
    (".windsurf/rules/a.md", "trigger: always_on", "always"),
    (".windsurf/rules/a.md", "trigger: model_decision\ndescription: Release work", "described"),
    (".windsurf/rules/a.md", "trigger: manual\ndescription: Release work", "described"),
    (".windsurf/rules/a.md", "trigger: glob\nglobs: *.py", "files"),
    (".windsurf/rules/a.md", "title: Style", "always"),
    # A file rule whose files are missing is not for everything.
    (".windsurf/rules/a.md", "trigger: glob\nglobs:", "described"),
    (".github/instructions/a.instructions.md", "description: Database work", "described"),
    (".claude/rules/a.md", "description: Style", "always"),
])
def test_a_rule_applies_as_its_own_agent_applies_it(tmp_path, path, head, applies):
    (tmp_path / path).parent.mkdir(parents=True)
    (tmp_path / path).write_text(f"---\n{head}\n---\nPublish on Fridays.\n", encoding="utf-8")
    rule = project_rules.read(tmp_path, path)
    assert rule.applies == applies
    assert "manual" not in head or not rule.about


def test_only_chosen_rules_reach_the_model_and_only_in_that_project(project):
    prompt = lambda session: _in(session, lambda: agents_md.system_prompt_block(project.folder))  # noqa: E731
    assert "Always tabs." not in prompt("s-work")
    project_rules.choose(project.id, [".cursorrules", ".cursor/rules/db.mdc", ".claude/rules/api.md"], True)
    text = prompt("s-work")
    assert "Agents say." in text and "Always tabs." in text and "Validate input." not in text
    assert "db.mdc: Database work" in text and "Use migrations." not in text
    assert "Always tabs." not in prompt("s-other")

    touch = lambda name, seen: _in("s-work", lambda: agents_md.nested_for(  # noqa: E731
        "read", {"file_path": str(project.folder / name)}, seen, cwd=project.folder))
    paths, attached = touch("src/api/a.ts", set())
    assert "Validate input." in attached and paths == [str(project.folder / ".claude/rules/api.md")]
    assert touch("src/api/a.ts", set(paths)) == ([], "") and touch("src/b.py", set()) == ([], "")

    (project.folder / ".cursorrules").write_text("Now spaces.\n", encoding="utf-8")
    assert "Now spaces." in prompt("s-work")
    project_rules.choose(project.id, [".cursorrules"], False)
    assert "Now spaces." not in prompt("s-work")


def test_the_project_page_lists_and_switches_them(project, monkeypatch):
    refused = []
    monkeypatch.setattr(routes, "_require_project_owner", lambda request, **_: ({}, refused[0] if refused else None))
    app = FastAPI()
    routes.register(app)
    client = TestClient(app)
    url = f"/api/projects/{project.id}/rule-files"
    files = {row["path"]: row for row in client.get(url).json()["files"]}
    assert not any(row["used"] for row in files.values()) and files[".cursorrules"]["owner"] == "Cursor"
    answer = client.post(url, json={"path": ".cursorrules", "used": True}).json()
    assert {row["path"] for row in answer["files"] if row["used"]} == {".cursorrules"}
    (project.folder / ".cursorrules").unlink()
    row = next(r for r in client.get(url).json()["files"] if r["path"] == ".cursorrules")
    assert row["missing"] and row["used"]
    assert client.post(url, json={"path": ".cursorrules", "used": False}).json()["files"]
    assert project_rules.chosen_paths(project.id) == []
    assert client.post(url, json={"path": ".cursorrules"}).status_code == 400
    assert client.get("/api/projects/none/rule-files").status_code == 404


def test_a_path_that_leads_out_of_the_project_is_not_read(project, tmp_path):
    (tmp_path / "outside.md").write_text("secret", encoding="utf-8")
    assert project_rules.read(project.folder, "../outside.md") is None
    assert project_rules.read(project.folder, ".claude/rules/../../../outside.md") is None
