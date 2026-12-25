"""Focused permission-rule matching: path deny, apply_patch, tool names."""
from __future__ import annotations

import os

import pytest

from openprogram.host._platform import command_shell
from openprogram.host._platform.command_shell import ShellProfile
from openprogram.runtime.permissions.policy import match_rule

from openprogram.runtime.permissions.modes import PermissionRules
from openprogram.runtime.conversation.session_settings.session_config import SessionRunConfig
from openprogram.runtime.permissions.rule import (
    load_merged_rules,
    parse_command,
    pattern_matches,
    parse_rule,
)
from openprogram.state.store.project import project_store


@pytest.fixture(autouse=True)
def bash(monkeypatch):
    """The commands here are written for bash, whatever shell this computer has."""
    monkeypatch.setattr(command_shell, "resolve_shell", lambda *a, **kw: ShellProfile("bash", "/bin/bash", "system"))


def _match_rule(rules, tool_name, args):
    return match_rule(rules, tool_name, args)[0]


def test_raw_windows_path_rule_preserves_separators():
    path = r"C:\Users\runneradmin\project/**"
    assert parse_rule(f"read({path})").pattern == path


def test_native_directory_rule_matches_without_symlink_privilege(tmp_path):
    target = tmp_path / "file.txt"
    target.write_text("contents")
    rules = PermissionRules(deny=[f"read({tmp_path}/**)"])
    assert _match_rule(rules, "read", {"path": str(target)}) == "deny"


def test_path_allow_does_not_match_resolution_env():
    rules = PermissionRules(allow=["bash(git:*)"])
    assert _match_rule(
        rules, "bash", {"command": "PATH=/evil git status"}
    ) is None
    assert _match_rule(
        rules, "bash", {"command": "env PATH=/evil git status"}
    ) is None


def test_path_deny_still_matches_resolution_env():
    rules = PermissionRules(deny=["bash(rm:*)"])
    assert _match_rule(
        rules, "bash", {"command": "PATH=/evil rm -rf /"}
    ) == "deny"


def test_deny_hits_case_variant_path():
    assert pattern_matches("/etc/**", "/Etc/passwd", allow=False)
    assert not pattern_matches("/etc/**", "/Etc/passwd", allow=True)
    rules = PermissionRules(deny=["read(/etc/**)"])
    assert _match_rule(rules, "read", {"path": "/Etc/passwd"}) == "deny"


def test_deny_hits_symlink_to_denied_path(tmp_path):
    target = tmp_path / "secret"
    target.write_text("x")
    link = tmp_path / "visible"
    try:
        link.symlink_to(target)
    except OSError as exc:
        pytest.skip(f"symlink creation is unavailable for this Windows account: {exc}")
    rules = PermissionRules(deny=[f"read({target.parent}/**)"])
    assert _match_rule(rules, "read", {"path": str(link)}) == "deny"
    assert parse_command("read", {"path": str(link)}) == os.path.realpath(target)


def test_apply_patch_deny_matches_target_paths():
    patch = (
        "*** Begin Patch\n"
        "*** Add File: /tmp/safe.txt\n"
        "+ok\n"
        "*** Update File: /Etc/passwd\n"
        "@@\n-a\n+b\n"
        "*** End Patch"
    )
    rules = PermissionRules(deny=["apply_patch(/etc/**)"])
    assert _match_rule(rules, "apply_patch", {"patch": patch}) == "deny"
    parsed = parse_command("apply_patch", {"patch": patch})
    assert parsed is not None
    parts = parsed.split("\x1e")
    assert len(parts) == 2
    assert any("safe.txt" in part for part in parts)


def test_list_jobs_is_not_a_path_tool():
    args = {"path": "/etc/passwd"}
    assert parse_command("list_jobs", args) == '{"path":"/etc/passwd"}'
    assert _match_rule(
        PermissionRules(deny=["list_jobs(/etc/**)"]), "list_jobs", args
    ) is None
    assert _match_rule(
        PermissionRules(deny=["list(/etc/**)"]), "list", args
    ) == "deny"


def _isolate_optional_layers(monkeypatch):
    monkeypatch.setattr(
        "openprogram.runtime.conversation.session_settings.session_config.load_session_run_config",
        lambda _sid: SessionRunConfig(),
    )
    monkeypatch.setattr("openprogram.state.user.config.read_config", lambda: {})


def test_load_merged_rules_raises_on_malformed_project_rules(
    monkeypatch, caplog,
):
    _isolate_optional_layers(monkeypatch)
    monkeypatch.setattr(project_store, "project_for_session", lambda _sid: type("P", (), {"id": "p"})())
    monkeypatch.setattr(
        project_store, "load_project_settings",
        lambda _pid: {"permission_rules": "not-a-dict"},
    )
    with caplog.at_level("WARNING"):
        with pytest.raises(ValueError, match="permission_rules"):
            load_merged_rules("s")
    assert "project permission_rules unusable" in caplog.text


def test_load_merged_rules_skips_missing_project(monkeypatch):
    _isolate_optional_layers(monkeypatch)
    monkeypatch.setattr(project_store, "project_for_session", lambda _sid: None)
    rules = load_merged_rules("s")
    assert rules.deny == []
    assert rules.allow == []


def test_apply_patch_move_to_destination_matches_deny_and_blocks_allow():
    patch = (
        "*** Begin Patch\n"
        "*** Update File: /tmp/safe/a.txt\n"
        "@@\n-a\n+b\n"
        "*** Move to: /etc/cron.d/pwn\n"
        "*** End Patch"
    )
    deny_rules = PermissionRules(deny=["apply_patch(/etc/**)"])
    assert _match_rule(deny_rules, "apply_patch", {"patch": patch}) == "deny"

    allow_rules = PermissionRules(allow=["apply_patch(/tmp/safe/**)"])
    assert _match_rule(allow_rules, "apply_patch", {"patch": patch}) is None


@pytest.mark.parametrize("command", [
    'bash -c "rm -rf /tmp/x"',
    'bash -c -- "rm -rf /tmp/x"',
    'bash -o errexit -c "rm -rf /tmp/x"',
    "sh -lc 'rm -rf /tmp/x'",
    "zsh -ec 'rm -rf /tmp/x'",
    'eval "rm -rf /tmp/x"',
    'env FOO=1 bash -c "rm -rf /tmp/x"',
])
def test_shell_evaluators_and_eval_cannot_bypass_deny_rule(command):
    rules = PermissionRules(deny=["bash(rm:*)"])
    assert _match_rule(rules, "bash", {"command": command}) == "deny"
