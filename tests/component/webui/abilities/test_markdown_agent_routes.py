"""The server's Agent routes on an Agent defined as a Markdown file, which is read-only."""
from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient

from openprogram.interfaces.server.routes.catalog import agents
from openprogram.runtime.agent_registry import manager, markdown_imports
from openprogram.state.safeguards import project_files


def test_the_server_answers_that_a_change_finds_no_saved_agent(tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir()
    writer = tmp_path / ".agents" / "agents" / "writer.md"
    writer.parent.mkdir(parents=True)
    writer.write_text("---\nname: Writer\ndescription: Writes docs.\n---\nWrite docs.\n", encoding="utf-8")
    monkeypatch.setattr("openprogram.state.worktree.context.current_worktree_path", lambda: str(tmp_path))
    monkeypatch.setattr(manager, "list_all", lambda: [manager.AgentSpec(id="main", name="Assistant")])
    for file in markdown_imports.project_files(tmp_path):
        project_files.trust(file.kind, file.path, file.sha256)
    assert "md:writer" in {spec.id for spec in markdown_imports.list_imports()}

    app = FastAPI()
    agents.register(app)
    client = TestClient(app, raise_server_exceptions=False)
    assert client.patch("/api/agents/md:writer", json={"name": "x", "expected_revision": 1}).status_code == 404
    assert client.post("/api/agents/md:writer/default").status_code == 404
    assert client.delete("/api/agents/md:writer").status_code == 204
    assert writer.exists()
