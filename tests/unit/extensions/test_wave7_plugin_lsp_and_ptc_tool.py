"""Unit tests for Wave 7C: plugin lspServers lifecycle, expanded LSP specialist policy, and ptc_execute."""
from __future__ import annotations

import asyncio
import json

from openprogram.extensions.plugins import loader as plugin_loader
from openprogram.extensions.plugins.loader import Plugin
from openprogram.extensions.plugins.manifest import PluginManifest
from openprogram.host.lsp import list_server_specs
from openprogram.host.lsp.client import spec_for_file
from openprogram.interfaces.acp.server import _tool_kind
from openprogram.programs._host.context import ProgramContext
from openprogram.programs.tools.code import ptc_execute as ptc_tool_mod
from openprogram.runtime.agent_registry import builtin_agents
from openprogram.runtime.execution.agent_journal import _READ_ONLY_TOOLS


def test_program_context_and_plugin_loader_lsp_servers_lifecycle(tmp_path):
    # 1. Direct ProgramContext.lsp_server registers and undoes cleanly.
    ctx = ProgramContext("test-lsp-plugin", tmp_path)
    try:
        undo = ctx.lsp_server(
            "zig-custom",
            {
                "binary": "zls-custom",
                "extensions": [".zig", ".zon"],
                "arguments": ["--stdio"],
                "install_hint": "brew install zls",
            },
        )
        assert callable(undo)
        assert spec_for_file("app.zig").binary == "zls-custom"
        assert "zig-custom" in {s.language_id for s in list_server_specs()}
    finally:
        ctx.dispose()
    assert spec_for_file("app.zig") is None

    # 2. Plugin loader reads relative lsp.json cleanly and cleans up on _deactivate().
    plugin_root = tmp_path / "ext_lsp"
    plugin_root.mkdir()
    (plugin_root / "lsp.json").write_text(
        json.dumps({
            "lspServers": {
                "elixir": {
                    "command": "elixir-ls",
                    "args": ["--stdio"],
                    "extensions": [".ex", ".exs"],
                }
            }
        }),
        encoding="utf-8",
    )
    plugin = Plugin(
        manifest=PluginManifest(
            name="elixir-plugin",
            version="1.0.0",
            root=plugin_root,
            entrypoints={"lspServers": "lsp.json"},
        )
    )
    plugin_loader._activate(plugin)
    try:
        assert spec_for_file("mod.ex").binary == "elixir-ls"
    finally:
        errors = plugin_loader._deactivate(plugin)
        assert errors == []
    assert spec_for_file("mod.ex") is None


def test_builtin_agents_journal_and_acp_expose_new_lsp_tools():
    for tool_name in ("lsp_hover", "lsp_symbols", "lsp_call_hierarchy"):
        assert tool_name in builtin_agents._CODE_READ
        assert tool_name in _READ_ONLY_TOOLS
        assert _tool_kind(tool_name) == "read"

    for aid in ("explorer", "bug-reproducer", "pr-producer", "pr-verifier"):
        for lang in ("en", "zh"):
            fp = builtin_agents._fingerprint(builtin_agents._shipped_record(aid, lang))
            assert builtin_agents._KNOWN_FINGERPRINTS[aid].get(fp) == lang


def test_ptc_execute_agent_tool_wires_broker_excludes_self_and_fails_closed(monkeypatch):
    assert ptc_tool_mod.ptc_execute.name == "ptc_execute"

    seen: dict = {}

    async def _fake_run_ptc_code(code: str, *, broker, cwd=None, timeout_s=30.0):
        from openprogram.runtime.ptc.runner import PTCResult

        seen["code"] = code
        seen["tool_names"] = sorted(broker._tools.keys())
        seen["cwd"] = cwd
        seen["timeout_s"] = timeout_s
        unscoped_res = await broker.call("echo", {"x": 1})
        seen["unscoped_res"] = unscoped_res
        return PTCResult(
            ok=True,
            stdout="ok\n",
            stderr="",
            return_value={"count": 2},
            tool_calls_count=1,
            elapsed_ms=12.5,
        )

    monkeypatch.setattr(ptc_tool_mod, "run_ptc_code", _fake_run_ptc_code)

    fake_echo = type("FakeTool", (), {"name": "echo"})()
    fake_self = type("FakeTool", (), {"name": "ptc_execute"})()

    out = asyncio.run(
        ptc_tool_mod._ptc_execute_impl(
            "print('hi')",
            tools_override={"echo": fake_echo, "ptc_execute": fake_self},
            timeout_s=15.0,
        )
    )
    assert not out.is_error
    assert seen["tool_names"] == ["echo"]
    # Without active PermissionRequest and allow_unscoped=False, broker must fail closed!
    assert seen["unscoped_res"]["ok"] is False
    assert seen["unscoped_res"]["error"] == "PTC_UNSCOPED_DENIED"
    payload = json.loads(out.text)
    assert payload["return_value"] == {"count": 2}
    assert payload["tool_calls"] == 1


def test_ptc_execute_intersects_turn_allowlist_and_coerces_permission_rules(monkeypatch):
    from openprogram.programs._host.tool_search import install_allowed_tool_names
    from openprogram.programs._host.runtime import _allowed_tool_names
    from openprogram.runtime.permissions.modes import PermissionRules

    rules = ptc_tool_mod._coerce_permission_rules({"allow": ["read"], "deny": ["bash"]})
    assert isinstance(rules, PermissionRules)
    assert rules.deny == ["bash"]
    ns = ptc_tool_mod._request_namespace({"tools_override": ["echo"], "permission_rules": {"allow": ["echo"]}})
    assert isinstance(ns.permission_rules, PermissionRules)

    tok = install_allowed_tool_names({"echo", "read"})
    try:
        allow_set = ptc_tool_mod._active_turn_tool_allowlist(ns)
        assert allow_set == {"echo"}
    finally:
        _allowed_tool_names.reset(tok)
