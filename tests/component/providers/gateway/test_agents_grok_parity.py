"""Grok Build, Kigi and Grok App level with magpie: Responses variants, the
"Compact at" percent, the agents' own models and routes in the picker, the
App's model picked in its composer, and the one-time route release. After
yetone/magpie's ``grok.go``, ``grok_compact_pct_test.go``, ``kigi.go`` and
``grokapp.go`` (MIT License, Copyright (c) yetone)."""
from __future__ import annotations

import json
import tomllib
from pathlib import Path

import pytest

from openprogram.models.gateway import edit

MODELS = [
    {"id": "deepseek/pro", "name": "Pro", "provider": "deepseek", "context_window": 1000000,
     "thinking_levels": ["low", "high"], "api": "openai-completions"},
    {"id": "deepseek/flash", "name": "Flash", "provider": "deepseek", "context_window": 200000},
    {"id": "codex/gpt-6", "name": "GPT-6", "provider": "codex", "api": "openai-codex-responses"},
    {"id": "azure/gpt-6", "name": "GPT-6 Azure", "provider": "azure", "api": "azure-openai-responses"},
]

GROK_USER = ('[model.my-own]\nmodel = "x"\nname = "Mine"\nbase_url = "https://x/v1"\n\n'
             '[models]\ndefault = "grok-4.6"\n')


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    for name in ("GROK_HOME", "KIGI_SHARE_DIR", "GROK_APP_HOME", "XDG_DATA_HOME", "APPDATA"):
        monkeypatch.delenv(name, raising=False)
    from openprogram.models.gateway import address, conversion
    from openprogram.models.gateway import agents
    from openprogram.models.gateway.agents import grok, grok_app, kigi
    from openprogram.models.providers.catalog import subscription_catalog
    from openprogram.state import settings
    monkeypatch.setattr(address, "worker_base_url", lambda stable=False: "http://127.0.0.1:18100")
    monkeypatch.setattr(conversion, "enabled_model_refs", lambda: [dict(m) for m in MODELS])
    monkeypatch.setattr(agents, "all_agents", lambda: [grok.agent(), kigi.agent(), grok_app.agent()])
    monkeypatch.setattr(settings, "setting_value", lambda key: 80 if key == "context.auto_compact_percent" else None)
    monkeypatch.setattr(subscription_catalog, "load_catalog",
                        lambda provider: ([{"id": "grok-5"}, {"id": "grok-4.6"}], 1.0)
                        if provider == "xai-subscription" else ([], None))
    return tmp_path


def _toml(path: Path) -> dict:
    return tomllib.loads(path.read_text())


def _pick(agent_id: str, value: str) -> bool:
    from openprogram.models.gateway.agents import find
    return find(agent_id).pick_own(value)


def test_every_responses_api_is_asked_on_responses(home) -> None:
    from openprogram.models.gateway.agents import engine
    engine.connect("grok", {"model": "deepseek/pro"})
    tables = _toml(home / ".grok" / "config.toml")["model"]
    assert tables["openprogram/codex/gpt-6"]["api_backend"] == "responses"
    assert tables["openprogram/azure/gpt-6"]["api_backend"] == "responses"
    assert tables["openprogram/deepseek/pro"]["api_backend"] == "chat_completions"
    # a window set by hand stays through every later sync, not only the first
    path = home / ".grok" / "config.toml"
    path.write_text(path.read_text().replace("context_window = 200000", "context_window = 150000"))
    engine.sync("grok")
    engine.sync("grok")
    assert _toml(path)["model"]["openprogram/deepseek/flash"]["context_window"] == 150000


