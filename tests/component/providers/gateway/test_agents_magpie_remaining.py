"""Grok Build's own account folded into its own models and each own model
labelled with its host, LiveAgent as a plain switch, Tuanjie Cowork's drift
as magpie's Check, and Bub's and oi's own model in the picker. After
yetone/magpie's ``grok.go``, ``grok_test.go``, ``grokapp.go``,
``liveagent.go``, ``tuanjiecowork.go``, ``bub.go`` and ``oi.go`` (MIT
License, Copyright (c) yetone)."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

GATEWAY = "http://127.0.0.1:18100/gateway"

MODELS = [
    {"id": "deepseek/pro", "name": "DeepSeek Pro", "provider": "deepseek", "context_window": 1048576},
    {"id": "xai-subscription/grok-4.3", "name": "Grok 4.3", "provider": "xai-subscription"},
    {"id": "openai/gpt-5.5", "name": "GPT", "provider": "openai", "api": "openai-responses", "vision": True},
]


@pytest.fixture
def home(tmp_path, monkeypatch):
    user = tmp_path / "home"
    user.mkdir()
    monkeypatch.setenv("HOME", str(user))
    monkeypatch.setenv("USERPROFILE", str(user))
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "state"))
    for name in ("GROK_HOME", "KIGI_SHARE_DIR", "GROK_APP_HOME", "XDG_DATA_HOME", "XDG_CONFIG_HOME", "APPDATA",
                 "BUB_HOME", "LIVEAGENT_HOME", "K_BRAIN_HOME"):
        monkeypatch.delenv(name, raising=False)
    from openprogram.models.gateway import address, agents, conversion
    from openprogram.models.gateway.agents import bub, grok, grok_app, kigi, liveagent, oi, tuanjie_cowork
    from openprogram.models.providers.catalog import subscription_catalog
    monkeypatch.setattr(address, "worker_base_url", lambda stable=False: "http://127.0.0.1:18100")
    monkeypatch.setattr(conversion, "enabled_model_refs", lambda: [dict(m) for m in MODELS])
    monkeypatch.setattr(subscription_catalog, "load_catalog", lambda provider: ([], None))
    monkeypatch.setattr(bub, "find_tool", lambda name: "")
    monkeypatch.setattr(liveagent, "pids", lambda: "")
    monkeypatch.setattr(agents, "all_agents", lambda: [
        grok.agent(), kigi.agent(), grok_app.agent(), liveagent.agent(), tuanjie_cowork.agent(), bub.agent(),
        oi.agent()])
    return user


def _signed_in(monkeypatch, email: str) -> None:
    """OpenProgram's xai-subscription sign-in is the account ``email``."""
    from openprogram.models.auth import selection

    def choose(provider, *args, **kwargs):
        if provider != "xai-subscription" or not email:
            raise RuntimeError("no credentials")
        return SimpleNamespace(identity={"email": email})
    monkeypatch.setattr(selection, "choose", choose)


def _grok_auth(home: Path, email: str) -> None:
    folder = home / ".grok"
    folder.mkdir(exist_ok=True)
    (folder / "auth.json").write_text(json.dumps({"auth.x.ai::client": {"key": "secret-token", "email": email}}))


# Grok Build

def test_grok_folds_its_own_account(home, monkeypatch) -> None:
    """magpie TestGrokFoldsItsOwnAccount: OpenProgram's rows for the account
    Grok Build is signed in to join its own list, after its own rows; the
    other providers' rows are left to the catalog."""
    from openprogram.models.gateway.agents import find, grok
    _grok_auth(home, "me@x.ai")
    (home / ".grok" / "models_cache.json").write_text(json.dumps({"models": {
        "grok-x": {"info": {"name": "Grok X"}}, "grok-h": {"info": {"hidden": True}}}}))
    _signed_in(monkeypatch, "me@x.ai")
    options = find("grok").field("model").options()
    assert options == [("grok-x", "Grok X · xAI"), ("xai-subscription/grok-4.3", "Grok 4.3 · me@x.ai · via OpenProgram")]
    # a pick of one of them goes through the gateway, not as Grok's own
    assert not find("grok").pick_own("xai-subscription/grok-4.3")
    # another account, or none signed in here: nothing folds
    _signed_in(monkeypatch, "other@x.ai")
    assert [v for v, _ in find("grok").field("model").options()] == ["grok-x"]
    _signed_in(monkeypatch, "")
    assert [v for v, _ in find("grok").field("model").options()] == ["grok-x"]
    # Grok signed out (no key in its auth.json): nothing folds
    _signed_in(monkeypatch, "me@x.ai")
    (home / ".grok" / "auth.json").write_text(json.dumps({"auth.x.ai::client": {"key": "", "email": "me@x.ai"}}))
    assert grok.signed_in(home / ".grok") == ""
    assert [v for v, _ in find("grok").field("model").options()] == ["grok-x"]
    # Kigi has no account of OpenProgram's to fold
    (home / ".kigi").mkdir()
    (home / ".kigi" / "auth.json").write_text(json.dumps({"a": {"key": "k", "email": "me@x.ai"}}))
    assert find("kigi").field("model").options() == []


