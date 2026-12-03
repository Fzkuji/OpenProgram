"""ZCode, after yetone/magpie ``internal/agent/zcode_test.go`` (MIT License,
Copyright (c) yetone): the models picked for it, a reply limit typed in ZCode,
an address on another machine, video input, and the home ZCode reads on
Windows."""
from __future__ import annotations

import json
import os
import time

import pytest

GW = "http://127.0.0.1:18100"
BASE = GW + "/gateway/anthropic"
ROWS = [
    {"id": "deepseek/pro", "name": "Pro", "provider": "deepseek", "context_window": 128000, "max_tokens": 8000,
     "vision": False, "thinking_levels": ["none", "low", "medium", "high"], "default_thinking_level": "high"},
    {"id": "deepseek/flash", "name": "Flash", "provider": "deepseek", "context_window": 64000, "max_tokens": None,
     "vision": True, "thinking_levels": [], "default_thinking_level": None},
]


@pytest.fixture
def home(tmp_path, monkeypatch):
    user = tmp_path / "home"
    user.mkdir()
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("HOME", str(user))
    monkeypatch.setenv("USERPROFILE", str(user))
    from openprogram.models.gateway import address, agents, conversion
    monkeypatch.setattr(agents, "MODULES", ("zcode",))
    monkeypatch.setattr(address, "worker_base_url", lambda stable=False: GW)
    monkeypatch.setattr(conversion, "enabled_model_refs", lambda: [dict(row) for row in ROWS])
    from openprogram.models.gateway.agents import running
    monkeypatch.setattr(running, "list_running", lambda pattern: [])
    (user / ".zcode" / "v2").mkdir(parents=True)
    return user


@pytest.fixture
def rows(monkeypatch):
    from openprogram.models.gateway import conversion

    def use(new):
        monkeypatch.setattr(conversion, "enabled_model_refs", lambda: [dict(row) for row in new])
    return use


def _json(path):
    return json.loads(path.read_text())


def _files(home):
    v2 = home / ".zcode" / "v2"
    return v2 / "config.json", v2 / "provider_config.json"


def _rule(doc):
    return next(r for r in doc["config"]["providerConfigRules"]["providerRules"] if r["providerId"] == "openprogram")


def _model_rules(doc):
    return {r["modelId"]: r for r in doc["config"]["modelConfigRules"]["providerModelRules"]
            if r["providerId"] == "openprogram"}


def _key():
    from openprogram.models.gateway.agents import engine, find
    return engine.agent_key(find("zcode"))


def test_zcode_lists_the_models_picked_for_it(home) -> None:
    """Connecting is the provider pick; the Models field narrows both files
    to the models picked for ZCode (magpie ListsModels)."""
    from openprogram.models.gateway.agents import engine
    from openprogram.models.gateway.agents.model_rows import LISTED_KEY
    row = engine.status("zcode")
    assert [f["key"] for f in row["fields"]] == ["provider", LISTED_KEY]
    assert row["fields"][0]["options"] == [{"value": "openprogram", "label": "OpenProgram"}]
    config, rules = _files(home)
    engine.connect("zcode", {"provider": "openprogram", LISTED_KEY: "deepseek/flash"})
    assert list(_json(config)["provider"]["openprogram"]["models"]) == ["deepseek/flash"]
    assert _rule(_json(rules))["config"]["personalModelIds"] == ["deepseek/flash"]
    assert list(_model_rules(_json(rules))) == ["deepseek/flash"]
    # none picked: every enabled model
    engine.connect("zcode", {"provider": "openprogram"})
    assert list(_json(config)["provider"]["openprogram"]["models"]) == ["deepseek/pro", "deepseek/flash"]
    engine.disconnect("zcode")
    assert not config.exists() or "openprogram" not in _json(config).get("provider", {})


