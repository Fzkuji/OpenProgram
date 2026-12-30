"""Unit tests for deferred PR/MR tools and deferred LSP refactoring/quick-fix tools."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import time
from types import SimpleNamespace
from typing import Any

from jsonschema import Draft7Validator
import pytest

from openprogram.host.lsp import client as lsp_client
from openprogram.models.providers.schema.dialects import gemini_openapi
from openprogram.models.providers.schema.strict import fixup_for_strict
from openprogram.programs import agent_tools, apply_default_deferral, split_tools_for_dispatch
from openprogram.programs._host.runtime import Tier, get as get_tool, tool_requires_approval, tool_tier
from openprogram.programs._host.tool_search import _tool_search_run, install_turn_tools
from openprogram.programs.tools.code.lsp import (
    lsp_code_actions,
    lsp_implementation,
    lsp_rename,
    shared as lsp_shared,
)
from openprogram.programs.tools.code.lsp.lsp_code_actions import _code_actions_impl
from openprogram.programs.tools.code.lsp.lsp_implementation import _implementation_impl
from openprogram.programs.tools.code.lsp.lsp_rename import _rename_impl
from openprogram.programs.tools.code.pr import (
    pr_checks,
    pr_diff,
    pr_list,
    pr_read,
    pr_reply_thread,
    pr_review,
)
from openprogram.programs.tools.code.pr import backend as pr_backend
from openprogram.runtime.agent_registry import builtin_agents
from openprogram.runtime.permissions import policy, tool_authority, tool_profiles
from openprogram.runtime.permissions.auto_mode.classifier import safe_call
from openprogram.runtime.permissions.auto_mode.risk_tier import assess_tool_risk
from openprogram.runtime.permissions.modes import PermissionRules
from openprogram.runtime.permissions.refusal import Refused as PermissionRefused
from openprogram.runtime.security.taint import TaintSummary
from openprogram.runtime.tool_calls import limits
from openprogram.state.subagent_envelope import (
    READ_ONLY_ALLOWED_TOOLS,
    READ_ONLY_DENIED_TOOLS,
    SubagentBudgetEnvelope,
    SubagentEnvelopeTracker,
)
from openprogram.state.worktree import folder_git, git_hosts, merge_requests, pull_requests
from openprogram.state.worktree.folder_git import FolderGitError
from openprogram.state.worktree.git_hosts import GitHost, GitLabServer

ALL_NEW_TOOL_NAMES = (
    "pr_list",
    "pr_read",
    "pr_diff",
    "pr_checks",
    "pr_review",
    "pr_reply_thread",
    "lsp_implementation",
    "lsp_code_actions",
    "lsp_rename",
)
PR_READ_NAMES = ("pr_list", "pr_read", "pr_diff", "pr_checks")
PR_WRITE_NAMES = ("pr_review", "pr_reply_thread")
HEAD_SHA = "a" * 40


def _owner_req(
    mode: str = "ask",
    *,
    rules: PermissionRules | None = None,
    can_approve: bool = True,
    source: str = "web",
) -> SimpleNamespace:
    from openprogram.runtime.permissions.authority import local_owner_authority

    auth = local_owner_authority()
    return SimpleNamespace(
        session_id="test-session",
        agent_id="main",
        permission_mode=mode,
        permission_rules=rules,
        source=source,
        can_approve=can_approve,
        approval_callback=(lambda *_a, **_kw: None) if can_approve else None,
        authority=auth,
        additional_working_dirs=[],
        **auth,
    )


# ---------------------------------------------------------------------------
# 1. Registration, Tier.DEFERRED, tool_search discovery, and strict schemas
# ---------------------------------------------------------------------------


def test_all_nine_new_tools_are_deferred_discoverable_and_strict_schema_valid() -> None:
    apply_default_deferral()
    full_tools = agent_tools(toolset="full")
    resident, catalog = split_tools_for_dispatch(full_tools, loaded=())
    resident_names = {t.name for t in resident}
    catalog_names = {name for name, _desc in catalog}

    for name in ALL_NEW_TOOL_NAMES:
        tool = get_tool(name)
        assert tool is not None, f"{name} is not registered"
        assert tool_tier(tool) is Tier.DEFERRED, f"{name} must be Tier.DEFERRED"
        assert name not in resident_names, f"{name} must NOT be resident"
        assert name in catalog_names, f"{name} must appear in deferred catalog"
        hint = getattr(tool, "_search_hint", "")
        assert isinstance(hint, str) and len(hint) >= 10, f"{name} missing concise search_hint"

        # Strict OpenAI/Anthropic schema + Gemini OpenAPI conversion.
        strict_schema = fixup_for_strict(tool.parameters)
        assert set(strict_schema["required"]) == set(strict_schema["properties"].keys())
        Draft7Validator.check_schema(strict_schema)
        gem_schema = gemini_openapi(tool.parameters)
        assert gem_schema["type"] == "object"

    # Discoverable via tool_search keywords & explicit select.
    install_turn_tools(full_tools)
    _text_pr, loaded_pr = _tool_search_run("pull request review diff", max_results=6)
    assert any(t.name.startswith("pr_") for t in loaded_pr)

    _text_lsp, loaded_lsp = _tool_search_run("lsp rename quick fix implementation", max_results=6)
    assert {t.name for t in loaded_lsp} & {"lsp_rename", "lsp_code_actions", "lsp_implementation"}

    _text_sel, loaded_sel = _tool_search_run("select:pr_read,lsp_rename")
    assert [t.name for t in loaded_sel] == ["pr_read", "lsp_rename"]


# ---------------------------------------------------------------------------
# 2. Permission profiles: read-only vs mutating, Plan, approval, subagent envelopes
# ---------------------------------------------------------------------------


def test_pr_and_lsp_permission_profiles_plan_mode_and_subagent_envelopes(tmp_path: Path) -> None:
    sample_file = tmp_path / "mod.py"
    sample_file.write_text("x = 1\n", encoding="utf-8")

    # Read-only tools: safe in Plan, Ask, Auto, and read-only subagents.
    for name in (*PR_READ_NAMES, "lsp_implementation"):
        tool = get_tool(name)
        assert tool is not None
        assert limits.reads_only(tool, {}) is True
        assert safe_call(name, {}) is True
        assert tool_authority.capability_for_tool(name, {}) == "fs.read"
        assert tool_requires_approval(tool, {})[0] is False
        assert name in READ_ONLY_ALLOWED_TOOLS
        assert name not in READ_ONLY_DENIED_TOOLS

        dec_plan = policy.permission_decision(tool, _owner_req("plan"), {})
        assert dec_plan.outcome == "allow", (name, dec_plan)
        dec_ask = policy.permission_decision(tool, _owner_req("ask"), {})
        assert dec_ask.outcome == "allow", (name, dec_ask)
        risk = assess_tool_risk(name, {}, agent_tool=tool)
        assert risk.tier == "low" and risk.fast_allow is True

    # Mutating PR tools: external side effects, denied in Plan & read-only envelopes, require approval.
    for name in PR_WRITE_NAMES:
        tool = get_tool(name)
        assert tool is not None
        assert limits.reads_only(tool, {"number": 1}) is False
        assert safe_call(name, {"number": 1}) is False
        assert tool_authority.capability_for_tool(name, {"number": 1}) == "network.send"
        assert policy.sends_on_behalf(name) is True
        assert tool_requires_approval(tool, {"number": 1})[0] is True
        assert name in READ_ONLY_DENIED_TOOLS

        dec_plan = policy.permission_decision(tool, _owner_req("plan"), {"number": 1})
        assert dec_plan.outcome == "deny" and dec_plan.code == "PLAN_MODE_DENY"

        dec_ask = policy.permission_decision(tool, _owner_req("ask"), {"number": 1})
        assert dec_ask.outcome == "ask"

        dec_accept = policy.permission_decision(tool, _owner_req("acceptEdits"), {"number": 1})
        assert dec_accept.outcome == "ask"

        # Respects explicit permission rules (deny / allow).
        dec_deny_rule = policy.permission_decision(
            tool, _owner_req("ask", rules=PermissionRules(deny=[name])), {"number": 1}
        )
        assert dec_deny_rule.outcome == "deny"
        dec_allow_rule = policy.permission_decision(
            tool, _owner_req("ask", rules=PermissionRules(allow=[name])), {"number": 1}
        )
        assert dec_allow_rule.outcome == "allow"

        # High risk in Auto mode, escalating to critical/ask under suspicious taint.
        risk_clean = assess_tool_risk(name, {"number": 1}, agent_tool=tool)
        assert risk_clean.tier == "high" and risk_clean.fast_allow is False
        risk_tainted = assess_tool_risk(
            name,
            {"number": 1},
            agent_tool=tool,
            taint=TaintSummary(tainted=True, suspicious=True, sources=("web_fetch",)),
        )
        assert risk_tainted.tier == "critical" and risk_tainted.escalation == "ask"

    # Dynamic read/write profile on lsp_code_actions (including Plan-mode Layer 8 & written_paths).
    from openprogram.runtime.permissions import file_safety

    assert limits.reads_only(lsp_code_actions, {"file": str(sample_file), "line": 1, "apply": False}) is True
    assert limits.reads_only(lsp_code_actions, {"file": str(sample_file), "line": 1, "apply": True}) is False
    assert file_safety.written_targets("lsp_code_actions", {"file": str(sample_file), "apply": False}) == []
    assert file_safety.written_targets("lsp_code_actions", {"file": str(sample_file), "apply": True}) == [
        os.path.abspath(str(sample_file))
    ]
    assert tool_authority.capability_for_tool("lsp_code_actions", {"apply": False}) == "fs.read"
    assert tool_authority.capability_for_tool("lsp_code_actions", {"apply": True}) == "fs.write"
    assert tool_requires_approval(lsp_code_actions, {"apply": False})[0] is False
    assert tool_requires_approval(lsp_code_actions, {"apply": True})[0] is True
    assert policy.permission_decision(
        lsp_code_actions, _owner_req("ask"), {"file": str(sample_file), "line": 1, "apply": False}
    ).outcome == "allow"
    assert policy.permission_decision(
        lsp_code_actions, _owner_req("ask"), {"file": str(sample_file), "line": 1, "apply": True}
    ).outcome == "ask"
    assert policy.permission_decision(
        lsp_code_actions, _owner_req("plan"), {"file": str(sample_file), "line": 1, "apply": False}
    ).outcome == "allow"
    dec_ca_plan = policy.permission_decision(
        lsp_code_actions,
        _owner_req("plan"),
        {"file": str(sample_file), "line": 1, "apply": True, "action_index": 1},
    )
    assert dec_ca_plan.outcome == "deny" and dec_ca_plan.code == "PLAN_MODE_DENY"
    dec_ca_plan_allow = policy.permission_decision(
        lsp_code_actions,
        _owner_req("plan", rules=PermissionRules(allow=["lsp_code_actions"])),
        {"file": str(sample_file), "line": 1, "apply": True, "action_index": 1},
    )
    assert dec_ca_plan_allow.outcome == "deny" and dec_ca_plan_allow.code == "PLAN_MODE_DENY"

    # lsp_rename: mutating by default, Plan-denied, read-only envelope denied, dry_run safe.
    assert "lsp_rename" in READ_ONLY_DENIED_TOOLS
    assert tool_authority.capability_for_tool("lsp_rename", {"dry_run": False}) == "fs.write"
    assert tool_authority.capability_for_tool("lsp_rename", {"dry_run": True}) == "fs.read"
    assert tool_requires_approval(lsp_rename, {"dry_run": False})[0] is True
    assert tool_requires_approval(lsp_rename, {"dry_run": True})[0] is False
    assert safe_call("lsp_rename", {"dry_run": True}) is True
    assert safe_call("lsp_rename", {"dry_run": False}) is False
    assert policy.permission_decision(
        lsp_rename, _owner_req("plan"), {"file": str(sample_file), "line": 1, "new_name": "y"}
    ).code == "PLAN_MODE_DENY"
    assert policy.permission_decision(
        lsp_rename, _owner_req("ask"), {"file": str(sample_file), "line": 1, "new_name": "y", "dry_run": False}
    ).outcome == "ask"

    # Read-only subagent envelopes (explorer & verifier presets + generic read_only envelope).
    ro_tracker = SubagentEnvelopeTracker(SubagentBudgetEnvelope(read_only=True), execution_id="ro-generic")
    for ro_name in (*PR_READ_NAMES, "lsp_implementation"):
        assert ro_tracker.check_tool_allowed(ro_name, is_known_read_only=True) is None
    assert ro_tracker.check_tool_allowed("lsp_code_actions", is_known_read_only=True) is None
    assert ro_tracker.check_tool_allowed("lsp_code_actions", is_known_read_only=False) is not None
    for mut_name in (*PR_WRITE_NAMES, "lsp_rename"):
        assert ro_tracker.check_tool_allowed(mut_name, is_known_read_only=True) is not None

    for preset_id in ("explorer", "verifier"):
        preset = builtin_agents.specialist_preset(preset_id)
        assert preset is not None
        tracker = SubagentEnvelopeTracker(builtin_agents.specialist_preset_envelope(preset), execution_id=preset_id)
        for allowed in (*PR_READ_NAMES, "lsp_implementation"):
            assert tracker.check_tool_allowed(allowed, is_known_read_only=True) is None
        for denied in (*PR_WRITE_NAMES, "lsp_rename"):
            assert tracker.check_tool_allowed(denied, is_known_read_only=True) is not None


def test_lsp_code_actions_apply_refuses_in_plan_mode(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "mod.py"
    target.write_text("x = 1\n", encoding="utf-8")
    from openprogram.runtime.agent.turns import request as turn_request

    monkeypatch.setattr(turn_request, "get_turn_request", lambda: _owner_req("plan"))
    with pytest.raises(PermissionRefused) as exc_info:
        _code_actions_impl(str(target), line=1, apply=True, action_index=1)
    assert exc_info.value.refusal.code == "PLAN_MODE_DENY"
    tool_res = asyncio.run(
        lsp_code_actions.execute(
            "call-plan-deny",
            {"file": str(target), "line": 1, "apply": True, "action_index": 1},
            None,
            None,
        )
    )
    assert tool_res.is_error is True
    assert "Plan mode" in tool_res.content[0].text


# ---------------------------------------------------------------------------
# 3. PR/MR tools — GitHub & GitLab mocks, auto-detection, bounded output, scrubbing
# ---------------------------------------------------------------------------


def test_pr_tools_github_local_and_explicit_remote(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo_dir = tmp_path / "gh_repo"
    repo_dir.mkdir()
    monkeypatch.setattr(pr_backend, "_default_workdir", lambda: str(repo_dir))
    monkeypatch.setattr(folder_git, "_require_repo", lambda p: str(repo_dir))
    monkeypatch.setattr(
        git_hosts,
        "of_folder",
        lambda _root: GitHost(git_hosts.GITHUB, "github.com", "acme/widget", "https://github.com/acme/widget"),
    )
    monkeypatch.setattr(folder_git, "folder_status", lambda _root, **_kw: {"branch": "feat/auth", "is_repo": True})
    monkeypatch.setattr(folder_git, "open_pull_request", lambda _root, _br: {"number": 42, "state": "OPEN"})

    monkeypatch.setattr(
        pull_requests,
        "list_open",
        lambda root, which="all", words="", after=None: {
            "repository": "acme/widget",
            "total": 2,
            "after": "cursor-2",
            "pulls": [
                {
                    "number": 42,
                    "title": "Add token refresh",
                    "url": "https://github.com/acme/widget/pull/42",
                    "author": "alice",
                    "branch": "feat/auth",
                    "base": "main",
                    "state": "OPEN",
                    "is_draft": False,
                    "review_decision": "REVIEW_REQUIRED",
                    "checks": {"total": 2, "passed": 1, "pending": 0, "failed_count": 1, "failed": [{"name": "pytest"}]},
                }
            ],
        },
    )
    secret_tok = "ghp_" + "A" * 36
    monkeypatch.setattr(
        pull_requests,
        "read",
        lambda root, num, threads=30: {
            "number": num,
            "url": f"https://github.com/acme/widget/pull/{num}",
            "title": "Add token refresh",
            "body": f"Fixes auth leak {secret_tok}",
            "state": "OPEN",
            "is_draft": False,
            "author": "alice",
            "branch": "feat/auth",
            "base": "main",
            "head": HEAD_SHA,
            "mergeable": "MERGEABLE",
            "merge_state": "CLEAN",
            "review_decision": "REVIEW_REQUIRED",
            "additions": 120,
            "deletions": 15,
            "files": 3,
            "checks": [
                {"name": "pytest", "outcome": "failed", "conclusion": "FAILURE", "required": True, "url": "https://ci/1"},
                {"name": "ruff", "outcome": "passed", "conclusion": "SUCCESS", "required": False, "url": "https://ci/2"},
            ],
            "comments": [{"author": "bob", "body": "Looks close", "at": "2026-01-01T00:00:00Z", "review": "COMMENTED"}],
            "threads": [
                {
                    "id": "PRRT_abc123",
                    "path": "src/auth.py",
                    "line": 18,
                    "resolved": False,
                    "outdated": False,
                    "diff": "@@ -15,3 +15,4 @@\n+refresh()",
                    "comments": [{"author": "bob", "body": "Check expiry edge case"}],
                    "comments_left_out": 0,
                }
            ],
            "threads_left_out": 0,
        },
    )
    monkeypatch.setattr(
        pull_requests,
        "changes",
        lambda root, num, page=1: {
            "head": HEAD_SHA,
            "total": 3,
            "next": None,
            "files": [
                {"path": "src/auth.py", "old_path": None, "op": "modify", "added": 50, "removed": 5, "diff": "+x\n" * 600},
                {"path": "src/huge.py", "old_path": None, "op": "modify", "added": 500, "removed": 0, "diff": "+line\n" * 1200},
                {"path": "assets/icon.png", "old_path": None, "op": "add", "added": 0, "removed": 0, "diff": None},
            ],
        },
    )
    monkeypatch.setattr(
        pull_requests,
        "read_checks",
        lambda root, num: {
            "number": num,
            "title": "Add token refresh",
            "state": "OPEN",
            "branch": "feat/auth",
            "base": "main",
            "head": HEAD_SHA,
            "checks": [
                {"name": "ruff", "outcome": "passed", "conclusion": "SUCCESS", "required": False, "url": "https://ci/2"},
                {"name": "pytest", "outcome": "failed", "conclusion": "FAILURE", "required": True, "url": "https://ci/1"},
            ],
        },
    )
    recorded_reviews: list[dict[str, Any]] = []
    monkeypatch.setattr(
        pull_requests,
        "review",
        lambda root, num, *, verdict, head, body="", lines=None: (
            recorded_reviews.append({"num": num, "verdict": verdict, "head": head, "body": body, "lines": lines})
            or {"review": "APPROVED" if verdict == "approve" else "COMMENTED"}
        ),
    )
    recorded_replies: list[tuple[int, str, str]] = []
    recorded_resolves: list[tuple[int, str, bool]] = []
    monkeypatch.setattr(
        pull_requests,
        "reply",
        lambda root, num, tid, body: (
            recorded_replies.append((num, tid, body)) or {"url": "https://github.com/acme/widget/pull/42#r1"}
        ),
    )
    monkeypatch.setattr(
        pull_requests,
        "resolve",
        lambda root, num, tid, *, resolved: (
            recorded_resolves.append((num, tid, resolved)) or {"resolved": resolved}
        ),
    )

    # pr_list
    out_list = pr_backend.pr_list_impl(which="all", limit=10)
    assert "#42 [OPEN] Add token refresh" in out_list
    assert "1 failed, 1 passed" in out_list
    assert "next cursor: cursor-2" in out_list

    # pr_read auto-detects PR #42 from branch, redacts secrets, surfaces thread_id
    out_read = pr_backend.pr_read_impl()
    assert "GitHub PR #42 [OPEN]: Add token refresh" in out_read
    assert f"Head: {HEAD_SHA}" in out_read
    assert "thread_id=PRRT_abc123 | src/auth.py:18 [unresolved]" in out_read
    assert secret_tok not in out_read

    # pr_diff bounds output strictly and supports path filtering
    out_diff_bounded = pr_backend.pr_diff_impl(max_chars=1200)
    assert len(out_diff_bounded) < 2000
    assert "truncated at 1200 chars" in out_diff_bounded
    assert "src/huge.py" in out_diff_bounded

    out_diff_filtered = pr_backend.pr_diff_impl(number=42, path="auth.py", max_chars=5000)
    assert "src/auth.py" in out_diff_filtered
    assert "src/huge.py" not in out_diff_filtered

    # pr_checks orders failed before passed and honors failed_only
    out_checks_all = pr_backend.pr_checks_impl()
    assert out_checks_all.index("[FAILED] pytest") < out_checks_all.index("[PASSED] ruff")
    out_checks_failed = pr_backend.pr_checks_impl(failed_only=True)
    assert "[FAILED] pytest" in out_checks_failed
    assert "[PASSED] ruff" not in out_checks_failed

    # pr_review auto-fetches head when omitted and forwards inline comments
    out_review = pr_backend.pr_review_impl(
        number=42,
        verdict="comment",
        body="One nit",
        comments=[{"path": "src/auth.py", "line": 18, "body": "Handle None", "side": "new"}],
    )
    assert "Submitted GitHub PR review on #42" in out_review
    assert recorded_reviews[0]["head"] == HEAD_SHA
    assert recorded_reviews[0]["lines"][0]["path"] == "src/auth.py"

    # pr_reply_thread replies + resolves
    out_reply = pr_backend.pr_reply_thread_impl(number=42, thread_id="PRRT_abc123", body="Fixed!", resolve=True)
    assert "Replied to thread PRRT_abc123 on GitHub PR #42" in out_reply
    assert "Thread PRRT_abc123 resolved" in out_reply
    assert recorded_replies == [(42, "PRRT_abc123", "Fixed!")]
    assert recorded_resolves == [(42, "PRRT_abc123", True)]

    # Empty body + resolve=None rejected cleanly
    assert pr_backend.pr_reply_thread_impl(number=42, thread_id="PRRT_abc123").startswith("Error:")


def test_pr_tools_gitlab_explicit_remote_url_and_mr_number_extraction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pr_backend, "_default_workdir", lambda: str(tmp_path))
    monkeypatch.setattr(folder_git, "_require_repo", lambda _p: (_ for _ in ()).throw(FolderGitError("not a git repo")))
    gl_server = GitLabServer("https://gitlab.example.com")
    gl_host = GitHost(
        git_hosts.GITLAB,
        "gitlab.example.com",
        "group/sub/proj",
        "https://gitlab.example.com/group/sub/proj",
        gl_server,
    )
    monkeypatch.setattr(git_hosts, "host_of", lambda _url: gl_host)
    monkeypatch.setattr(
        merge_requests,
        "read",
        lambda place, _root, num, threads=30: {
            "number": num,
            "url": f"{place.page}/-/merge_requests/{num}",
            "title": "Migrate pipeline",
            "body": "GitLab MR description",
            "state": "OPEN",
            "is_draft": True,
            "author": "dana",
            "branch": "feat/ci",
            "base": "main",
            "head": HEAD_SHA,
            "blocker": "ci_must_pass",
            "checks": [{"name": "unit", "outcome": "pending", "conclusion": "", "required": True}],
            "comments": [],
            "threads": [{"id": "abcdef1234", "path": "ci.yml", "line": 4, "resolved": False, "comments": []}],
            "threads_left_out": 0,
            "host": place.view(),
        },
    )
    unapproved: list[int] = []
    monkeypatch.setattr(
        merge_requests,
        "unapprove",
        lambda place, _root, num: (unapproved.append(num) or {"review": "UNAPPROVED"}),
    )

    out = pr_backend.pr_read_impl(repo="https://gitlab.example.com/group/sub/proj/-/merge_requests/17")
    assert "GitLab MR !17 [OPEN] [DRAFT]: Migrate pipeline" in out
    assert "blocker: ci_must_pass" in out
    assert "thread_id=abcdef1234 | ci.yml:4 [unresolved]" in out

    out_un = pr_backend.pr_review_impl(
        number=17,
        verdict="unapprove",
        repo="https://gitlab.example.com/group/sub/proj",
    )
    assert "GitLab MR review on !17" in out_un and "UNAPPROVED" in out_un
    assert unapproved == [17]


def test_pr_tools_remote_github_slug_works_outside_git_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pr_backend, "_default_workdir", lambda: str(tmp_path))
    monkeypatch.setattr(folder_git, "_require_repo", lambda _p: (_ for _ in ()).throw(FolderGitError("not a git repo")))
    seen_args: list[tuple[str, ...]] = []

    def fake_gh_json(root: str, *args: str, stdin=None, timeout=0):
        seen_args.append(args)
        if args[:2] == ("pr", "view"):
            return {
                "number": 99,
                "url": "https://github.com/octocat/hello-world/pull/99",
                "title": "Remote PR",
                "state": "OPEN",
                "headRefName": "patch-1",
                "headRefOid": HEAD_SHA,
                "baseRefName": "main",
                "isCrossRepository": True,
                "statusCheckRollup": [{"name": "build", "status": "COMPLETED", "conclusion": "SUCCESS"}],
            }
        return {}

    monkeypatch.setattr(pull_requests, "_gh_json", fake_gh_json)
    out = pr_backend.pr_checks_impl(repo="https://github.com/octocat/hello-world/pull/99")
    assert "GitHub PR #99 [OPEN]: Remote PR" in out
    assert "[PASSED] build (SUCCESS)" in out
    assert any("--repo" in call and "octocat/hello-world" in call for call in seen_args)


# ---------------------------------------------------------------------------
# 4. LSP implementation, code_actions, rename — transactional edit, rollback, security
# ---------------------------------------------------------------------------


class _FakeLspServer:
    def __init__(self, workspace: str) -> None:
        self.workspace = workspace
        self.last_used_at = time.monotonic()
        self._diagnostics: dict[str, list[dict[str, Any]]] = {}
        self.implementations: list[dict[str, Any]] = []
        self.actions: list[dict[str, Any]] = []
        self.resolved_edits: dict[str, dict[str, Any]] = {}
        self.prepare_supported: bool = False
        self.prepare_result: dict[str, Any] | None = {"range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 3}}}
        self.rename_edit: dict[str, Any] | None = None
        self.calls: list[tuple[str, Any]] = []

    def open_file(self, path: str) -> str:
        return lsp_client.path_to_uri(path)

    def implementation(self, uri: str, pos: dict[str, int]) -> list[dict[str, Any]]:
        self.calls.append(("implementation", (uri, pos)))
        return list(self.implementations)

    def code_actions(
        self,
        uri: str,
        range_dict: dict[str, Any],
        diagnostics: list[dict[str, Any]] | None = None,
        *,
        only: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        self.calls.append(("code_actions", {"uri": uri, "range": range_dict, "diagnostics": diagnostics, "only": only}))
        return list(self.actions)

    def supports_code_action_resolve(self) -> bool:
        return bool(self.resolved_edits)

    def resolve_code_action(self, action: dict[str, Any]) -> dict[str, Any]:
        self.calls.append(("resolve_code_action", action.get("title")))
        title = str(action.get("title") or "")
        return {**action, "edit": self.resolved_edits.get(title)}

    def supports_prepare_rename(self) -> bool:
        return self.prepare_supported

    def prepare_rename(self, uri: str, pos: dict[str, int]) -> dict[str, Any] | None:
        self.calls.append(("prepare_rename", (uri, pos)))
        return self.prepare_result

    def rename(self, uri: str, pos: dict[str, int], new_name: str) -> dict[str, Any] | None:
        self.calls.append(("rename", (uri, pos, new_name)))
        return self.rename_edit


def test_lsp_implementation_symbol_snap_and_formatting(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    iface = tmp_path / "iface.py"
    impl_file = tmp_path / "impl.py"
    iface.write_text("😀class Runner:\n    def execute(self) -> None: ...\n", encoding="utf-8")
    impl_file.write_text("class FastRunner(Runner):\n    def execute(self) -> None:\n        pass\n", encoding="utf-8")

    server = _FakeLspServer(str(tmp_path))
    server.implementations = [
        {
            "targetUri": lsp_client.path_to_uri(str(impl_file)),
            "targetSelectionRange": {"start": {"line": 1, "character": 8}, "end": {"line": 1, "character": 15}},
        }
    ]
    monkeypatch.setattr(lsp_shared, "get_server", lambda _p: server)

    out = _implementation_impl(str(iface), line=2, symbol="execute")
    assert "1 implementation" in out
    assert "impl.py:2:9  def execute(self) -> None:" in out
    assert server.calls[-1][1][1] == {"line": 1, "character": 8}


def test_lsp_code_actions_list_preview_resolve_and_apply(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src = tmp_path / "app.py"
    src.write_text("def run():\n    return path.join('a', 'b')\n", encoding="utf-8")
    src_uri = lsp_client.path_to_uri(str(src))

    server = _FakeLspServer(str(tmp_path))
    server._diagnostics[src_uri] = [
        {"range": {"start": {"line": 1, "character": 11}, "end": {"line": 1, "character": 15}}, "message": "path undefined"}
    ]
    server.actions = [
        {
            "title": "Import os.path as path",
            "kind": "quickfix",
            "isPreferred": True,
            "data": {"id": 1},
        },
        {
            "title": "Run server command",
            "kind": "refactor",
            "command": {"title": "cmd", "command": "ext.do"},
        },
    ]
    server.resolved_edits["Import os.path as path"] = {
        "changes": {
            src_uri: [
                {
                    "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 0}},
                    "newText": "from os import path\n\n",
                }
            ]
        }
    }
    monkeypatch.setattr(lsp_shared, "get_server", lambda _p: server)
    monkeypatch.setattr("openprogram.programs.tools.files._post_edit_sync.sync_after_file_mutation", lambda *_a, **_kw: "")

    # 1. List mode passes overlapping diagnostics & kind filter, touches nothing on disk.
    listed = _code_actions_impl(str(src), line=2, symbol="path", kind="quickfix")
    assert "2 code actions" in listed
    assert "1. [quickfix] Import os.path as path (preferred, resolvable)" in listed
    assert server.calls[-1][1]["only"] == ["quickfix"]
    assert len(server.calls[-1][1]["diagnostics"]) == 1
    assert src.read_text(encoding="utf-8").startswith("def run():")

    # 2. Preview mode resolves lazy edit & shows unified diff without mutating disk.
    preview = _code_actions_impl(str(src), line=2, symbol="path", action_index=1, apply=False)
    assert "Preview code action 'Import os.path as path'" in preview
    assert "+from os import path" in preview
    assert src.read_text(encoding="utf-8").startswith("def run():")

    # 3. Command-only action cleanly refused.
    err_cmd = _code_actions_impl(str(src), line=2, symbol="path", action_index=2, apply=True)
    assert "does not carry a WorkspaceEdit" in err_cmd

    # 4. Apply mode commits transactionally via changing.py.
    applied = _code_actions_impl(str(src), line=2, symbol="path", action_title="Import os.path", apply=True)
    assert "Applied code action 'Import os.path as path'" in applied
    assert src.read_text(encoding="utf-8").startswith("from os import path\n\ndef run():")


def test_lsp_rename_multifile_transactional_dry_run_utf16_crlf_and_post_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    file_a = tmp_path / "defs.py"
    file_b = tmp_path / "caller.py"
    file_a.write_bytes(b"# \xf0\x9f\x98\x80\r\ndef old_fn(x):\r\n    return x + 1\r\n")
    file_b.write_text("from defs import old_fn\nresult = old_fn(2)\n", encoding="utf-8")

    uri_a = lsp_client.path_to_uri(str(file_a))
    uri_b = lsp_client.path_to_uri(str(file_b))
    server = _FakeLspServer(str(tmp_path))
    server.prepare_supported = True
    server.rename_edit = {
        "documentChanges": [
            {
                "textDocument": {"uri": uri_a, "version": 1},
                "edits": [
                    {"range": {"start": {"line": 1, "character": 4}, "end": {"line": 1, "character": 10}}, "newText": "new_fn"}
                ],
            },
            {
                "textDocument": {"uri": uri_b, "version": None},
                "edits": [
                    {"range": {"start": {"line": 0, "character": 17}, "end": {"line": 0, "character": 23}}, "newText": "new_fn"},
                    {"range": {"start": {"line": 1, "character": 9}, "end": {"line": 1, "character": 15}}, "newText": "new_fn"},
                ],
            },
        ]
    }
    monkeypatch.setattr(lsp_shared, "get_server", lambda _p: server)

    synced: list[str] = []
    monkeypatch.setattr(
        "openprogram.programs.tools.files._post_edit_sync.sync_after_file_mutation",
        lambda path, op="edit", content=None: (synced.append(path) or ""),
    )

    # Dry run previews both files and leaves disk untouched.
    dry = _rename_impl(str(file_a), line=2, symbol="old_fn", new_name="new_fn", dry_run=True)
    assert "would modify 2 files (3 edits)" in dry
    assert "-def old_fn(x):" in dry and "+def new_fn(x):" in dry
    assert b"old_fn" in file_a.read_bytes()
    assert "old_fn" in file_b.read_text(encoding="utf-8")

    # Real commit applies both files, preserves CRLF on file_a, syncs LSP/index for both.
    committed = _rename_impl(str(file_a), line=2, symbol="old_fn", new_name="new_fn", dry_run=False)
    assert "Rename to 'new_fn' (committed):" in committed
    assert "Applied 2 files (3 edits)" in committed
    assert file_a.read_bytes() == b"# \xf0\x9f\x98\x80\r\ndef new_fn(x):\r\n    return x + 1\r\n"
    assert file_b.read_text(encoding="utf-8") == "from defs import new_fn\nresult = new_fn(2)\n"
    assert {Path(p).resolve() for p in synced} == {file_a.resolve(), file_b.resolve()}


def test_lsp_rename_prepare_rejects_and_rollback_restores_all_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    file_a = tmp_path / "a.py"
    file_b = tmp_path / "b.py"
    orig_a = "def alpha():\n    return 1\n"
    orig_b = "x = alpha()\n"
    file_a.write_text(orig_a, encoding="utf-8")
    file_b.write_text(orig_b, encoding="utf-8")

    uri_a = lsp_client.path_to_uri(str(file_a))
    uri_b = lsp_client.path_to_uri(str(file_b))
    server = _FakeLspServer(str(tmp_path))
    monkeypatch.setattr(lsp_shared, "get_server", lambda _p: server)

    # 1. prepareRename returning None aborts before textDocument/rename is called.
    server.prepare_supported = True
    server.prepare_result = None
    err_prep = _rename_impl(str(file_a), line=1, symbol="alpha", new_name="beta")
    assert "cannot be renamed" in err_prep
    assert not any(c[0] == "rename" for c in server.calls)

    # 2. Failure writing file_b atomically rolls back file_a via changing.carry_out!
    server.prepare_supported = False
    server.rename_edit = {
        "changes": {
            uri_a: [{"range": {"start": {"line": 0, "character": 4}, "end": {"line": 0, "character": 9}}, "newText": "beta"}],
            uri_b: [{"range": {"start": {"line": 0, "character": 4}, "end": {"line": 0, "character": 9}}, "newText": "beta"}],
        }
    }

    from openprogram.programs.tools.files import changing

    real_write = changing.THIS_COMPUTER.write
    written_count = 0

    def failing_second_write(change: changing.Change) -> None:
        nonlocal written_count
        written_count += 1
        if written_count == 2:
            raise ValueError("optimistic version conflict: file changed externally")
        real_write(change)

    monkeypatch.setattr(changing.THIS_COMPUTER, "write", failing_second_write)
    res = _rename_impl(str(file_a), line=1, symbol="alpha", new_name="beta")
    assert res.startswith("Error:")
    assert "optimistic version conflict" in res
    # Atomic rollback: file_a MUST hold its exact original bytes!
    assert file_a.read_text(encoding="utf-8") == orig_a
    assert file_b.read_text(encoding="utf-8") == orig_b


def test_lsp_workspace_edit_rejects_outside_workspace_symlink_protected_and_sandbox(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "ws"
    outside = tmp_path / "outside"
    ws.mkdir()
    outside.mkdir()

    inside_file = ws / "mod.py"
    outside_file = outside / "secret.py"
    inside_file.write_text("foo = 1\n", encoding="utf-8")
    outside_file.write_text("foo = 2\n", encoding="utf-8")

    # Symlink inside workspace escaping to outside_file.
    escape_link = ws / "escape.py"
    escape_link.symlink_to(outside_file)

    # Protected file inside .git.
    git_hook = ws / ".git" / "hooks" / "pre-commit"
    git_hook.parent.mkdir(parents=True)
    git_hook.write_text("#!/bin/sh\n", encoding="utf-8")

    server = _FakeLspServer(str(ws))
    monkeypatch.setattr(lsp_shared, "get_server", lambda _p: server)

    edit_span = [{"range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 3}}, "newText": "bar"}]

    # 1. Outside-workspace file rejected atomically (inside_file untouched too!).
    server.rename_edit = {
        "changes": {
            lsp_client.path_to_uri(str(inside_file)): edit_span,
            lsp_client.path_to_uri(str(outside_file)): edit_span,
        }
    }
    res_out = _rename_impl(str(inside_file), line=1, symbol="foo", new_name="bar")
    assert "outside workspace" in res_out
    assert inside_file.read_text(encoding="utf-8") == "foo = 1\n"
    assert outside_file.read_text(encoding="utf-8") == "foo = 2\n"

    # 2. Symlink escaping workspace rejected.
    server.rename_edit = {"changes": {lsp_client.path_to_uri(str(escape_link)): edit_span}}
    res_sym = _rename_impl(str(inside_file), line=1, symbol="foo", new_name="bar")
    assert "outside workspace" in res_sym
    assert outside_file.read_text(encoding="utf-8") == "foo = 2\n"

    # 3. Protected .git file rejected.
    server.rename_edit = {"changes": {lsp_client.path_to_uri(str(git_hook)): edit_span}}
    res_git = _rename_impl(str(inside_file), line=1, symbol="foo", new_name="bar")
    assert "protected WorkspaceEdit target" in res_git

    # 4. Sandbox write policy refusal propagates cleanly through @function wrapper.
    server.rename_edit = {"changes": {lsp_client.path_to_uri(str(inside_file)): edit_span}}
    monkeypatch.setattr("openprogram.host.sandbox.validate_write_path", lambda _p: "sandbox is read-only")
    tool_res = asyncio.run(
        lsp_rename.execute(
            "call-sandbox-1",
            {"file": str(inside_file), "line": 1, "symbol": "foo", "new_name": "bar"},
            None,
            None,
        )
    )
    assert tool_res.is_error is True
    assert "read-only" in tool_res.content[0].text
    assert inside_file.read_text(encoding="utf-8") == "foo = 1\n"


def test_lsp_workspace_edit_create_rename_delete_and_overlap_rejection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from openprogram.programs.tools.code.lsp._workspace_edit import (
        WorkspaceEditError,
        apply_workspace_edit,
    )

    monkeypatch.setattr(
        "openprogram.programs.tools.files._post_edit_sync.sync_after_file_mutation",
        lambda *_a, **_kw: "",
    )

    ws = tmp_path / "ws"
    ws.mkdir()
    old_file = ws / "old.py"
    drop_file = ws / "obsolete.py"
    old_file.write_text("VALUE = 1\n", encoding="utf-8")
    drop_file.write_text("unused = True\n", encoding="utf-8")

    new_file = ws / "renamed.py"
    created_file = ws / "extra.py"

    # Overlapping edits rejected cleanly before any write.
    with pytest.raises(WorkspaceEditError, match="overlapping TextEdits"):
        apply_workspace_edit(
            {
                "changes": {
                    lsp_client.path_to_uri(str(old_file)): [
                        {"range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 5}}, "newText": "X"},
                        {"range": {"start": {"line": 0, "character": 3}, "end": {"line": 0, "character": 8}}, "newText": "Y"},
                    ]
                }
            },
            workspace=str(ws),
            tool_name="lsp_rename",
        )
    assert old_file.read_text(encoding="utf-8") == "VALUE = 1\n"

    # Full documentChanges pipeline: create + edit + rename + delete atomically via changing.py.
    outcome = apply_workspace_edit(
        {
            "documentChanges": [
                {"kind": "create", "uri": lsp_client.path_to_uri(str(created_file))},
                {
                    "textDocument": {"uri": lsp_client.path_to_uri(str(created_file)), "version": None},
                    "edits": [
                        {"range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 0}}, "newText": "NEW = 2\n"}
                    ],
                },
                {
                    "kind": "rename",
                    "oldUri": lsp_client.path_to_uri(str(old_file)),
                    "newUri": lsp_client.path_to_uri(str(new_file)),
                },
                {
                    "textDocument": {"uri": lsp_client.path_to_uri(str(new_file)), "version": None},
                    "edits": [
                        {"range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 5}}, "newText": "RENAMED"}
                    ],
                },
                {"kind": "delete", "uri": lsp_client.path_to_uri(str(drop_file))},
            ]
        },
        workspace=str(ws),
        tool_name="lsp_code_actions",
    )
    assert outcome.files_changed == 4
    assert not old_file.exists()
    assert not drop_file.exists()
    assert new_file.read_text(encoding="utf-8") == "RENAMED = 1\n"
    assert created_file.read_text(encoding="utf-8") == "NEW = 2\n"


def test_lsp_workspace_edit_rejects_dotdot_traversal_and_tracks_rename_recreate_counts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from openprogram.programs.tools.code.lsp._workspace_edit import (
        WorkspaceEditError,
        apply_workspace_edit,
    )

    monkeypatch.setattr(
        "openprogram.programs.tools.files._post_edit_sync.sync_after_file_mutation",
        lambda *_a, **_kw: "",
    )

    ws = tmp_path / "ws"
    outside = tmp_path / "outside_secret"
    ws.mkdir()
    outside.mkdir()
    ok_file = ws / "ok.py"
    ok_file.write_text("alpha = 1\n", encoding="utf-8")

    # Regression 1A: CreateFile + TextDocumentEdit via non-existent subdir + '..' traversal.
    traversal_uri = f"file://{ws}/nonexistent_sub/../../outside_secret/pwned.txt"
    with pytest.raises(WorkspaceEditError, match="traversal|outside workspace"):
        apply_workspace_edit(
            {
                "documentChanges": [
                    {"kind": "create", "uri": traversal_uri},
                    {
                        "textDocument": {"uri": traversal_uri, "version": None},
                        "edits": [
                            {
                                "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 0}},
                                "newText": "PWNED\n",
                            }
                        ],
                    },
                ]
            },
            workspace=str(ws),
            tool_name="lsp_code_actions",
        )
    assert not (outside / "pwned.txt").exists()

    # Regression 1A (percent-encoded %2e%2e).
    enc_uri = f"file://{ws}/newdir/%2e%2e/%2e%2e/outside_secret/enc_pwn.txt"
    with pytest.raises(WorkspaceEditError, match="traversal|outside workspace"):
        apply_workspace_edit(
            {"documentChanges": [{"kind": "create", "uri": enc_uri}]},
            workspace=str(ws),
            tool_name="lsp_code_actions",
        )
    assert not (outside / "enc_pwn.txt").exists()

    # Regression 1B: RenameFile out of workspace via non-existent subdir + '..'.
    exfil_uri = f"file://{ws}/newdir/../../outside_secret/exfil.py"
    with pytest.raises(WorkspaceEditError, match="traversal|outside workspace"):
        apply_workspace_edit(
            {
                "documentChanges": [
                    {
                        "kind": "rename",
                        "oldUri": lsp_client.path_to_uri(str(ok_file)),
                        "newUri": exfil_uri,
                    }
                ]
            },
            workspace=str(ws),
            tool_name="lsp_rename",
        )
    assert ok_file.exists() and ok_file.read_text(encoding="utf-8") == "alpha = 1\n"
    assert not (outside / "exfil.py").exists()

    # Regression 5 (P2): Edit -> Rename does not double-count total_edits, and Delete -> Create clears deleted.
    renamed = ws / "moved.py"
    recreated = ws / "recreated.py"
    recreated.write_text("old = 1\n", encoding="utf-8")
    outcome = apply_workspace_edit(
        {
            "documentChanges": [
                {
                    "textDocument": {"uri": lsp_client.path_to_uri(str(ok_file)), "version": None},
                    "edits": [
                        {
                            "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 5}},
                            "newText": "beta",
                        }
                    ],
                },
                {
                    "kind": "rename",
                    "oldUri": lsp_client.path_to_uri(str(ok_file)),
                    "newUri": lsp_client.path_to_uri(str(renamed)),
                },
                {"kind": "delete", "uri": lsp_client.path_to_uri(str(recreated))},
                {"kind": "create", "uri": lsp_client.path_to_uri(str(recreated))},
                {
                    "textDocument": {"uri": lsp_client.path_to_uri(str(recreated)), "version": None},
                    "edits": [
                        {
                            "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 0}},
                            "newText": "fresh = 2\n",
                        }
                    ],
                },
            ]
        },
        workspace=str(ws),
        tool_name="lsp_code_actions",
    )
    assert outcome.total_edits == 2
    assert not ok_file.exists()
    assert renamed.read_text(encoding="utf-8") == "beta = 1\n"
    assert recreated.read_text(encoding="utf-8") == "fresh = 2\n"


def test_pr_backend_rejects_flag_injection_traversal_and_enforces_sandbox_deny_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from openprogram.host.sandbox import SandboxPolicy
    from openprogram.state.worktree.folder_git import FolderGitError

    ws = tmp_path / "workspace"
    secret_repo = tmp_path / "denied_repo"
    ws.mkdir()
    secret_repo.mkdir()
    monkeypatch.setattr(pr_backend, "_default_workdir", lambda: str(ws))

    # Regression 2A: CLI option/flag injection, REST path traversal, and unconfigured bogus hosts.
    bad_specs = [
        "-u/evil",
        "--help/repo",
        "foo/--bar",
        "https://github.com/-u/evil",
        "https://--evil.com/a/b",
        "https://unconfigured-host.example/a/b",
        "foo/..",
        "foo/.",
        "https://github.com/foo/..",
        "https://github.com/foo/%2e%2e",
        "a/b/../../c",
        "https://gitlab.com/a/b/../../c",
        "https://user:pass@github.com/a/b",
        "--evil.com/a/b",
    ]
    for spec in bad_specs:
        with pytest.raises(FolderGitError):
            pr_backend._resolve_target(spec, tool_name="pr_list")
        out = pr_backend.pr_list_impl(repo=spec)
        assert out.startswith("Error:"), (spec, out)

    # Regression 2B: Active sandbox deny_read refuses local repo path BEFORE calling git.
    from openprogram.host import sandbox as host_sandbox

    git_called = {"count": 0}

    def fail_if_called(path: str) -> str:
        git_called["count"] += 1
        return path

    monkeypatch.setattr(folder_git, "_require_repo", fail_if_called)
    pol = SandboxPolicy(
        writable_roots=(str(ws),),
        deny_read=(f"{secret_repo}/**", str(secret_repo)),
    )
    monkeypatch.setattr(host_sandbox, "resolve_policy", lambda **_kw: pol)
    with pytest.raises(PermissionRefused) as exc_list:
        pr_backend.pr_list_impl(repo=str(secret_repo))
    assert exc_list.value.refusal.code == "SANDBOX_DENIED"
    with pytest.raises(PermissionRefused) as exc_read:
        pr_backend.pr_read_impl(number=1, repo=str(secret_repo))
    assert exc_read.value.refusal.code == "SANDBOX_DENIED"
    assert git_called["count"] == 0


def test_pr_checks_scrubs_secrets_and_bounds_output(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    monkeypatch.setattr(pr_backend, "_default_workdir", lambda: str(repo_dir))
    monkeypatch.setattr(folder_git, "_require_repo", lambda _p: str(repo_dir))
    monkeypatch.setattr(
        git_hosts,
        "of_folder",
        lambda _p: git_hosts.GitHost(git_hosts.GITHUB, "github.com", "acme/app", "https://github.com/acme/app"),
    )

    secret_token = "ghp_" + "1234567890abcdef1234567890abcdef1234"
    noisy_checks = [
        {
            "name": f"job-{i} {secret_token} " + ("x" * 180),
            "outcome": "failed" if i == 0 else "passed",
            "conclusion": "FAILURE",
            "required": i == 0,
            "url": f"https://ci.example/run/{i}?token={secret_token}&pad=" + ("y" * 400),
        }
        for i in range(60)
    ]
    monkeypatch.setattr(
        pull_requests,
        "read_checks",
        lambda _r, _n: {
            "number": 55,
            "title": "Scrub checks",
            "state": "OPEN",
            "branch": "feat/x",
            "base": "main",
            "head": "abc1234567890",
            "checks": noisy_checks,
        },
    )
    out = pr_backend.pr_checks_impl(number=55)
    assert secret_token not in out
    assert len(out) <= pr_backend._MAX_CHECKS_CHARS + 64
    assert "[output truncated]" in out


def test_delegation_and_rewind_classify_lsp_writers() -> None:
    from openprogram.runtime.agent_registry import delegation
    from openprogram.runtime.agent_registry.manager import AgentSpec
    from openprogram.runtime.conversation.rewinds import rewind

    assert "lsp_rename" in delegation.WRITE_TOOLS
    assert "lsp_code_actions" in delegation.WRITE_TOOLS
    assert "lsp_rename" in rewind._WRITE_TOOLS
    assert "lsp_code_actions" in rewind._WRITE_TOOLS

    code_actions_agent = AgentSpec(
        id="ca-writer",
        name="CodeActionsWriter",
        tools={"mode": "selected", "allowed": ["read", "lsp_code_actions"]},
    )
    assert delegation.writes_files(code_actions_agent) is True
    ro_agent = AgentSpec(
        id="ro-reader",
        name="ReadOnlyAgent",
        tools={"mode": "selected", "allowed": ["read", "lsp_implementation", "pr_read"]},
    )
    assert delegation.writes_files(ro_agent) is False