def test_grok_signed_in_reads_the_first_sign_in_by_key(home) -> None:
    """magpie readGrokCredential: the entries in key order, the first holding a key."""
    from openprogram.models.gateway.agents import grok
    folder = home / ".grok"
    folder.mkdir()
    (folder / "auth.json").write_text(json.dumps({
        "b": {"key": "k2", "email": "second@x.ai"}, "a": {"key": "k1", "email": "first@x.ai"},
        "0": {"email": "none@x.ai"}}))
    assert grok.signed_in(folder) == "first@x.ai"
    (folder / "auth.json").write_text("not json")
    assert grok.signed_in(folder) == ""


def test_grok_labels_each_own_model_with_its_host(home) -> None:
    """magpie grokOwnOptions' Direct: xAI for Grok's sign-in and the default
    it has now, a table's base_url host (port kept) for the user's own."""
    from openprogram.models.gateway.agents import find, grok
    folder = home / ".grok"
    folder.mkdir()
    (folder / "config.toml").write_text(
        '[models]\ndefault = "grok-9"\n\n'
        '[model."local"]\nname = "Local"\nbase_url = "http://LocalHost:8080/v1"\n\n'
        '[model."bare"]\nmodel = "x"\n')
    assert find("grok").field("model").options() == [
        ("grok-9", "grok-9 · xAI"), ("local", "Local · localhost:8080"), ("bare", "bare · xAI")]
    assert grok.host_of(" https://API.example.com:443/v1?x#y ") == "api.example.com:443"
    assert grok.host_of("") == ""


# LiveAgent

def test_liveagent_is_a_switch(home) -> None:
    """magpie liveAgent: one provider field, OpenProgram its one option, the
    model picked in LiveAgent's own picker; the default is the first model."""
    from openprogram.models.gateway.agents import engine, find
    agent = find("liveagent")
    assert agent.switch and agent.field("model") is None
    assert agent.field("provider").options() == [
        ("openprogram", "OpenProgram", "every OpenProgram model in LiveAgent's model picker")]
    path = home / ".liveagent" / "config.json"
    path.parent.mkdir()
    path.write_text('{"providers": {"demo": {"name": "demo", "baseUrl": "", "models": [{"id": "model1"}]}},'
                    ' "defaultModel": "model1", "defaultProvider": "demo"}')
    engine.connect("liveagent", {})
    data = json.loads(path.read_text())
    assert (data["defaultModel"], data["defaultProvider"]) == ("deepseek/pro", "openprogram")
    assert engine.status("liveagent")["switch"]
    engine.disconnect("liveagent")
    assert json.loads(path.read_text())["defaultModel"] == "model1"


# Tuanjie Cowork

def _cowork(home: Path) -> Path:
    path = home / ".codely" / "settings.json"
    path.parent.mkdir()
    path.write_text("{}")
    return path


def _edit(path: Path, change) -> None:
    data = json.loads(path.read_text())
    change(data)
    path.write_text(json.dumps(data, indent=2))


def _cowork_said() -> tuple[list, str]:
    from openprogram.models.gateway.agents import engine
    config = engine.status("tuanjie-cowork")["config"]
    return config["drift"], config["error"] or ""


def test_cowork_drift_is_magpies_check(home) -> None:
    """magpie tuanjieCowork Check: only the provider's baseUrl and apiKey, and
    its model being there, say anything; the rest is Cowork's."""
    from openprogram.models.gateway.agents import engine
    from openprogram.models.gateway.keys import gateway_key
    path = _cowork(home)
    engine.connect("tuanjie-cowork", {"model": "openai/gpt-5.5"})
    assert _cowork_said() == ([], "")
    # what Cowork's own settings change: authType, the model and its fields
    _edit(path, lambda d: (d["customModelProviders"][0].update(authType="anthropic", name="GW"),
                           d["customModels"][0].update(model="other", displayName="X", wireApi="responses")))
    assert _cowork_said() == ([], "")
    # another key the gateway takes still reaches it
    _edit(path, lambda d: d["customModelProviders"][0].update(apiKey=gateway_key()))
    assert _cowork_said() == ([], "")
    # a key the gateway doesn't take
    _edit(path, lambda d: d["customModelProviders"][0].update(apiKey="sk-other"))
    drift, error = _cowork_said()
    assert not drift and error == ("Tuanjie Cowork's apiKey (settings.json) was changed, "
                                   "so OpenProgram's gateway won't take its requests")
    # the address moved elsewhere while the key is still the gateway's
    engine.connect("tuanjie-cowork", {"model": "openai/gpt-5.5"})
    _edit(path, lambda d: d["customModelProviders"][0].update(baseUrl="http://elsewhere/v1"))
    assert _cowork_said()[1] == (f"Tuanjie Cowork's baseUrl (settings.json) is http://elsewhere/v1, "
                                 f"not OpenProgram's gateway at {GATEWAY}/openai/v1")
    # its model gone
    engine.connect("tuanjie-cowork", {"model": "openai/gpt-5.5"})
    _edit(path, lambda d: d.update(customModels=[]))
    assert _cowork_said()[1] == "Tuanjie Cowork's OpenProgram model (settings.json) is gone, so it no longer reaches OpenProgram"


