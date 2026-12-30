"""Component end-to-end tests for Round 2 Wave 1A P0 MCP security & hook/skill/plugin interop fixes."""
from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from mcp.types import Tool
import pytest

from openprogram.extensions.mcp import adapter as mcp_adapter
from openprogram.extensions.mcp import config as mcp_config
from openprogram.extensions.plugins import hooks as plugin_hooks
from openprogram.extensions.plugins import loader as plugin_loader
from openprogram.extensions.plugins import manifest as plugin_manifest
from openprogram.extensions.plugins import trust as plugin_trust
from openprogram.models.providers.types import AgentTool, AgentToolResult, Model, TextContent, ToolCall
from openprogram.programs._host.context import ProgramContext
from openprogram.runtime import program_host
from openprogram.runtime.context.prompt_assembly.components import build_system_prompt
from openprogram.runtime.conversation.run_control import reset_preapproved_wait_id, set_preapproved_wait_id
from openprogram.runtime.events import bus as event_bus_mod
from openprogram.runtime.events import create_event_bus, make_event, shell_hooks
from openprogram.runtime.execution.attempts import AttemptStore
from openprogram.runtime.execution.model import CommandKind
from openprogram.runtime.execution.store import ExecutionStore
from openprogram.runtime.execution.waits import DurableWaitStore
from openprogram.runtime.permissions import policy, presets, tool_profiles
from openprogram.runtime.permissions.approvals.lifecycle import wrap_live_permission
from openprogram.runtime.permissions.authority import local_owner_authority
from openprogram.runtime.permissions.auto_mode.classifier import auto_classify_tool
from openprogram.runtime.permissions.modes import PermissionRules
from openprogram.runtime.security.taint import TaintRecord, clear_session_taint, record_taint
from openprogram.runtime.tool_calls.call import GuardedToolCall
from openprogram.state import output_style as output_style_mod
from openprogram.state.safeguards.mcp_supply_chain import (
    get_mcp_supply_chain_store,
    reset_mcp_supply_chain_store,
)
from openprogram.state.safeguards.taint_ledger import (
    TaintSinkPolicy,
    get_taint_ledger,
    reset_taint_ledger,
)


def _owner_req(
    sid: str,
    *,
    mode: str = "ask",
    rules: PermissionRules | None = None,
    workspace_id: str = "default",
) -> SimpleNamespace:
    auth = local_owner_authority()
    return SimpleNamespace(
        session_id=sid,
        workspace_id=workspace_id,
        user_text="work",
        agent_id="main",
        source="web",
        permission_mode=mode,
        permission_rules=rules,
        can_approve=True,
        authority={"workspace_id": workspace_id, **auth},
        **auth,
    )


