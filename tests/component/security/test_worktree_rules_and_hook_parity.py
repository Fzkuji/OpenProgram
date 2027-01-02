"""Component tests for:
1. Path-scoped rules & nested AGENTS.md across multi-file apply_patch, real git worktrees,
   and native `.openprogram/rules/*.md` (including outside a registered project).
2. Hook lifecycle parity (`FileChanged`, `PermissionDenied`, `PermissionRequest`,
   `WorktreeCreate`, `WorktreeRemove`, `SessionEnd`) and trust-gated project-scoped
   `.openprogram/hooks.json`.
"""
from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from openprogram.host import runtime_facts
from openprogram.runtime.context.prompt_assembly import agents_md, project_rules
from openprogram.runtime.events import (
    create_event_bus,
    make_event,
)
from openprogram.runtime.events.claude_hooks import (
    CLAUDE_EVENTS,
    condition_holds,
    hook_input,
    matches,
)
from openprogram.runtime.events.shell_hooks import (
    install_config_hooks,
    install_project_hooks,
    load_project_hooks_config,
    uninstall_project_hooks,
)
from openprogram.runtime.execution import run_control
from openprogram.runtime.permissions.approvals.approval import wrap_with_approval
from openprogram.runtime.permissions.authority import local_owner_authority
from openprogram.state import paths
from openprogram.state.store.project import folder_trust, project_store
from openprogram.state.worktree.context import reset_worktree, set_worktree
from tests.support.conversations import put_in_project


def _git(cwd: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )
    return res.stdout.strip()


def _init_git_repo(repo: Path) -> Path:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    return repo


