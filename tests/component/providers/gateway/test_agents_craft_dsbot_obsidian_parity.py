"""Craft Agents' own models, DS Bot found by its app alone, and Copilot for
Obsidian's default, reasoning levels and Models field, after yetone/magpie
``internal/agent/craftagents.go``, ``dsbot.go`` and ``obsidian.go`` (MIT
License, Copyright (c) yetone)."""
from __future__ import annotations

import json
import sys

import pytest

from openprogram.models.gateway.agents import engine
from openprogram.models.gateway.agents.engine import AgentConfigError

from .test_agent_obsidian import USER, _vault


def _json(path):
    return json.loads(path.read_text())


def _write(path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2))


# Craft Agents

@pytest.fixture
def craft(agent_home, monkeypatch):
    from openprogram.models.gateway import agents
    from openprogram.models.gateway.agents import craft_agents, running
    monkeypatch.delenv("CRAFT_CONFIG_DIR", raising=False)
    monkeypatch.setattr(running, "any_running", lambda *patterns: False)
    monkeypatch.setattr(agents, "all_agents", lambda: [craft_agents.agent()])
    return craft_agents


MINE = {"slug": "mine", "name": "Mine", "providerType": "anthropic", "models": [{"id": "claude-a"}, {"id": "claude-b"}]}


def test_craft_offers_its_own_connections_model_while_off(craft, agent_home) -> None:
    path = agent_home / ".craft-agent" / "config.json"
    _write(path, {"workspaces": [], "llmConnections": [MINE], "defaultLlmConnection": "mine"})
    field = craft.agent().field("model")
    assert field.with_catalog and field.options() == [("claude-a", "claude-a")]
    _write(path, {"workspaces": [], "llmConnections": [dict(MINE, defaultModel="claude-b")]})
    assert field.options() == [("claude-b", "claude-b")]  # no default: the first connection
    engine.connect("craft-agents", {"model": "deepseek/deepseek-chat"})
    assert field.options() == []  # on OpenProgram's connection: nothing of Craft's offered
    assert any(f["key"] == "model" and f.get("withCatalog") for f in engine.status("craft-agents")["fields"])


def test_craft_own_pick_steps_out_and_sets_the_users_connection(craft, agent_home) -> None:
    path = agent_home / ".craft-agent" / "config.json"
    _write(path, {"workspaces": [], "llmConnections": [MINE], "defaultLlmConnection": "mine"})
    engine.connect("craft-agents", {"model": "deepseek/deepseek-chat"})
    made = craft.agent()
    assert made.pick_own("deepseek/deepseek-chat") is False  # one of OpenProgram's: wired as usual
    assert made.pick_own("openprogram/later/m") is False
    assert made.pick_own("claude-b") is True
    data = _json(path)
    assert [c["slug"] for c in data["llmConnections"]] == ["mine"] and data["defaultLlmConnection"] == "mine"
    assert data["llmConnections"][0]["defaultModel"] == "claude-b"
    assert engine.status("craft-agents")["config"]["applied"] is False
    # the model it starts on already: nothing written
    before = path.read_text()
    assert made.pick_own("claude-b") is True and path.read_text() == before


def test_craft_own_pick_needs_a_connection_of_its_own(craft, agent_home) -> None:
    path = agent_home / ".craft-agent" / "config.json"
    _write(path, {"workspaces": [], "llmConnections": []})
    engine.connect("craft-agents", {"model": "deepseek/deepseek-chat"})
    with pytest.raises(AgentConfigError, match="no connection of its own"):
        craft.agent().pick_own("claude-a")
    assert _json(path)["llmConnections"] == []  # OpenProgram's is out all the same, as magpie's Set


def test_craft_found_by_its_windows_install(craft, agent_home, monkeypatch) -> None:
    from openprogram.models.gateway.agents import desktop_apps
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(desktop_apps, "installed", lambda app: False)
    assert not craft.agent().installed()
    monkeypatch.setattr(desktop_apps, "installed", lambda app: app is craft.APP)
    assert craft.agent().installed()  # no config folder yet: the app tells it is here


# DS Bot

