"""A plugin's hooks are shell commands declared in its manifest (plugins/hooks.py)."""
from __future__ import annotations

import pytest

from openprogram.extensions.plugins.hooks import CommandHook, command_hooks


def test_openprogram_shape_reads_event_and_command():
    assert command_hooks({"tool.after": [{"command": "log.sh", "timeout": 5}]}) == [
        CommandHook("tool.after", "log.sh", 5.0, "")]


def test_claude_code_shape_maps_events_matchers_and_the_plugin_root():
    value = {"hooks": {
        "PreToolUse": [{"matcher": "Bash|Write", "hooks": [
            {"type": "command", "command": "${CLAUDE_PLUGIN_ROOT}/check.sh", "timeout": 9}]}],
        "Stop": [{"hooks": [{"type": "command", "command": "done.sh"}]}],
    }}
    assert command_hooks(value, "/plugins/demo") == [
        CommandHook("tool.before", "/plugins/demo/check.sh", 9.0, "Bash|Write"),
        CommandHook("turn.stop", "done.sh", 60.0, ""),
    ]


def test_unknown_events_and_unknown_hook_types_are_skipped():
    value = {"Nope": [{"command": "x"}], "PostToolUse": [{"hooks": [{"type": "unknown_type", "prompt": "p"}]}]}
    assert command_hooks(value) == []
    assert command_hooks("not a mapping") == []


def test_http_prompt_and_agent_hooks_keep_their_entry():
    value = {"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [
        {"type": "prompt", "prompt": "No rm -rf"},
        {"type": "agent", "prompt": "Verify changes safely", "max_turns": 4, "model": "anthropic/claude-haiku-4-5"},
        {"type": "http", "url": "http://127.0.0.1:9/hook", "timeout": 3}]}]}}
    prompt, agent, http = command_hooks(value)
    assert (prompt.event, prompt.matcher, prompt.entry["prompt"]) == ("tool.before", "Bash", "No rm -rf")
    assert (agent.event, agent.matcher, agent.entry["type"], agent.entry["prompt"], agent.entry["max_turns"]) == (
        "tool.before", "Bash", "agent", "Verify changes safely", 4,
    )
    assert (http.entry["url"], http.timeout) == ("http://127.0.0.1:9/hook", 3.0)


def test_matcher_selects_tools(tmp_path):
    from openprogram.runtime.events import make_event
    from openprogram.extensions.plugins.hooks import _matches
    hook = CommandHook("tool.before", "x", 1.0, "Bash|Write")
    assert _matches(hook, make_event("tool.before", "tool", {"tool": "Write"}))
    assert not _matches(hook, make_event("tool.before", "tool", {"tool": "read"}))
    assert _matches(CommandHook("tool.before", "x"), make_event("tool.before", "tool", {"tool": "read"}))


def test_a_hook_keeps_its_shell_and_args_in_both_shapes():
    hook = {"command": "python ${CLAUDE_PLUGIN_ROOT}/check.py", "shell": "powershell"}
    direct = {"command": "python", "args": ["${CLAUDE_PLUGIN_ROOT}/check.py", "a b"]}
    for value in ({"tool.before": [hook, direct]},
                  {"hooks": {"PreToolUse": [{"hooks": [{"type": "command", **hook}, {"type": "command", **direct}]}]}}):
        powershell, program = command_hooks(value, r"C:\my plugins\demo")
        # PowerShell expands its own variable; a program's arguments pass no shell, so nothing is quoted.
        assert (powershell.shell, powershell.args) == ("powershell", None)
        assert powershell.command == "python ${env:CLAUDE_PLUGIN_ROOT}/check.py"
        assert (program.command, program.args) == ("python", (r"C:\my plugins\demo/check.py", "a b"))
    assert command_hooks({"tool.before": [{"command": "python", "args": "check.py"}]}) == []


