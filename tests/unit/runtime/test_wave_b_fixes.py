"""Unit regression tests for Wave B: harness permissions, continuation routing, and remote HTTP resolution."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from openprogram.interfaces.server.remote_machines import links
from openprogram.interfaces.server.remote_machines.http_proxy import (
    resolve_remote_http_target,
)
from openprogram.runtime.conversation.turn_runtime import loop_runner
from openprogram.runtime.harnesses.antigravity import engine as ag_engine
from openprogram.runtime.harnesses.cursor import engine as cursor_engine
from openprogram.runtime.harnesses import permissions
from openprogram.runtime.harnesses.permissions import has_deny_rules, plan_mode_prefix
from openprogram.runtime.permissions.authority import local_owner_authority
from openprogram.runtime.permissions.modes import PermissionRules


def _asking(**fields):
    return SimpleNamespace(**local_owner_authority(), session_id="s1", source="cli", agent_id="main", **fields)


def evaluate_harness_permission(req, **call):
    found = permissions.evaluate_harness_permission(req, **call)
    return found.outcome, found.code


@pytest.fixture
def clean_remote_links():
    yield
    for machine_id in list(links._sessions) + list(links._projects):
        links._sessions.pop(machine_id, None)
        links._projects.pop(machine_id, None)
    links._owner.clear()
    links._route.clear()


def test_harness_permission_modes_and_rules(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "openprogram.state.worktree.context.current_worktree_path",
        lambda: str(tmp_path),
    )

    # 1. Explicit deny beats bypass.
    req_bypass_deny = _asking(
        permission_mode="bypass",
        permission_rules=PermissionRules(deny=["bash(rm *)"]),
        additional_working_dirs=[],
    )
    assert evaluate_harness_permission(
        req_bypass_deny, tool="bash", arguments={"command": "rm -rf /tmp/foo"}, kind="execute"
    ) == ("deny", "RULE_DENY")
    assert evaluate_harness_permission(
        req_bypass_deny, tool="bash", arguments={"command": "ls -la"}, kind="execute"
    ) == ("allow", "MODE_UNRESTRICTED")

    # 2. Plan mode denies non-read-only even if allow/ask rules exist, permits read-only.
    req_plan = _asking(
        permission_mode="plan",
        permission_rules=PermissionRules(allow=["bash(*)"]),
        additional_working_dirs=[],
    )
    assert evaluate_harness_permission(
        req_plan, tool="bash", arguments={"command": "ls"}, kind="execute"
    ) == ("deny", "PLAN_MODE_DENY")
    assert evaluate_harness_permission(
        req_plan, tool="read_file", arguments={"path": str(tmp_path / "a.py")}, kind="read"
    ) == ("allow", "SAFE_TOOL")

    # 3. Allow rule skips interactive prompt in ask mode; ask rule wins over allow.
    req_rules = _asking(
        permission_mode="ask",
        permission_rules=PermissionRules(allow=["read_file"], ask=["bash(git push*)"]),
        additional_working_dirs=[],
    )
    assert evaluate_harness_permission(
        req_rules, tool="read_file", arguments={"path": "README.md"}, kind="read"
    ) == ("allow", "RULE_ALLOW")
    assert evaluate_harness_permission(
        req_rules, tool="bash", arguments={"command": "git push origin dev"}, kind="execute"
    ) == ("ask", "RULE_ASK")

    # 4. acceptEdits allows reads and workspace edits, asks on unsafe edit paths or shell commands.
    req_accept = _asking(
        permission_mode="acceptEdits",
        permission_rules=None,
        additional_working_dirs=[],
    )
    assert evaluate_harness_permission(
        req_accept, tool="edit_file", arguments={"path": str(tmp_path / "src.py")}, kind="edit"
    ) == ("allow", "SAFE_EDIT")
    assert evaluate_harness_permission(
        req_accept, tool="edit_file", arguments={"path": "/etc/passwd"}, kind="edit"
    ) == ("ask", "MODE_APPROVAL")
    assert evaluate_harness_permission(
        req_accept, tool="bash", arguments={"command": "pytest"}, kind="execute"
    ) == ("ask", "MODE_APPROVAL")

    # 5. auto allows read-only and ordinary calls, and asks only about destructive ones.
    req_auto = _asking(permission_mode="auto", permission_rules=None)
    assert evaluate_harness_permission(
        req_auto, tool="grep", arguments={"pattern": "foo"}, kind="search"
    ) == ("allow", "SAFE_TOOL")
    assert evaluate_harness_permission(
        req_auto, tool="write_file", arguments={"path": str(tmp_path / "x.txt")}, kind="edit"
    ) == ("allow", "AUTO_RULES")
    assert evaluate_harness_permission(
        req_auto, tool="bash", arguments={"command": "pytest -q"}, kind="execute"
    ) == ("allow", "AUTO_RULES")
    assert evaluate_harness_permission(
        req_auto, tool="bash", arguments={"command": "rm -rf ~/"}, kind="execute"
    ) == ("ask", "AUTO_HIGH_RISK")


@pytest.mark.parametrize("arguments, verdict", [
    ({"cmd": "rm -rf ~/work"}, "deny"), ({"command": ["bash", "-lc", "rm -rf x"]}, "deny"),
    ({"command": "rm", "args": ["-rf", "x"]}, "deny"), ({"commandLine": "ls"}, "allow"),
    ({}, "ask"), ({"command": ""}, "ask"), ({"title": "clean up"}, "ask"),
])
def test_a_command_is_read_however_the_agent_names_it(arguments, verdict):
    """A rule for the shell holds for every spelling; a command that was not sent is asked about."""
    rules = PermissionRules(deny=["bash(rm:*)"], allow=["bash"])
    for mode in ("auto", "bypass"):
        req = _asking(permission_mode=mode, permission_rules=rules)
        assert evaluate_harness_permission(req, tool="Run", arguments=arguments, kind="execute")[0] == verdict
    plain = _asking(permission_mode="bypass", permission_rules=None)
    assert evaluate_harness_permission(plain, tool="Run", arguments=arguments, kind="execute")[0] == "allow"


def test_cursor_and_antigravity_permission_helpers(monkeypatch):
    req_bypass_clean = SimpleNamespace(
        session_id="s1", user_text="hi", attachments=[], permission_mode="bypass", permission_rules=None,
    )
    t_clean = cursor_engine.CursorTurn(
        req=req_bypass_clean, history=[], on_event=lambda _: None, cancel_event=None,
        assistant_msg_id="m1", ordered_blocks_out=[],
    )
    assert t_clean.force is True

    req_bypass_deny = SimpleNamespace(
        session_id="s1", user_text="hi", attachments=[], permission_mode="bypass",
        permission_rules=PermissionRules(deny=["bash(rm *)"]),
    )
    assert has_deny_rules(req_bypass_deny) is True
    t_deny = cursor_engine.CursorTurn(
        req=req_bypass_deny, history=[], on_event=lambda _: None, cancel_event=None,
        assistant_msg_id="m1", ordered_blocks_out=[],
    )
    assert t_deny.force is False

    monkeypatch.setattr("openprogram.state.authority.render_outside_input", lambda _r, text: text)
    req_plan = SimpleNamespace(
        session_id="s1", user_text="inspect code", attachments=[], permission_mode="plan", permission_rules=None,
    )
    assert "Plan mode: read-only" in plan_mode_prefix(req_plan)
    t_plan = cursor_engine.CursorTurn(
        req=req_plan, history=[], on_event=lambda _: None, cancel_event=None,
        assistant_msg_id="m1", ordered_blocks_out=[],
    )
    assert "Plan mode: read-only" in t_plan._text(None)

    ag_turn = ag_engine.AntigravityTurn(
        req=req_plan, history=[], on_event=lambda _: None, cancel_event=None,
        assistant_msg_id="m1", ordered_blocks_out=[],
    )
    ag_turn.via = ag_engine.APP
    assert "Plan mode: read-only" in ag_turn._text(None)


def test_resolve_remote_http_target_variants(clean_remote_links, monkeypatch):
    monkeypatch.setattr(links, "_projects_changed", lambda: None)
    links._store("studio", "sessions", [{"id": "s-rem", "title": "Remote chat"}])

    # Session REST path (singular and plural)
    assert resolve_remote_http_target("/api/session/s-rem/activity/runs", [("limit", "20")]) == (
        "studio", "/api/session/s-rem/activity/runs", [("limit", "20")], None,
    )
    assert resolve_remote_http_target("/api/sessions/s-rem/export", [("format", "md")]) == (
        "studio", "/api/sessions/s-rem/export", [("format", "md")], None,
    )

    # Project REST paths (URL-encoded and @machine/id segments)
    assert resolve_remote_http_target("/api/projects/%40studio%2Fp1/logo", []) == (
        "studio", "/api/projects/p1/logo", [], None,
    )
    assert resolve_remote_http_target("/api/projects/@studio/p1/logo/generate", []) == (
        "studio", "/api/projects/p1/logo/generate", [], None,
    )

    # Query params with remote session_id or @machine/project
    assert resolve_remote_http_target("/api/file-thumbnail", [("session_id", "s-rem"), ("path", "a.pptx")]) == (
        "studio", "/api/file-thumbnail", [("session_id", "s-rem"), ("path", "a.pptx")], None,
    )
    assert resolve_remote_http_target("/files/raw", [("project_id", "@studio/p1"), ("path", "a.png")]) == (
        "studio", "/files/raw", [("project_id", "p1"), ("path", "a.png")], None,
    )

    # JSON body target for /api/chat/* claims draft session & rewrites project_id
    res = resolve_remote_http_target(
        "/api/chat/branch", [], body_json={"session_id": "draft-9", "project_id": "@studio/p1"},
    )
    assert res == ("studio", "/api/chat/branch", [], {"session_id": "draft-9", "project_id": "p1"})
    assert links.owner_of("draft-9") == "studio"

    # Excluded paths and machine conflict
    assert resolve_remote_http_target("/api/projects/logo-capabilities", []) is None
    assert resolve_remote_http_target("/api/sessions/archive", []) is None
    assert resolve_remote_http_target("/api/auth/login", [("session_id", "s-rem")]) is None
    assert resolve_remote_http_target(
        "/api/session/s-rem/executions", [("project_id", "@other/p2")],
    ) is None


def test_loop_runner_continuation_for_harness_pinned_session(monkeypatch):
    from openprogram.runtime import harness_link

    calls = []

    class _FakeEngine:
        def run_turn(self, **kwargs):
            calls.append(("harness", kwargs["req"].model_override))
            return "harness-ok", {}, []

    fake_engine = _FakeEngine()
    monkeypatch.setattr(
        harness_link,
        "turn_engine",
        lambda r: None if str(getattr(r, "model_override", "") or "").startswith("anthropic/") else fake_engine,
    )

    # Case 1: continuation has NO native durable model -> routes to harness instead of crashing
    cont_harness = SimpleNamespace(resolved_snapshot={"model": {"provider": "codex-harness", "id": "gpt-5"}})
    req1 = SimpleNamespace(session_id="s1", user_msg_id="u1", model_override="codex-harness/gpt-5")
    text, _, _ = loop_runner.run_loop_blocking(
        req=req1, history=[], on_event=lambda _: None, cancel_event=None, continuation=cont_harness,
    )
    assert text == "harness-ok"
    assert calls == [("harness", "codex-harness/gpt-5")]

    # Case 2: continuation carries a native durable model -> preserves native continuation req.model_override
    seen_req = []

    def _fake_resolve(r, **_kwargs):
        seen_req.append(r.model_override)
        raise RuntimeError("reached_native_resolve")

    monkeypatch.setattr(loop_runner, "resolve_agent_runtime", _fake_resolve)
    cont_native = SimpleNamespace(
        resolved_snapshot={"model": {"provider": "anthropic", "id": "claude-sonnet-4"}},
    )
    req2 = SimpleNamespace(session_id="s1", user_msg_id="u1", model_override="deepseek-harness/ds", branch_id=None)
    monkeypatch.setattr(
        "openprogram.runtime.conversation.session_settings.workdir.runtime_location_for",
        lambda *_a, **_k: {"workdir": "/tmp"},
    )
    with pytest.raises(RuntimeError, match="reached_native_resolve"):
        loop_runner.run_loop_blocking(
            req=req2, history=[], on_event=lambda _: None, cancel_event=None, continuation=cont_native,
        )
    assert seen_req == ["anthropic/claude-sonnet-4"]
