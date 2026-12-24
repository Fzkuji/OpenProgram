"""Directory references in the permission decision, the sandbox, the file
mention routes and the system context.

A read-only reference takes no write in any mode, Bypass included; a
writable one counts as a working directory for Accept edits and as a
writable root for the sandbox.
"""
from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from openprogram.models.providers.types import AgentTool, AgentToolResult
from openprogram.runtime.agent.turns.request import TurnRequest
from openprogram.runtime.permissions.authority import local_owner_authority
from openprogram.runtime.permissions.policy import permission_decision
from openprogram.state import directory_references as references


@pytest.fixture(autouse=True)
def state(tmp_path, monkeypatch):
    root = tmp_path / "state"
    root.mkdir()
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(root))
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.setenv("OPENPROGRAM_WORKDIR", str(work))
    monkeypatch.chdir(work)
    monkeypatch.setattr("openprogram.runtime.permissions.rule.load_merged_rules", lambda _sid: None)
    return root


@pytest.fixture
def docs(tmp_path):
    folder = tmp_path / "docs"
    (folder / "api").mkdir(parents=True)
    (folder / "api" / "auth.md").write_text("# auth", encoding="utf-8")
    return folder


def _tool(name: str) -> AgentTool:
    async def _exec(call_id, args, cancel, on_update):
        return AgentToolResult(content=[], details={})
    tool = AgentTool(name=name, description="", parameters={}, label=name, execute=_exec)
    tool._accept_edits_safe = True
    return tool


def _request(mode: str) -> TurnRequest:
    return TurnRequest(session_id="s", user_text="", agent_id="main", source="web",
                       permission_mode=mode, **local_owner_authority())


@pytest.mark.parametrize("mode", ["bypass", "acceptEdits", "ask", "auto"])
def test_no_mode_writes_into_a_read_only_reference(mode, docs):
    references.add_reference("docs", str(docs))
    decision = permission_decision(_tool("write"), _request(mode),
                                   {"file_path": str(docs / "api" / "auth.md"), "content": "x"})
    assert decision.outcome == "deny" and decision.code == "READ_ONLY_REFERENCE"
    assert "@docs" in decision.refusal.text


def test_a_patch_into_a_read_only_reference_is_refused(docs):
    references.add_reference("docs", str(docs))
    patch = f"*** Begin Patch\n*** Update File: {docs / 'api' / 'auth.md'}\n@@\n-# auth\n+# login\n*** End Patch"
    decision = permission_decision(_tool("apply_patch"), _request("bypass"), {"patch": patch})
    assert decision.code == "READ_ONLY_REFERENCE"


def test_reading_a_reference_is_not_refused(docs):
    references.add_reference("docs", str(docs))
    decision = permission_decision(_tool("read"), _request("bypass"), {"file_path": str(docs / "api" / "auth.md")})
    assert decision.outcome == "allow"


def test_a_writable_reference_is_a_working_directory_for_accept_edits(docs):
    target = {"file_path": str(docs / "api" / "auth.md"), "content": "x"}
    references.add_reference("docs", str(docs), writable=True)
    decision = permission_decision(_tool("write"), _request("acceptEdits"), target)
    assert decision.outcome == "allow" and decision.code == "SAFE_EDIT"


def test_outside_every_working_directory_accept_edits_still_asks(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    decision = permission_decision(_tool("write"), _request("acceptEdits"),
                                   {"file_path": str(outside / "f.txt"), "content": "x"})
    assert decision.outcome != "allow"


def test_the_sandbox_writes_only_into_writable_references(docs, tmp_path, monkeypatch):
    from openprogram.host import sandbox
    other = tmp_path / "other"
    other.mkdir()
    references.add_reference("docs", str(docs), writable=True)
    references.add_reference("other", str(other))
    policy = sandbox._policy_from_section({"mode": "workspace-write"})
    assert str(docs) in policy.writable_roots and str(other) not in policy.writable_roots


def test_reading_a_reference_carries_no_outside_worktree_warning(docs, tmp_path):
    from openprogram.state.worktree.context import reset_worktree, set_worktree
    from openprogram.state.worktree.path_resolve import resolve_path
    references.add_reference("docs", str(docs))
    token = set_worktree(str(tmp_path / "work"))
    try:
        assert resolve_path(str(docs / "api" / "auth.md"))[1] is None
        assert resolve_path(str(tmp_path / "elsewhere.md"))[1] is not None
    finally:
        reset_worktree(token)


# ── the composer's @ routes ────────────────────────────────────────────────

@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENPROGRAM_PROJECT_ROOT", str(tmp_path / "work"))
    from openprogram.interfaces.server.routes.files import file_search
    app = FastAPI()
    file_search.register(app)
    return TestClient(app)


def test_at_name_suggests_the_reference_and_searches_inside_it(client, docs):
    references.add_reference("docs", str(docs))
    names = client.get("/api/file-search", params={"q": "do"}).json()["matches"]
    assert names[0] == {"path": "docs", "is_dir": True, "reference": True}
    inside = client.get("/api/file-search", params={"q": "docs/auth"}).json()
    assert inside["matches"] == [{"path": "docs/api/auth.md", "is_dir": False, "reference": True}]


def test_at_name_path_resolves_to_the_absolute_file(client, docs):
    references.add_reference("docs", str(docs))
    got = client.get("/api/file-resolve", params={"path": "docs/api/auth.md"})
    assert got.status_code == 200 and got.json()["path"] == str((docs / "api" / "auth.md").resolve())
    assert client.get("/api/file-resolve", params={"path": "docs/../work"}).status_code == 400
    assert client.get("/api/file-resolve", params={"path": "docs/api/none.md"}).status_code == 404


def test_an_attached_reference_file_opens_in_the_chat(docs):
    from openprogram.state import attachments
    references.add_reference("docs", str(docs))
    assert docs in attachments.readable_roots(None)


# ── the system context ─────────────────────────────────────────────────────

def test_the_environment_block_lists_the_references(docs):
    from openprogram.runtime.context.prompt_assembly import components
    assert "References" not in components.environment_block()
    references.add_reference("docs", str(docs))
    block = components.environment_block()
    assert f"@docs = {docs} (read-only)" in block
    assert components.environment_block() == block


# ── /references ────────────────────────────────────────────────────────────

def test_the_slash_command_adds_lists_and_removes(docs):
    from openprogram.runtime.commands import registry
    from openprogram.runtime.commands.directory_references import run
    registry.register_shared_builtins()
    assert registry.resolve("references") is not None
    assert "No references yet" in run("")
    assert run(f'add docs "{docs}" --description "product docs"').startswith("Added @docs")
    assert f"@docs  {docs}  read-only  product docs" in run("list")
    assert run("add docs").startswith("the following arguments are required")
    assert run("remove docs") == "Removed @docs."