@pytest.mark.parametrize("source, text", [
    # tests/component/core/test_hook_processes.py runs these forms in PowerShell.
    ("& '${CLAUDE_PLUGIN_ROOT}/h.ps1'", "& 'C:\\it''s/h.ps1'"),
    ('& "${CLAUDE_PLUGIN_ROOT}/h.ps1"', '& "${env:CLAUDE_PLUGIN_ROOT}/h.ps1"'),
    ("${CLAUDE_PLUGIN_ROOT}/h.ps1 a; ${CLAUDE_PLUGIN_ROOT}/i.ps1",
     "& ${env:CLAUDE_PLUGIN_ROOT}/h.ps1 a; & ${env:CLAUDE_PLUGIN_ROOT}/i.ps1"),
    ("python `\n  ${CLAUDE_PLUGIN_ROOT}/h.py", "python `\n  ${env:CLAUDE_PLUGIN_ROOT}/h.py"),
    ("${CLAUDE_PLUGIN_ROOT} | Get-ChildItem", "${env:CLAUDE_PLUGIN_ROOT} | Get-ChildItem"),
    # Neither quote opens a string, so what follows is not inside one.
    ("# don't\npython a`'b ${CLAUDE_PLUGIN_ROOT}/h.py", "# don't\npython a`'b ${env:CLAUDE_PLUGIN_ROOT}/h.py"),
    ("@'\nit's ${CLAUDE_PLUGIN_ROOT}\n'@", "@'\nit's C:\\it's\n'@"),
])
def test_the_plugin_folder_is_written_as_powershell_reads_it(source, text):
    hook, = command_hooks({"tool.before": [{"command": source, "shell": "powershell"}]}, r"C:\it's")
    assert hook.command == text


@pytest.mark.parametrize("event, made", [("tool.before", "make_shell_gate"), ("tool.after", "make_shell_notifier")])
def test_a_mounted_hook_runs_with_its_shell_and_args(monkeypatch, event, made):
    from types import SimpleNamespace

    from openprogram.extensions.plugins import trust
    from openprogram.extensions.plugins.hooks import mount
    from openprogram.runtime.events import shell_hooks

    asked = []
    monkeypatch.setattr(trust, "get_trust", lambda name: "verified")
    monkeypatch.setattr(shell_hooks, made, lambda *a, **kwargs: asked.append((kwargs["shell"], kwargs["args"])))
    ctx = SimpleNamespace(name="demo", root="", gate=lambda *a: None, on=lambda *a: None)
    for hook in command_hooks({event: [{"command": "a", "shell": "powershell"}, {"command": "python", "args": ["x.py"]}]}):
        assert mount(ctx, hook) == ""
    assert asked == [("powershell", None), ("bash", ["x.py"])]


@pytest.mark.parametrize("policy, mounted", [("warn", False), ("refuse", True)])
def test_the_powershell_hook_of_a_community_plugin_has_no_sandbox_in_wsl2(monkeypatch, tmp_path, policy, mounted):
    from types import SimpleNamespace

    from openprogram.extensions.plugins import hooks, trust
    from openprogram.host import sandbox
    from openprogram.host._platform import command_shell

    monkeypatch.setattr(hooks.sys, "platform", "win32")
    monkeypatch.setattr(trust, "get_trust", lambda name: "community")
    monkeypatch.setattr(sandbox, "unavailable_policy", lambda: policy)
    monkeypatch.setattr(sandbox, "unavailable_reason", lambda: None)
    monkeypatch.setattr(hooks, "_community_hook_cwd", lambda: str(tmp_path))
    monkeypatch.setattr(command_shell, "resolve_shell", lambda *a, **k: command_shell.ShellProfile(
        "wsl-bash", "/bin/bash", "sandbox", sandboxed=True))
    gates = []
    ctx = SimpleNamespace(name="demo", root="", gate=lambda event, gate: gates.append(gate))
    powershell, bash = command_hooks({"tool.before": [{"command": "exit 2", "shell": "powershell"}, {"command": "exit 2"}]})
    notice = hooks.mount(ctx, powershell)
    assert bool(gates) is mounted and ("not in PowerShell" in notice) is not mounted
    assert hooks.mount(ctx, bash) == ""


