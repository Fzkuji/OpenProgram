"""Antigravity CLI (agy), Cursor CLI and Devin in the agent
registry, after yetone/magpie's tests of the same agents
(``internal/agent/agy_test.go``,
``agy_effort_test.go``, ``devin_test.go``,
``internal/provider/devin_models_test.go``)."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from openprogram.models.gateway import edit


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / ".config"))
    monkeypatch.delenv("GEMINI_CLI_HOME", raising=False)
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("PATH", str(tmp_path / "bin"))
    from openprogram.models.gateway import address, conversion
    from openprogram.models.gateway.agents import base
    monkeypatch.setattr(address, "worker_base_url", lambda stable=False: "http://127.0.0.1:18100")
    monkeypatch.setattr(base, "_tool_dirs", lambda: [])
    from openprogram.models.gateway.agents import shellfn
    monkeypatch.setattr(shellfn, "shell_profiles", lambda: [shellfn.Profile("posix", tmp_path / ".zshrc", True)])
    monkeypatch.setattr(conversion, "enabled_model_refs", lambda: [
        {"id": "deepseek/deepseek-chat", "name": "DS", "provider": "deepseek", "thinking_levels": []},
        {"id": "openai/gpt-5", "name": "GPT-5", "provider": "openai", "thinking_levels": ["minimal", "low", "medium", "high"]},
    ])
    return tmp_path


def _command(home: Path, name: str) -> None:
    folder = home / "bin"
    folder.mkdir(exist_ok=True)
    path = folder / name
    path.write_text("#!/bin/sh\n")
    path.chmod(0o755)


# Antigravity CLI

def test_agy_runs_from_a_settings_file_of_its_own(home) -> None:
    """magpie agy_test.go: settings.json stays the user's; the launch command carries the gateway."""
    from openprogram.models.gateway.agents import agy, engine
    from openprogram.models.gateway.keys import token_for
    folder = home / ".gemini" / "antigravity-cli"
    folder.mkdir(parents=True)
    path = folder / "settings.json"
    mine = {"customModelsConfig": {"customModels": {"mine": {"apiProvider": "API_PROVIDER_GOOGLE_GEMINI",
                                                             "modelName": "gemini-3-pro"}}},
            "model": "mine", "modelProvider": "vertex", "trustedWorkspaces": ["/w"]}
    path.write_text(json.dumps(mine, indent=2))
    assert engine.status("agy")["launch"] == ""

    engine.connect("agy", {"model": "openai/gpt-5"})
    assert json.loads(path.read_text()) == mine
    over = folder / "openprogram-settings.json"
    written = json.loads(over.read_text())
    assert written["model"] == "openprogram/openai/gpt-5" and written["modelProvider"] == "gemini"
    models = written["customModelsConfig"]["customModels"]
    assert models["openprogram/deepseek/deepseek-chat"] == {"apiProvider": "API_PROVIDER_GOOGLE_GEMINI",
                                                            "modelName": "deepseek/deepseek-chat"}
    assert models["mine"] == mine["customModelsConfig"]["customModels"]["mine"]
    # a model that takes low, medium and high is listed once more per level (agy_effort_test.go)
    assert models["openprogram/openai/gpt-5:high"]["thinkingLevel"] == "high"
    assert "openprogram/openai/gpt-5:minimal" not in models and "openprogram/deepseek/deepseek-chat:low" not in models

    status = engine.status("agy")
    want = (f"GEMINI_API_KEY={token_for('agy')} GOOGLE_GEMINI_BASE_URL=http://127.0.0.1:18100/gateway/gemini "
            f"agy --settings '{over}' --model 'openprogram/openai/gpt-5'")
    if os.name != "nt":
        assert status["launch"] == want and want in status["notice"]

    engine.disconnect("agy")
    assert not over.exists() and json.loads(path.read_text()) == mine


def test_agy_launch_quotes_for_each_shell() -> None:
    from openprogram.models.gateway.agents.agy import launch_command, levels
    assert launch_command("http://g", "k", "/a b/it's.json", "m", False) == (
        "GEMINI_API_KEY=k GOOGLE_GEMINI_BASE_URL=http://g agy --settings '/a b/it'\\''s.json' --model 'm'")
    assert launch_command("http://g", "k", "C:\\it's.json", "m", True) == (
        '$env:GEMINI_API_KEY="k"; $env:GOOGLE_GEMINI_BASE_URL="http://g"; '
        "agy --settings 'C:\\it''s.json' --model 'm'")
    assert levels(["high"]) == [] and levels(["HIGH", "low", "xhigh", "none"]) == ["low", "high", "xhigh"]