def test_cowork_provider_made_the_users_is_no_drift_and_not_synced(home) -> None:
    """magpie: a provider with OpenProgram's id that is no longer OpenProgram's
    (neither its key nor its address) says nothing, and a sync leaves it."""
    from openprogram.models.gateway.agents import engine
    path = _cowork(home)
    engine.connect("tuanjie-cowork", {"model": "openai/gpt-5.5"})
    _edit(path, lambda d: d["customModelProviders"][0].update(baseUrl="https://relay.example/v1", apiKey="sk-own"))
    before = path.read_text()
    assert _cowork_said() == ([], "")
    engine.sync("tuanjie-cowork")
    assert path.read_text() == before


def test_cowork_sync_keeps_the_files_model(home) -> None:
    """magpie Sync wires the model the file has, not the one picked here."""
    from openprogram.models.gateway.agents import engine, tuanjie_cowork
    path = _cowork(home)
    engine.connect("tuanjie-cowork", {"model": "openai/gpt-5.5"})
    _edit(path, lambda d: d["customModels"][0].update(model="deepseek/pro"))
    at = engine.wiring(tuanjie_cowork.agent(), {"model": "openai/gpt-5.5"}, syncing=True)
    model = tuanjie_cowork._wire(at)[0].members["customModels"].items[0]
    assert model["model"] == model["displayName"] == "deepseek/pro" and model["supportsMultimodal"] is False


# Bub

BUB = "model: openrouter:qwen/qwen3-coder\nproviders:\n  openrouter:\n    type: openrouter\n"


def test_bub_offers_its_own_model(home) -> None:
    """magpie bubOwn: the model Bub started on before OpenProgram and the one
    it starts on now; picking one steps out and makes it Bub's model."""
    from openprogram.models.gateway import stash
    from openprogram.models.gateway.agents import engine, find
    path = home / ".bub" / "config.yml"
    path.parent.mkdir()
    path.write_text(BUB)
    field = find("bub").field("model")
    assert field.with_catalog
    assert field.options() == [("openrouter:qwen/qwen3-coder", "openrouter:qwen/qwen3-coder · Bub's own")]
    engine.connect("bub", {"model": "deepseek/pro"})
    # connected: the model from before is offered, OpenProgram's is not
    assert [v for v, _ in field.options()] == ["openrouter:qwen/qwen3-coder"]
    path.write_text(path.read_text().replace("openrouter:qwen/qwen3-coder", "openprogram:deepseek/pro"))
    assert not find("bub").pick_own("deepseek/pro")
    assert find("bub").pick_own("openrouter:qwen/qwen3-coder")
    doc = yaml.safe_load(path.read_text())
    assert stash.entry("bub") is None and doc["model"] == "openrouter:qwen/qwen3-coder"
    assert "openprogram" not in doc["providers"]
    assert not find("bub").pick_own("anthropic:claude")  # not one Bub offers


# oi

def test_oi_offers_its_own_model(home) -> None:
    """magpie oi's Options: the model oi starts on now, unless it is
    OpenProgram's; picking it steps out and keeps it oi's model."""
    from openprogram.models.gateway import stash
    from openprogram.models.gateway.agents import engine, find
    path = home / ".config" / "oi" / "config.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"model": "mine/my-model", "theme": "dark"}))
    field = find("oi").field("model")
    assert field.with_catalog and field.options() == [("mine/my-model", "mine/my-model")]
    engine.connect("oi", {"model": "deepseek/pro"})
    assert field.options() == []  # oi's model is OpenProgram's now
    # oi's own model picked in oi since: it is offered, and picking it here steps out
    _edit(path, lambda d: d.update(model="mine/other"))
    assert field.options() == [("mine/other", "mine/other")]
    assert find("oi").pick_own("mine/other")
    data = json.loads(path.read_text())
    assert stash.entry("oi") is None and data["model"] == "mine/other" and "providers" not in data
    assert data["theme"] == "dark"
