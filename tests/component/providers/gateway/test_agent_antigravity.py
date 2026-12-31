"""Antigravity on the gateway, after yetone/magpie's ``antigravity_test.go``."""
from __future__ import annotations

import json
import types
from pathlib import Path

import pytest

from openprogram.models.gateway import edit

MODELS = [
    {"id": "deepseek/deepseek-chat", "name": "DeepSeek Chat", "provider": "deepseek", "context_window": 128000,
     "max_tokens": 8192, "vision": False, "reasoning": True, "thinking_levels": ["low", "medium", "high"],
     "default_thinking_level": "high"},
    {"id": "openrouter/x", "name": "X", "provider": "openrouter", "context_window": None, "max_tokens": None,
     "vision": True, "reasoning": False, "thinking_levels": [], "default_thinking_level": None},
]
REF = "deepseek/deepseek-chat"


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("PATH", str(tmp_path / "nobin"))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.delenv("APPDATA", raising=False)
    monkeypatch.delenv("AGY_LLM_GATEWAY_URL", raising=False)
    from openprogram.models.gateway import address, conversion
    monkeypatch.setattr(address, "worker_base_url", lambda stable=False: "http://127.0.0.1:18100")
    monkeypatch.setattr(conversion, "enabled_model_refs", lambda: [dict(m) for m in MODELS])
    return tmp_path


def use(monkeypatch, *built):
    """Make ``built`` the registry the engine finds agents in."""
    from openprogram.models.gateway import agents
    monkeypatch.setattr(agents, "all_agents", lambda: list(built))
    return built[0]


def jsonc(path: Path):
    return edit.load("jsonc", path.read_text())


# Antigravity

def test_antigravity_both_files_and_back(home, monkeypatch) -> None:
    from openprogram.models.gateway.agents import antigravity, engine
    from openprogram.models.gateway.keys import token_for
    legacy = home / ".antigravity" / "settings.json"
    legacy.parent.mkdir()
    legacy.write_text(json.dumps({"gateway": {"enabled": True, "url": "https://corp", "apiKey": "mine"},
                                  "models": {"defaultModelId": "gemini-3", "list": [{"modelId": "gemini-3"}]},
                                  "other": 1}))
    monkeypatch.setattr(antigravity, "app_version", lambda: "")
    agent = use(monkeypatch, antigravity.agent())
    assert not agent.installed()
    (home / ".gemini" / "antigravity").mkdir(parents=True)
    (home / ".gemini" / "antigravity" / "agyhub_summaries_proto.pb").write_text("")
    assert agent.installed()

    engine.connect("antigravity", {"model": REF})
    config = home / ".gemini" / "config" / "config.json"
    for path in (config, legacy):
        doc = json.loads(path.read_text())
        assert doc["gateway"] == {"enabled": True, "url": "http://127.0.0.1:18100/gateway/openai",
                                  "apiKey": token_for("antigravity"), "wireProtocol": "openai"}
        # the catalog lists DeepSeek once a level; the app starts on medium
        assert doc["models"]["defaultModelId"] == REF + ":medium" and "list" not in doc["models"]
        assert doc["models"]["listSource"] == "http://127.0.0.1:18100/gateway/openai/v1/models?format=antigravity"
    assert antigravity.start_model() == REF + ":medium"
    # a level the user picked stays while the catalog lists it
    assert antigravity.start_on(REF, REF + ":high") == REF + ":high"
    assert antigravity.start_on(REF, REF + ":max") == REF + ":medium"
    assert antigravity.start_on("openrouter/x", REF + ":high") == "openrouter/x"
    assert "restart Antigravity" in engine.status("antigravity")["notice"]
    assert not engine.status("antigravity")["config"]["drift"]

    monkeypatch.setenv("AGY_LLM_GATEWAY_URL", "https://elsewhere")
    assert "AGY_LLM_GATEWAY_URL" in engine.status("antigravity")["config"]["error"]
    monkeypatch.delenv("AGY_LLM_GATEWAY_URL")

    engine.disconnect("antigravity")
    assert json.loads(legacy.read_text()) == {"gateway": {"enabled": True, "url": "https://corp", "apiKey": "mine"},
                                              "models": {"defaultModelId": "gemini-3",
                                                         "list": [{"modelId": "gemini-3"}]}, "other": 1}
    assert not config.exists()


