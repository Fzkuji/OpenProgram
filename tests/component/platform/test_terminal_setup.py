"""``openprogram terminal-setup``: detection, the listed changes, backups, refusals."""
from __future__ import annotations

import json
import plistlib
import subprocess
import tomllib
from pathlib import Path

import pytest

from openprogram.host import terminal_setup as setup


@pytest.fixture(autouse=True)
def _linux_paths(monkeypatch):
    monkeypatch.setattr(setup.sys, "platform", "linux")


def _vscode_file(home: Path) -> Path:
    return home / ".config" / "Code" / "User" / "keybindings.json"


@pytest.mark.parametrize("env, expected", [
    ({"TERM_PROGRAM": "vscode"}, "vscode"),
    ({"TERM_PROGRAM": "vscode", "CURSOR_TRACE_ID": "x"}, "cursor"),
    ({"TERM_PROGRAM": "vscode", "VSCODE_GIT_ASKPASS_MAIN": "/Applications/Windsurf.app/x"}, "windsurf"),
    ({"TERM_PROGRAM": "vscode", "TERM_PROGRAM_VERSION": "1.97.0-insider"}, "vscode-insiders"),
    ({"TERM_PROGRAM": "iTerm.app"}, "iterm2"),
    ({"TERM_PROGRAM": "ghostty"}, "ghostty"),
    ({"TERM_PROGRAM": "WezTerm"}, "wezterm"),
    ({"TERM": "xterm-kitty"}, "kitty"),
    ({"TERM_PROGRAM": "Apple_Terminal"}, "apple-terminal"),
    ({"WT_SESSION": "abc"}, "windows-terminal"),
    ({"ALACRITTY_WINDOW_ID": "1"}, "alacritty"),
    ({"TERM": "xterm-256color"}, None),
])
def test_detects_the_terminal(env, expected):
    assert setup.detect(env) == expected


def test_native_terminals_change_nothing(tmp_path):
    result = setup.plan({"TERM_PROGRAM": "ghostty"}, home=tmp_path)
    assert result.state == "native" and not result.changes


def test_vscode_creates_its_keybindings_and_backs_nothing_up(tmp_path):
    result = setup.plan({"TERM_PROGRAM": "vscode"}, home=tmp_path)
    assert result.state == "changes"
    assert not _vscode_file(tmp_path).exists()  # a plan only reads
    setup.apply(result)
    bindings = setup.parse_jsonc(_vscode_file(tmp_path).read_text())
    assert bindings == [{"key": "shift+enter", "command": "workbench.action.terminal.sendSequence",
                         "args": {"text": setup.SHIFT_ENTER}, "when": "terminalFocus"}]
    assert "delete" in result.changes[0].undo
    again = setup.plan({"TERM_PROGRAM": "vscode"}, home=tmp_path)
    assert again.state == "configured"


def test_vscode_keeps_comments_and_other_bindings_and_backs_up(tmp_path):
    path = _vscode_file(tmp_path)
    path.parent.mkdir(parents=True)
    original = ('// my bindings\n[\n  /* save */\n  { "key": "ctrl+s", "command": "workbench.action.files.save" },\n]\n')
    path.write_text(original)
    result = setup.plan({"TERM_PROGRAM": "vscode"}, home=tmp_path)
    setup.apply(result)
    text = path.read_text()
    assert "// my bindings" in text and "/* save */" in text
    keys = [b["key"] for b in setup.parse_jsonc(text)]
    assert keys == ["shift+enter", "ctrl+s"]
    backups = list(path.parent.glob("keybindings.json.openprogram-backup-*"))
    assert len(backups) == 1 and backups[0].read_text() == original
    assert str(backups[0]) in result.changes[0].undo


def test_vscode_refuses_a_conflicting_binding_and_bad_json(tmp_path):
    path = _vscode_file(tmp_path)
    path.parent.mkdir(parents=True)
    path.write_text('[{"key": "shift+enter", "command": "something.else", "when": "terminalFocus"}]')
    assert setup.plan({"TERM_PROGRAM": "vscode"}, home=tmp_path).state == "refused"
    path.write_text('[{"key": "shift+enter", "command": "x", "when": "editorTextFocus"}]')
    assert setup.plan({"TERM_PROGRAM": "vscode"}, home=tmp_path).state == "changes"
    path.write_text('[{"key": "ctrl+s",')
    refused = setup.plan({"TERM_PROGRAM": "vscode"}, home=tmp_path)
    assert refused.state == "refused" and not refused.changes


def test_a_symlinked_file_is_written_through_the_link(tmp_path):
    real = tmp_path / "dotfiles" / "keybindings.json"
    real.parent.mkdir()
    real.write_text("[]\n")
    link = _vscode_file(tmp_path)
    link.parent.mkdir(parents=True)
    link.symlink_to(real)
    setup.apply(setup.plan({"TERM_PROGRAM": "vscode"}, home=tmp_path))
    assert link.is_symlink()
    assert setup.parse_jsonc(real.read_text())[0]["key"] == "shift+enter"


def test_remote_vscode_is_not_edited(tmp_path):
    result = setup.plan({"TERM_PROGRAM": "vscode", "SSH_CONNECTION": "1 2 3 4"}, home=tmp_path)
    assert result.state == "unsupported" and not result.changes


