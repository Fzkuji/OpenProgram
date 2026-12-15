"""/vim is a shared built-in that writes the editor.vim_mode setting."""
from __future__ import annotations

import pytest

from openprogram.runtime.commands import registry
from openprogram.runtime.commands import vim_mode
from openprogram.runtime.commands.dispatch import invoke
from openprogram.runtime.conversation.turn_admission import local_commands
from openprogram.state.settings import get_settings, setting_value


@pytest.fixture()
def isolated_commands(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(registry, "_buckets", {source: {} for source in registry.SOURCE_ORDER})
    monkeypatch.setattr(registry, "_aliases", {source: {} for source in registry.SOURCE_ORDER})
    monkeypatch.setattr(registry, "_loaded", False)
    monkeypatch.setattr(registry, "load_user", lambda: [])
    monkeypatch.setattr(registry, "load_project", lambda cwd=None: [])
    import openprogram.extensions.plugins.commands as plugin_adapter
    import openprogram.extensions.skills.commands as skill_adapter

    monkeypatch.setattr(plugin_adapter, "sync_into_registry", lambda: None)
    monkeypatch.setattr(skill_adapter, "sync_into_registry", lambda: None)
    registry.reload()
    yield


@pytest.fixture()
def config(monkeypatch: pytest.MonkeyPatch):
    """config.json in memory, and the change signals sent."""
    stored: dict = {}
    signals: list[str] = []

    def update(mutator):
        mutator(stored)

    monkeypatch.setattr("openprogram.state.user.config.read_config", lambda: stored)
    monkeypatch.setattr("openprogram.state.user.config.update_config", update)
    monkeypatch.setattr("openprogram.host._platform.changes.signal", lambda topic, *keys: signals.append(topic))
    return stored, signals


def _run(text: str):
    return local_commands.run(local_commands.resolve(text, "s1"), "s1")


def test_vim_is_a_local_built_in(isolated_commands):
    result = invoke("/vim")
    assert (result.ok, result.kind, result.command_name) == (True, "local", "vim")
    spec = registry.get("vim")
    assert spec is not None and spec.to_view()["argument_hint"] == "[on|off]"


def test_off_by_default_and_listed_with_the_editor_rows(config):
    assert setting_value("editor.vim_mode") is False
    rows = get_settings(key_prefix="editor.")
    assert [(row["key"], row["widget"], row["value"]) for row in rows] == [
        ("editor.vim_mode", "toggle", False),
    ]


def test_toggle_on_then_off_persists_and_signals(isolated_commands, config):
    stored, signals = config
    outcome = _run("/vim")
    assert outcome.text == vim_mode.ON_TEXT and outcome.send_text is None
    assert stored == {"editor": {"vim_mode": True}}
    assert setting_value("editor.vim_mode") is True
    assert _run("/vim").text == vim_mode.OFF_TEXT
    assert stored == {"editor": {"vim_mode": False}}
    assert signals == ["settings", "settings"]


def test_explicit_on_and_off(isolated_commands, config):
    stored, _signals = config
    assert _run("/vim on").text == vim_mode.ON_TEXT
    assert _run("/vim on").text == vim_mode.ON_TEXT
    assert stored["editor"]["vim_mode"] is True
    assert _run("/vim OFF").text == vim_mode.OFF_TEXT
    assert stored["editor"]["vim_mode"] is False


def test_unknown_argument_changes_nothing(isolated_commands, config):
    stored, signals = config
    assert _run("/vim sideways").text.startswith("Usage: /vim [on|off]")
    assert stored == {} and signals == []