def _antigravity(home, monkeypatch):
    from openprogram.models.gateway.agents import antigravity
    monkeypatch.setattr(antigravity, "app_version", lambda: "")
    (home / ".gemini" / "antigravity").mkdir(parents=True)
    (home / ".gemini" / "antigravity" / "agyhub_summaries_proto.pb").write_text("")
    config = home / ".gemini" / "config" / "config.json"
    config.parent.mkdir(parents=True)
    return use(monkeypatch, antigravity.agent()), config


def test_antigravity_block_and_pick_put_back(home, monkeypatch) -> None:
    """The gateway block is OpenProgram's whole; the model picked in the app
    goes back on disconnect while the gateway still carries OpenProgram's
    key, and stays when the user moved the gateway off it."""
    from openprogram.models.gateway.agents import engine
    _, config = _antigravity(home, monkeypatch)
    before = {"gateway": {"enabled": False, "url": "https://corp"}, "models": {"defaultModelId": "gemini-3"}}
    config.write_text(json.dumps(before))
    engine.connect("antigravity", {"model": REF})
    doc = json.loads(config.read_text())
    doc["gateway"]["timeout"] = 30
    doc["models"]["defaultModelId"] = "openrouter/x"
    config.write_text(json.dumps(doc))
    engine.sync("antigravity")
    doc = json.loads(config.read_text())
    assert doc["gateway"]["timeout"] == 30 and doc["models"]["defaultModelId"] == "openrouter/x"
    engine.disconnect("antigravity")
    assert json.loads(config.read_text()) == before

    engine.connect("antigravity", {"model": REF})
    doc = json.loads(config.read_text())
    doc["gateway"]["apiKey"] = "theirs"
    doc["models"]["defaultModelId"] = "gemini-x"
    config.write_text(json.dumps(doc))
    engine.disconnect("antigravity")
    assert json.loads(config.read_text())["models"]["defaultModelId"] == "gemini-x"


def test_antigravity_effort_starts_the_model_at_it(home, monkeypatch) -> None:
    from openprogram.models.gateway.agents import antigravity, engine
    agent, config = _antigravity(home, monkeypatch)
    effort = next(field for field in agent.fields if field.key == "effort")
    assert effort.options() == []  # offered only while on OpenProgram
    engine.connect("antigravity", {"model": REF})
    assert effort.options() == [("low", "low"), ("medium", "medium"), ("high", "high")]
    engine.connect("antigravity", {"model": REF, "effort": "high"})
    assert antigravity.start_model() == REF + ":high"
    engine.disconnect("antigravity")


def test_antigravity_catalog(home, monkeypatch) -> None:
    from openprogram.models.gateway import model_information
    listed = model_information.antigravity_list()["list"]
    # a model with two or more levels is listed once a level, as the app's picker gathers them
    assert listed[0] == {"modelId": REF + ":low", "displayName": "DeepSeek Chat (Low)", "maxTokens": 128000,
                         "maxOutputTokens": 8192, "supportsThinking": True}
    assert [e["modelId"] for e in listed] == [REF + ":low", REF + ":medium", REF + ":high", "openrouter/x"]
    assert listed[3] == {"modelId": "openrouter/x", "displayName": "X", "supportsImages": True}
    from openprogram.models.gateway import conversion
    many = [{"id": f"p/m{i}", "name": f"M{i}"} for i in range(40)]
    monkeypatch.setattr(conversion, "enabled_model_refs", lambda: many)
    fitted = model_information.antigravity_list(start="p/m39")["list"]
    assert len(fitted) == 32 and fitted[-1]["modelId"] == "p/m39"


def test_antigravity_levels() -> None:
    from openprogram.models.gateway.model_information import antigravity_levels
    assert antigravity_levels(["high", "low"]) == ["low", "high"]
    assert antigravity_levels(["none", "minimal", "low", "medium", "high", "xhigh", "max"]) == [
        "low", "medium", "high", "xhigh", "max"]
    assert antigravity_levels(["minimal", "high"]) == [] and antigravity_levels(["high"]) == []


