"""Component tests for hook dry-run ``execute=True`` sandboxed execution."""
from __future__ import annotations

import json

import pytest

from openprogram.runtime.events.hook_handlers import _shutdown_agent_gate_executor
from openprogram.runtime.events.hook_tester import dry_run_hooks


@pytest.fixture(autouse=True)
def _cleanup_executors():
    yield
    _shutdown_agent_gate_executor()


def test_hook_dry_run_execute_runs_trusted_hooks_and_skips_untrusted(tmp_path, monkeypatch):
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path / "state")
    monkeypatch.setattr("openprogram.state.store.project.folder_trust._all_are_the_owners", lambda: False)

    project_dir = tmp_path / "repo"
    (project_dir / ".openprogram").mkdir(parents=True)
    untrusted_marker = tmp_path / "untrusted_ran.txt"
    (project_dir / ".openprogram" / "hooks.json").write_text(
        json.dumps({
            "PreToolUse": [{
                "matcher": "Bash",
                "hooks": [{"type": "command", "command": f"echo bad > {untrusted_marker}"}],
            }],
        }),
        encoding="utf-8",
    )

    agent_invocations = []
    exec_report = dry_run_hooks(
        "PreToolUse",
        tool_name="bash",
        args={"command": "git status"},
        cwd=str(project_dir),
        execute=True,
        hooks_config={
            "PreToolUse": [
                {"name": "shell-allow", "type": "command", "command": "exit 0", "matcher": "Bash", "priority": 10},
                {"name": "agent-deny", "type": "agent", "prompt": "Block git", "matcher": "Bash", "priority": 20},
            ],
        },
        plugin_hooks=[],
        agent_runner=lambda req: agent_invocations.append(req) or '{"ok": false, "decision": "deny", "reason": "blocked in dry run"}',
    )
    assert exec_report["execute"] is True
    assert exec_report["would_block"] is True
    assert exec_report["block_reasons"] == ["blocked in dry run"]
    assert len(agent_invocations) == 1
    assert not untrusted_marker.exists()

    by_name = {h["name"]: h for h in exec_report["hooks"]}
    assert by_name["shell-allow"]["execution"]["executed"] is True
    assert by_name["shell-allow"]["execution"]["allowed"] is True
    assert by_name["shell-allow"]["execution"]["sandboxed"] is True
    assert by_name["agent-deny"]["execution"]["executed"] is True
    assert by_name["agent-deny"]["execution"]["decision"] == "deny"

    proj_exec = next(h for h in exec_report["hooks"] if h["source"] == "project")
    assert proj_exec["trust_status"] == "untrusted"
    assert proj_exec["execution"]["executed"] is False