# Cursor CLI

def test_cursor_sets_its_own_model_only(home) -> None:
    from openprogram.models.gateway.agents import engine, find
    cursor = find("cursor-agent")
    assert cursor.id == "cursor" and not cursor.gateway
    # the Cursor editor's ~/.cursor says nothing of the CLI
    (home / ".cursor" / "extensions").mkdir(parents=True)
    assert not cursor.installed()
    path = home / ".cursor" / "cli-config.json"
    path.write_text('{"permissions": {"allow": []}, "model": {"modelId": "gpt-5"}}')
    assert cursor.installed()
    status = engine.status("cursor")
    model = next(f for f in status["fields"] if f["key"] == "model")
    assert status["gateway"] is False and [o["value"] for o in model["options"]] == ["auto"]

    engine.connect("cursor", {"model": "auto"})
    loaded = json.loads(path.read_text())
    assert loaded["model"] == {"modelId": "auto", "displayModelId": "auto", "displayName": "auto"}
    assert loaded["hasChangedDefaultModel"] is True
    engine.disconnect("cursor")
    assert json.loads(path.read_text()) == {"permissions": {"allow": []}, "model": {"modelId": "gpt-5"}}


def test_own_model_agents_are_left_out_of_reseat_and_rewire(home, monkeypatch) -> None:
    from openprogram.models.gateway import address
    from openprogram.models.gateway.agents import engine, lifecycle
    (home / ".cursor").mkdir()
    engine.connect("cursor", {"model": "auto"})
    assert lifecycle.reseat(["deepseek/deepseek-chat"]) == []
    monkeypatch.setattr(address, "worker_base_url", lambda stable=False: "http://127.0.0.1:18200")
    assert lifecycle.rewire() == []


def test_own_model_route_takes_an_own_id(home, monkeypatch) -> None:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from openprogram.interfaces.server.routes.settings import harness_models
    app = FastAPI()
    harness_models.register(app)
    (home / ".cursor").mkdir()
    (home / ".cursor" / "cli-config.json").write_text("{}")
    answer = TestClient(app).put("/api/harnesses/models", json={"harness": "cursor", "model": "auto"})
    assert answer.status_code == 200 and answer.json()["model"] == "auto"
    assert TestClient(app).put("/api/harnesses/models", json={"harness": "gemini", "model": "auto"}).status_code == 400


# Devin

DEVIN_LIST = {"families": [
    {"family_uid": "Adaptive", "family_label": "Adaptive", "variants": [{"model_uid": "adaptive", "label": "Adaptive"}]},
    {"family_uid": "swe-2", "family_label": "SWE-2", "aliases": ["swe"], "variants": [
        {"model_uid": "swe-2-high", "label": "SWE-2 High"}, {"model_uid": "swe-2-medium", "label": "SWE-2 Medium"},
        {"model_uid": "swe-2-max", "label": "SWE-2 Max"},
        {"model_uid": "swe-2-low-fast", "label": "SWE-2 Low Fast"},
        {"model_uid": "swe-2-high-fast", "label": "SWE-2 High Fast"}]},
    {"family_uid": "glm-5.2", "family_label": "GLM-5.2", "variants": [
        {"model_uid": "glm-5-2", "label": "GLM-5.2"}, {"model_uid": "glm-5-2-max", "label": "GLM-5.2 Max"},
        {"model_uid": "glm-5-2-1m", "label": "GLM-5.2 1M"}]},
]}


@pytest.fixture
def devin_list(monkeypatch):
    from openprogram.models.gateway.agents import devin
    families = devin.parse_models(json.dumps(DEVIN_LIST))
    monkeypatch.setattr(devin, "families", lambda wait=False: families)
    return families