def test_grok_compact_at_percent(home) -> None:
    from openprogram.models.gateway.agents import engine, find, grok
    from openprogram.models.gateway.kept_picks import kept
    assert grok.compact_percent_at(300000, 1000000, 65) == 19 and grok.compact_percent_at(300000, 1000000, 0) == 30
    field = find("grok").field("compact_pct")
    assert field is not None and field.kept and "65" in [v for v, _ in field.options()]
    assert find("kigi").field("compact_pct") is None  # Kigi has no knob of its own for it
    path = home / ".grok" / "config.toml"

    engine.connect("grok", {"model": "deepseek/pro"})
    tables = _toml(path)["model"]
    # none picked: where OpenProgram compacts
    assert tables["openprogram/deepseek/pro"]["auto_compact_threshold_percent"] == 80
    engine.connect("grok", {"model": "deepseek/pro", "compact_pct": "65"})
    tables = _toml(path)["model"]
    assert tables["openprogram/deepseek/pro"]["auto_compact_threshold_percent"] == 65
    assert tables["openprogram/deepseek/flash"]["auto_compact_threshold_percent"] == 65
    # the user's own percent in a table stays theirs
    path.write_text(path.read_text().replace("auto_compact_threshold_percent = 65", "auto_compact_threshold_percent = 60", 1))
    engine.connect("grok", {"model": "deepseek/pro", "compact_pct": "75"})
    tables = _toml(path)["model"]
    assert tables["openprogram/deepseek/pro"]["auto_compact_threshold_percent"] == 60
    assert tables["openprogram/deepseek/flash"]["auto_compact_threshold_percent"] == 75
    assert engine.sync("grok") is False and not engine.status("grok")["config"]["drift"]
    # the user's own setting outlives disconnecting
    engine.disconnect("grok")
    assert kept("grok") == {"compact_pct": "75"} and engine.status("grok")["values"]["compact_pct"] == "75"


def test_grok_offers_its_own_models(home) -> None:
    from openprogram.models.gateway.agents import find
    grok_home = home / ".grok"
    grok_home.mkdir()
    (grok_home / "config.toml").write_text(GROK_USER)
    (grok_home / "models_cache.json").write_text(json.dumps({"models": {
        "grok-4.6": {"info": {"name": "Grok 4.6"}}, "grok-old": {"info": {"hidden": True}},
        "grok-code": {"info": {"name": "Grok Code"}}}}))
    field = find("grok").field("model")
    assert field.with_catalog
    # each labelled with who Grok asks for it (magpie Option.Direct): xAI, or a table's host
    assert field.options() == [("grok-4.6", "Grok 4.6 · xAI"), ("grok-code", "Grok Code · xAI"),
                               ("grok-5", "grok-5 · xAI"), ("my-own", "Mine · x")]
    # Kigi: its own list, never the xAI subscription's; its default first
    kigi_home = home / ".kigi"
    kigi_home.mkdir()
    (kigi_home / "config.toml").write_text('[models]\ndefault = "kimi-k3"\n')
    (kigi_home / "models_cache.json").write_text(json.dumps({"models": {"glm-6": {"info": {"name": "GLM 6"}}}}))
    assert find("kigi").field("model").options() == [("kimi-k3", "kimi-k3 · Kigi"), ("glm-6", "GLM 6 · Kigi")]


def test_picking_grok_own_model_steps_out(home) -> None:
    from openprogram.models.gateway import stash
    from openprogram.models.gateway.agents import engine, find
    path = home / ".grok" / "config.toml"
    path.parent.mkdir()
    path.write_text(GROK_USER)
    engine.connect("grok", {"model": "deepseek/pro"})
    assert not _pick("grok", "deepseek/pro")  # one of OpenProgram's is wired, not picked as Grok's own
    assert _pick("grok", "my-own")
    doc = _toml(path)
    assert stash.entry("grok") is None and "openprogram" not in path.read_text()
    assert doc["models"]["default"] == "my-own" and doc["features"]["campaigns"] is False
    assert doc["model"]["my-own"]["base_url"] == "https://x/v1"
    # with nothing there yet, the file is made
    assert _pick("kigi", "glm-6") is False  # not one Kigi offers
    (home / ".kigi").mkdir()
    (home / ".kigi" / "models_cache.json").write_text(json.dumps({"models": {"glm-6": {"info": {}}}}))
    assert _pick("kigi", "glm-6")
    assert _toml(home / ".kigi" / "config.toml")["models"]["default"] == "glm-6"
    # magpie's notice follows a disconnect too
    assert find("grok").notice_off is not None and find("kigi").notice_off is not None


