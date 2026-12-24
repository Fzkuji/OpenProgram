"""``/hooks`` lists the hooks of the configuration, switches one on or off and removes it."""
from __future__ import annotations

from openprogram.runtime.commands.hooks import hooks_builtin_handler
from openprogram.state.settings import set_setting, setting_value


def _run(words: str = "", **session) -> str:
    return hooks_builtin_handler(session, words)["text"]


def test_a_hook_is_listed_switched_and_removed(tmp_path, monkeypatch):
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path)
    assert _run().startswith("No hook is set.")
    guard = {"command": "guard", "args": ["a b"], "matcher": "Bash", "if": "Bash(git *)"}
    told = {"type": "http", "url": "https://a.example/h?key=sk-ant-api03-" + "a1B2" * 12, "headers": {"X": "secret-value"}}
    assert not set_setting("hooks", {"tool.before": [guard], "turn.stop": [told]}).get("error")
    listing = _run()
    assert listing.splitlines()[0] == "1. PreToolUse · Bash · Bash(git *): guard a b"
    assert "2. Stop: https://a.example/h" in listing and "secret-value" not in listing and "sk-ant-api03" not in listing

    assert "1. PreToolUse · Bash · Bash(git *): guard a b  (off)" in _run("off 1")
    assert setting_value("hooks")["tool.before"] == [{**guard, "enabled": False}]
    _run("on 1")
    assert setting_value("hooks")["tool.before"] == [guard]
    _run("remove 1")
    assert setting_value("hooks") == {"turn.stop": [told]}


def test_wrong_words_and_someone_else_change_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path)
    set_setting("hooks", {"turn.stop": [{"command": "x"}]})
    assert _run("off").startswith("Usage") and _run("drop 1").startswith("Usage")
    assert _run("off 7").startswith("There is no hook 7.")
    assert "Only the owner" in _run(scoped=True) and "Only the owner" in _run("remove 1", scoped=True)
    assert setting_value("hooks") == {"turn.stop": [{"command": "x"}]}