def test_antigravity_model_starts_on_a_level(home, monkeypatch) -> None:
    from openprogram.models.gateway import conversion, model_information
    rows = [{"id": "ds/three", "thinking_levels": ["low", "medium", "high"]},
            {"id": "ds/two", "thinking_levels": ["low", "high"]}, {"id": "ds/plain"}]
    monkeypatch.setattr(conversion, "enabled_model_refs", lambda: rows)
    assert model_information.antigravity_model("ds/three") == "ds/three:medium"
    assert model_information.antigravity_model("ds/two") == "ds/two:low"
    assert model_information.antigravity_model("ds/plain") == "ds/plain"
    assert model_information.antigravity_model("ds/gone") == "ds/gone"


@pytest.mark.parametrize("n", [25, 40])
def test_antigravity_catalog_fits_the_app(home, monkeypatch, n) -> None:
    from openprogram.models.gateway import conversion, model_information
    rows = [{"id": f"ds/m{i:02d}", "thinking_levels": ["low", "medium", "high"]} for i in range(n)]
    monkeypatch.setattr(conversion, "enabled_model_refs", lambda: rows)
    listed = [e["modelId"] for e in model_information.antigravity_list(start="none/x")["list"]]
    assert len(listed) <= model_information.ANTIGRAVITY_MENU_MAX
    bases: list[str] = []
    for model_id in listed:
        base = model_id.split(":")[0]
        if not bases or bases[-1] != base:
            bases.append(base)
    assert bases == [r["id"] for r in rows[:model_information.ANTIGRAVITY_MENU_MAX]]
    if n < model_information.ANTIGRAVITY_MENU_MAX:
        assert len(listed) >= model_information.ANTIGRAVITY_MENU_MAX - 1
    for base in bases:
        start = model_information.antigravity_model(base)
        assert start in [e["modelId"] for e in model_information.antigravity_list(start=base)["list"]]


@pytest.mark.parametrize("n,at", [(20, 15), (40, 36)])
def test_antigravity_start_model_keeps_its_levels(home, monkeypatch, n, at) -> None:
    from openprogram.models.gateway import conversion, model_information
    neon = ["low", "medium", "high", "xhigh"]
    rows = [{"id": "cpa/gemini-4-neon" if i == at else f"cpa/m{i:02d}",
             "thinking_levels": neon if i == at else ["low", "medium", "high"]} for i in range(n)]
    monkeypatch.setattr(conversion, "enabled_model_refs", lambda: rows)
    got = [e["modelId"] for e in model_information.antigravity_list(start="cpa/gemini-4-neon")["list"]]
    assert len(got) <= model_information.ANTIGRAVITY_MENU_MAX
    assert all(f"cpa/gemini-4-neon:{level}" in got for level in neon)


# The Windows app, found by what its installer registered (magpie
# antigravity_windows_app_test.go; the registry itself is desktop_apps')

def test_antigravity_is_found_on_windows_by_its_registered_version(home, monkeypatch) -> None:
    from openprogram.models.gateway.agents import antigravity, desktop_apps
    assert antigravity.APP.guid == "121a0be4-63bd-531e-acf8-fc3924c7e984"
    assert antigravity.APP.win == "antigravity/Antigravity.exe"
    folder = home / "Programs" / "antigravity"
    folder.mkdir(parents=True)
    version = {"v": "1.11.3"}
    monkeypatch.setattr(desktop_apps, "sys", types.SimpleNamespace(platform="win32"))
    monkeypatch.setattr(desktop_apps, "windows_registered", lambda guid: (str(folder), version["v"])
                        if guid == antigravity.WINDOWS_GUID else ("", ""))
    # its program isn't in the folder registered: not it
    assert antigravity.app_version() == "" and not antigravity.detect()
    (folder / "Antigravity.exe").write_bytes(b"MZ")
    # one before 2.15, which takes no gateway, isn't it
    assert antigravity.app_version() == "1.11.3" and not antigravity.detect()
    version["v"] = "2.30.0"
    assert antigravity.app_version() == "2.30.0" and antigravity.detect()