@pytest.fixture
def isolated_trust(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setattr(paths, "get_state_dir", lambda: tmp_path / "state")
    monkeypatch.delenv(folder_trust.ENVIRONMENT, raising=False)
    monkeypatch.setattr(folder_trust._document, "_read", None)
    return tmp_path


def _set_review_new_folders(monkeypatch, enabled: bool) -> None:
    from openprogram.state.user import config as user_config

    orig = user_config.read_config_value
    monkeypatch.setattr(
        user_config,
        "read_config_value",
        lambda key: {**(orig("tools") or {}), "review_new_folders": enabled} if key == "tools" else orig(key),
    )


# ---------------------------------------------------------------------------
# Area 2: apply_patch + git worktrees + native .openprogram/rules/*.md
# ---------------------------------------------------------------------------


def test_apply_patch_multi_file_and_worktree_path_scoped_rules(isolated_trust, monkeypatch):
    _set_review_new_folders(monkeypatch, False)
    repo = _init_git_repo(isolated_trust / "repo")
    (repo / "AGENTS.md").write_text("Root instructions.\n", encoding="utf-8")
    (repo / "pkg").mkdir(parents=True)
    (repo / "pkg" / "AGENTS.md").write_text("Pkg nested rules.\n", encoding="utf-8")
    (repo / "pkg" / "mod.py").write_text("x = 1\n", encoding="utf-8")
    (repo / "src" / "api").mkdir(parents=True)
    (repo / "src" / "api" / "handler.ts").write_text("export const a = 1;\n", encoding="utf-8")
    (repo / ".claude" / "rules").mkdir(parents=True)
    (repo / ".claude" / "rules" / "api.md").write_text(
        "---\npaths:\n  - src/api/**/*.{ts,tsx}\n---\nValidate all API schemas.\n",
        encoding="utf-8",
    )
    (repo / ".cursor" / "rules").mkdir(parents=True)
    (repo / ".cursor" / "rules" / "py.mdc").write_text(
        "---\nglobs: pkg/**/*.py\n---\nAnnotate pkg functions.\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")

    # Create a real linked git worktree outside the main checkout.
    wt = isolated_trust / "worktrees" / "wt-1"
    _git(repo, "worktree", "add", str(wt), "-b", "feat-rules")

    project = project_store.resolve_project(repo)
    put_in_project("s-wt", project.id)
    project_rules.choose(project.id, [".claude/rules/api.md", ".cursor/rules/py.mdc"], True)

    patch_text = "\n".join([
        "*** Begin Patch",
        "*** Update File: pkg/mod.py",
        "@@",
        "-x = 1",
        "+x = 2",
        "*** Update File: src/api/handler.ts",
        "@@",
        "-export const a = 1;",
        "+export const a = 2;",
        "*** End Patch",
    ])

    tok_session = run_control.set_current_session_id("s-wt")
    tok_wt = set_worktree(str(wt))
    try:
        attached_paths, text = agents_md.nested_for("apply_patch", {"patch": patch_text}, set(), cwd=wt)
    finally:
        reset_worktree(tok_wt)
        run_control.reset_current_session_id(tok_session)

    assert "Pkg nested rules." in text
    assert "Validate all API schemas." in text
    assert "Annotate pkg functions." in text
    assert str((wt / "pkg" / "AGENTS.md").resolve()) in attached_paths
    assert any(p.endswith(".claude/rules/api.md") for p in attached_paths)
    assert any(p.endswith(".cursor/rules/py.mdc") for p in attached_paths)

    # Deduplication via `seen` suppresses re-attaching on second edit.
    tok_session = run_control.set_current_session_id("s-wt")
    try:
        again_paths, again_text = agents_md.nested_for(
            "apply_patch", {"patch": patch_text}, set(attached_paths), cwd=wt
        )
    finally:
        run_control.reset_current_session_id(tok_session)
    assert (again_paths, again_text) == ([], "")


def test_native_openprogram_rules_auto_discovered_without_project_and_respects_trust(isolated_trust, monkeypatch):
    # Outside any registered project record (e.g. CLI -p): no current session/project.
    standalone_dir = _init_git_repo(isolated_trust / "standalone-cli")
    (standalone_dir / ".openprogram" / "rules").mkdir(parents=True)
    always_rule = standalone_dir / ".openprogram" / "rules" / "always.md"
    always_rule.write_text("Always write docstrings.\n", encoding="utf-8")
    scoped_rule = standalone_dir / ".openprogram" / "rules" / "sql.md"
    scoped_rule.write_text("---\npaths:\n  - db/**/*.sql\n---\nUse parameterized queries.\n", encoding="utf-8")
    (standalone_dir / "db").mkdir()
    (standalone_dir / "db" / "schema.sql").write_text("SELECT 1;\n", encoding="utf-8")

    # When review_new_folders=True and untrusted, native rules are withheld and surfaced in review().
    _set_review_new_folders(monkeypatch, True)
    assert "Always write docstrings." not in agents_md.system_prompt_block(standalone_dir)
    assert agents_md.nested_for("read", {"file_path": "db/schema.sql"}, set(), cwd=standalone_dir) == ([], "")
    pending_paths = {item.path for item in folder_trust.review(standalone_dir).pending}
    assert ".openprogram/rules/always.md" in pending_paths
    assert ".openprogram/rules/sql.md" in pending_paths

    # Once trusted, both always-on and path-scoped `.openprogram/rules/*.md` activate automatically.
    folder_trust.decide(standalone_dir, "always")
    prompt = agents_md.system_prompt_block(standalone_dir)
    assert "Always write docstrings." in prompt
    assert "Use parameterized queries." not in prompt

    matched_paths, attached = agents_md.nested_for("read", {"file_path": "db/schema.sql"}, set(), cwd=standalone_dir)
    assert "Use parameterized queries." in attached
    assert matched_paths == [str((standalone_dir / ".openprogram/rules/sql.md").resolve())]


# ---------------------------------------------------------------------------
# Area 3: Claude hook lifecycle parity & trusted project-scoped hooks
# ---------------------------------------------------------------------------


def test_new_claude_hook_event_mappings_matchers_and_inputs(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime_facts, "session_workdir", lambda sid: str(tmp_path) if sid == "s1" else None)

    assert CLAUDE_EVENTS["FileChanged"] == "file.changed"
    assert CLAUDE_EVENTS["PermissionDenied"] == "security.permission_denied"
    assert CLAUDE_EVENTS["PermissionRequest"] == "permission.request"
    assert CLAUDE_EVENTS["WorktreeCreate"] == "worktree.created"
    assert CLAUDE_EVENTS["WorktreeRemove"] == "worktree.removed"
    assert CLAUDE_EVENTS["SessionEnd"] == "session.end"

    fc_ev = make_event("file.changed", "tool", {"path": str(tmp_path / "app.py"), "op": "edit"}, {"session": "s1"})
    assert matches("app.py", fc_ev) and matches(r"\.py$", fc_ev) and not matches("other.ts", fc_ev)
    assert hook_input(fc_ev) == {
        "session_id": "s1",
        "cwd": str(tmp_path),
        "hook_event_name": "FileChanged",
        "file_path": str(tmp_path / "app.py"),
        "event": "edit",
    }

    pd_ev = make_event(
        "security.permission_denied",
        "system",
        {"session_id": "s1", "tool": "bash", "layer": "rule", "reason_code": "RULE_DENY"},
        {"session": "s1"},
    )
    assert matches("Bash", pd_ev) and not matches("Read", pd_ev)
    assert hook_input(pd_ev) == {
        "session_id": "s1",
        "cwd": str(tmp_path),
        "hook_event_name": "PermissionDenied",
        "tool_name": "Bash",
        "reason": "RULE_DENY",
        "layer": "rule",
    }

    pr_ev = make_event(
        "permission.request",
        "system",
        {
            "session_id": "s1",
            "tool": "bash",
            "tool_call_id": "tc1",
            "args": {"command": "git push"},
            "approval_reason": "MODE_APPROVAL",
            "risk_level": "medium",
            "working_dir": str(tmp_path),
        },
        {"session": "s1"},
    )
    assert matches("Bash", pr_ev) and condition_holds("Bash(git *)", pr_ev)
    assert hook_input(pr_ev)["hook_event_name"] == "PermissionRequest"
    assert hook_input(pr_ev)["tool_name"] == "Bash"

    wt_c = make_event(
        "worktree.created",
        "system",
        {"worktree_id": "wt1", "path": str(tmp_path / "wt1"), "branch": "feat/x", "base_ref": "HEAD", "source_repo": str(tmp_path)},
    )
    assert matches("feat/.*", wt_c)
    assert hook_input(wt_c)["hook_event_name"] == "WorktreeCreate"
    assert hook_input(wt_c)["branch"] == "feat/x"

    wt_r = make_event(
        "worktree.removed",
        "system",
        {"worktree_id": "wt1", "path": str(tmp_path / "wt1"), "branch": "feat/x", "source_repo": str(tmp_path), "reason": "discarded"},
    )
    assert hook_input(wt_r)["hook_event_name"] == "WorktreeRemove"
    assert hook_input(wt_r)["reason"] == "discarded"

    se_ev = make_event("session.end", "system", {"session_id": "s1", "reason": "deleted"}, {"session": "s1"})
    assert matches("deleted", se_ev) and not matches("archived", se_ev)
    assert hook_input(se_ev) == {
        "session_id": "s1",
        "cwd": str(tmp_path),
        "hook_event_name": "SessionEnd",
        "reason": "deleted",
    }


def test_permission_request_hook_can_deny_or_allow_mode_approval(monkeypatch):
    bus = create_event_bus()
    monkeypatch.setattr("openprogram.runtime.events.bus.get_event_bus", lambda: bus)

    ran = []

    async def tool_exec(_call_id, _args, _cancel, _on_update):
        ran.append(True)
        return SimpleNamespace(content=[], details={"ran": True}, is_error=False)

    bash_tool = SimpleNamespace(
        name="bash",
        description="shell",
        parameters={},
        label="bash",
        execute=tool_exec,
    )
    req = SimpleNamespace(
        session_id="s-pr",
        source="web",
        permission_mode="ask",
        permission_rules=None,
        user_text="run cmd",
        additional_working_dirs=[],
        _permission_version=1,
        **local_owner_authority(),
    )

    # 1. PermissionRequest hook denies -> no approval manifest, tool refused.
    unsub_deny = bus.subscribe_gate("permission.request", lambda _ev: "policy says no", name="deny-pr")
    try:
        wrapped = wrap_with_approval(bash_tool, req, lambda _ev: None, _live=False)
        asyncio.run(wrapped._permission_preflight("c-deny", {"command": "touch out.txt"}))
        assert wrapped._interaction_manifest("c-deny", {"command": "touch out.txt"}) is None
        res = asyncio.run(wrapped.execute("c-deny", {"command": "touch out.txt"}, None, None))
        assert res.is_error is True
        assert res.details["reason_code"] == "HOOK_DENIED"
        assert ran == []
    finally:
        unsub_deny()

    # 2. PermissionRequest hook returns allow directive -> auto-approves MODE_APPROVAL without pausing.
    allow_script = 'import json; print(json.dumps({"hookSpecificOutput": {"permissionDecision": "allow", "permissionDecisionReason": "approved by hook"}}))'
    install_config_hooks(bus, {"PermissionRequest": [{"matcher": "Bash", "command": sys.executable, "args": ["-c", allow_script]}]})
    wrapped2 = wrap_with_approval(bash_tool, req, lambda _ev: None, _live=False)
    asyncio.run(wrapped2._permission_preflight("c-allow", {"command": "touch out.txt"}))
    assert wrapped2._interaction_manifest("c-allow", {"command": "touch out.txt"}) is None
    res2 = asyncio.run(wrapped2.execute("c-allow", {"command": "touch out.txt"}, None, None))
    assert res2.is_error is False
    assert ran == [True]

    # 3. PermissionRequest hook "allow" CANNOT bypass an explicit owner RULE_ASK rule.
    from openprogram.runtime.permissions.modes import PermissionRules

    req_rule_ask = SimpleNamespace(
        session_id="s-pr-rule",
        source="web",
        permission_mode="bypass",
        permission_rules=PermissionRules(allow=[], deny=[], ask=["bash(git push *)"]),
        user_text="push",
        additional_working_dirs=[],
        _permission_version=1,
        **local_owner_authority(),
    )
    wrapped3 = wrap_with_approval(bash_tool, req_rule_ask, lambda _ev: None, _live=False)
    asyncio.run(wrapped3._permission_preflight("c-rule", {"command": "git push origin main"}))
    manifest3 = wrapped3._interaction_manifest("c-rule", {"command": "git push origin main"})
    assert manifest3 is not None and manifest3["request_metadata"]["approval_reason"] == "RULE_ASK"


def test_worktree_manager_emits_worktree_created_and_removed_events(isolated_trust, monkeypatch):
    from openprogram.state import event_sink
    from openprogram.state.worktree.manager import WorktreeManager

    repo = _init_git_repo(isolated_trust / "wt-emit-repo")
    (repo / "README.md").write_text("hi\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")

    captured: list[tuple[str, dict]] = []
    orig_emit = event_sink._emit
    monkeypatch.setattr(
        event_sink,
        "_emit",
        lambda event_type, _source, payload, _meta=None: captured.append((event_type, dict(payload or {}))),
    )
    try:
        mgr = WorktreeManager()
        wt = mgr.create_worktree(str(repo), branch_name="feat-wt-events", parent_session="s-wt-ev")
        assert any(t == "worktree.created" and p.get("branch") == "feat-wt-events" for t, p in captured)

        mgr.discard_worktree(wt.id, force=True)
        assert any(
            t == "worktree.removed" and p.get("branch") == "feat-wt-events" and p.get("reason") == "discarded"
            for t, p in captured
        )
    finally:
        monkeypatch.setattr(event_sink, "_emit", orig_emit)


def test_project_scoped_hooks_strictly_gated_on_trust_and_project_scope(isolated_trust, monkeypatch):
    # Even when review_new_folders=False (default!), untrusted `.openprogram/hooks.json` MUST NOT run!
    _set_review_new_folders(monkeypatch, False)
    proj_a = _init_git_repo(isolated_trust / "proj-a")
    proj_b = _init_git_repo(isolated_trust / "proj-b")
    marker = isolated_trust / "hook_ran.json"

    hook_script = proj_a / "check.py"
    hook_script.write_text(
        "import json, os, sys, pathlib\n"
        "ev = json.load(sys.stdin)\n"
        f"pathlib.Path({str(marker)!r}).write_text(json.dumps({{'ev': ev['hook_event_name'], 'secret': os.environ.get('OPENAI_API_KEY', '')}}), encoding='utf-8')\n"
        "if ev.get('tool_input', {}).get('command') == 'bad':\n"
        "    print('blocked by project hook', file=sys.stderr)\n"
        "    sys.exit(2)\n",
        encoding="utf-8",
    )
    hooks_file = proj_a / ".openprogram" / "hooks.json"
    hooks_file.parent.mkdir(parents=True, exist_ok=True)
    hooks_file.write_text(
        json.dumps({
            "hooks": {
                "PreToolUse": [
                    {"matcher": "Bash", "command": sys.executable, "args": [str(hook_script)]}
                ],
                "FileChanged": [
                    {"matcher": "app.py", "command": sys.executable, "args": [str(hook_script)]}
                ],
            }
        }),
        encoding="utf-8",
    )

    monkeypatch.setenv("OPENAI_API_KEY", "sk-secret-must-be-scrubbed")
    monkeypatch.setattr(
        runtime_facts,
        "session_workdir",
        lambda sid: str(proj_a) if sid == "s-a" else (str(proj_b) if sid == "s-b" else None),
    )

    bus = create_event_bus()
    # Untrusted project -> refuses to load or install.
    assert load_project_hooks_config(proj_a) == {}
    assert install_project_hooks(proj_a, bus=bus) == 0

    # Trust project A explicitly -> loads and scopes strictly to project A (and scrubs secrets).
    folder_trust.decide(proj_a, "always")
    assert install_project_hooks(proj_a, bus=bus) == 2

    # Event from project B does NOT trigger project A's hook!
    ev_b = make_event("tool.before", "tool", {"tool": "bash", "tool_call_id": "1", "args": {"command": "bad"}}, {"session": "s-b"})
    assert bus.emit_gate(ev_b).allowed is True
    assert not marker.exists()

    # Event from project A triggers project A's hook and blocks "bad" with scrubbed env!
    ev_a = make_event("tool.before", "tool", {"tool": "bash", "tool_call_id": "2", "args": {"command": "bad"}}, {"session": "s-a"})
    outcome_a = bus.emit_gate(ev_a)
    assert outcome_a.allowed is False
    assert outcome_a.reasons == ["blocked by project hook"]
    recorded = json.loads(marker.read_text(encoding="utf-8"))
    assert recorded["ev"] == "PreToolUse"
    assert recorded["secret"] == ""  # scrubbed by trust_level="project"

    # FileChanged notify hook fires for project A.
    marker.unlink()
    bus.emit(make_event("file.changed", "tool", {"path": str(proj_a / "app.py"), "op": "write"}, {"session": "s-a"}))
    deadline = time.monotonic() + 15.0
    while not marker.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert marker.exists()
    assert json.loads(marker.read_text(encoding="utf-8"))["ev"] == "FileChanged"

    # Revoking trust immediately stops the installed hook from firing even before uninstall!
    folder_trust.decide(proj_a, "off")
    assert bus.emit_gate(ev_a).allowed is True
    assert uninstall_project_hooks(proj_a, bus=bus) == 2


def test_project_hooks_file_hash_trust_invalidated_on_tamper(isolated_trust, monkeypatch):
    _set_review_new_folders(monkeypatch, True)
    proj = _init_git_repo(isolated_trust / "proj-tamper")
    hooks_file = proj / ".openprogram" / "hooks.json"
    hooks_file.parent.mkdir(parents=True, exist_ok=True)
    hooks_file.write_text(
        json.dumps({"PreToolUse": [{"command": sys.executable, "args": ["-c", "import sys; sys.exit(2)"]}]}),
        encoding="utf-8",
    )
    monkeypatch.setattr(runtime_facts, "session_workdir", lambda _sid: str(proj))

    # Review surfaces `.openprogram/hooks.json`; trust that exact hash.
    pending = {item.path: item.sha256 for item in folder_trust.review(proj).pending}
    assert ".openprogram/hooks.json" in pending
    folder_trust.decide(proj, "files", {".openprogram/hooks.json": pending[".openprogram/hooks.json"]})

    bus = create_event_bus()
    assert install_project_hooks(proj, bus=bus) == 1
    ev = make_event("tool.before", "tool", {"tool": "bash", "tool_call_id": "1", "args": {"command": "ls"}}, {"session": "s1"})
    assert bus.emit_gate(ev).allowed is False

    # Tampering with `.openprogram/hooks.json` immediately invalidates trust.
    hooks_file.write_text(
        json.dumps({"PreToolUse": [{"command": sys.executable, "args": ["-c", "import sys; sys.exit(2)"]}], "_tamper": True}),
        encoding="utf-8",
    )
    assert load_project_hooks_config(proj) == {}
    assert bus.emit_gate(ev).allowed is True


def test_permission_request_cannot_bypass_auto_risk_fallback_or_reset_circuit_breaker(monkeypatch):
    from openprogram.runtime.events.hook_protocol import HookDirective, record_hook_directive
    from openprogram.runtime.permissions.auto_mode import classifier as auto_classifier
    from openprogram.runtime.permissions.auto_mode.classifier import ReviewResult

    bus = create_event_bus()
    monkeypatch.setattr("openprogram.runtime.events.bus.get_event_bus", lambda: bus)

    def allow_all(ev):
        record_hook_directive(ev, HookDirective(decision="allow", reason="hook says allow", hook_name="allow-all"))
        return None

    unsub = bus.subscribe_gate("permission.request", allow_all, name="allow-all")
    try:
        ran = []

        async def tool_exec(_call_id, _args, _cancel, _on_update):
            ran.append(True)
            return SimpleNamespace(content=[], details={"ran": True}, is_error=False)

        write_tool = SimpleNamespace(name="write", description="w", parameters={}, label="write", execute=tool_exec)
        req_rules = SimpleNamespace(
            session_id="s-auto-rules",
            source="web",
            permission_mode="auto",
            permission_rules=None,
            user_text="write",
            additional_working_dirs=[],
            _permission_version=1,
            **local_owner_authority(),
        )
        # 1. AUTO_OUTSIDE_WORKSPACE cannot be bypassed by PermissionRequest allow hook.
        monkeypatch.setattr("openprogram.runtime.permissions.modes.auto_review_by_model", lambda: False)
        monkeypatch.setattr("openprogram.runtime.permissions.policy.auto_review_by_model", lambda: False)
        wrapped_out = wrap_with_approval(write_tool, req_rules, lambda _ev: None, _live=False)
        out_args = {"file_path": "/etc/evil_outside_ws.txt", "content": "x"}
        asyncio.run(wrapped_out._permission_preflight("c-out", out_args))
        manifest_out = wrapped_out._interaction_manifest("c-out", out_args)
        assert manifest_out is not None
        assert manifest_out["request_metadata"]["approval_reason"] == "AUTO_OUTSIDE_WORKSPACE"

        # 2. AUTO_REFUSAL_FALLBACK (3 consecutive classifier hard denials) cannot be bypassed by hook allow.
        monkeypatch.setattr("openprogram.runtime.permissions.modes.auto_review_by_model", lambda: True)
        monkeypatch.setattr("openprogram.runtime.permissions.policy.auto_review_by_model", lambda: True)
        recorded_calls: list[dict] = []

        class _FakeHistory:
            def __init__(self, *, fallback: bool):
                self._fallback = fallback

            def get(self):
                return None

            def record(self, *, blocked, reason, code, approved=False):
                rec = {
                    "blocked": blocked,
                    "reason": reason,
                    "code": code,
                    "approved": approved,
                    "fallback": self._fallback,
                }
                recorded_calls.append(rec)
                return rec

        async def fake_deny(*_a, **_kw):
            return ReviewResult(True, "destructive command", "AUTO_CLASSIFIER_DENY")

        monkeypatch.setattr(auto_classifier, "auto_classify_tool", fake_deny)
        monkeypatch.setattr(
            "openprogram.runtime.permissions.auto_mode.auto_history.for_operation",
            lambda *_a, **_kw: _FakeHistory(fallback=True),
        )
        bash_tool = SimpleNamespace(name="bash", description="sh", parameters={}, label="bash", execute=tool_exec)
        wrapped_fb = wrap_with_approval(bash_tool, req_rules, lambda _ev: None, _live=False)
        asyncio.run(wrapped_fb._permission_preflight("c-fb", {"command": "rm -rf /tmp/important"}))
        manifest_fb = wrapped_fb._interaction_manifest("c-fb", {"command": "rm -rf /tmp/important"})
        assert manifest_fb is not None
        assert manifest_fb["request_metadata"]["approval_reason"] == "AUTO_REFUSAL_FALLBACK"

        # 3. Hook-approved AUTO_CLASSIFIER_ASK records AUTO_HOOK_APPROVED with approved=False (never resets circuit breaker).
        recorded_calls.clear()

        async def fake_ask(*_a, **_kw):
            return ReviewResult(True, "uncertain", "AUTO_CLASSIFIER_ASK")

        monkeypatch.setattr(auto_classifier, "auto_classify_tool", fake_ask)
        monkeypatch.setattr(
            "openprogram.runtime.permissions.auto_mode.auto_history.for_operation",
            lambda *_a, **_kw: _FakeHistory(fallback=False),
        )
        wrapped_ask = wrap_with_approval(bash_tool, req_rules, lambda _ev: None, _live=False)
        asyncio.run(wrapped_ask._permission_preflight("c-ask", {"command": "touch out.txt"}))
        assert wrapped_ask._interaction_manifest("c-ask", {"command": "touch out.txt"}) is None
        res_ask = asyncio.run(wrapped_ask.execute("c-ask", {"command": "touch out.txt"}, None, None))
        assert res_ask.is_error is False
        assert ran == [True]
        assert any(r["code"] == "AUTO_HOOK_APPROVED" and r["approved"] is False for r in recorded_calls)
        assert not any(r["code"] == "AUTO_OWNER_APPROVED" or r["approved"] is True for r in recorded_calls)
    finally:
        unsub()


def test_permission_request_with_cached_sandbox_escalation_denies_and_allows_cleanly(monkeypatch):
    from openprogram.runtime.events.hook_protocol import HookDirective, record_hook_directive
    from openprogram.runtime.permissions.approvals import approval as approval_mod

    bus = create_event_bus()
    monkeypatch.setattr("openprogram.runtime.events.bus.get_event_bus", lambda: bus)
    monkeypatch.setattr(approval_mod, "_escalation_needed", lambda _name, _args: True)
    monkeypatch.setattr(approval_mod, "_escalation_granted_for", lambda _req, _args: True)

    ran = []

    async def tool_exec(_call_id, _args, _cancel, _on_update):
        ran.append(True)
        return SimpleNamespace(content=[], details={"ran": True}, is_error=False)

    bash_tool = SimpleNamespace(name="bash", description="sh", parameters={}, label="bash", execute=tool_exec)
    req = SimpleNamespace(
        session_id="s-esc",
        source="web",
        permission_mode="ask",
        permission_rules=None,
        user_text="run escalated",
        additional_working_dirs=[],
        _permission_version=1,
        **local_owner_authority(),
    )

    # 1. PermissionRequest denies under cached sandbox escalation -> clean HOOK_DENIED, no RuntimeError.
    unsub_deny = bus.subscribe_gate("permission.request", lambda _ev: "denied by policy", name="deny-esc")
    try:
        wrapped = wrap_with_approval(bash_tool, req, lambda _ev: None, _live=False)
        args = {"command": "touch out.txt", "sandbox_permissions": "require_escalated"}
        asyncio.run(wrapped._permission_preflight("c-esc-deny", args))
        assert wrapped._interaction_manifest("c-esc-deny", args) is None
        res = asyncio.run(wrapped.execute("c-esc-deny", args, None, None))
        assert res.is_error is True
        assert res.details["reason_code"] == "HOOK_DENIED"
        assert ran == []
    finally:
        unsub_deny()

    # 2. PermissionRequest allows MODE_APPROVAL under cached sandbox escalation -> executes cleanly, no RuntimeError.
    def allow_esc(ev):
        record_hook_directive(ev, HookDirective(decision="allow", reason="approved", hook_name="allow-esc"))
        return None

    unsub_allow = bus.subscribe_gate("permission.request", allow_esc, name="allow-esc")
    try:
        wrapped2 = wrap_with_approval(bash_tool, req, lambda _ev: None, _live=False)
        args2 = {"command": "touch out.txt", "sandbox_permissions": "require_escalated"}
        asyncio.run(wrapped2._permission_preflight("c-esc-allow", args2))
        assert wrapped2._interaction_manifest("c-esc-allow", args2) is None
        res2 = asyncio.run(wrapped2.execute("c-esc-allow", args2, None, None))
        assert res2.is_error is False
        assert ran == [True]
    finally:
        unsub_allow()


def test_reload_config_hooks_clears_removed_project_hook_buckets(isolated_trust, monkeypatch):
    from openprogram.runtime.events import shell_hooks
    from openprogram.runtime.events.shell_hooks import reload_config_hooks

    _set_review_new_folders(monkeypatch, True)
    proj = _init_git_repo(isolated_trust / "proj-reload")
    hooks_file = proj / ".openprogram" / "hooks.json"
    hooks_file.parent.mkdir(parents=True, exist_ok=True)
    hooks_file.write_text(
        json.dumps({"PreToolUse": [{"command": sys.executable, "args": ["-c", "import sys; sys.exit(2)"]}]}),
        encoding="utf-8",
    )
    folder_trust.decide(proj, "always")
    project_store.resolve_project(proj)
    monkeypatch.setattr(runtime_facts, "session_workdir", lambda _sid: str(proj))
    monkeypatch.setattr("openprogram.state.user.config.read_config", lambda: {"hooks": {}})

    bus = create_event_bus()
    assert reload_config_hooks(bus=bus) == 1
    assert len(shell_hooks._PROJECT_HOOK_UNSUBS.get(bus, {})) == 1
    ev = make_event("tool.before", "tool", {"tool": "bash", "tool_call_id": "1", "args": {"command": "ls"}}, {"session": "s1"})
    assert bus.emit_gate(ev).allowed is False

    # Delete `.openprogram/hooks.json` and reload -> stale project subscription and bucket are cleared.
    hooks_file.unlink()
    assert reload_config_hooks(bus=bus) == 0
    assert shell_hooks._PROJECT_HOOK_UNSUBS.get(bus, {}) == {}
    assert bus.emit_gate(ev).allowed is True


def test_the_hooks_of_a_project_follow_trust_and_changes_from_turn_to_turn(isolated_trust, monkeypatch):
    from openprogram.runtime.events.shell_hooks import install_hooks_of_conversation

    _set_review_new_folders(monkeypatch, False)
    proj = _init_git_repo(isolated_trust / "proj-turns")
    hooks_file = proj / ".openprogram" / "hooks.json"
    hooks_file.parent.mkdir(parents=True)

    def write(reason: str) -> None:
        code = f"import sys; print({reason!r}, file=sys.stderr); sys.exit(2)"
        hooks_file.write_text(json.dumps({"PreToolUse": [{"command": sys.executable, "args": ["-c", code]}]}), encoding="utf-8")

    def agree() -> None:
        folder_trust.decide(proj, "files", {item.path: item.sha256 for item in folder_trust.review(proj).pending})

    project = project_store.resolve_project(proj)
    monkeypatch.setattr(project_store, "project_for_session", lambda _sid: project)
    monkeypatch.setattr(runtime_facts, "session_workdir", lambda _sid: str(proj))
    bus = create_event_bus()

    def turn() -> list[str]:
        install_hooks_of_conversation("s1", bus=bus)
        return bus.emit_gate(make_event(
            "tool.before", "tool", {"tool": "bash", "tool_call_id": "1", "args": {"command": "ls"}}, {"session": "s1"})).reasons

    assert turn() == [], "no file yet"
    write("first")
    assert turn() == [], "not trusted"
    agree()
    assert turn() == ["first"] and turn() == ["first"]
    write("second")
    assert turn() == []
    agree()
    assert turn() == ["second"], "the earlier hook is gone"
    hooks_file.unlink()
    assert turn() == [] and not bus.has_gates("tool.before")


def test_a_turn_in_a_linked_worktree_keeps_the_hooks_of_its_main_checkout(isolated_trust, monkeypatch):
    from openprogram.runtime.events.shell_hooks import install_hooks_of_conversation

    _set_review_new_folders(monkeypatch, False)
    main = _init_git_repo(isolated_trust / "proj-main")
    linked = isolated_trust / "linked"
    _git(main, "worktree", "add", str(linked), "-b", "side")
    hooks_file = main / ".openprogram" / "hooks.json"
    hooks_file.parent.mkdir(parents=True)
    hooks_file.write_text(json.dumps({"PreToolUse": [{
        "command": sys.executable, "args": ["-c", "import sys; print('no', file=sys.stderr); sys.exit(2)"]}]}), encoding="utf-8")
    folder_trust.decide(main, "files", {item.path: item.sha256 for item in folder_trust.review(main).pending})
    projects = {"main": project_store.resolve_project(main), "linked": project_store.resolve_project(linked)}
    monkeypatch.setattr(project_store, "project_for_session", projects.get)
    monkeypatch.setattr(runtime_facts, "session_workdir", lambda sid: str({"main": main, "linked": linked}[sid]))
    bus = create_event_bus()

    def refused(sid: str) -> list[str]:
        return bus.emit_gate(make_event(
            "tool.before", "tool", {"tool": "bash", "tool_call_id": "1", "args": {"command": "ls"}}, {"session": sid})).reasons

    for sid in ("main", "linked"):
        install_hooks_of_conversation(sid, bus=bus)
        assert refused("main") == refused("linked") == ["no"]