GROK_APP_USER = ('[models]\ndefault = "deepseek"\n\n'
                 '[model.deepseek]\nmodel = "deepseek-chat"\nbase_url = "https://api.deepseek.com/v1"\nname = "DeepSeek"\n')


def _app(home, monkeypatch, text: str = GROK_APP_USER) -> Path:
    monkeypatch.setenv("GROK_APP_HOME", str(home / "app"))
    path = home / "app" / "agent-home" / "config.toml"
    path.parent.mkdir(parents=True)
    path.write_text(text)
    return path


def test_grok_app_keeps_the_model_picked_in_the_app(home, monkeypatch) -> None:
    from openprogram.models.gateway.agents import engine
    path = _app(home, monkeypatch)
    engine.connect("grok_app", {"model": "deepseek/pro"})
    assert _toml(path)["model"]["openprogram"]["context_window"] == 1000000
    # the App's composer picks Flash: the channel takes its window and efforts
    path.write_text(edit.edit("toml", path.read_text(), sets={
        "model.openprogram.model": "deepseek/flash", "model.openprogram.context_window": 200000,
        "model.openprogram.app_efforts": "[]", "model.openprogram.supports_reasoning_effort": False}))
    assert not engine.status("grok_app")["config"]["drift"]
    engine.sync("grok_app")
    channel = _toml(path)["model"]["openprogram"]
    assert channel["model"] == "deepseek/flash" and channel["context_window"] == 200000
    assert channel["supports_reasoning_effort"] is False
    # a rewire on the same pick leaves it; a new pick here wins
    engine.connect("grok_app", {"model": "deepseek/pro"})
    assert _toml(path)["model"]["openprogram"]["model"] == "deepseek/flash"
    engine.connect("grok_app", {"model": "deepseek/flash"})
    engine.connect("grok_app", {"model": "deepseek/pro"})
    channel = _toml(path)["model"]["openprogram"]
    assert channel["model"] == "deepseek/pro" and channel["context_window"] == 1000000
    engine.disconnect("grok_app")
    assert _toml(path) == tomllib.loads(GROK_APP_USER)


def test_grok_app_releases_a_route_left_on_it_once(home, monkeypatch) -> None:
    from openprogram.models.gateway.agents import engine
    path = _app(home, monkeypatch, GROK_APP_USER.replace('default = "deepseek"', 'default = "openprogram"'))
    engine.connect("grok_app", {"model": "deepseek/pro"})
    # no route of the App's to go back to: the route is cleared, the App on its own again
    assert "default" not in (_toml(path).get("models") or {})
    # a Use pressed after that stays
    path.write_text(edit.edit("toml", path.read_text(), sets={"models.default": "openprogram"}))
    engine.sync("grok_app")
    engine.connect("grok_app", {"model": "deepseek/flash"})
    assert _toml(path)["models"]["default"] == "openprogram"


def test_grok_app_offers_its_own_routes(home, monkeypatch) -> None:
    from openprogram.models.gateway import stash
    from openprogram.models.gateway.agents import engine, find
    path = _app(home, monkeypatch, GROK_APP_USER + '\n[model.empty]\nname = "No URL"\n')
    field = find("grok_app").field("model")
    assert field.with_catalog
    assert field.options() == [("grok", "Grok (official) · xAI"), ("deepseek", "DeepSeek · api.deepseek.com")]
    engine.connect("grok_app", {"model": "deepseek/pro"})
    assert [v for v, _ in field.options()] == ["grok", "deepseek"]  # OpenProgram's channel is no route of the App's
    assert _pick("grok_app", "grok")
    doc = _toml(path)
    assert stash.entry("grok_app") is None and "openprogram" not in doc["model"]
    assert doc["models"]["default"] == "grok"
    # a channel of OpenProgram's left behind goes with a route picked
    path.write_text(path.read_text() + '\n[model.openprogram]\nmodel = "deepseek/pro"\nbase_url = "http://x"\n')
    assert _pick("grok_app", "deepseek")
    doc = _toml(path)
    assert "openprogram" not in doc["model"] and doc["models"]["default"] == "deepseek"