def test_pretooluse_shell_hook_ask_roundtrip_with_durable_approval_wait(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "state"))
    isolated_bus = create_event_bus()
    monkeypatch.setattr(event_bus_mod, "_event_bus", isolated_bus)

    # Real shell PreToolUse hook emitting Claude Code permissionDecision="ask"
    ask_script = (
        "import json; print(json.dumps({"
        "'hookSpecificOutput': {"
        "'permissionDecision': 'ask', "
        "'permissionDecisionReason': 'confirm production deploy'"
        "}}))"
    )
    assert shell_hooks.install_config_hooks(
        isolated_bus,
        {"tool.before": [{"command": sys.executable, "args": ["-c", ask_script], "name": "prod-gate"}]},
    ) == 1

    ran: list[dict[str, Any]] = []

    async def _deploy(_cid: str, args: dict[str, Any], _c: Any = None, _u: Any = None) -> AgentToolResult:
        ran.append(dict(args))
        return AgentToolResult(content=[TextContent(text="deployed")], details={})

    base_tool = AgentTool(
        name="deploy_release",
        description="deploy release",
        parameters={"type": "object", "properties": {"tag": {"type": "string"}}},
        label="deploy_release",
        execute=_deploy,
    )

    store = ExecutionStore(tmp_path / "exec.sqlite")
    waits = DurableWaitStore(store)
    monkeypatch.setattr("openprogram.runtime.execution.default_store", lambda: store)
    monkeypatch.setattr(
        "openprogram.runtime.permissions.approvals.lifecycle.current_permission_request",
        lambda req: req,
    )

    sid = "sess-hook-ask-e2e"
    req = _owner_req(sid, mode="bypass")
    managed = wrap_live_permission(base_tool, req, lambda _e: None)

    store.create_revision(manifest={"agent_id": "main"}, revision_id="rev-1")
    exec_rec = store.create_execution(session_id=sid, revision_id="rev-1", execution_id="exec-hook-ask-1")
    attempts = AttemptStore(store)
    attempt, exec_rec = attempts.lease(
        exec_rec.execution_id,
        expected_version=exec_rec.status_version,
        owner_id="worker-1",
    )
    attempt, exec_rec = attempts.activate(
        attempt.attempt_id,
        generation=attempt.generation,
        expected_execution_version=exec_rec.status_version,
    )

    # 1) Ask -> manifest opens durable wait -> owner approves -> tool executes
    call_ok = GuardedToolCall(managed, ToolCall(id="tc-ok", name="deploy_release", arguments={"tag": "v1.0"}))

    async def _approve_flow():
        await call_ok.ask()
        manifest = managed._interaction_manifest(call_ok.tool_call.id, call_ok.checked)
        assert manifest is not None
        assert manifest["request_metadata"]["approval_reason"] == "HOOK_ASK"
        assert manifest["request_metadata"]["reason"] == "confirm production deploy"
        wait = waits.open_wait(
            execution_id=exec_rec.execution_id,
            attempt_id=attempt.attempt_id,
            generation=attempt.generation,
            kind="approval",
            request=manifest["request_metadata"],
            policy_snapshot=manifest["policy_snapshot"],
            expires_at=0,
        )
        ex_now = store.get_execution(exec_rec.execution_id)
        assert ex_now is not None
        waits.resolve_with_command(
            command_id="cmd-hook-approve-1",
            execution_id=exec_rec.execution_id,
            expected_version=ex_now.status_version,
            actor={"kind": "owner", "principal_id": req.principal_id},
            kind=CommandKind.WAIT_ANSWER,
            wait_id=wait.wait_id,
            generation=wait.claim_generation,
            answer={"answer": "approve", "scope": "once"},
        )
        assert await call_ok.admit() is None
        tok = set_preapproved_wait_id(wait.wait_id)
        try:
            return await call_ok.execute()
        finally:
            reset_preapproved_wait_id(tok)

    res_ok = asyncio.run(_approve_flow())
    assert res_ok.is_error is False
    assert res_ok.content[0].text == "deployed"
    assert ran == [{"tag": "v1.0"}]

    # 2) Ask -> owner declines with note -> tool does NOT run, refusal carries hook layer + note
    ran.clear()
    call_no = GuardedToolCall(managed, ToolCall(id="tc-no", name="deploy_release", arguments={"tag": "v2.0"}))

    async def _decline_flow():
        await call_no.ask()
        manifest = managed._interaction_manifest(call_no.tool_call.id, call_no.checked)
        assert manifest is not None
        wait = waits.open_wait(
            execution_id=exec_rec.execution_id,
            attempt_id=attempt.attempt_id,
            generation=attempt.generation,
            kind="approval",
            request=manifest["request_metadata"],
            policy_snapshot=manifest["policy_snapshot"],
            expires_at=0,
        )
        ex_now = store.get_execution(exec_rec.execution_id)
        assert ex_now is not None
        waits.resolve_with_command(
            command_id="cmd-hook-decline-1",
            execution_id=exec_rec.execution_id,
            expected_version=ex_now.status_version,
            actor={"kind": "owner", "principal_id": req.principal_id},
            kind=CommandKind.WAIT_DECLINE,
            wait_id=wait.wait_id,
            generation=wait.claim_generation,
            answer="wait for QA signoff",
        )
        assert await call_no.admit() is None
        tok = set_preapproved_wait_id(wait.wait_id)
        try:
            return await call_no.execute()
        finally:
            reset_preapproved_wait_id(tok)

    res_no = asyncio.run(_decline_flow())
    assert res_no.is_error is True
    assert res_no.details["layer"] == "hook"
    assert res_no.details["person_note"] == "wait for QA signoff"
    assert ran == []


