"""LiveAgent after yetone/magpie ``liveagent.go`` (MIT License, Copyright (c)
yetone): a change refused while LiveAgent runs (a sync still written), the
compact model set with the default while it is K-brain's own, the models
picked for it, and K-brain's demo provider back when a disconnect would
leave none."""
from __future__ import annotations

import pytest

from .test_pi_agents import _json, _write, home  # noqa: F401 - fixture


@pytest.fixture
def quiet(home, monkeypatch):
    from openprogram.models.gateway import agents
    from openprogram.models.gateway.agents import liveagent
    monkeypatch.setattr(liveagent, "pids", lambda: "")
    monkeypatch.setattr(agents, "all_agents", lambda: [liveagent.agent()])
    return home


def _running(monkeypatch, on: bool) -> None:
    from openprogram.models.gateway.agents import running
    monkeypatch.setattr(running, "any_running", lambda *patterns: on)
    monkeypatch.setattr(running, "win_pids", lambda *exes: [7] if on else [], raising=False)


def test_refused_while_it_runs_but_synced(quiet, monkeypatch) -> None:
    from openprogram.models.gateway.agents import engine
    path = quiet / ".liveagent" / "config.json"
    _write(path, {"providers": {"mine": {"name": "Mine", "type": "codex", "baseUrl": "http://x",
                                         "api": "openai-completions", "apiKey": "k", "models": [{"id": "a"}]}}})
    engine.connect("liveagent", {})
    _running(monkeypatch, True)
    before = path.read_text()
    with pytest.raises(engine.AgentConfigError, match="quit LiveAgent"):
        engine.disconnect("liveagent")
    assert path.read_text() == before and engine.status("liveagent")["config"]["applied"]
    # a connect again while on (a moved gateway, a new key) and a sync are written
    engine.connect("liveagent", {})
    engine.sync("liveagent")
    _running(monkeypatch, False)
    engine.disconnect("liveagent")
    assert sorted(_json(path)["providers"]) == ["mine"]


def test_compact_model_set_while_k_brains_own(quiet) -> None:
    from openprogram.models.gateway.agents import engine
    path = quiet / ".liveagent" / "config.json"
    _write(path, {"defaultModel": "model1", "defaultProvider": "demo", "compactModel": "model1",
                  "compactProvider": "demo", "taskModel": "",
                  "providers": {"demo": {"name": "demo", "baseUrl": "", "models": [{"id": "model1"}]}}})
    engine.connect("liveagent", {})
    data = _json(path)
    # the first of OpenProgram's models (magpie: the first of the order)
    assert (data["compactModel"], data["compactProvider"]) == ("deepseek/deepseek-chat", "openprogram")
    assert (data["defaultModel"], data["defaultProvider"]) == ("deepseek/deepseek-chat", "openprogram")
    assert data["taskModel"] == ""
    engine.disconnect("liveagent")
    data = _json(path)
    assert (data["compactModel"], data["compactProvider"]) == ("model1", "demo")
    # no compactModel in the file: none is added
    _write(path, {"providers": {"demo": {"name": "demo", "baseUrl": "", "models": [{"id": "model1"}]}}})
    engine.connect("liveagent", {})
    assert "compactModel" not in _json(path)


def test_lists_the_models_picked_for_it(quiet) -> None:
    from openprogram.models.gateway.agents import engine, find
    path = quiet / ".liveagent" / "config.json"
    _write(path, {"providers": {"demo": {"name": "demo", "baseUrl": "", "models": [{"id": "model1"}]}}})
    engine.connect("liveagent", {"listed_models": "deepseek/deepseek-chat"})
    data = _json(path)
    assert set(data["providers"]) == {"demo", "openprogram"}
    assert [m["id"] for m in data["providers"]["openprogram"]["models"]] == ["deepseek/deepseek-chat"]
    assert find("liveagent").field("listed_models").multi


def test_disconnect_leaving_no_provider_puts_the_demo_back(quiet) -> None:
    from openprogram.models.gateway.agents import engine, liveagent
    path = quiet / ".liveagent" / "config.json"
    _write(path, {"theme": "dark", "providers": {"demo": {"name": "demo", "baseUrl": "",
                                                          "models": [{"id": "model1"}]}},
                  "defaultModel": "model1", "defaultProvider": "demo"})
    engine.connect("liveagent", {"model": "deepseek/deepseek-chat"})
    data = _json(path)
    del data["providers"]["demo"]  # deleted in LiveAgent
    _write(path, data)
    engine.disconnect("liveagent")
    data = _json(path)
    assert data["providers"] == {"demo": liveagent.DEMO_PROVIDER} and data["theme"] == "dark"
    assert (data["defaultModel"], data["defaultProvider"]) == ("model1", "demo")


def test_file_openprogram_made_goes_whole(quiet) -> None:
    from openprogram.models.gateway.agents import engine
    path = quiet / ".liveagent" / "config.json"
    path.parent.mkdir(parents=True)
    engine.connect("liveagent", {"model": "deepseek/deepseek-chat"})
    assert path.exists()
    engine.disconnect("liveagent")
    assert not path.exists()