def test_devin_offers_families(devin_list, monkeypatch) -> None:
    """magpie TestDevinOptionsOfferFamilies."""
    from openprogram.models.gateway.agents import devin
    assert [o["value"] for o in devin.offered(devin_list)] == [
        "Adaptive", "swe-2", "swe-2-fast", "glm-5.2", "glm-5-2", "glm-5-2-1m"]
    assert devin_list[1].efforts() == ["medium", "high", "max"] and devin_list[1].efforts("fast") == ["low", "high"]
    monkeypatch.setattr(devin, "picked", lambda agent_id: {"model": "gone-model"})
    assert devin._options()[0] == ("gone-model", "gone-model")


def test_devin_split_and_pick(devin_list) -> None:
    """magpie TestDevinModelAndEffort, for the model field."""
    from openprogram.models.gateway.agents.devin import pick, split, tier_of
    assert split(devin_list, "swe-2-max") == ("swe-2", "max")
    assert split(devin_list, "swe-2-high-fast") == ("swe-2-fast", "high")
    assert split(devin_list, "glm-5-2-1m") == ("glm-5-2-1m", "")
    assert pick(devin_list, "swe-2-fast", "high") == "swe-2-high-fast"
    assert pick(devin_list, "swe-2-fast", "medium") == "swe-2-high-fast"  # a tie goes up
    assert pick(devin_list, "swe-2-fast", "") == "swe-2-high-fast"       # the family's default effort
    assert pick(devin_list, "glm-5.2", "max") == "glm-5-2-max"
    assert pick(devin_list, "glm-5.2", "") == "glm-5.2"
    assert pick(devin_list, "swe-2-medium", "") == "swe-2-medium"
    assert tier_of("swe-1-6-fast") == ("", "")


def test_devin_keeps_the_effort_and_puts_its_own_back(home, devin_list, monkeypatch) -> None:
    from openprogram.models.gateway.agents import devin, engine
    monkeypatch.delenv("APPDATA", raising=False)  # Devin's folder on Windows when it is set
    path = devin.config_path()
    assert path == home / ".config" / "devin" / "config.json"
    path.parent.mkdir(parents=True)
    path.write_text('{\n  // mine\n  "theme_mode": "dark",\n  "agent": {"model": "swe-2-max"}\n}\n')
    assert engine.status("devin")["installed"]
    engine.connect("devin", {"model": "swe-2-fast"})
    assert edit.load("jsonc", path.read_text())["agent"]["model"] == "swe-2-high-fast"
    assert "// mine" in path.read_text()
    engine.disconnect("devin")
    assert edit.load("jsonc", path.read_text()) == {"theme_mode": "dark", "agent": {"model": "swe-2-max"}}


def test_registry_lists_the_new_agents() -> None:
    from openprogram.models.gateway.agents import all_agents
    ids = [a.id for a in all_agents()]
    assert {"agy", "cursor", "devin"} <= set(ids)
    assert "gemini" not in ids


def test_antigravity_follows_explicit_agy_model_and_rejects_loop(home, monkeypatch) -> None:
    from openprogram.models.gateway.agents import agy, antigravity, engine

    monkeypatch.delenv("AGY_LLM_GATEWAY_URL", raising=False)
    monkeypatch.setattr(antigravity, "admin_path", lambda: home / "no-admin.json")
    with pytest.raises(ValueError, match="Install Antigravity CLI"):
        agy.follow_model()
    _command(home, "agy")
    assert agy.follow_model() == ""
    engine.connect("antigravity", {"model": "openai/gpt-5"})
    with pytest.raises(ValueError, match="desktop gateway"):
        agy.follow_model()
    engine.connect("agy", {"model": "deepseek/deepseek-chat"})
    assert agy.follow_model() == "deepseek/deepseek-chat"
    # A CLI-native pick can replace the settings page's choice and include effort.
    config = json.loads(agy.override_path().read_text())
    config["model"] = "openprogram/openai/gpt-5:high"
    agy.override_path().write_text(json.dumps(config))
    assert agy.follow_model() == "openai/gpt-5"
    engine.disconnect("agy")
    assert agy.follow_model(release_followed_gateway=True) == ""
    engine.disconnect("antigravity")
    org = agy.config_path()
    org.parent.mkdir(exist_ok=True, parents=True)
    org.write_text('{"modelProvider":"vertex","model":"my-custom-model"}')
    with pytest.raises(ValueError, match="custom configuration"):
        agy.follow_model()