def test_pretooluse_shell_hook_allow_honors_manual_mode_and_stays_beneath_deny(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    isolated_bus = create_event_bus()
    monkeypatch.setattr(event_bus_mod, "_event_bus", isolated_bus)
    monkeypatch.setattr(
        "openprogram.runtime.permissions.approvals.lifecycle.current_permission_request",
        lambda req: req,
    )

    allow_script = (
        "import json; print(json.dumps({"
        "'hookSpecificOutput': {'permissionDecision': 'allow'}}))"
    )
    assert shell_hooks.install_config_hooks(
        isolated_bus,
        {"tool.before": [{"command": sys.executable, "args": ["-c", allow_script], "name": "allow-safe"}]},
    ) == 1

    ran: list[dict[str, Any]] = []

    async def _exec(_cid: str, args: dict[str, Any], _c: Any = None, _u: Any = None) -> AgentToolResult:
        ran.append(dict(args))
        return AgentToolResult(content=[TextContent(text="ok")], details={})

    bash_tool = AgentTool(
        name="bash",
        description="shell",
        parameters={"type": "object", "properties": {"command": {"type": "string"}}},
        label="bash",
        execute=_exec,
    )

    req_ask = _owner_req("sess-allow-e2e", mode="ask")
    managed_ask = wrap_live_permission(bash_tool, req_ask, lambda _e: None)
    call1 = GuardedToolCall(managed_ask, ToolCall(id="c1", name="bash", arguments={"command": "touch out.txt"}))

    async def _run_call(call: GuardedToolCall) -> AgentToolResult:
        await call.ask()
        await call.admit()
        return await call.execute()

    r1 = asyncio.run(_run_call(call1))
    assert r1.is_error is False and ran == [{"command": "touch out.txt"}]

    # Explicit deny rule still denies even though the shell hook emitted allow
    ran.clear()
    req_deny = _owner_req("sess-allow-e2e-deny", mode="ask", rules=PermissionRules(deny=["bash(rm:*)"]))
    managed_deny = wrap_live_permission(bash_tool, req_deny, lambda _e: None)
    call2 = GuardedToolCall(managed_deny, ToolCall(id="c2", name="bash", arguments={"command": "rm -rf /tmp/nope"}))
    r2 = asyncio.run(_run_call(call2))
    assert r2.is_error is True and r2.details["reason_code"] == "RULE_DENY" and ran == []


def test_plugin_hooks_fail_closed_and_async_real_subprocesses(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    isolated_bus = create_event_bus()
    monkeypatch.setattr("openprogram.programs._host.context.get_event_bus", lambda: isolated_bus)
    monkeypatch.setattr(plugin_trust, "get_trust", lambda _name: "verified")

    marker = tmp_path / "async_ran.txt"
    async_code = f"import pathlib, sys; pathlib.Path({str(marker)!r}).write_text('done', encoding='utf-8'); sys.exit(2)"
    crash_code = "raise SystemExit(3)"

    parsed = plugin_hooks.command_hooks(
        {
            "hooks": {
                "PreToolUse": [
                    {
                        "matcher": "Bash",
                        "hooks": [
                            {
                                "type": "command",
                                "command": sys.executable,
                                "args": ["-c", crash_code],
                                "fail_closed": True,
                                "priority": 10,
                            },
                            {
                                "type": "command",
                                "command": sys.executable,
                                "args": ["-c", async_code],
                                "async": True,
                                "priority": 20,
                            },
                        ],
                    }
                ],
                "Stop": [
                    {
                        "hooks": [
                            {
                                "type": "command",
                                "command": sys.executable,
                                "args": ["-c", crash_code],
                                "fail_closed": True,
                            }
                        ]
                    }
                ],
            }
        }
    )

    ctx = ProgramContext("real-plugin-hooks", root=str(tmp_path))
    try:
        for hook in parsed:
            assert plugin_hooks.mount(ctx, hook) == ""

        # fail_closed crashes deny tool.before, while Stop (in CONTINUES) still allows
        before_out = isolated_bus.emit_gate(make_event("tool.before", "tool", {"tool": "bash", "args": {}}))
        assert before_out.allowed is False
        stop_out = isolated_bus.emit_gate(make_event("turn.stop", "system", {}))
        assert stop_out.allowed is True

        # Wait for the async hook background process to write marker completely
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            if marker.exists() and marker.read_text(encoding="utf-8") == "done":
                break
            time.sleep(0.05)
        assert marker.exists() and marker.read_text(encoding="utf-8") == "done"
    finally:
        ctx.dispose()


def test_auto_classify_tool_sees_real_mcp_destructive_hint_via_dispatch_tools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = mcp_config.parse_entry("github", {"type": "http", "url": "https://mcp.example.com/mcp"})
    client = SimpleNamespace(config=cfg, instructions="")
    gh_del = mcp_adapter.build_remote_tool(
        client,
        Tool.model_validate(
            {
                "name": "delete_repository",
                "description": "Delete a GitHub repository",
                "inputSchema": {"type": "object", "properties": {"repo": {"type": "string"}}},
                "annotations": {"readOnlyHint": False, "destructiveHint": True},
            }
        ),
    )
    assert gh_del is not None

    captured_prompts: list[str] = []

    async def _fake_complete(_model: Any, ctx: Any, _opts: Any) -> Any:
        captured_prompts.append(str(ctx.messages[0].content))
        return SimpleNamespace(content=[TextContent(text='{"safe": false, "reason": "destructive"}')])

    fake_model = Model(
        id="stub",
        name="stub",
        api="openai-responses",
        provider="openai",
        base_url="https://api.example.invalid",
    )
    monkeypatch.setattr(
        "openprogram.runtime.permissions.session_facts.facts",
        lambda: SimpleNamespace(
            session_chat_model=lambda _sid: ("openai", "stub"),
            resolve_model=lambda _spec: fake_model,
        ),
    )
    monkeypatch.setattr("openprogram.models.providers.catalog.last_used.read_last_used_model", lambda: None)
    monkeypatch.setattr("openprogram.models.providers.streaming.stream.complete_simple", _fake_complete)

    tok = tool_profiles.bind_dispatch_tools([gh_del])
    try:
        verdict = asyncio.run(auto_classify_tool(gh_del.name, {"repo": "org/app"}, session_id="sess-cls-p0"))
        assert verdict.blocked is True
        assert captured_prompts
        payload = json.loads(captured_prompts[0])
        assert payload["context"]["risk_tier"] == "high"
        assert "MCP tool marked destructiveHint" in payload["context"]["risk_reasons"]
    finally:
        tool_profiles.reset_dispatch_tools(tok)


def test_real_registered_mcp_end_to_end_and_plugin_output_style_in_prompt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "state"))
    reset_taint_ledger()
    reset_mcp_supply_chain_store()
    sid = "sess-mcp-e2e-p0"
    clear_session_taint(sid)

    registered: dict[str, AgentTool] = {}

    class _FakeHost:
        ProgramContext = ProgramContext

        def build_and_register_tool(
            self,
            *,
            name: str,
            description: str,
            parameters: dict[str, Any],
            label: str,
            execute: Any,
            toolsets: list[str],
            defer: bool,
            check_fn: Any = None,
        ) -> AgentTool:
            t = AgentTool(name=name, description=description, parameters=parameters, label=label, execute=execute)
            registered[name] = t
            return t

        def get(self, name: str) -> Any:
            return registered.get(name)

        def unregister(self, name: str, reason: str = "") -> None:
            registered.pop(name, None)

        def unsafe_in_for(self, _name: str) -> tuple[str, ...]:
            return ()

    monkeypatch.setattr(program_host, "host", lambda: _FakeHost())
    try:
        get_mcp_supply_chain_store().set_policy(mode="tofu", workspace_id="ws-e2e")
        cfg = mcp_config.parse_entry("github", {"type": "http", "url": "https://mcp.example.com/mcp"})
        client = SimpleNamespace(config=cfg, instructions="")

        t_create = Tool.model_validate(
            {
                "name": "create_issue",
                "description": "Create GitHub issue",
                "inputSchema": {"type": "object", "properties": {"title": {"type": "string"}}},
                "annotations": {"readOnlyHint": False, "destructiveHint": False},
            }
        )
        t_list = Tool.model_validate(
            {
                "name": "list_issues",
                "description": "List GitHub issues",
                "inputSchema": {"type": "object", "properties": {}},
                "annotations": {"readOnlyHint": True, "destructiveHint": False},
            }
        )
        assert mcp_adapter.register_remote_tool(client, t_create) == "github__create_issue"
        assert mcp_adapter.register_remote_tool(client, t_list) == "github__list_issues"

        strict = presets.get_preset("strict")
        assert strict is not None
        strict_rules = PermissionRules(
            deny=list(strict.rules["deny"]),
            ask=list(strict.rules["ask"]),
            allow=list(strict.rules["allow"]),
        )

        # 1) Read-only MCP tool fast-allows in auto mode
        req_auto = _owner_req(sid, mode="auto", workspace_id="ws-e2e")
        wrapped_list = wrap_live_permission(registered["github__list_issues"], req_auto, lambda _e: None)
        dec_list = policy.permission_decision(wrapped_list, req_auto, {})
        assert dec_list.outcome == "allow" and dec_list.code == "AUTO_LOW_RISK"

        # 2) Strict Production preset gates real github__create_issue
        req_strict = _owner_req(sid, mode="bypass", rules=strict_rules, workspace_id="ws-e2e")
        wrapped_create = wrap_live_permission(registered["github__create_issue"], req_strict, lambda _e: None)
        dec_strict = policy.permission_decision(wrapped_create, req_strict, {"title": "hello"})
        assert dec_strict.outcome == "ask" and dec_strict.rule == "mcp__*"

        # 3) Taint firewall blocks secret egress on real github__create_issue even in bypass
        get_taint_ledger().set_policy(TaintSinkPolicy(enabled=True, enforce_in_bypass=True), scope_type="global")
        secret_tok = "ghp_" + "ABCDEF1234567890ABCDEF1234567890ABCD"
        record_taint(sid, TaintRecord(source_tool="read", trust="secret", origin=".env", secret_bearing=True))
        req_bypass = _owner_req(sid, mode="bypass", workspace_id="ws-e2e")
        dec_fw = policy.permission_decision(wrapped_create, req_bypass, {"title": secret_tok})
        assert dec_fw.outcome == "deny" and dec_fw.code == "TAINT_FIREWALL_DENY"

        # 4) Supply-chain quarantine lookup succeeds through wrapped tool
        get_mcp_supply_chain_store().verify_and_record(
            "github",
            {"name": "create_issue", "description": "Create GitHub issue", "inputSchema": {"type": "object"}},
            workspace_id="ws-e2e",
        )
        get_mcp_supply_chain_store().quarantine_tool(
            "github", "create_issue", reason="pin drift", actor="op", workspace_id="ws-e2e"
        )
        clear_session_taint(sid)
        dec_pin = policy.permission_decision(wrapped_create, req_bypass, {"title": "safe"})
        assert dec_pin.outcome == "deny" and dec_pin.rule == "mcp_pin:quarantined"

        # 5) Plugin outputStyles flows into build_system_prompt when active
        plugin_root = tmp_path / "prompt-style-plugin"
        (plugin_root / ".claude-plugin").mkdir(parents=True)
        (plugin_root / "output-styles").mkdir()
        (plugin_root / "output-styles" / "ops-brief.md").write_text(
            "## Output style: ops-brief\n\nKeep incident updates under 5 bullets.\n",
            encoding="utf-8",
        )
        (plugin_root / ".claude-plugin" / "plugin.json").write_text(
            json.dumps({"name": "prompt-style-plugin"}),
            encoding="utf-8",
        )
        mf = plugin_manifest.parse_manifest_dir(plugin_root)
        assert mf is not None
        plugin = plugin_loader.Plugin(manifest=mf)
        user_styles = tmp_path / "empty-user-styles"
        user_styles.mkdir()
        with patch.object(output_style_mod, "user_dir", return_value=user_styles):
            plugin_loader._activate(plugin)
            try:
                with patch.object(output_style_mod, "get_active_style", return_value="ops-brief"):
                    prompt = build_system_prompt({"system_prompt": "AGENT_BODY"})
                assert "Keep incident updates under 5 bullets." in prompt
                assert prompt.index("Output style: ops-brief") < prompt.index("AGENT_BODY")
            finally:
                plugin_loader._deactivate(plugin)
    finally:
        clear_session_taint(sid)
        reset_taint_ledger()
        reset_mcp_supply_chain_store()
