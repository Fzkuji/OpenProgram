"""A Claude Code or Codex plugin contributes what lies in its standard folders, named in the manifest or not."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from openprogram.extensions.plugins import loader, paths
from openprogram.extensions.plugins.manifest import parse_manifest_dir


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


@pytest.fixture
def root(tmp_path, monkeypatch) -> Path:
    from openprogram.state import paths as state
    monkeypatch.setattr(state, "get_state_dir", lambda: tmp_path / "state")
    folder = tmp_path / "deploy-tools"
    _write(folder / ".claude-plugin" / "plugin.json", json.dumps({"name": "deploy-tools"}))
    _write(folder / "skills" / "deploy" / "SKILL.md", "---\nname: deploy\ndescription: d\n---\nRun ${CLAUDE_PLUGIN_ROOT}/x.py\n")
    _write(folder / "commands" / "status.md", "---\ndescription: Status\n---\nRead ${CLAUDE_PLUGIN_ROOT}/s.md\n")
    _write(folder / "agents" / "reviewer.md", "---\nname: reviewer\ndescription: r\n---\nReview.\n")
    _write(folder / "hooks" / "hooks.json", json.dumps({"hooks": {"PreToolUse": [
        {"matcher": "Bash", "hooks": [{"type": "command", "command": "a.sh"}]}]}}))
    _write(folder / ".mcp.json", json.dumps({"mcpServers": {"api": {
        "command": "node", "args": ["${CLAUDE_PLUGIN_ROOT}/server.js"],
        "env": {"DATA": "${CLAUDE_PLUGIN_DATA}", "KEY": "${user_config.api_key}", "SITE": "${user_config.site}"}}}}))
    _write(folder / ".lsp.json", json.dumps({"go": {"command": "gopls", "extensionToLanguage": {".go": "go"}}}))
    return folder


def _manifest(root: Path, **keys) -> loader.Plugin:
    _write(root / ".claude-plugin" / "plugin.json", json.dumps({"name": "deploy-tools", **keys}))
    return loader.Plugin(manifest=parse_manifest_dir(root))


def test_what_the_manifest_does_not_name_is_found(root):
    entries = _manifest(root).manifest.entrypoints
    assert entries == {"skills": "./skills", "commands": "./commands", "agents": "./agents",
                       "hooks": "./hooks/hooks.json", "mcpServers": "./.mcp.json", "lspServers": "./.lsp.json"}


def test_declared_paths_replace_or_join_the_standard_ones(root):
    _write(root / "more" / "one.md", "One.\n")
    plugin = _manifest(root, commands=["./more/one.md"], skills="./extra", hooks={"Stop": []},
                       mcpServers={"api": {"url": "https://a.example/mcp"}, "b": {"command": "b"}})
    entries = plugin.manifest.entrypoints
    assert entries["commands"] == ["./more/one.md"] and entries["skills"] == ["./skills", "./extra"]
    assert len(loader._hook_values(plugin, entries["hooks"])) == 2
    assert [c["name"] for c in loader._md_commands(plugin, entries["commands"])] == ["one"]
    servers = loader._mcp_entries(plugin, entries["mcpServers"])
    assert servers == {"api": {"url": "https://a.example/mcp"}, "b": {"command": "b"}}


def test_the_variables_name_the_plugin_its_data_and_its_settings(root, tmp_path):
    plugin = _manifest(root)
    paths.options_dir().joinpath("deploy-tools.json").write_text('{"site": "eu"}', encoding="utf-8")
    server = loader._mcp_entries(plugin, plugin.manifest.entrypoints["mcpServers"])["api"]
    assert server["args"] == [f"{root.resolve().as_posix()}/server.js"]
    assert server["env"] == {"DATA": (tmp_path / "state" / "plugin-data" / "deploy-tools").as_posix(),
                             "KEY": "${user_config.api_key}", "SITE": "eu"}
    assert Path(server["env"]["DATA"]).is_dir()
    command, = loader._md_commands(plugin, plugin.manifest.entrypoints["commands"])
    assert command["prompt"] == f"Read {root.resolve().as_posix()}/s.md"
    assert loader._lsp_entries(plugin, plugin.manifest.entrypoints["lspServers"])["go"]["extensions"] == [".go"]


def test_a_command_defined_by_name_reads_its_source_or_content(root):
    plugin = _manifest(root)
    assert loader._mapped_command(plugin, {"source": "./commands/status.md"})[1] == "Status"
    assert loader._mapped_command(plugin, {"content": "Explain.", "description": "About"}) == ("Explain.", "About")


def test_a_skill_of_a_plugin_names_the_files_of_its_plugin(root, monkeypatch):
    from openprogram.extensions.skills.tool import _with_plugin_folder
    from types import SimpleNamespace
    monkeypatch.setattr(loader, "get_plugin", lambda name: _manifest(root) if name == "deploy-tools" else None)
    text = "Run ${CLAUDE_PLUGIN_ROOT}/x.py"
    assert _with_plugin_folder(SimpleNamespace(source="plugin:deploy-tools/2"), text) == f"Run {root.resolve().as_posix()}/x.py"
    assert _with_plugin_folder(SimpleNamespace(source="user"), text) == text
