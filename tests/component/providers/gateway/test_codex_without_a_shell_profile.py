"""Codex connects where no shell runs a profile.

Windows PowerShell runs none under its default execution policy, so there is
nowhere to put the function ``codex``; connecting then failed altogether.
"""
from __future__ import annotations

import sys

import pytest

from openprogram.models.gateway.agents import codex_cli, engine, shellfn
from tests.component.providers.gateway.test_agent_codex_parity import _toml, homes  # noqa: F401


@pytest.fixture
def no_profile(homes, monkeypatch):  # noqa: F811
    monkeypatch.setattr(codex_cli, "installed", lambda: True)
    monkeypatch.setattr(shellfn, "shell_profiles", lambda: [])
    # one shell, whichever system runs the test
    monkeypatch.setattr(shellfn, "powershells_without",
                        lambda name: [] if shellfn.shell_function_in(name) else ["Windows PowerShell"])
    return homes


def test_both_rows_connect_and_name_the_command_that_starts_codex(no_profile):
    engine.connect("codex", {"model": "deepseek/deepseek-chat"})
    engine.connect("codex_cli", {"model": "openrouter/x"})
    assert _toml(no_profile / "codex" / "config.toml")["model"] == "deepseek/deepseek-chat"
    assert _toml(codex_cli.config_path())["model"] == "openrouter/x"
    # the launcher's own markers, without which it starts plain Codex
    assert {".active", ".app-connected", ".cli-connected"} <= {path.name for path in codex_cli.home().iterdir()}
    for agent, aim in (("codex", "For the terminal's own settings"), ("codex_cli", "For the settings chosen here")):
        status = engine.status(agent)
        notice = status["startNotice"]
        assert notice not in status["notice"]
        assert aim in notice
        assert "in no shell profile" in notice and "codex_cli_launch.py" in notice
        # the command ends the text, so it can be copied
        assert notice.endswith(codex_cli.without_function())
    assert "typing codex uses the Codex app's settings" in codex_cli._start_notice()
    engine.disconnect("codex")
    assert "typing codex uses Codex's own settings" in codex_cli._start_notice()
    engine.disconnect("codex_cli")
    assert not (codex_cli.home() / ".active").exists()
    assert engine.status("codex")["startNotice"] == "" == engine.status("codex_cli")["startNotice"]


def test_the_command_is_quoted_for_the_shell_it_is_typed_in(no_profile, monkeypatch):
    monkeypatch.setattr(codex_cli, "_program", lambda: [r"C:\a b\python.exe", "it's"])
    monkeypatch.setattr(sys, "platform", "win32")
    assert codex_cli.without_function() == r"& 'C:\a b\python.exe' 'it''s'"
    # cmd and Git Bash read that as a syntax error
    assert "in PowerShell run & " in codex_cli._start_notice()


def test_a_profile_that_cannot_be_written_still_fails(no_profile, monkeypatch):
    profile = no_profile / ".bashrc"
    monkeypatch.setattr(shellfn, "home_profiles", lambda: [shellfn.Profile("posix", profile, True)])
    monkeypatch.setattr(shellfn, "shell_function", lambda name, body: [])
    with pytest.raises(engine.AgentConfigError, match="terminal shell profile"):
        engine.connect("codex", {"model": "deepseek/deepseek-chat"})


def test_the_function_is_added_once_a_profile_can_run(no_profile, monkeypatch):
    from openprogram.models.gateway.agents import lifecycle

    engine.connect("codex_cli", {"model": "openrouter/x"})
    profile = no_profile / ".bashrc"
    monkeypatch.setattr(shellfn, "home_profiles", lambda: [shellfn.Profile("posix", profile, True)])
    monkeypatch.setattr(shellfn, "shell_profiles", shellfn.home_profiles)
    # the policy was changed; the function is still missing, and that is said
    assert codex_cli.without_function()
    lifecycle.rewire()
    assert "codex()" in profile.read_text()
    assert codex_cli.without_function() == "" and engine.status("codex_cli")["startNotice"] == ""
    engine.disconnect("codex_cli")
    assert "codex()" not in profile.read_text()


def test_a_function_the_user_took_out_stays_out(no_profile, monkeypatch):
    from openprogram.models.gateway.agents import lifecycle

    profile = no_profile / ".bashrc"
    monkeypatch.setattr(shellfn, "home_profiles", lambda: [shellfn.Profile("posix", profile, True)])
    monkeypatch.setattr(shellfn, "shell_profiles", shellfn.home_profiles)
    engine.connect("codex_cli", {"model": "openrouter/x"})
    assert "codex()" in profile.read_text()
    profile.write_text("mine\n")
    lifecycle.rewire()
    assert profile.read_text() == "mine\n"


def test_another_openprogram_leaves_the_function_to_the_one_connected(no_profile, monkeypatch, tmp_path):
    from openprogram.models.gateway.agents import lifecycle

    engine.connect("codex_cli", {"model": "openrouter/x"})
    profile = no_profile / ".bashrc"
    monkeypatch.setattr(shellfn, "home_profiles", lambda: [shellfn.Profile("posix", profile, True)])
    monkeypatch.setattr(shellfn, "shell_profiles", shellfn.home_profiles)
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "other-state"))
    lifecycle.rewire()
    assert not profile.exists()


def test_a_profile_is_left_alone_while_codex_is_not_connected(no_profile, monkeypatch):
    profile = no_profile / ".bashrc"
    monkeypatch.setattr(shellfn, "home_profiles", lambda: [shellfn.Profile("posix", profile, True)])
    monkeypatch.setattr(shellfn, "shell_profiles", shellfn.home_profiles)
    codex_cli.restore_function()
    assert not profile.exists()
