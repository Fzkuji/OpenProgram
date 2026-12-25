"""A server set up for one project is there in the conversations of that project only (mcp/scope.py)."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

from mcp.types import Tool
import pytest

from openprogram.extensions import lower_layers
from openprogram.extensions.mcp import adapter, registry, scope
from openprogram.extensions.mcp.client import MCPClient
from openprogram.extensions.mcp.config import MCPServerConfig, load_configs, parse_entry, save_configs
from openprogram.programs import agent_tools
from openprogram.programs._host import runtime
from openprogram.runtime.commands import registry as commands
from openprogram.runtime.execution import run_control
from tests.support.conversations import put_in_project


@pytest.fixture
def worker(tmp_path, monkeypatch):
    import openprogram.state.paths as paths
    from openprogram.state.store.project import project_store

    monkeypatch.setattr(paths, "get_state_dir", lambda: tmp_path / "state")
    projects = {}
    for name in ("alpha", "beta"):
        (tmp_path / name).mkdir()
        projects[name] = project_store.resolve_project(tmp_path / name)
        put_in_project(f"s-{name}", projects[name].id)
    saved = runtime.snapshot_registry()
    yield SimpleNamespace(projects=projects, folder=tmp_path)
    runtime.restore_registry(saved)


def _client(worker, **config):
    config = MCPServerConfig(name="files", command=["uvx", "files"], projects=[worker.projects["alpha"].id], **config)
    return SimpleNamespace(config=config, is_ready=True, standby=False, instructions="", tools=[], prompts=[], error=None)


def in_session(session_id, run):
    token = run_control.set_current_session_id(session_id)
    try:
        return run()
    finally:
        run_control.reset_current_session_id(token)


def _offered():
    return "files__read" in {t.name for t in agent_tools(toolset="full", only_available=True)}


def test_its_tools_are_offered_and_run_in_that_project_only(worker):
    client = _client(worker)
    tool = Tool(name="read", inputSchema={"type": "object", "properties": {}})
    assert adapter.register_remote_tool(client, tool) == "files__read"
    assert in_session("s-alpha", _offered)
    assert not in_session("s-beta", _offered) and not _offered()
    built = adapter.build_remote_tool(client, tool)
    refused = in_session("s-beta", lambda: asyncio.run(built.execute("c", {}, None, None)))
    assert refused.is_error and "another project" in refused.content[0].text


def test_its_resources_prompts_and_gateway_entry_stay_out_elsewhere(worker, monkeypatch):
    from openprogram.programs.tools.runtime.mcp_meta import shared

    client = _client(worker)
    client.standby, client.prompts = True, [{"name": "hello"}]
    monkeypatch.setattr(registry, "_clients", {"files": client})
    assert in_session("s-alpha", lambda: shared.ready_client("files"))[0] is client
    assert in_session("s-beta", lambda: shared.ready_client("files"))[0] is None
    assert lower_layers._mcp_hub_servers() == []
    asyncio.run(commands.sync_mcp_prompts([client]))
    names = lambda project: {c.name for c in commands.list_all(project=project)}  # noqa: E731
    assert "files:hello" in names(worker.folder / "alpha")
    assert "files:hello" not in names(worker.folder / "beta") and "files:hello" not in names(None)
    asyncio.run(commands.sync_mcp_prompts([]))


def test_the_projects_and_the_folder_are_kept_and_shown(worker):
    alpha = worker.projects["alpha"]
    config = parse_entry("files", {"command": ["./run"], "projects": [alpha.id, 3], "cwd": str(worker.folder / "alpha")})
    save_configs([config])
    (kept,) = load_configs()
    assert kept == config and kept.projects == [alpha.id]
    status = registry._status_dict("files", MCPClient(kept))
    assert status["projects"] == [{"id": alpha.id, "name": "alpha", "path": alpha.path}]
    assert status["cwd"] == str(worker.folder / "alpha")
    assert scope.serves(kept, alpha.id) and not scope.serves(kept, None)
    assert lower_layers._mcp_servers() == []


def test_a_local_server_starts_in_its_folder(worker, monkeypatch):
    script = worker.folder / "alpha" / "serve.exe"
    script.write_text("")
    script.chmod(0o755)
    client = MCPClient(MCPServerConfig(name="files", command=["./serve.exe"], cwd=str(worker.folder / "alpha")))
    assert client._local_parameters().cwd == str(worker.folder / "alpha")
    gone = MCPClient(MCPServerConfig(name="files", command=["./serve.exe"], cwd=str(worker.folder / "gone")))
    with pytest.raises(FileNotFoundError, match="gone"):
        gone._local_parameters()


def test_a_server_is_limited_to_a_project_from_the_command_line(worker, monkeypatch, capsys):
    from openprogram.interfaces.cli.commands.capabilities import mcp as cli

    sent = []
    monkeypatch.setattr(cli, "_connect", lambda name, method, path, body: sent.append(body) or 0)
    alpha = worker.projects["alpha"]
    for named in (alpha.id, str(worker.folder / "alpha"), "alpha"):
        assert cli._cmd_mcp_set("files", project=named) == 0
    assert cli._cmd_mcp_set("files", project="all", cwd=str(worker.folder)) == 0
    assert cli._cmd_mcp_set("files", project="nowhere") == 1 and "no project here" in capsys.readouterr().err
    assert sent == [{"projects": [alpha.id]}] * 3 + [{"projects": [], "cwd": str(worker.folder)}]
    shown = cli._render_detail({"name": "files", "type": "local", "tool_count": 0, "projects": [{"id": "p", "name": "alpha"}],
                                "cwd": "/x", "enabled": True, "ready": True, "error": None})
    assert "projects:       alpha" in shown and "cwd:            /x" in shown