@pytest.mark.parametrize("source, text", [
    ("sh '${CLAUDE_PLUGIN_ROOT}/a.sh'", "sh '/it'\"'\"'s here/a.sh'"),
    ('sh "${CLAUDE_PLUGIN_ROOT}/a.sh"', 'sh "/it\'s here/a.sh"'),
    ("sh ${CLAUDE_PLUGIN_ROOT}/a.sh", "sh '/it'\"'\"'s here'/a.sh"),
    # Another program's argument, and the script argument of a shell that runs a file, are no shell source.
    ("python -c 'x' '${CLAUDE_PLUGIN_ROOT}'", "python -c 'x' '/it'\"'\"'s here'"),
    ("sh run.sh -c '${CLAUDE_PLUGIN_ROOT}'", "sh run.sh -c '/it'\"'\"'s here'"),
    ("bash -c 'echo $0' '${CLAUDE_PLUGIN_ROOT}'", "bash -c 'echo $0' '/it'\"'\"'s here'"),
    ("yq eval '${CLAUDE_PLUGIN_ROOT}'", "yq eval '/it'\"'\"'s here'"),
])
def test_the_plugin_folder_is_written_as_bash_reads_it(source, text):
    # tests/component/core/test_hook_processes.py runs these forms in bash.
    hook, = command_hooks({"tool.before": [{"command": source}]}, "/it's here")
    assert hook.command == text


def test_the_data_folder_is_written_as_the_program_or_shell_reads_it():
    data = "/it's data"
    entries = [{"command": "node", "args": ["${CLAUDE_PLUGIN_ROOT}/save.js", "${CLAUDE_PLUGIN_DATA}/state.json"]},
               {"command": "node x.js '${CLAUDE_PLUGIN_DATA}/state.json'"},
               {"command": "node x.js \"${CLAUDE_PLUGIN_DATA}/state.json\"", "shell": "powershell"},
               {"command": "node x.js '${CLAUDE_PLUGIN_DATA}/state.json'", "shell": "powershell"}]
    program, bash, powershell, literal = command_hooks({"tool.before": entries}, "/demo", data)
    assert program.args == ("/demo/save.js", "/it's data/state.json")
    assert bash.command == "node x.js '/it'\"'\"'s data/state.json'"
    # Without a bash, Windows PowerShell runs it: there ``${NAME}`` names no environment variable.
    assert bash.powershell_command == literal.command == "node x.js '/it''s data/state.json'"
    assert powershell.command == 'node x.js "${env:CLAUDE_PLUGIN_DATA}/state.json"'


@pytest.mark.parametrize("command", [
    "bash -c '${CLAUDE_PLUGIN_ROOT}/a.sh'",
    "cd x && /bin/sh -ec 'echo '\"'\"'a'\"'\"'; sh ${CLAUDE_PLUGIN_ROOT}/a.sh'",
    "timeout 5 bash --noprofile -o pipefail -c \\\n  'sh ${CLAUDE_PLUGIN_ROOT}/a.sh'",
    "x=1; eval 'sh ${CLAUDE_PLUGIN_ROOT}/a.sh'",
])
def test_the_source_of_a_second_shell_keeps_the_variable(command):
    hook, = command_hooks({"tool.before": [{"command": command}]}, "/it's here")
    assert hook.command == command


def test_a_second_shell_reads_a_windows_path_in_double_quotes(monkeypatch):
    from openprogram.extensions.plugins import hooks

    monkeypatch.setattr(hooks.sys, "platform", "win32")
    entries = [{"command": 'bash -c "sh ${CLAUDE_PLUGIN_ROOT}/a.sh"'}, {"command": 'type "${CLAUDE_PLUGIN_ROOT}/a"'}]
    assert [hook.command for hook in command_hooks({"tool.before": entries}, "C:\\p")] == [
        'bash -c "sh C:/p/a.sh"', 'type "C:\\\\p/a"']