def test_zcode_keeps_a_reply_limit_typed_in_zcode(home, rows) -> None:
    """A limit.output typed into config.json and a maxOutputTokens typed into a
    model's rule stay through syncs and catalog changes; a model new to the
    files gets OpenProgram's (magpie outputsKept)."""
    from openprogram.models.gateway.agents import engine
    config, rules = _files(home)
    engine.connect("zcode", {"provider": "openprogram"})
    assert _json(config)["provider"]["openprogram"]["models"]["deepseek/pro"]["limit"]["output"] == 8000
    assert _model_rules(_json(rules))["deepseek/pro"]["config"]["optionSpecs"]["maxOutputTokens"] == {"max": 8000}

    doc = _json(config)
    doc["provider"]["openprogram"]["models"]["deepseek/pro"]["limit"]["output"] = 4000
    config.write_text(json.dumps(doc))
    doc = _json(rules)
    _model_rules(doc)["deepseek/pro"]["config"]["optionSpecs"]["maxOutputTokens"]["max"] = 5000
    rules.write_text(json.dumps(doc))
    new = {**ROWS[1], "id": "deepseek/lite", "name": "Lite", "max_tokens": 6000}
    rows([{**ROWS[0], "max_tokens": 9000}, ROWS[1], new])
    for _ in range(2):
        engine.sync("zcode")
        models = _json(config)["provider"]["openprogram"]["models"]
        assert models["deepseek/pro"]["limit"]["output"] == 4000
        assert models["deepseek/lite"]["limit"]["output"] == 6000
        assert "output" not in models["deepseek/flash"]["limit"]
        ruled = _model_rules(_json(rules))
        assert ruled["deepseek/pro"]["config"]["optionSpecs"]["maxOutputTokens"] == {"max": 5000}
        assert ruled["deepseek/lite"]["config"]["optionSpecs"]["maxOutputTokens"] == {"max": 6000}

    # a value OpenProgram wanted before is OpenProgram's: it follows the catalog
    doc = _json(config)
    doc["provider"]["openprogram"]["models"]["deepseek/pro"]["limit"]["output"] = 8000
    config.write_text(json.dumps(doc))
    engine.sync("zcode")
    assert _json(config)["provider"]["openprogram"]["models"]["deepseek/pro"]["limit"]["output"] == 9000


def test_zcode_output_kept_within_the_window(home, rows) -> None:
    """A vendor output past the window is held to it, and past 128000 capped."""
    from openprogram.models.gateway.agents import engine
    config, _ = _files(home)
    rows([{**ROWS[0], "context_window": 6000, "max_tokens": 8000},
          {**ROWS[1], "context_window": 204800, "max_tokens": 500000},
          {**ROWS[1], "id": "x/unknown", "context_window": None}])
    engine.connect("zcode", {"provider": "openprogram"})
    models = _json(config)["provider"]["openprogram"]["models"]
    assert models["deepseek/pro"]["limit"] == {"context": 6000, "output": 6000}
    assert models["deepseek/flash"]["limit"] == {"context": 204800, "output": 128000}
    assert models["x/unknown"]["limit"] == {"context": 200000}


def test_zcode_keeps_an_address_on_another_machine(home, rows) -> None:
    """A provider pointed at an OpenProgram on a NAS keeps that address and key
    through a sync, in both files, carried from whichever file ZCode changed;
    one on loopback follows the gateway; connecting points it here."""
    from openprogram.models.gateway.agents import engine
    config, rules = _files(home)
    engine.connect("zcode", {"provider": "openprogram"})
    key = _key()

    def addr():
        options = _json(config)["provider"]["openprogram"]["options"]
        rule = _rule(_json(rules))["config"]
        return options["baseURL"], options["apiKey"], rule["api"]["baseUrl"], rule["access"]["apiKey"]

    def point(base, new_key, files=(config, rules)):
        for path in files:
            doc = _json(path)
            if path == config:
                doc["provider"]["openprogram"]["options"] = {"baseURL": base, "apiKey": new_key}
            else:
                cfg = _rule(doc)["config"]
                cfg["api"]["baseUrl"], cfg["access"]["apiKey"] = base, new_key
            path.write_text(json.dumps(doc))

    nas = "http://192.168.1.20:18100/gateway/anthropic"
    point(nas, "nas-key")
    rows([*ROWS, {**ROWS[1], "id": "deepseek/lite", "name": "Lite"}])
    engine.sync("zcode")
    assert addr() == (nas, "nas-key", nas, "nas-key")
    assert "deepseek/lite" in _rule(_json(rules))["config"]["personalModelIds"]

    point("http://localhost:4000/gateway/anthropic", "old")
    engine.sync("zcode")
    assert addr() == (BASE, key, BASE, key)

    point("https://nas.example:8443/gateway/anthropic", "nas-key")
    engine.connect("zcode", {"provider": "openprogram"})
    assert addr() == (BASE, key, BASE, key)

    # ZCode's own settings change one file only: a sync carries it to the other
    other = "http://10.0.0.8:18100/gateway/anthropic"
    for path in (rules, config):
        engine.connect("zcode", {"provider": "openprogram"})
        point(other, "nas-key", (path,))
        engine.sync("zcode")
        assert addr() == (other, "nas-key", other, "nas-key"), path.name


