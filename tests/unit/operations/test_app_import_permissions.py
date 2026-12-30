"""External harness permission modes and rules: Codex, Claude Code, Cursor, Antigravity, Hermes, and projects."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from openprogram.operations import app_import
from openprogram.operations.app_import.rules import (
    antigravity_permission_mode,
    antigravity_rule,
    claude_permission_mode,
    codex_permission_mode,
    cursor_rule,
    hermes_permission_mode,
)
from openprogram.runtime.harnesses.permissions import codex_thread_permission_mode
from openprogram.runtime.permissions.modes import PermissionRules
from openprogram.runtime.permissions.policy import match_rule
from openprogram.state.settings import set_setting
from openprogram.state.store.project import project_store

from tests.support.app_setup import _digests, _items, _statuses, _write, home, state  # noqa: F401


def _config(state_dir: Path) -> dict:
    path = state_dir / "config.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}


# --- pure mode mapping & security invariants --------------------------------

@pytest.mark.parametrize("cfg,allow_ae,expected", [
    ({"approval_policy": "never", "sandbox_mode": "danger-full-access"}, False, "bypass"),
    ({"approval_policy": "never", "sandbox_mode": "workspace-write"}, False, "auto"),
    ({"approval_policy": "never", "sandbox_mode": "read-only"}, False, "plan"),
    ({"approval_policy": "on-request", "sandbox_mode": "workspace-write", "approvals_reviewer": "auto_review"}, False, "auto"),
    ({"approval_policy": "on-request", "sandbox_mode": "workspace-write", "approvals_reviewer": "guardian_subagent"}, False, "auto"),
    ({"approval_policy": "on-request", "sandbox_mode": "workspace-write", "approvals_reviewer": "user"}, False, "ask"),
    ({"approval_policy": "on-request", "sandbox_mode": "workspace-write", "approvals_reviewer": "user"}, True, "acceptEdits"),
    ({"approval_policy": "untrusted", "sandbox_mode": "read-only"}, False, "ask"),
    ({"approval_policy": "on-request", "sandbox_mode": "read-only"}, False, "ask"),
    ({"approval_policy": "on-request", "sandbox_mode": "danger-full-access"}, False, "ask"),
    ({"sandbox_mode": "read-only"}, False, "ask"),
    # Security invariants: never infer bypass from partial or unrecognized fields.
    ({"approval_policy": "never"}, False, None),
    ({"sandbox_mode": "danger-full-access"}, False, None),
    ({"sandbox_mode": "workspace-write"}, False, None),
    ({"approval_policy": {"reject": {"sandbox_approval": True}}, "sandbox_mode": "danger-full-access"}, False, None),
    ({}, False, None),
    # Active profile overrides top-level config.
    ({
        "approval_policy": "untrusted",
        "sandbox_mode": "read-only",
        "profile": "fast",
        "profiles": {"fast": {"approval_policy": "never", "sandbox_mode": "danger-full-access"}},
    }, False, "bypass"),
])
def test_codex_permission_mode_mapping(cfg, allow_ae, expected):
    assert codex_permission_mode(cfg, allow_accept_edits=allow_ae) == expected


def test_codex_thread_permission_mode_handles_sqlite_json_policies():
    assert codex_thread_permission_mode("never", '{"type":"disabled"}') == "bypass"
    assert codex_thread_permission_mode("never", '{"type":"danger-full-access"}') == "bypass"
    assert codex_thread_permission_mode("never", '{"type":"workspace-write","network_access":false}') == "auto"
    assert codex_thread_permission_mode("on-request", '{"type":"read-only"}') == "ask"
    assert codex_thread_permission_mode("never", '{"type":"read-only"}') == "plan"
    managed_write = json.dumps({
        "type": "managed",
        "file_system": {
            "type": "restricted",
            "entries": [
                {"access": "read", "path": {"type": "special", "value": {"kind": "root"}}},
                {"access": "write", "path": {"type": "path", "path": "/work/repo"}},
            ],
        },
    })
    managed_ro = json.dumps({
        "type": "managed",
        "file_system": {
            "type": "restricted",
            "entries": [{"access": "read", "path": {"type": "special", "value": {"kind": "root"}}}],
        },
    })
    assert codex_thread_permission_mode("never", managed_write) == "auto"
    assert codex_thread_permission_mode("on-request", managed_write, allow_accept_edits=True) == "acceptEdits"
    assert codex_thread_permission_mode("never", managed_ro) == "plan"
    assert codex_thread_permission_mode("on-request", managed_ro) == "ask"


def test_claude_antigravity_and_hermes_mode_mapping():
    assert claude_permission_mode("default") == "ask"
    assert claude_permission_mode("plan") == "plan"
    assert claude_permission_mode("auto") == "auto"
    assert claude_permission_mode("bypassPermissions") == "bypass"
    assert claude_permission_mode("acceptEdits", allow_accept_edits=False) is None
    assert claude_permission_mode("acceptEdits", allow_accept_edits=True) == "acceptEdits"
    assert claude_permission_mode("dontAsk", allow_accept_edits=True) is None

    assert antigravity_permission_mode("AGENT_PERMISSION_PRESET_TURBO") == "bypass"
    assert antigravity_permission_mode("AGENT_PERMISSION_PRESET_ALWAYS_PROCEED") == "bypass"
    assert antigravity_permission_mode("AGENT_PERMISSION_PRESET_AUTO") == "auto"
    assert antigravity_permission_mode("AGENT_PERMISSION_PRESET_DEFAULT") == "auto"
    assert antigravity_permission_mode("AGENT_PERMISSION_PRESET_REQUEST_REVIEW") == "ask"
    assert antigravity_permission_mode("AGENT_PERMISSION_PRESET_UNSPECIFIED") is None

    assert hermes_permission_mode({"approvals": {"mode": "off"}}) == "bypass"
    # YAML 1.1 unquoted ``mode: off`` parses as bool False.
    assert hermes_permission_mode({"approvals": {"mode": False}}) == "bypass"
    assert hermes_permission_mode({"approvals": {"mode": "smart"}}) == "auto"
    assert hermes_permission_mode({"approvals": {"mode": "manual"}}) == "ask"
    assert hermes_permission_mode({"approvals": {"mode": True}}) is None
    assert hermes_permission_mode({}) is None


# --- Cursor and Antigravity rule translation --------------------------------

def test_cursor_and_antigravity_rules_translate_safely(home):  # noqa: F811
    assert cursor_rule("Shell(ls)", "allow") == ["bash(ls:*)"]
    assert cursor_rule("Shell(rm -rf *)", "deny") == ["bash(rm -rf *)"]
    assert cursor_rule("Shell(*)", "deny") == ["bash"]
    assert cursor_rule("WebFetch(api.github.com)", "allow") == ["web_fetch(domain:api.github.com)"]
    assert cursor_rule("Mcp(github:delete)", "deny") == ["github__delete"]
    assert cursor_rule("Mcp(github)", "deny") == ["github__*"]
    # Security invariants: never emit bare wildcard '*' or misread colon/relative-allow rules.
    for bad in ("Mcp(*)", "Shell(npm:test)", "Read(src/**)", "Write(src/**)", "Unknown(x)", ""):
        assert cursor_rule(bad, "allow") == [], bad

    assert antigravity_rule("command(git)", "allow") == ["bash(git:*)"]
    assert antigravity_rule("command(regex:^git status$)", "allow") == []
    assert antigravity_rule("mcp(github:search)", "allow") == ["github__search"]
    assert antigravity_rule("mcp(*)", "allow") == []
    assert antigravity_rule("read_file(~/work/**)", "allow") == [f"read({home.as_posix()}/work/**)"]
    assert antigravity_rule("write_file(.env)", "deny") == ["edit(*/.env)", "edit(*/.env/**)",
                                                           "write(*/.env)", "write(*/.env/**)",
                                                           "apply_patch(*/.env)", "apply_patch(*/.env/**)"]

    # Translated rules match actual calls in policy.match_rule.
    allow = PermissionRules(allow=cursor_rule("Shell(ls)", "allow"))
    deny = PermissionRules(deny=cursor_rule("Shell(rm)", "deny"))
    assert match_rule(allow, "bash", {"command": "ls -la"})[0] == "allow"
    assert match_rule(allow, "bash", {"command": "ls && rm -rf /"})[0] is None
    assert match_rule(deny, "bash", {"command": "rm -rf /tmp/x"})[0] == "deny"


# --- global import & undo across all five harnesses -------------------------

def test_global_permissions_from_codex_cursor_antigravity_hermes_and_claude_local(home, state):  # noqa: F811
    # Start OpenProgram on 'ask' so Codex/Antigravity 'bypass' shows as taken (replaces 'ask').
    assert not set_setting("tools.default_permission_mode", "ask").get("error")

    _write(home / ".codex" / "config.toml",
           'approval_policy = "never"\nsandbox_mode = "danger-full-access"\napprovals_reviewer = "user"\n')
    _write(home / ".claude" / "settings.json", json.dumps({
        "permissions": {"defaultMode": "plan", "deny": ["Bash(git push:*)"]},
    }))
    _write(home / ".claude" / "settings.local.json", json.dumps({
        "permissions": {"defaultMode": "auto", "deny": ["Bash(rm -rf *)"], "allow": ["Bash(pytest:*)"]},
    }))
    _write(home / ".cursor" / "cli-config.json", json.dumps({
        "permissions": {"allow": ["Shell(ls)", "Mcp(*)"], "deny": ["Read(.env)"]},
    }))
    _write(home / ".gemini" / "config" / "config.json", json.dumps({
        "userSettings": {"permissionPreset": "AGENT_PERMISSION_PRESET_TURBO"},
    }))
    _write(home / ".gemini" / "antigravity-cli" / "settings.json", json.dumps({
        "permissions": {"allow": ["command(git)", "command(regex:^ls$)"], "deny": ["mcp(prod:drop)"]},
    }))
    _write(home / ".hermes" / "config.yaml",
           "approvals:\n  mode: off\ncommand_allowlist:\n  - recursive delete\n  - delete in root path\n")

    before = _digests(home)
    scan = app_import.scan()
    items = {i["id"]: i for i in scan["items"]}

    # Claude Code merged settings.json + settings.local.json (local overrides defaultMode).
    assert items["claude-code/setting/defaultMode"]["name"] == "auto"
    assert items["claude-code/setting/defaultMode"]["suggested"] is False
    assert items["claude-code/setting/permissions.deny"]["notes"] == [{
        "code": "rules", "rules": ["bash(git push:*)", "bash(rm -rf *)"], "left_out": 0,
    }]
    assert items["claude-code/setting/permissions.allow"]["suggested"] is False

    # Codex global mode -> bypass (replaces ask), unchecked.
    codex_mode = items["codex/setting/permission_mode"]
    assert (codex_mode["name"], codex_mode["state"], codex_mode["suggested"]) == ("bypass", "taken", False)
    assert {"code": "replaces", "value": "ask"} in codex_mode["notes"]
    preview = app_import.preview(codex_mode["id"])
    assert "approval_policy = never" in preview["parts"][0]["text"]
    assert "-ask" in preview["parts"][0]["diff"]

    # Antigravity & Hermes also map to bypass -> deduplicated against Codex via same_as.
    assert items["antigravity/setting/permission_mode"]["name"] == "bypass"
    assert items["antigravity/setting/permission_mode"]["same_as"] == "Codex"
    assert items["hermes/setting/permission_mode"]["name"] == "bypass"
    assert items["hermes/setting/permission_mode"]["same_as"] == "Codex"

    # Hermes command_allowlist danger-category labels are left out and counted, never turned into bash rules.
    assert "hermes/setting/permissions.allow" not in items
    assert {"app": "hermes", "app_label": "Hermes", "kind": "setting", "count": 2, "reason": "rule"} in scan["left_out"]

    # Cursor & Antigravity CLI rules: deny suggested, allow NOT suggested, unmappable rules counted.
    assert items["cursor/setting/permissions.allow"]["suggested"] is False
    assert items["cursor/setting/permissions.allow"]["notes"] == [{"code": "rules", "rules": ["bash(ls:*)"], "left_out": 1}]
    assert items["cursor/setting/permissions.deny"]["suggested"] is True
    assert items["antigravity/setting/permissions.allow"]["suggested"] is False
    assert items["antigravity/setting/permissions.allow"]["notes"] == [{"code": "rules", "rules": ["bash(git:*)"], "left_out": 1}]
    assert items["antigravity/setting/permissions.deny"]["suggested"] is True
    assert items["antigravity/setting/permissions.deny"]["notes"] == [{"code": "rules", "rules": ["prod__drop"], "left_out": 0}]

    # Import Codex mode + Cursor rules + Antigravity deny rule, then undo.
    chosen = [
        "codex/setting/permission_mode",
        "cursor/setting/permissions.allow",
        "cursor/setting/permissions.deny",
        "antigravity/setting/permissions.deny",
    ]
    outcome = app_import.bring(chosen)
    assert set(_statuses(outcome).values()) == {"added"}
    cfg = _config(state)
    assert cfg["tools"]["default_permission_mode"] == "bypass"
    assert "bash(ls:*)" in cfg["tools"]["permission_rules"]["allow"]
    assert "prod__drop" in cfg["tools"]["permission_rules"]["deny"]
    assert "read(*/.env)" in cfg["tools"]["permission_rules"]["deny"]
    # External app config files were never modified.
    assert _digests(home) == before

    # Undo restores everything cleanly.
    undone = app_import.undo()
    assert {r["status"] for r in undone["results"]} == {"undone"}
    cfg_after = _config(state)
    assert cfg_after["tools"]["default_permission_mode"] == "ask"
    assert not any(cfg_after["tools"]["permission_rules"].values())


# --- project-level external permissions -------------------------------------

def test_project_level_external_permissions_scan_bring_and_undo(home, state):  # noqa: F811
    work = home / "work"
    untrusted_dir = home / "untrusted-repo"
    _write(work / ".claude" / "settings.json", json.dumps({
        "permissions": {"defaultMode": "plan", "deny": ["Bash(git push:*)"]},
    }))
    _write(work / ".claude" / "settings.local.json", json.dumps({
        "permissions": {
            "defaultMode": "acceptEdits",
            "allow": ["Read(src/**)", "Read(../outside/**)", "Read(.//etc/passwd)", "Read(..\\secret/**)"],
        },
    }))
    _write(work / ".codex" / "config.toml",
           'approval_policy = "on-request"\nsandbox_mode = "workspace-write"\napprovals_reviewer = "auto_review"\n')
    _write(work / ".codex" / "rules" / "project.rules",
           'prefix_rule(pattern=["pytest"], decision="allow")\n')
    _write(work / ".cursor" / "cli.json", json.dumps({
        "permissions": {"deny": ["Shell(rm)"], "allow": ["Write(src/**)"]},
    }))
    # Untrusted folder in Codex's config: project .codex/config.toml must NOT be trusted/imported.
    _write(untrusted_dir / ".codex" / "config.toml",
           'approval_policy = "never"\nsandbox_mode = "danger-full-access"\n')
    _write(untrusted_dir / ".codex" / "rules" / "bad.rules",
           'prefix_rule(pattern=["curl"], decision="allow")\n')
    _write(home / ".codex" / "config.toml", (
        f'[projects."{work.as_posix()}"]\ntrust_level = "trusted"\n'
        f'[projects."{untrusted_dir.as_posix()}"]\ntrust_level = "untrusted"\n'
    ))

    before = _digests(home)
    items = _items()
    w = str(work.resolve())
    u = str(untrusted_dir.resolve())

    # Every project-level permission item is unchecked (suggested=False).
    claude_mode = items[f"projects/setting/.claude/permission_mode@{w}"]
    claude_deny = items[f"projects/setting/.claude/permissions.deny@{w}"]
    claude_allow = items[f"projects/setting/.claude/permissions.allow@{w}"]
    codex_mode = items[f"projects/setting/.codex/permission_mode@{w}"]
    codex_allow = items[f"projects/setting/.codex/permissions.allow@{w}"]
    cursor_deny = items[f"projects/setting/.cursor/permissions.deny@{w}"]
    cursor_allow = items[f"projects/setting/.cursor/permissions.allow@{w}"]

    for item in (claude_mode, claude_deny, claude_allow, codex_mode, codex_allow, cursor_deny, cursor_allow):
        assert item["suggested"] is False and item["folder"] == w

    assert claude_mode["name"] == "acceptEdits"
    assert codex_mode["name"] == "auto"
    # Relative project path allowed inside project; traversal & rooted bypasses rejected!
    assert claude_allow["notes"] == [{"code": "rules", "rules": [f"read({work.resolve().as_posix()}/src/**)"], "left_out": 3}]
    assert codex_allow["notes"] == [{"code": "rules", "rules": ["bash(pytest:*)"], "left_out": 0}]
    assert cursor_deny["notes"] == [{"code": "rules", "rules": ["bash(rm:*)"], "left_out": 0}]
    assert f"edit({work.resolve().as_posix()}/src/**)" in cursor_allow["notes"][0]["rules"]

    # Untrusted project in Codex: maps to 'ask', and untrusted .codex/rules is ignored!
    assert items[f"projects/setting/.codex/permission_mode@{u}"]["name"] == "ask"
    assert f"projects/setting/.codex/permissions.allow@{u}" not in items

    # Previews work for project-level mode & rules.
    assert app_import.preview(codex_mode["id"])["parts"][0]["name"] == "project · permission_mode"
    assert app_import.preview(cursor_deny["id"])["parts"][0]["name"] == "project · permission_rules.deny"

    # Bring writes ONLY to project settings, leaving global config untouched.
    outcome = app_import.bring([claude_mode["id"], claude_deny["id"], cursor_deny["id"], codex_allow["id"]])
    assert set(_statuses(outcome).values()) == {"added"}
    assert "tools" not in _config(state)
    proj = next(p for p in project_store.list_projects() if Path(p.path).resolve() == work.resolve())
    saved = project_store.load_project_settings(proj.id)
    assert saved["permission_mode"] == "acceptEdits"
    assert saved["permission_rules"]["deny"] == ["bash(git push:*)", "bash(rm:*)"]
    assert saved["permission_rules"]["allow"] == ["bash(pytest:*)"]
    # Every external config file stays completely untouched (only OpenProgram's own .openprogram/ metadata is created).
    assert {p: d for p, d in _digests(home).items() if "/.openprogram/" not in p} == before

    # Re-scan marks imported items present, and Codex's different mode ('auto') as taken replacing 'acceptEdits'.
    rescan = _items()
    assert rescan[claude_mode["id"]]["state"] == "present"
    assert rescan[claude_deny["id"]]["state"] == "present"
    assert rescan[codex_mode["id"]]["state"] == "taken"
    assert {"code": "replaces", "value": "acceptEdits"} in rescan[codex_mode["id"]]["notes"]

    # Undo cleans up project settings cleanly.
    undone = app_import.undo()
    assert {r["status"] for r in undone["results"]} == {"undone"}
    after = project_store.load_project_settings(proj.id)
    assert "permission_mode" not in after and "permission_rules" not in after


def test_project_permission_undo_keeps_user_edits_and_preserves_existing_rules(home, state):  # noqa: F811
    work = home / "app"
    _write(work / ".claude" / "settings.json", json.dumps({
        "permissions": {"defaultMode": "plan", "deny": ["Bash(git push:*)"]},
    }))
    _write(home / ".claude.json", json.dumps({
        "projects": {work.as_posix(): {"allowedTools": ["Bash(pytest:*)"]}},
    }))
    proj = project_store.resolve_project(str(work))
    project_store.save_project_settings(proj.id, {
        "permission_mode": "ask",
        "permission_rules": {"deny": ["bash(rm:*)"], "allow": [], "ask": []},
    })

    w = str(work.resolve())
    items = _items()
    mode_id = f"projects/setting/.claude/permission_mode@{w}"
    deny_id = f"projects/setting/.claude/permissions.deny@{w}"
    allow_id = f"projects/setting/.claude/permissions.allow@{w}"
    assert items[mode_id]["state"] == "taken"
    assert {"code": "replaces", "value": "ask"} in items[mode_id]["notes"]
    assert items[allow_id]["notes"] == [{"code": "rules", "rules": ["bash(pytest:*)"], "left_out": 0}]

    app_import.bring([mode_id, deny_id, allow_id])
    saved = project_store.load_project_settings(proj.id)
    assert saved["permission_mode"] == "plan"
    assert saved["permission_rules"]["deny"] == ["bash(rm:*)", "bash(git push:*)"]
    assert saved["permission_rules"]["allow"] == ["bash(pytest:*)"]

    # User manually changes permission_mode after import; undo must keep it while undoing the rules.
    saved["permission_mode"] = "auto"
    project_store.save_project_settings(proj.id, saved)
    undone = {r["id"]: r["status"] for r in app_import.undo()["results"]}
    assert undone == {mode_id: "kept", deny_id: "undone", allow_id: "undone"}
    after = project_store.load_project_settings(proj.id)
    assert after["permission_mode"] == "auto"
    assert after["permission_rules"]["deny"] == ["bash(rm:*)"]
    assert after["permission_rules"]["allow"] == []