def test_ds_bot_found_by_its_app_with_its_data_folder_unknown(agent_home, tmp_path, monkeypatch) -> None:
    from openprogram.models.gateway.agents import desktop_apps, ds_bot
    monkeypatch.delenv("DS_BOT_HOME", raising=False)
    monkeypatch.delenv("DS_BOT_SHELL_DATA", raising=False)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(ds_bot, "user_config_dir", lambda: tmp_path / "appdata")
    _write(tmp_path / "appdata" / "DS Bot" / "locations.json", {"dataDir": ""})
    assert ds_bot.data_dir() is None
    monkeypatch.setattr(desktop_apps, "installed", lambda app: False)
    assert not ds_bot.agent().installed()
    monkeypatch.setattr(desktop_apps, "installed", lambda app: app is ds_bot.APP)
    assert ds_bot.agent().installed()


# Obsidian

@pytest.fixture
def obsidian(agent_home, monkeypatch):
    from openprogram.models.gateway import agents
    from openprogram.models.gateway.agents import obsidian as module
    monkeypatch.setenv("XDG_CONFIG_HOME", str(agent_home / ".config"))
    monkeypatch.setenv("APPDATA", str(agent_home / "AppData" / "Roaming"))
    monkeypatch.setattr(agents, "all_agents", lambda: [module.agent()])
    return module


def test_obsidian_default_back_from_any_openprogram_model(obsidian, agent_home) -> None:
    path = _vault(obsidian, "a1b2", agent_home / "Notes", "4.0.19", json.dumps(USER))
    engine.connect("obsidian", {"model": "deepseek/deepseek-chat"})
    data = _json(path)
    # the user picks another of OpenProgram's models as Copilot's default
    data["defaultModelKey"] = obsidian.model_id("openai/gpt-5")
    path.write_text(json.dumps(data))
    engine.disconnect("obsidian")
    back = _json(path)
    assert back["defaultModelKey"] == "m-1" and "openprogram" not in back["providers"]


def test_obsidian_default_left_when_the_user_picked_their_own(obsidian, agent_home) -> None:
    path = _vault(obsidian, "a1b2", agent_home / "Notes", "4.0.19", json.dumps(dict(USER, configuredModels=[
        *USER["configuredModels"], {"configuredModelId": "m-2", "providerId": "mine", "info": {"id": "y"}}])))
    engine.connect("obsidian", {"model": "deepseek/deepseek-chat"})
    data = _json(path)
    data["defaultModelKey"] = "m-2"
    path.write_text(json.dumps(data))
    engine.disconnect("obsidian")
    assert _json(path)["defaultModelKey"] == "m-2"


def test_obsidian_default_goes_when_there_was_none(obsidian, agent_home) -> None:
    user = {k: v for k, v in USER.items() if k != "defaultModelKey"}
    path = _vault(obsidian, "a1b2", agent_home / "Notes", "4.0.19", json.dumps(user))
    engine.connect("obsidian", {"model": "deepseek/deepseek-chat"})
    data = _json(path)
    data["defaultModelKey"] = obsidian.model_id("openai/gpt-5")
    path.write_text(json.dumps(data))
    engine.disconnect("obsidian")
    assert "defaultModelKey" not in _json(path)


def test_obsidian_lists_the_models_picked_for_it(obsidian, agent_home) -> None:
    from openprogram.models.gateway.agents.model_rows import LISTED_KEY
    path = _vault(obsidian, "a1b2", agent_home / "Notes", "4.0.19", json.dumps(USER))
    made = obsidian.agent()
    assert made.switch and made.field(LISTED_KEY) is not None
    engine.connect("obsidian", {LISTED_KEY: "openai/gpt-5"})
    ours = [m["info"]["id"] for m in _json(path)["configuredModels"] if m["providerId"] == "openprogram"]
    assert ours == ["openai/gpt-5"]


def test_obsidian_reasoning_levels_as_the_catalog_fills_them(obsidian) -> None:
    rows = [{"id": "a/x", "thinking_levels": ["off", "low", "high"], "reasoning": True},
            {"id": "a/y", "thinking_levels": [], "reasoning": True},
            {"id": "a/z", "thinking_levels": ["off"], "reasoning": False}]
    infos = {m["info"]["id"]: m["info"] for m in obsidian.configured(rows, 1, {})}
    assert infos["a/x"]["reasoningEfforts"] == ["low", "high"]
    assert infos["a/y"]["reasoning"] is True and infos["a/y"]["reasoningEfforts"] == ["low", "medium", "high"]
    assert "reasoning" not in infos["a/z"] and "reasoningEfforts" not in infos["a/z"]