def test_zcode_told_of_video_input(home, rows) -> None:
    """A model whose catalog entry takes video says so in both files while
    the format is Messages or Chat Completions, not on Responses."""
    from openprogram.models.gateway.agents import engine
    config, rules = _files(home)
    rows([{**ROWS[1], "id": "media/gemini", "input": ["text", "image", "video", "audio", "pdf"]},
          {**ROWS[1], "id": "media/plain", "input": ["text", "image"]}])
    engine.connect("zcode", {"provider": "openprogram"})
    for api in ("anthropic-messages", "openai-chat-completions", "openai-responses"):
        if api != "anthropic-messages":
            doc = _json(rules)
            _rule(doc)["config"]["api"]["type"] = api
            rules.write_text(json.dumps(doc))
            later = time.time() + 60
            os.utime(rules, (later, later))
            engine.sync("zcode")
        assert _rule(_json(rules))["config"]["api"]["type"] == api
        video = api != "openai-responses"
        models = _json(config)["provider"]["openprogram"]["models"]
        assert models["media/gemini"]["modalities"]["input"] == ["text", "image"] + (["video"] if video else [])
        assert models["media/plain"]["modalities"]["input"] == ["text", "image"]
        ruled = _model_rules(_json(rules))
        assert ruled["media/gemini"]["config"]["properties"]["inputFormat"] == (
            {"supportsImage": True, "supportsVideo": True} if video else {"supportsImage": True})
        assert ruled["media/plain"]["config"]["properties"]["inputFormat"] == {"supportsImage": True}


def test_zcode_carries_a_default_variant_over(home) -> None:
    """A default kept as defaultVariant by an older writer is carried to defaultLevel."""
    from openprogram.models.gateway.agents import engine
    config, _ = _files(home)
    config.write_text(json.dumps({"provider": {"openprogram": {"models": {
        "deepseek/pro": {"reasoning": {"defaultVariant": "low"}}}}}}))
    engine.connect("zcode", {"provider": "openprogram"})
    assert _json(config)["provider"]["openprogram"]["models"]["deepseek/pro"]["reasoning"]["defaultLevel"] == "low"


def test_zcode_removed_in_zcode_comes_back_only_on_connect(home) -> None:
    """A rule taken out in ZCode isn't put back by a sync; connecting again does."""
    from openprogram.models.gateway.agents import engine
    _, rules = _files(home)
    engine.connect("zcode", {"provider": "openprogram"})
    doc = _json(rules)
    doc["config"]["providerConfigRules"]["providerRules"] = []
    rules.write_text(json.dumps(doc))
    engine.sync("zcode")
    assert _json(rules)["config"]["providerConfigRules"]["providerRules"] == []
    engine.connect("zcode", {"provider": "openprogram"})
    assert _rule(_json(rules))["providerName"] == "OpenProgram"


def test_zcode_on_windows_uses_the_home_zcode_reads(home, tmp_path, monkeypatch) -> None:
    """On Windows ZCode reads HOME before the profile folder: its data is
    under HOME when that is set and rooted, the profile folder otherwise;
    a folder that isn't the profile is ZCode's as given."""
    from pathlib import Path

    from openprogram.models.gateway.agents import engine, zcode
    profile = home
    set_home = tmp_path / "msys"
    (set_home / ".zcode" / "v2").mkdir(parents=True)
    monkeypatch.setattr(zcode, "_platform", lambda: "win32")
    monkeypatch.setenv("HOME", str(set_home))
    monkeypatch.setenv("USERPROFILE", str(profile))
    assert zcode.home() == set_home / ".zcode"
    engine.connect("zcode", {"provider": "openprogram"})
    assert "openprogram" in _json(set_home / ".zcode" / "v2" / "config.json")["provider"]
    assert not (profile / ".zcode" / "v2" / "config.json").exists()

    # the data folder moved in ZCode's settings is read from HOME's setting.json
    moved = tmp_path / "moved"
    (set_home / ".zcode" / "v2" / "setting.json").write_text(json.dumps({"dataBaseDir": str(moved)}))
    assert zcode.home() == moved / ".zcode"
    (set_home / ".zcode" / "v2" / "setting.json").unlink()

    for value in ("", "  ", "relative"):
        monkeypatch.setenv("HOME", value)
        assert zcode.home() == profile / ".zcode", value
    monkeypatch.setenv("HOME", str(set_home))
    other = tmp_path / "distro"
    assert zcode.home_on("win32", other) == other
    assert zcode.home_on("darwin", Path(str(profile))) == profile