def test_windows_terminal_adds_an_action(tmp_path):
    path = tmp_path / "Packages" / "Microsoft.WindowsTerminal_8wekyb3d8bbwe" / "LocalState" / "settings.json"
    path.parent.mkdir(parents=True)
    path.write_text('// generated\n{\n    "actions": [\n        { "command": "copy", "keys": "ctrl+c" }\n    ],\n'
                    '    "profiles": {}\n}\n')
    env = {"WT_SESSION": "1", "LOCALAPPDATA": str(tmp_path)}
    result = setup.plan(env, home=tmp_path)
    assert result.state == "changes"
    setup.apply(result)
    settings = setup.parse_jsonc(path.read_text())
    assert settings["actions"][0] == {"command": {"action": "sendInput", "input": setup.SHIFT_ENTER},
                                      "keys": "shift+enter"}
    assert setup.plan(env, home=tmp_path).state == "configured"


def test_windows_terminal_without_actions_gets_them(tmp_path):
    path = tmp_path / "Microsoft" / "Windows Terminal" / "settings.json"
    path.parent.mkdir(parents=True)
    path.write_text('{ "profiles": {} }')
    env = {"WT_SESSION": "1", "LOCALAPPDATA": str(tmp_path)}
    setup.apply(setup.plan(env, home=tmp_path))
    assert setup.parse_jsonc(path.read_text())["actions"][0]["keys"] == "shift+enter"


def test_alacritty_appends_a_binding(tmp_path):
    path = tmp_path / ".config" / "alacritty" / "alacritty.toml"
    path.parent.mkdir(parents=True)
    path.write_text('[font]\nsize = 13\n')
    env = {"ALACRITTY_WINDOW_ID": "1"}
    setup.apply(setup.plan(env, home=tmp_path))
    config = tomllib.loads(path.read_text())
    assert config["font"]["size"] == 13
    assert config["keyboard"]["bindings"] == [{"key": "Enter", "mods": "Shift", "chars": setup.SHIFT_ENTER}]
    assert setup.plan(env, home=tmp_path).state == "configured"


def test_alacritty_inline_bindings_are_refused(tmp_path):
    path = tmp_path / ".config" / "alacritty" / "alacritty.toml"
    path.parent.mkdir(parents=True)
    path.write_text('[keyboard]\nbindings = [{ key = "N", mods = "Control", action = "SpawnNewInstance" }]\n')
    assert setup.plan({"ALACRITTY_WINDOW_ID": "1"}, home=tmp_path).state == "refused"


class _FakeDefaults:
    def __init__(self, prefs):
        self.prefs = prefs
        self.calls = []

    def __call__(self, argv, input=None, capture_output=True, check=False):
        self.calls.append(argv)
        if argv[1] == "export":
            return subprocess.CompletedProcess(argv, 0, plistlib.dumps(self.prefs), b"")
        if argv[1] == "import":
            self.prefs = plistlib.loads(input)
            return subprocess.CompletedProcess(argv, 0, b"", b"")
        raise AssertionError(argv)


def test_terminal_app_turns_on_option_as_meta(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    fake = _FakeDefaults({"Default Window Settings": "Pro", "Window Settings": {"Pro": {"name": "Pro"}}})
    result = setup.plan({"TERM_PROGRAM": "Apple_Terminal"}, home=tmp_path, runner=fake)
    assert result.state == "changes"
    assert not any(call[1] == "import" for call in fake.calls)  # listing changes nothing
    setup.apply(result)
    assert fake.prefs["Window Settings"]["Pro"]["useOptionAsMetaKey"] is True
    assert "defaults import com.apple.Terminal" in result.changes[0].undo
    backup = Path(result.changes[0].undo.split("'")[1])
    assert "useOptionAsMetaKey" not in plistlib.loads(backup.read_bytes())["Window Settings"]["Pro"]
    assert setup.plan({"TERM_PROGRAM": "Apple_Terminal"}, home=tmp_path, runner=fake).state == "configured"


def test_tmux_names_its_settings(tmp_path):
    result = setup.plan({"TERM_PROGRAM": "tmux", "TMUX": "/tmp/x"}, home=tmp_path)
    assert result.state == "unsupported"
    assert "extended-keys on" in "\n".join(result.notes)


def test_run_lists_then_applies(tmp_path):
    env = {"TERM_PROGRAM": "vscode", "HOME": str(tmp_path)}
    code, text = setup.run(apply_changes=False, env=env)
    assert code == 0 and "Will change" in text and not _vscode_file(tmp_path).exists()
    code, text = setup.run(apply_changes=True, env=env)
    assert code == 0 and "Undo:" in text and _vscode_file(tmp_path).exists()
    assert setup.run(apply_changes=False, terminal="nope", env=env)[0] == 2


def test_the_shared_command_runs_only_with_a_terminal(tmp_path):
    from openprogram.runtime.commands.terminal_setup import terminal_setup_handler

    assert "terminal UI" in terminal_setup_handler({"session_id": "s"}, "")["text"]
    env = {"TERM_PROGRAM": "vscode", "HOME": str(tmp_path)}
    listed = terminal_setup_handler({"terminal_env": env}, "")["text"]
    assert "/terminal-setup apply" in listed and not _vscode_file(tmp_path).exists()
    terminal_setup_handler({"terminal_env": env}, "apply")
    assert json.dumps(setup.parse_jsonc(_vscode_file(tmp_path).read_text()))


def test_the_command_is_registered():
    from openprogram.runtime import commands

    commands.registry.register_shared_builtins()
    spec = commands.registry.resolve("terminal-setup")
    assert spec is not None and callable(spec.builtin_handler)
