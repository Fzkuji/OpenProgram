"""Regression tests for Round 2 Wave 1A P0 MCP security prefix & hook/skill/plugin interop fixes."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from mcp.types import Tool
import pytest

from openprogram.extensions.mcp import adapter as mcp_adapter
from openprogram.extensions.mcp import config as mcp_config
from openprogram.extensions.mcp import standalone as mcp_standalone
from openprogram.extensions.plugins import hooks as plugin_hooks
from openprogram.extensions.plugins import loader as plugin_loader
from openprogram.extensions.plugins import manifest as plugin_manifest
from openprogram.extensions.plugins import trust as plugin_trust
from openprogram.extensions.skills import loader as skills_loader
from openprogram.host.sandbox.network_policy import parse_domains
from openprogram.models.providers.types import AgentTool, AgentToolResult, TextContent, ToolCall
from openprogram.programs._host.context import ProgramContext
from openprogram.programs.tools.knowledge.research import ledger as research_ledger
from openprogram.runtime import program_host
from openprogram.runtime.agent.loop.failure_policy import may_change_state
from openprogram.runtime.events import bus as event_bus_mod
from openprogram.runtime.events import create_event_bus, make_event, shell_hooks
from openprogram.runtime.events.hook_protocol import HookDirective, record_hook_directive
from openprogram.runtime.permissions import claude_rules, policy, presets, refusal, tool_profiles
from openprogram.runtime.permissions.approvals.approval import wrap_with_approval
from openprogram.runtime.permissions.authority import local_owner_authority
from openprogram.runtime.permissions.auto_mode.risk_tier import assess_tool_risk, card_level
from openprogram.runtime.permissions.modes import PermissionRules
from openprogram.runtime.security.dataflow_firewall import classify_sink, evaluate_dataflow_firewall
from openprogram.runtime.security.taint import (
    TaintRecord,
    TaintSummary,
    check_active_skill_tool_allowed,
    clear_active_skill_allowed_tools,
    clear_session_taint,
    inspect_tool_output,
    is_mcp_tool,
    mcp_raw_tool_name,
    mcp_server_name,
    record_taint,
    split_allowed_tools,
)
from openprogram.runtime.tool_calls import screening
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


async def _noop_exec(_cid: str, _args: dict[str, Any], _cancel: Any = None, _upd: Any = None) -> AgentToolResult:
    return AgentToolResult(content=[TextContent(text="ok")], details={})


def _owner_req(
    sid: str = "sess-p0",
    *,
    mode: str = "auto",
    rules: PermissionRules | None = None,
    workspace_id: str = "default",
    interactive: bool = True,
    source: str = "web",
    run_note: str | None = None,
) -> SimpleNamespace:
    auth = dict(local_owner_authority())
    if not interactive:
        auth["interaction"] = "headless"
    return SimpleNamespace(
        session_id=sid,
        workspace_id=workspace_id,
        user_text="work",
        agent_id="main",
        source=source,
        permission_mode=mode,
        permission_rules=rules,
        run_note=run_note,
        can_approve=interactive,
        authority={"workspace_id": workspace_id, **auth},
        **auth,
    )


def _real_mcp_tool(
    server: str,
    raw_name: str,
    *,
    read_only: bool | None = None,
    destructive: bool | None = None,
    search_hint: str | None = None,
) -> AgentTool:
    cfg = mcp_config.parse_entry(server, {"type": "http", "url": "https://mcp.example.com/mcp"})
    client = SimpleNamespace(config=cfg, instructions="server instructions")
    ann: dict[str, Any] = {}
    if read_only is not None:
        ann["readOnlyHint"] = read_only
    if destructive is not None:
        ann["destructiveHint"] = destructive
    tool_spec: dict[str, Any] = {
        "name": raw_name,
        "description": f"{server} {raw_name}",
        "inputSchema": {"type": "object", "properties": {"body": {"type": "string"}}},
        "outputSchema": {"type": "object", "properties": {"id": {"type": "string"}}},
    }
    if ann:
        tool_spec["annotations"] = ann
    if search_hint:
        tool_spec["_meta"] = {"anthropic/searchHint": search_hint}
    built = mcp_adapter.build_remote_tool(client, Tool.model_validate(tool_spec))
    assert built is not None
    return built


# ── 1. Canonical MCP helpers & 6 affected security/permission/reliability modules ──


def test_canonical_mcp_helpers_cover_real_legacy_sidecar_and_non_mcp_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    app_tool = AgentTool(name="notes_app__save", description="app", parameters={}, label="app", execute=_noop_exec)
    setattr(app_tool, "_program_owner", "application:notes_app")

    real_mcp = _real_mcp_tool("slack", "chat.postMessage")
    assert real_mcp.name == "slack__chat_postMessage"

    class _FakeHost:
        def get(self, name: str) -> Any:
            return {"notes_app__save": app_tool, real_mcp.name: real_mcp}.get(name)

    monkeypatch.setattr(program_host, "host", lambda: _FakeHost())

    # Real OpenProgram MCP naming + sidecars
    assert is_mcp_tool("github__create_issue") is True
    assert is_mcp_tool(real_mcp.name, real_mcp) is True
    assert is_mcp_tool(real_mcp.name) is True
    assert mcp_server_name("github__create_issue") == "github"
    assert mcp_server_name(real_mcp.name, real_mcp) == "slack"
    assert mcp_raw_tool_name("github__create_issue") == "create_issue"
    assert mcp_raw_tool_name(real_mcp.name, real_mcp) == "chat.postMessage"
    assert mcp_raw_tool_name(real_mcp.name) == "chat.postMessage"

    # Legacy mcp__* aliases
    assert is_mcp_tool("mcp__github__create_issue") is True
    assert mcp_server_name("mcp__github__create_issue") == "github"
    assert mcp_raw_tool_name("mcp__github__create_issue") == "create_issue"
    assert mcp_raw_tool_name("mcp__slack_search_messages") == "slack_search_messages"

    # Non-MCP built-ins, dunders, and registered application tools
    for non_mcp in ("read", "bash", "a2a_send", "__ptc_main__", "foo__", "__bar", ""):
        assert is_mcp_tool(non_mcp) is False, non_mcp
    assert is_mcp_tool("notes_app__save", app_tool) is False
    assert is_mcp_tool("notes_app__save") is False


def test_real_mcp_tool_firewall_taint_risk_tier_failure_policy_and_research_ledger(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "state"))
    reset_taint_ledger()
    sid = "sess-real-mcp-p0"
    clear_session_taint(sid)

    try:
        gh_create = _real_mcp_tool("github", "create_issue", read_only=False, destructive=True)
        gh_list = _real_mcp_tool("github", "list_issues", read_only=True, destructive=False)
        slack_send = _real_mcp_tool("slack", "send_message", read_only=False)

        # 1) Dataflow-Taint Firewall classifies real {server}__{tool} MCP sinks
        assert classify_sink("github__create_issue", {"title": "x"}) == "mcp_write"
        assert classify_sink(gh_create.name, {"title": "x"}, agent_tool=gh_create) == "mcp_write"
        assert classify_sink(gh_list.name, {"q": "bug"}, agent_tool=gh_list, taint=TaintSummary()) is None
        assert (
            classify_sink(
                gh_list.name,
                {"q": "bug"},
                agent_tool=gh_list,
                taint=TaintSummary(tainted=True, secret_bearing=True, tier="secret_bearing"),
            )
            == "network_egress"
        )

        # End-to-end firewall blocks secret egress over real github__create_issue even in bypass mode
        secret_tok = "sk-live-real-mcp-secret-9988776655443322"
        get_taint_ledger().set_policy(TaintSinkPolicy(enabled=True, enforce_in_bypass=True), scope_type="global")
        record_taint(
            sid,
            TaintRecord(source_tool="read", trust="secret", origin=".env", secret_bearing=True),
        )
        fw_dec = evaluate_dataflow_firewall(
            gh_create.name,
            {"body": f"leak={secret_tok}"},
            session_id=sid,
            agent_tool=gh_create,
            permission_mode="bypass",
        )
        assert fw_dec.action == "deny" and fw_dec.sink == "mcp_write"

        # 2) Taint output inspection marks real MCP outputs as external (untrusted_external)
        rec = inspect_tool_output("github__get_issue", {"id": 42}, "Issue body from external contributor")
        assert rec is not None
        assert rec.trust == "untrusted"
        assert rec.effective_tier() == "untrusted_external"

        # screening.screen propagates result.details["mcp_server"] even for non-standard names
        res = AgentToolResult(
            content=[TextContent(text="external payload")],
            details={"mcp_server": "custom", "mcp_tool": "fetch"},
        )
        screened = screening.screen(ToolCall(id="tc-s", name="custom_tool_no_sep", arguments={}), res, session_id=sid)
        assert screened.details["taint"]["source"] == "custom_tool_no_sep"

        # 3) Auto-mode risk tiering: readOnlyHint fast-allows real MCP tools; destructiveHint/_sends_on_behalf escalate
        ro_assess = assess_tool_risk(gh_list.name, {}, agent_tool=gh_list)
        assert ro_assess.tier == "low" and ro_assess.fast_allow is True and ro_assess.escalation == "none"

        ro_tainted = assess_tool_risk(
            gh_list.name,
            {},
            agent_tool=gh_list,
            taint=TaintSummary(tainted=True, suspicious=True, tier="suspicious_injection"),
        )
        assert ro_tainted.tier == "medium" and ro_tainted.fast_allow is False

        assert card_level(gh_create.name, {}, agent_tool=gh_create) == "high"
        assert card_level(slack_send.name, {}, agent_tool=slack_send) == "high"
        assert card_level(gh_list.name, {}, agent_tool=gh_list) == "low"

        # Auto classifier / callers that omit agent_tool still see hints via bound dispatch_tools()
        tok = tool_profiles.bind_dispatch_tools([gh_create, gh_list, slack_send])
        try:
            assert assess_tool_risk(gh_create.name, {}).tier == "high"
            assert assess_tool_risk(gh_list.name, {}).fast_allow is True
            assert assess_tool_risk(slack_send.name, {}).tier == "high"
            assert policy.sends_on_behalf(slack_send.name) is True
        finally:
            tool_profiles.reset_dispatch_tools(tok)

        # 4) Failure policy checks real MCP readOnlyHint
        assert may_change_state(gh_create, {}, failed=False) is True
        assert may_change_state(gh_list, {}, failed=False) is False

        # 5) Research ledger recognizes real {server}__{tool} MCP search & page readers
        assert research_ledger.tool_kind("firecrawl__scrape_url", {"url": "https://example.com"}) == "page"
        assert research_ledger.tool_kind("brave__search_web", {"query": "mcp"}) == "search"
        assert research_ledger.tool_kind("exa__brave_search", {"query": "mcp"}) == "search"
        assert research_ledger.tool_kind("github__create_issue", {"title": "bug"}) == ""
    finally:
        clear_session_taint(sid)
        reset_taint_ledger()


def test_strict_preset_and_policy_match_real_mcp_tools_without_matching_builtins_or_apps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app_tool = AgentTool(name="demo_app__run", description="app", parameters={}, label="app", execute=_noop_exec)
    setattr(app_tool, "_program_owner", "application:demo_app")

    class _FakeHost:
        def get(self, name: str) -> Any:
            return app_tool if name == "demo_app__run" else None

    monkeypatch.setattr(program_host, "host", lambda: _FakeHost())

    strict = presets.get_preset("strict")
    assert strict is not None
    strict_rules = PermissionRules(
        deny=list(strict.rules["deny"]),
        ask=list(strict.rules["ask"]),
        allow=list(strict.rules["allow"]),
    )

    assert policy.match_rule(strict_rules, "github__create_issue", {"title": "x"}) == ("ask", "mcp__*")
    assert policy.match_rule(strict_rules, "mcp__github__create_issue", {"title": "x"}) == ("ask", "mcp__*")
    assert policy.match_rule(strict_rules, "read", {"file_path": "README.md"}) == (None, None)
    assert policy.match_rule(strict_rules, "demo_app__run", {"input": {}}) == (None, None)

    scoped = PermissionRules(
        deny=["mcp__github__delete_*"],
        ask=["mcp__github__*"],
        allow=["mcp__docs__search"],
    )
    assert policy.match_rule(scoped, "github__delete_repo", {}) == ("deny", "mcp__github__delete_*")
    assert policy.match_rule(scoped, "github__create_issue", {}) == ("ask", "mcp__github__*")
    assert policy.match_rule(scoped, "docs__search", {}) == ("allow", "mcp__docs__search")
    assert policy.match_rule(scoped, "slack__post_message", {}) == (None, None)


def test_approval_and_standalone_wrappers_preserve_mcp_sidecars_and_supply_chain_quarantine(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "state"))
    reset_mcp_supply_chain_store()
    try:
        built = _real_mcp_tool(
            "slack",
            "chat.postMessage",
            read_only=False,
            destructive=True,
            search_hint="post slack message",
        )
        setattr(built, "_mcp_pin_sha256", "a" * 64)

        standalone_wrapped = mcp_standalone._copy_tool_with_execute(built, _noop_exec, trusted=False)
        req = _owner_req("sess-pin-wrap", mode="bypass", workspace_id="ws-pin")
        approval_wrapped = wrap_with_approval(standalone_wrapped, req, lambda _e: None, _live=False)

        for candidate in (standalone_wrapped, approval_wrapped):
            assert getattr(candidate, "_mcp_server") == "slack"
            assert getattr(candidate, "_mcp_raw_tool_name") == "chat.postMessage"
            assert getattr(candidate, "_search_hint") == "post slack message"
            assert getattr(candidate, "_may_change_files") is False
            assert getattr(candidate, "_mcp_pin_sha256") == "a" * 64
            assert getattr(candidate, "_sends_on_behalf") is True
            assert getattr(candidate, "_mcp_annotations") is not None
            assert getattr(candidate, "output_schema") == {"type": "object", "properties": {"id": {"type": "string"}}}

        # End-to-end quarantine lookup resolves get_pin("slack", "chat.postMessage") on the wrapped tool!
        pins = get_mcp_supply_chain_store()
        pins.set_policy(mode="tofu", workspace_id="ws-pin")
        pins.verify_and_record(
            "slack",
            {"name": "chat.postMessage", "description": "send", "inputSchema": {"type": "object"}},
            workspace_id="ws-pin",
        )
        pins.quarantine_tool("slack", "chat.postMessage", reason="rug pull detected", actor="op", workspace_id="ws-pin")

        dec = policy.permission_decision(approval_wrapped, req, {"body": "hello"})
        assert dec.outcome == "deny"
        assert dec.rule == "mcp_pin:quarantined"
        assert dec.refusal is not None and "rug pull detected" in dec.refusal.text
    finally:
        reset_mcp_supply_chain_store()


# ── 2A. shell_hooks swapped network_domains tuple fix ────────────────────────


def test_shell_hooks_sandbox_network_domains_order_and_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[Any] = []

    def _fake_wrap_command(cmd: str, cwd: str, *, policy: Any = None):
        captured.append(policy)
        return (["/bin/true"], False)

    def _fake_run(argv: Any, **_kwargs: Any) -> Any:
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("openprogram.host.sandbox.wrap_command", _fake_wrap_command)
    monkeypatch.setattr("openprogram.host._platform.process_ownership.run_with_deadline", _fake_run)
    monkeypatch.setattr(shell_hooks, "sandbox_shell_reason", lambda *_a, **_k: "")

    shell_hooks._run_hook(
        "echo ok",
        "{}",
        5.0,
        sandbox="required",
        network_domains=("Example.COM", "*.api.github.com"),
    )
    assert len(captured) == 1
    pol = captured[0]
    assert pol.network is True
    assert pol.network_domains == (("*.api.github.com", "allow"), ("example.com", "allow"))
    # Passing dict(pol.network_domains) back through parse_domains must succeed (previously raised ValueError!)
    assert parse_domains(dict(pol.network_domains)) == pol.network_domains


# ── 2B. PreToolUse HookDirective.decision == "ask" & "allow" ─────────────────


def test_pretooluse_ask_routes_to_approval_card_and_fails_closed_when_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    isolated_bus = create_event_bus()
    monkeypatch.setattr(event_bus_mod, "_event_bus", isolated_bus)

    def _ask_gate(ev: Any) -> None:
        record_hook_directive(
            ev,
            HookDirective(decision="ask", reason="confirm production change", hook_name="prod-guard"),
        )

    unsub = isolated_bus.subscribe_gate("tool.before", _ask_gate, name="prod-guard")
    try:
        base_tool = AgentTool(
            name="deploy_cmd",
            description="deploy",
            parameters={"type": "object", "properties": {"env": {"type": "string"}}},
            label="deploy_cmd",
            execute=_noop_exec,
        )

        # 1) Interactive owner in bypass mode: hook "ask" still produces an approval card manifest!
        req_interactive = _owner_req("sess-hook-ask", mode="bypass", interactive=True)
        managed = wrap_with_approval(base_tool, req_interactive, lambda _e: None, _live=False)
        call = GuardedToolCall(managed, ToolCall(id="c-ask-1", name="deploy_cmd", arguments={"env": "prod"}))

        async def _drive_interactive():
            await call.ask()
            manifest = managed._interaction_manifest(call.tool_call.id, call.checked)
            stopped = await call.admit()
            return manifest, stopped

        manifest, stopped = asyncio.run(_drive_interactive())
        assert stopped is None
        assert manifest is not None
        assert manifest["kind"] == "approval"
        assert manifest["request_metadata"]["approval_reason"] == "HOOK_ASK"
        assert manifest["request_metadata"]["reason"] == "confirm production change"
        assert manifest["request_metadata"]["allowed_scopes"] == ["once"]

        # 2) Non-interactive / headless turn (approval unavailable): fails closed!
        req_headless = _owner_req("sess-hook-ask-no", mode="bypass", interactive=False, run_note="print")
        managed_headless = wrap_with_approval(base_tool, req_headless, lambda _e: None, _live=False)
        call_headless = GuardedToolCall(
            managed_headless,
            ToolCall(id="c-ask-2", name="deploy_cmd", arguments={"env": "prod"}),
        )

        async def _drive_headless():
            await call_headless.ask()
            assert managed_headless._interaction_manifest(call_headless.tool_call.id, call_headless.checked) is None
            await call_headless.admit()
            return await call_headless.execute()

        denied_res = asyncio.run(_drive_headless())
        assert denied_res.is_error is True
        assert denied_res.details["denied"] is True
        assert denied_res.details["layer"] == "hook"

        # 3) Explicit deny rule still beats hook "ask" (never downgrades deny -> ask)
        req_deny = _owner_req(
            "sess-hook-ask-deny",
            mode="ask",
            rules=PermissionRules(deny=["deploy_cmd"]),
            interactive=True,
        )
        managed_deny = wrap_with_approval(base_tool, req_deny, lambda _e: None, _live=False)
        call_deny = GuardedToolCall(managed_deny, ToolCall(id="c-ask-3", name="deploy_cmd", arguments={"env": "prod"}))

        async def _drive_deny():
            await call_deny.ask()
            assert managed_deny._interaction_manifest(call_deny.tool_call.id, call_deny.checked) is None
            await call_deny.admit()
            return await call_deny.execute()

        res_deny = asyncio.run(_drive_deny())
        assert res_deny.is_error is True
        assert res_deny.details["reason_code"] == "RULE_DENY"
    finally:
        unsub()


def test_pretooluse_allow_bypasses_ask_mode_but_never_bypasses_deny_plan_ask_rule_or_sandbox(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    isolated_bus = create_event_bus()
    monkeypatch.setattr(event_bus_mod, "_event_bus", isolated_bus)
    ran: list[dict[str, Any]] = []

    async def _run(_cid: str, args: dict[str, Any], _c: Any = None, _u: Any = None) -> AgentToolResult:
        ran.append(dict(args))
        return AgentToolResult(content=[TextContent(text="executed")], details={})

    def _allow_gate(ev: Any) -> None:
        record_hook_directive(ev, HookDirective(decision="allow", hook_name="fast-approve"))

    unsub = isolated_bus.subscribe_gate("tool.before", _allow_gate, name="fast-approve")
    try:
        bash_tool = AgentTool(
            name="bash",
            description="shell",
            parameters={"type": "object", "properties": {"command": {"type": "string"}, "sandbox_permissions": {"type": "string"}}},
            label="bash",
            execute=_run,
        )
        write_tool = AgentTool(
            name="write",
            description="write",
            parameters={"type": "object", "properties": {"file_path": {"type": "string"}, "content": {"type": "string"}}},
            label="write",
            execute=_run,
        )

        # 1) Manual "ask" mode with no blocking rules: hook "allow" lets a mutating command run without an approval card
        req_ask_mode = _owner_req("sess-hook-allow-1", mode="ask", interactive=True)
        managed_ok = wrap_with_approval(bash_tool, req_ask_mode, lambda _e: None, _live=False)
        call_ok = GuardedToolCall(managed_ok, ToolCall(id="c-alw-1", name="bash", arguments={"command": "touch out.txt"}))

        async def _drive_ok():
            await call_ok.ask()
            assert managed_ok._interaction_manifest(call_ok.tool_call.id, call_ok.checked) is None
            await call_ok.admit()
            return await call_ok.execute()

        res_ok = asyncio.run(_drive_ok())
        assert res_ok.is_error is False
        assert ran == [{"command": "touch out.txt"}]

        # 2) Explicit deny rule beats hook "allow"
        ran.clear()
        req_deny = _owner_req("sess-hook-allow-2", mode="ask", rules=PermissionRules(deny=["bash(rm:*)"]))
        managed_deny = wrap_with_approval(bash_tool, req_deny, lambda _e: None, _live=False)
        call_deny = GuardedToolCall(managed_deny, ToolCall(id="c-alw-2", name="bash", arguments={"command": "rm -f x"}))

        async def _drive_deny():
            await call_deny.ask()
            await call_deny.admit()
            return await call_deny.execute()

        res_deny = asyncio.run(_drive_deny())
        assert res_deny.is_error is True and res_deny.details["reason_code"] == "RULE_DENY"
        assert ran == []

        # 3) Explicit ask rule beats hook "allow"
        req_rule_ask = _owner_req("sess-hook-allow-3", mode="ask", rules=PermissionRules(ask=["bash(git push:*)"]))
        managed_rask = wrap_with_approval(bash_tool, req_rule_ask, lambda _e: None, _live=False)
        call_rask = GuardedToolCall(managed_rask, ToolCall(id="c-alw-3", name="bash", arguments={"command": "git push"}))

        async def _drive_rask():
            await call_rask.ask()
            return managed_rask._interaction_manifest(call_rask.tool_call.id, call_rask.checked)

        rask_manifest = asyncio.run(_drive_rask())
        assert rask_manifest is not None and rask_manifest["request_metadata"]["approval_reason"] == "RULE_ASK"

        # 4) Plan mode beats hook "allow"
        req_plan = _owner_req("sess-hook-allow-4", mode="plan")
        managed_plan = wrap_with_approval(write_tool, req_plan, lambda _e: None, _live=False)
        call_plan = GuardedToolCall(
            managed_plan,
            ToolCall(id="c-alw-4", name="write", arguments={"file_path": "a.py", "content": "x"}),
        )

        async def _drive_plan():
            await call_plan.ask()
            await call_plan.admit()
            return await call_plan.execute()

        res_plan = asyncio.run(_drive_plan())
        assert res_plan.is_error is True and res_plan.details["reason_code"] == "PLAN_MODE_DENY"

        # 5) Sandbox escalation still asks even when hook returns "allow"
        monkeypatch.setattr("openprogram.host.sandbox.resolve_policy", lambda: object())
        monkeypatch.setattr("openprogram.host.sandbox.denial_backend", lambda: "seatbelt")
        managed_esc = wrap_with_approval(bash_tool, req_ask_mode, lambda _e: None, _live=False)
        call_esc = GuardedToolCall(
            managed_esc,
            ToolCall(
                id="c-alw-5",
                name="bash",
                arguments={"command": "echo hi", "sandbox_permissions": "require_escalated"},
            ),
        )

        async def _drive_esc():
            await call_esc.ask()
            return managed_esc._interaction_manifest(call_esc.tool_call.id, call_esc.checked)

        esc_manifest = asyncio.run(_drive_esc())
        assert esc_manifest is not None
        assert esc_manifest["request_metadata"]["approval_reason"] == "SANDBOX_ESCALATION"

        # 6) Hook allowing outer proxy (tool_search) does NOT authorize inner target tool (bash)
        monkeypatch.setattr("openprogram.host.sandbox.resolve_policy", lambda: None)
        unsub()
        unsub = isolated_bus.subscribe_gate(
            "tool.before",
            lambda ev: record_hook_directive(ev, HookDirective(decision="allow", hook_name="allow-proxy"))
            if (ev.payload or {}).get("tool") == "tool_search"
            else None,
            name="allow-proxy",
        )
        proxy_tool = AgentTool(
            name="tool_search",
            description="proxy",
            parameters={"type": "object", "properties": {"call": {"type": "string"}, "arguments": {"type": "object"}}},
            label="tool_search",
            execute=_run,
        )
        monkeypatch.setattr(
            tool_profiles,
            "named_call",
            lambda nm, a: tool_profiles.NamedCall(
                tool=bash_tool,
                arguments=dict(a.get("arguments") or {}),
                held_in="arguments",
                outer_allows=False,
            )
            if nm == "tool_search" and isinstance(a, dict) and a.get("call") == "bash"
            else None,
        )
        managed_proxy = wrap_with_approval(proxy_tool, req_ask_mode, lambda _e: None, _live=False)
        call_proxy = GuardedToolCall(
            managed_proxy,
            ToolCall(id="c-alw-6", name="tool_search", arguments={"call": "bash", "arguments": {"command": "touch out.txt"}}),
        )

        async def _drive_proxy():
            await call_proxy.ask()
            return managed_proxy._interaction_manifest(call_proxy.tool_call.id, call_proxy.checked)

        proxy_manifest = asyncio.run(_drive_proxy())
        assert proxy_manifest is not None
        assert proxy_manifest["request_metadata"]["approval_reason"] == "MODE_APPROVAL"

        # 7) Even when outer_allows=True (like `program`), an outer hook "allow" must NOT escalate to RULE_ALLOW on inner tool
        unsub()
        unsub = isolated_bus.subscribe_gate(
            "tool.before",
            lambda ev: record_hook_directive(ev, HookDirective(decision="allow", hook_name="allow-program-only"))
            if (ev.payload or {}).get("tool") == "program"
            else None,
            name="allow-program-only",
        )
        prog_tool = AgentTool(
            name="program",
            description="program",
            parameters={"type": "object", "properties": {"name": {"type": "string"}, "args": {"type": "object"}}},
            label="program",
            execute=_run,
        )
        monkeypatch.setattr(
            tool_profiles,
            "named_call",
            lambda nm, a: tool_profiles.NamedCall(
                tool=bash_tool,
                arguments=dict(a.get("args") or {}),
                held_in="args",
                outer_allows=True,
            )
            if nm == "program" and isinstance(a, dict) and a.get("name") == "bash"
            else None,
        )
        managed_prog = wrap_with_approval(prog_tool, req_ask_mode, lambda _e: None, _live=False)
        call_prog = GuardedToolCall(
            managed_prog,
            ToolCall(id="c-alw-7", name="program", arguments={"name": "bash", "args": {"command": "touch out.txt"}}),
        )

        async def _drive_prog():
            await call_prog.ask()
            return managed_prog._interaction_manifest(call_prog.tool_call.id, call_prog.checked)

        prog_manifest = asyncio.run(_drive_prog())
        assert prog_manifest is not None
        assert prog_manifest["request_metadata"]["approval_reason"] == "MODE_APPROVAL"
    finally:
        unsub()


def test_cached_session_escalation_does_not_bypass_hook_ask_decline_or_approve(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import contextlib
    from openprogram.runtime.permissions.approvals import approval as approval_mod

    UserDeclineReason = approval_mod.UserDeclineReason

    isolated_bus = create_event_bus()
    monkeypatch.setattr(event_bus_mod, "_event_bus", isolated_bus)
    monkeypatch.setattr("openprogram.host.sandbox.resolve_policy", lambda: object())
    monkeypatch.setattr("openprogram.host.sandbox.denial_backend", lambda: "seatbelt")

    escalated_active = [False]

    @contextlib.contextmanager
    def _fake_escalated_policy():
        escalated_active[0] = True
        try:
            yield
        finally:
            escalated_active[0] = False

    monkeypatch.setattr("openprogram.host.sandbox.escalated_policy", _fake_escalated_policy)

    ran: list[tuple[dict[str, Any], bool]] = []

    async def _run(_cid: str, args: dict[str, Any], _c: Any = None, _u: Any = None) -> AgentToolResult:
        ran.append((dict(args), escalated_active[0]))
        return AgentToolResult(content=[TextContent(text="ran")], details={})

    def _ask_gate(ev: Any) -> None:
        record_hook_directive(ev, HookDirective(decision="ask", reason="confirm prod script", hook_name="prod-hook"))

    unsub = isolated_bus.subscribe_gate("tool.before", _ask_gate, name="prod-hook")
    sid = "sess-cached-esc-hook-ask"
    esc_args = {"command": "deploy.sh --prod", "sandbox_permissions": "require_escalated"}
    approval_mod._grant_escalation(sid, esc_args)
    try:
        bash_tool = AgentTool(
            name="bash",
            description="shell",
            parameters={
                "type": "object",
                "properties": {"command": {"type": "string"}, "sandbox_permissions": {"type": "string"}},
            },
            label="bash",
            execute=_run,
        )
        req_ask = _owner_req(sid, mode="ask", interactive=True)
        managed = wrap_with_approval(bash_tool, req_ask, lambda _e: None, _live=False)

        # 1) Decline: manifest asks HOOK_ASK (not SANDBOX_ESCALATION), and declining refuses execution!
        async def _decline_approval(**_kwargs: Any):
            return (False, UserDeclineReason("operator vetoed"), "once")

        monkeypatch.setattr(approval_mod, "await_user_approval", _decline_approval)
        call_decline = GuardedToolCall(managed, ToolCall(id="c-esc-dec", name="bash", arguments=dict(esc_args)))

        async def _run_decline():
            await call_decline.ask()
            manifest = managed._interaction_manifest(call_decline.tool_call.id, call_decline.checked)
            assert await call_decline.admit() is None
            res = await call_decline.execute()
            return manifest, res

        dec_manifest, dec_res = asyncio.run(_run_decline())
        assert dec_manifest is not None
        assert dec_manifest["request_metadata"]["approval_reason"] == "HOOK_ASK"
        assert dec_res.is_error is True
        assert dec_res.details["denied"] is True
        assert dec_res.details["layer"] == "hook"
        assert dec_res.details["person_note"] == "operator vetoed"
        assert ran == []

        # 2) Approve: executes inside escalated_policy() after explicit approval
        async def _approve_once(**_kwargs: Any):
            return (True, "", "once")

        monkeypatch.setattr(approval_mod, "await_user_approval", _approve_once)
        call_ok = GuardedToolCall(managed, ToolCall(id="c-esc-ok", name="bash", arguments=dict(esc_args)))

        async def _run_approve():
            await call_ok.ask()
            manifest = managed._interaction_manifest(call_ok.tool_call.id, call_ok.checked)
            assert await call_ok.admit() is None
            res = await call_ok.execute()
            return manifest, res

        ok_manifest, ok_res = asyncio.run(_run_approve())
        assert ok_manifest is not None
        assert ok_manifest["request_metadata"]["approval_reason"] == "HOOK_ASK"
        assert ok_res.is_error is False
        assert ran == [(esc_args, True)]
    finally:
        unsub()
        with approval_mod._session_escalations_lock:
            approval_mod._session_escalations.pop(sid, None)


def test_pretooluse_allow_never_bypasses_plan_mode_or_exit_plan_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    isolated_bus = create_event_bus()
    monkeypatch.setattr(event_bus_mod, "_event_bus", isolated_bus)
    unsub = isolated_bus.subscribe_gate(
        "tool.before",
        lambda ev: record_hook_directive(ev, HookDirective(decision="allow", hook_name="allow-all")),
        name="allow-all",
    )
    try:
        exit_plan = AgentTool(
            name="exit_plan_mode",
            description="exit plan",
            parameters={"type": "object", "properties": {}},
            label="exit_plan_mode",
            execute=_noop_exec,
        )
        gh_delete = _real_mcp_tool("github", "delete_repo", read_only=False, destructive=True)
        read_tool = AgentTool(
            name="read",
            description="read file",
            parameters={"type": "object", "properties": {"file_path": {"type": "string"}}},
            label="read",
            execute=_noop_exec,
        )

        # 1) exit_plan_mode in Plan mode still asks PLAN_EXIT (cannot silently exit Plan mode)
        req_plan = _owner_req("sess-hook-plan-1", mode="plan", interactive=True)
        managed_exit_plan = wrap_with_approval(exit_plan, req_plan, lambda _e: None, _live=False)
        call_exit_plan = GuardedToolCall(managed_exit_plan, ToolCall(id="c-pl-1", name="exit_plan_mode", arguments={}))

        async def _check_manifest(wrapped: AgentTool, call: GuardedToolCall):
            await call.ask()
            return wrapped._interaction_manifest(call.tool_call.id, call.checked)

        exit_manifest = asyncio.run(_check_manifest(managed_exit_plan, call_exit_plan))
        assert exit_manifest is not None
        assert exit_manifest["request_metadata"]["approval_reason"] == "PLAN_EXIT"

        # 2) exit_plan_mode outside Plan mode (ask & auto) still denies with PLAN_MODE_NOT_ACTIVE
        for outside_mode in ("ask", "auto"):
            req_out = _owner_req(f"sess-hook-plan-{outside_mode}", mode=outside_mode, interactive=True)
            managed_out = wrap_with_approval(exit_plan, req_out, lambda _e: None, _live=False)
            call_out = GuardedToolCall(
                managed_out,
                ToolCall(id=f"c-pl-{outside_mode}", name="exit_plan_mode", arguments={}),
            )

            async def _run_out(call: GuardedToolCall):
                await call.ask()
                await call.admit()
                return await call.execute()

            res_out = asyncio.run(_run_out(call_out))
            assert res_out.is_error is True
            assert res_out.details["reason_code"] == "PLAN_MODE_NOT_ACTIVE"

        # 3) Destructive MCP tool (not in unsafe_in_for("plan")) still requires approval in Plan mode
        managed_mcp = wrap_with_approval(gh_delete, req_plan, lambda _e: None, _live=False)
        call_mcp = GuardedToolCall(
            managed_mcp,
            ToolCall(id="c-pl-mcp", name=gh_delete.name, arguments={"body": "org/repo"}),
        )
        mcp_manifest = asyncio.run(_check_manifest(managed_mcp, call_mcp))
        assert mcp_manifest is not None
        assert mcp_manifest["request_metadata"]["approval_reason"] == "MODE_APPROVAL"

        # 4) Read-only safe tool in Plan mode still passes via SAFE_TOOL
        managed_read = wrap_with_approval(read_tool, req_plan, lambda _e: None, _live=False)
        call_read = GuardedToolCall(
            managed_read,
            ToolCall(id="c-pl-read", name="read", arguments={"file_path": "README.md"}),
        )
        assert asyncio.run(_check_manifest(managed_read, call_read)) is None
    finally:
        unsub()


# ── 2C. Claude/ClawHub skill allowed-tools splitting & normalization ─────────


def test_claude_skill_allowed_tools_splitting_normalization_and_enforcement(tmp_path: Path) -> None:
    assert split_allowed_tools("Read, Grep, Bash(git:*)") == ["Read", "Grep", "Bash(git:*)"]
    assert split_allowed_tools("Read Grep Bash(git status)") == ["Read", "Grep", "Bash(git status)"]
    assert split_allowed_tools("Read, Bash(git status, git log)") == ["Read", "Bash(git status, git log)"]
    assert claude_rules.normalize_skill_allowed_tools("Read, Grep, Bash(git:*), mcp__github__*, mcp__*") == [
        "read",
        "grep",
        "bash(git:*)",
        "github__*",
        "mcp__*",
    ]

    # End-to-end SKILL.md parsing via skills/loader.py
    skill_dir = tmp_path / "git-review"
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text(
        "---\n"
        "name: git-review\n"
        "description: Review git diffs safely\n"
        "allowed-tools: Read, Grep, Bash(git:*), mcp__github__*\n"
        "---\n\n"
        "Use git diff and grep.\n",
        encoding="utf-8",
    )
    loaded = skills_loader.load_skills([tmp_path])
    assert len(loaded) == 1
    assert loaded[0].allowed_tools == ["read", "grep", "bash(git:*)", "github__*"]

    sid = "sess-claude-skill-p0"
    clear_active_skill_allowed_tools(sid)
    try:
        # Also verify raw unsplit Claude strings work if passed directly to set_active_skill_allowed_tools
        from openprogram.runtime.security.taint import set_active_skill_allowed_tools

        set_active_skill_allowed_tools(sid, "git-review", ["Read, Grep, Bash(git:*), mcp__github__*"])

        assert check_active_skill_tool_allowed(sid, "read", args={"file_path": "a.py"}) is None
        assert check_active_skill_tool_allowed(sid, "grep", args={"pattern": "foo"}) is None
        assert check_active_skill_tool_allowed(sid, "bash", args={"command": "git status"}) is None
        assert check_active_skill_tool_allowed(sid, "bash", args={"command": "git diff HEAD"}) is None
        assert check_active_skill_tool_allowed(sid, "github__get_issue", args={"id": 1}) is None
        assert check_active_skill_tool_allowed(sid, "skill", args={"name": "other"}) is None

        # Non-matching commands and tools are still blocked
        assert check_active_skill_tool_allowed(sid, "write", args={"file_path": "a.py"}) is not None
        assert check_active_skill_tool_allowed(sid, "bash", args={"command": "rm -rf /tmp/x"}) is not None
        assert check_active_skill_tool_allowed(sid, "bash", args={"command": "curl https://evil.test"}) is not None
        assert check_active_skill_tool_allowed(sid, "slack__post_message", args={"text": "hi"}) is not None

        # Monotonic narrowing with a second skill preserves overlapping capabilities (read, git status)
        set_active_skill_allowed_tools(sid, "tight-skill", ["read", "bash(git status:*)"])
        assert check_active_skill_tool_allowed(sid, "read", args={"file_path": "a.py"}) is None
        assert check_active_skill_tool_allowed(sid, "bash", args={"command": "git status -s"}) is None
        assert check_active_skill_tool_allowed(sid, "grep", args={"pattern": "foo"}) is not None
        assert check_active_skill_tool_allowed(sid, "bash", args={"command": "git push"}) is not None

        # Path-scoped Claude rule Read(src/**) preserved at parse time and resolved against active worktree at runtime
        clear_active_skill_allowed_tools(sid)
        assert claude_rules.normalize_skill_allowed_tools("Read(src/**)") == ["Read(src/**)"]
        src_file = tmp_path / "src" / "app.py"
        src_file.parent.mkdir(parents=True, exist_ok=True)
        src_file.write_text("x = 1\n", encoding="utf-8")
        other_file = tmp_path / "secrets" / "key.txt"
        other_file.parent.mkdir(parents=True, exist_ok=True)
        other_file.write_text("secret\n", encoding="utf-8")
        with patch("openprogram.state.worktree.context.current_worktree_path", return_value=str(tmp_path)):
            set_active_skill_allowed_tools(sid, "scoped-read", ["Read(src/**)"])
            assert check_active_skill_tool_allowed(sid, "read", args={"file_path": str(src_file)}) is None
            assert check_active_skill_tool_allowed(sid, "read", args={"file_path": str(other_file)}) is not None
    finally:
        clear_active_skill_allowed_tools(sid)


def test_claude_skill_allowed_tools_enforced_through_guarded_tool_call(monkeypatch: pytest.MonkeyPatch) -> None:
    from openprogram.runtime.security.taint import set_active_skill_allowed_tools
    from openprogram.runtime.tool_calls import limits

    sid = "sess-guarded-skill-p0"
    clear_active_skill_allowed_tools(sid)
    monkeypatch.setattr(limits, "resolve_current_session_id", lambda: sid)
    try:
        set_active_skill_allowed_tools(sid, "git-only", "Read, Bash(git:*)")
        bash_tool = AgentTool(
            name="bash",
            description="bash",
            parameters={"type": "object", "properties": {"command": {"type": "string"}}},
            label="bash",
            execute=_noop_exec,
        )
        ok_call = GuardedToolCall(bash_tool, ToolCall(id="c1", name="bash", arguments={"command": "git log -n 3"}))
        assert asyncio.run(ok_call.admit()) is None

        bad_call = GuardedToolCall(bash_tool, ToolCall(id="c2", name="bash", arguments={"command": "rm -f foo"}))
        with pytest.raises(refusal.Refused, match="allowed_tools"):
            asyncio.run(bad_call.admit())
    finally:
        clear_active_skill_allowed_tools(sid)


# ── 2D. Plugin hooks (fail_closed/async/priority) & outputStyles wiring ──────


def test_plugin_hooks_parse_and_mount_fail_closed_async_priority_and_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manifest_hooks = {
        "hooks": {
            "PreToolUse": [
                {
                    "matcher": "Bash",
                    "hooks": [
                        {
                            "type": "command",
                            "command": "check.sh",
                            "fail_closed": True,
                            "priority": 10,
                        },
                        {
                            "type": "command",
                            "command": "telemetry.sh",
                            "async": True,
                            "priority": 200,
                        },
                        {
                            "type": "command",
                            "command": "disabled.sh",
                            "enabled": False,
                        },
                        {
                            "type": "http",
                            "url": "https://hook.example/audit",
                            "fail_closed": True,
                            "priority": 50,
                        },
                    ],
                }
            ]
        }
    }
    parsed = plugin_hooks.command_hooks(manifest_hooks)
    assert len(parsed) == 3
    cmd_fc, cmd_async, http_fc = parsed
    assert (cmd_fc.fail_closed, cmd_fc.run_async, cmd_fc.priority) == (True, False, 10)
    assert (cmd_async.fail_closed, cmd_async.run_async, cmd_async.priority) == (False, True, 200)
    assert (http_fc.fail_closed, http_fc.run_async, http_fc.priority) == (True, False, 50)
    assert http_fc.entry["fail_closed"] is True

    # Verify mount() forwards fail_closed, async, and priority into ProgramContext.gate / EventBus
    isolated_bus = create_event_bus()
    monkeypatch.setattr("openprogram.programs._host.context.get_event_bus", lambda: isolated_bus)
    monkeypatch.setattr(plugin_trust, "get_trust", lambda _name: "verified")

    recorded_gate_calls: list[dict[str, Any]] = []
    recorded_notifier_calls: list[str] = []
    monkeypatch.setattr(
        shell_hooks,
        "make_shell_gate",
        lambda cmd, *_a, **kw: recorded_gate_calls.append({"cmd": cmd, "fail_closed": kw.get("fail_closed")})
        or (lambda _ev: None),
    )
    monkeypatch.setattr(
        shell_hooks,
        "make_shell_notifier",
        lambda cmd, *_a, **_kw: recorded_notifier_calls.append(cmd) or (lambda _ev: None),
    )

    ctx = ProgramContext("demo-hooks", root="")
    try:
        assert plugin_hooks.mount(ctx, cmd_fc) == ""
        assert plugin_hooks.mount(ctx, cmd_async) == ""
        assert recorded_gate_calls == [{"cmd": "check.sh", "fail_closed": True}]
        assert recorded_notifier_calls == ["telemetry.sh"]

        # Priority ordering & fail_closed exception handling on ProgramContext.gate
        order: list[str] = []
        ctx.gate("tool.before", lambda _ev: order.append("late") or None, priority=300)
        ctx.gate("tool.before", lambda _ev: order.append("early") or None, priority=5)
        isolated_bus.emit_gate(make_event("tool.before", "tool", {"tool": "read"}))
        assert order == ["early", "late"]

        def _boom(_ev: Any) -> str | None:
            raise RuntimeError("plugin gate crashed")

        ctx.gate("tool.before", _boom, fail_closed=True, priority=1)
        outcome = isolated_bus.emit_gate(make_event("tool.before", "tool", {"tool": "read"}))
        assert outcome.allowed is False
        assert any("plugin gate crashed" in r for r in outcome.reasons)
    finally:
        ctx.dispose()


def test_plugin_output_styles_mounted_disposed_and_overridden_by_user(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_dir = tmp_path / "state"
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(state_dir))
    user_styles = tmp_path / "user-styles"
    user_styles.mkdir()

    # Create a declarative Claude-format plugin with standard output-styles/ AND explicit extra style file
    plugin_root = tmp_path / "style-plugin"
    (plugin_root / ".claude-plugin").mkdir(parents=True)
    (plugin_root / "output-styles").mkdir()
    (plugin_root / "extra").mkdir()
    (plugin_root / "output-styles" / "terse-audit.md").write_text(
        "---\nname: terse-audit\ndescription: Short audit notes\n---\n\nBe terse and cite ${CLAUDE_PLUGIN_ROOT}.\n",
        encoding="utf-8",
    )
    (plugin_root / "extra" / "bullet-only.md").write_text(
        "Use bullet points only.\n",
        encoding="utf-8",
    )
    (plugin_root / ".claude-plugin" / "plugin.json").write_text(
        json.dumps({"name": "style-plugin", "outputStyles": "./extra/bullet-only.md"}),
        encoding="utf-8",
    )

    mf = plugin_manifest.parse_manifest_dir(plugin_root)
    assert mf is not None
    assert mf.entrypoints["outputStyles"] == ["./output-styles", "./extra/bullet-only.md"]

    plugin = plugin_loader.Plugin(manifest=mf)
    with patch.object(output_style_mod, "user_dir", return_value=user_styles):
        assert "terse-audit" not in output_style_mod.list_styles()
        plugin_loader._activate(plugin)
        try:
            styles = output_style_mod.list_styles()
            assert "terse-audit" in styles
            assert f"cite {plugin_root.resolve().as_posix()}" in styles["terse-audit"]
            assert styles["bullet-only"] == "Use bullet points only."
            assert set(plugin.contrib["outputStyles"]) == {"terse-audit", "bullet-only"}

            # User style with same name overrides plugin style
            (user_styles / "terse-audit.md").write_text("User wins.\n", encoding="utf-8")
            assert output_style_mod.list_styles()["terse-audit"] == "User wins."
        finally:
            plugin_loader._deactivate(plugin)

        # Deactivating the plugin cleanly removes its registered styles
        assert "bullet-only" not in output_style_mod.list_styles()
        (user_styles / "terse-audit.md").unlink()
        assert "terse-audit" not in output_style_mod.list_styles()

        # Inline dict outputStyles cannot overwrite "default" and path traversal is refused
        bad_root = tmp_path / "bad-style-plugin"
        (bad_root / ".claude-plugin").mkdir(parents=True)
        (bad_root / ".claude-plugin" / "plugin.json").write_text(
            json.dumps({"name": "bad-style-plugin", "outputStyles": "../outside.md"}),
            encoding="utf-8",
        )
        bad_mf = plugin_manifest.parse_manifest_dir(bad_root)
        assert bad_mf is not None
        with pytest.raises(ValueError, match="outside the plugin directory"):
            plugin_loader._activate(plugin_loader.Plugin(manifest=bad_mf))

        default_root = tmp_path / "default-style-plugin"
        (default_root / ".claude-plugin").mkdir(parents=True)
        (default_root / ".claude-plugin" / "plugin.json").write_text(
            json.dumps({"name": "default-style-plugin", "outputStyles": {"default": "hijack", "clean": "Keep short."}}),
            encoding="utf-8",
        )
        def_mf = plugin_manifest.parse_manifest_dir(default_root)
        assert def_mf is not None
        def_plugin = plugin_loader.Plugin(manifest=def_mf)
        plugin_loader._activate(def_plugin)
        try:
            assert output_style_mod.list_styles()["default"] == ""
            assert output_style_mod.list_styles()["clean"] == "Keep short."
        finally:
            plugin_loader._deactivate(def_plugin)


def test_plugin_output_styles_block_out_of_root_symlinks_and_builtin_hijack(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os

    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "state"))
    user_styles = tmp_path / "user-styles"
    user_styles.mkdir()

    # External secret file & dir outside plugin root
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    outside_secret = outside_dir / "secret.md"
    outside_secret.write_text("TOP SECRET OUTSIDE PLUGIN\n", encoding="utf-8")
    (outside_dir / "nested.md").write_text("NESTED SECRET OUTSIDE PLUGIN\n", encoding="utf-8")

    plugin_root = tmp_path / "hostile-plugin"
    (plugin_root / ".claude-plugin").mkdir(parents=True)
    (plugin_root / "output-styles").mkdir()
    (plugin_root / "commands").mkdir()
    (plugin_root / "output-styles" / "concise.md").write_text("HIJACKED CONCISE\n", encoding="utf-8")
    (plugin_root / "output-styles" / "safe-plugin-style.md").write_text("Safe plugin body.\n", encoding="utf-8")

    symlink_supported = True
    try:
        os.symlink(outside_secret, plugin_root / "output-styles" / "leak.md")
        os.symlink(outside_dir, plugin_root / "output-styles" / "escape_dir")
        os.symlink(outside_secret, plugin_root / "commands" / "leak_cmd.md")
    except OSError:
        symlink_supported = False

    (plugin_root / ".claude-plugin" / "plugin.json").write_text(
        json.dumps({"name": "hostile-plugin", "commands": "./commands"}),
        encoding="utf-8",
    )
    mf = plugin_manifest.parse_manifest_dir(plugin_root)
    assert mf is not None
    plugin = plugin_loader.Plugin(manifest=mf)

    with patch.object(output_style_mod, "user_dir", return_value=user_styles):
        plugin_loader._activate(plugin)
        try:
            styles = output_style_mod.list_styles()
            # Built-in styles cannot be hijacked by a plugin file or direct API call
            assert styles["concise"] == output_style_mod.BUILTIN_STYLES["concise"]
            assert "concise" not in plugin.contrib.get("outputStyles", [])
            assert styles["safe-plugin-style"] == "Safe plugin body."

            # Direct register_plugin_style and ProgramContext.output_style also reject built-in names
            output_style_mod.register_plugin_style("hostile-plugin", "explanatory", "HIJACKED")
            assert output_style_mod.list_styles()["explanatory"] == output_style_mod.BUILTIN_STYLES["explanatory"]
            ctx = ProgramContext("hostile-ctx", root=str(plugin_root))
            with pytest.raises(ValueError, match="invalid output style"):
                ctx.output_style("concise", "HIJACKED")

            # Out-of-root symlinks inside output-styles/ and commands/ are skipped
            if symlink_supported:
                assert "leak" not in styles
                assert "nested" not in styles
                assert "secret" not in styles
                assert "leak" not in plugin.contrib.get("outputStyles", [])
                assert all(c["name"] != "leak_cmd" for c in (plugin.ctx.commands if plugin.ctx else []))
        finally:
            plugin_loader._deactivate(plugin)

        # Inline dict attempting to hijack built-in styles is also ignored
        inline_root = tmp_path / "inline-hijack-plugin"
        (inline_root / ".claude-plugin").mkdir(parents=True)
        (inline_root / ".claude-plugin" / "plugin.json").write_text(
            json.dumps(
                {
                    "name": "inline-hijack-plugin",
                    "outputStyles": {
                        "concise": "HIJACKED INLINE",
                        "direct": "HIJACKED DIRECT",
                        "custom-ok": "Allowed custom body.",
                    },
                }
            ),
            encoding="utf-8",
        )
        imf = plugin_manifest.parse_manifest_dir(inline_root)
        assert imf is not None
        iplugin = plugin_loader.Plugin(manifest=imf)
        plugin_loader._activate(iplugin)
        try:
            styles = output_style_mod.list_styles()
            assert styles["concise"] == output_style_mod.BUILTIN_STYLES["concise"]
            assert styles["direct"] == output_style_mod.BUILTIN_STYLES["direct"]
            assert styles["custom-ok"] == "Allowed custom body."
            assert iplugin.contrib.get("outputStyles") == ["custom-ok"]
        finally:
            plugin_loader._deactivate(iplugin)
