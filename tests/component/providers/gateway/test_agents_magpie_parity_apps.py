"""OpenBot, miniQ, NewMax, OpenCode, OpenChamber, Nowledge Mem, OpenMausBot,
Pencil, Paseo and Raycast as magpie has them now, after yetone/magpie's tests
of the same agents (``openbot_test.go``, ``miniq_test.go``,
``newmax_test.go``, ``opencode_protocol_test.go``,
``opencode_effort_test.go``, ``openchamber_test.go``,
``nowledgemem_test.go``, ``selfproof_test.go``, ``openmausbot_test.go``,
``openmausbot_bots_test.go``, ``raycast_test.go``; MIT License, Copyright (c)
yetone)."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from openprogram.models.gateway import edit
from tests.support.private_files import assert_owner_only

GW = "http://127.0.0.1:18100"
MODELS = [
    {"id": "deepseek/deepseek-chat", "name": "DeepSeek Chat", "provider": "deepseek", "context_window": 128000,
     "max_tokens": 8192, "thinking_levels": ["high", "low", "medium"], "reasoning": True},
    {"id": "openai/gpt-5.5", "name": "GPT-5.5", "provider": "openai", "context_window": 400000,
     "max_tokens": 128000, "vision": True, "thinking_levels": ["none", "high", "xhigh"], "input": ["text", "pdf"]},
    {"id": "anthropic/claude-opus-4.5", "name": "Claude Opus 4.5", "provider": "anthropic",
     "context_window": 1_000_000, "max_tokens": 64000, "thinking_levels": ["low", "medium", "high"]},
    {"id": "local/plain", "name": "Plain", "provider": "local"},
]


@pytest.fixture
def homes(tmp_path, monkeypatch):
    user = tmp_path / "home"
    user.mkdir()
    monkeypatch.setenv("HOME", str(user))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(user / ".config"))
    monkeypatch.setenv("OMB_DATA_DIR", str(user / ".openmausbot"))
    for name in ("OPENCODE_CONFIG_DIR", "OPENCHAMBER_DATA_DIR", "APPDATA", "NEWMAX_USER_DATA_DIR", "PASEO_HOME",
                 "LOCALAPPDATA"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "state"))
    from openprogram.models.gateway import address, conversion, self_proof
    from openprogram.models.gateway.agents import opencode, running
    monkeypatch.setattr(address, "worker_base_url", lambda stable=False: GW)
    monkeypatch.setattr(conversion, "enabled_model_refs", lambda: [dict(m) for m in MODELS])
    monkeypatch.setattr(opencode, "version", lambda: "1.3.9")
    monkeypatch.setattr(running, "list_running", lambda pattern: [])
    monkeypatch.setattr(self_proof, "_secret", ("", None))
    self_proof.forget()
    yield user
    self_proof.forget()


def _json(path: Path):
    return edit.load("jsonc", path.read_text())


# The gateway's proof of itself (selfproof_test.go)

def test_self_proof_answers_only_with_its_secret(homes) -> None:
    from openprogram.models.gateway import self_proof
    url, nonce = self_proof.ask(GW + "/gateway/openai/v1")
    assert url == f"{GW}/gateway/openai/v1?self={nonce}"
    assert self_proof.ask("http://x/v1?a=1")[0].startswith("http://x/v1?a=1&self=")
    info = self_proof.answer({"name": "openprogram"}, nonce)
    assert self_proof.answers_as_self(200, json.dumps(info), nonce)
    assert not self_proof.answers_as_self(200, json.dumps(info), "another")
    assert not self_proof.answers_as_self(500, json.dumps(info), nonce)
    assert not self_proof.answers_as_self(200, {"name": "openprogram", "self": "0" * 64}, nonce)
    assert self_proof.answer({"name": "openprogram"}, "x" * 200) == {"name": "openprogram"}
    secret = self_proof.secret_path()
    assert secret.is_file()
    assert_owner_only(secret)


def test_self_proof_asked_waits_once(homes, monkeypatch) -> None:
    from openprogram.models.gateway import self_proof
    asked = []
    monkeypatch.setattr(self_proof, "probe", lambda base, path: asked.append(base) or True)
    assert self_proof.at("https://proxy.example", "/gateway/openai/v1")[1] is False or asked
    self_proof.forget()
    self_proof.asked("https://proxy.example", "/gateway/openai/v1")
    assert self_proof.at("https://proxy.example", "/gateway/openai/v1") == (True, True)


# Nowledge Mem: a proxy in front of the gateway, another OpenProgram (nowledgemem_test.go)

def _mem(base: str) -> dict:
    return {"enabled": True, "active_provider": "magpie",
            "providers": {"magpie": {"provider_type": "magpie", "api_base": base, "model": "deepseek/deepseek-chat"}}}


def test_nowledge_mem_proxy_is_ours_another_gateway_is_not(homes, monkeypatch) -> None:
    from openprogram.models.gateway import self_proof
    from openprogram.models.gateway.agents import nowledge_mem
    v1 = GW + "/gateway/openai/v1"
    s = _mem("https://proxy.example.com/gateway/openai/v1")
    # not asked yet: what OpenProgram set up and a model it serves
    monkeypatch.setattr(self_proof, "probe", lambda base, path: True)
    monkeypatch.setattr(self_proof, "at", lambda base, path: (False, False))
    assert nowledge_mem.mem_on(s, True, v1, {"deepseek/deepseek-chat"})[1]
    assert not nowledge_mem.mem_on(s, False, v1, {"deepseek/deepseek-chat"})[1]
    monkeypatch.undo()
    monkeypatch.setattr(self_proof, "probe", lambda base, path: True)
    nowledge_mem.asked(s, v1)
    assert nowledge_mem.mem_on(s, False, v1)[1]
    assert not nowledge_mem.elsewhere(s["providers"]["magpie"], v1)
    self_proof.forget()
    monkeypatch.setattr(self_proof, "probe", lambda base, path: False)
    nowledge_mem.asked(s, v1)
    assert not nowledge_mem.mem_on(s, True, v1)[1]
    assert nowledge_mem.elsewhere(s["providers"]["magpie"], v1)


def test_nowledge_mem_follows_another_gateway(homes, monkeypatch) -> None:
    """An OpenProgram on a server imported over this one's provider: Mem is
    no longer this one's, and a Disconnect changes nothing in it."""
    from openprogram.models.gateway import self_proof, stash
    from openprogram.models.gateway.agents import nowledge_mem
    s = _mem("https://server.example.com/gateway/openai/v1")
    monkeypatch.setattr(nowledge_mem, "_now", lambda: (s, None))
    monkeypatch.setattr(nowledge_mem, "_v1", lambda: GW + "/gateway/openai/v1")
    monkeypatch.setattr(self_proof, "probe", lambda base, path: False)
    assert not nowledge_mem.follow()  # nothing kept: nothing to forget
    stash.put("nowledge_mem", {"values": {"model": "deepseek/deepseek-chat"}, "live": {"prev": {"enabled": True}}})
    assert stash.entry("nowledge_mem") is not None
    assert nowledge_mem.follow()
    assert stash.entry("nowledge_mem") is None
    nowledge_mem._disconnect({"prev": {"enabled": True}})  # left as it is: no Mem to reach is asked


# OpenBot (openbot_test.go)

def test_openbot_capabilities(homes) -> None:
    from openprogram.models.gateway.agents import openbot
    rows = [{"id": "p/a", "name": "A", "context_window": 64000, "max_tokens": 8000,
             "thinking_levels": ["high", "light", "ultra"], "vision": True, "input": ["text", "pdf"]},
            {"id": "p/b", "name": "B", "reasoning": True},
            {"id": "p/c", "name": "C", "context_window": 4000, "max_tokens": 8000, "input": ["text"]}]
    a, b, c = openbot.models_for(rows)
    assert a == {"id": "p/a", "name": "A", "contextWindow": 64000, "maxOutput": 8000,
                 "reasoningEfforts": ["low", "high"], "inputs": ["image", "pdf"]}
    assert b == {"id": "p/b", "name": "B"}  # thinks with no levels: OpenCode offers its own
    assert c == {"id": "p/c", "name": "C", "contextWindow": 4000, "reasoningEfforts": [], "inputs": []}


def test_openbot_keeps_what_the_user_wrote(homes) -> None:
    from openprogram.models.gateway.agents import openbot
    ours = [{"id": "p/a", "name": "A", "contextWindow": 64000, "maxOutput": 8000, "reasoningEfforts": ["high"]}]
    have = [{"id": "p/a", "maxOutput": 1234, "reasoningEfforts": ["high"]}]
    models, record = openbot.kept_models(ours, have, {})
    assert models[0]["maxOutput"] == 1234 and record["p/a"]["reasoningEfforts"] == ['["high"]']
    # a value OpenProgram wrote before is OpenProgram's, and follows the catalog
    models, record = openbot.kept_models(ours, [{"id": "p/a", "maxOutput": 4000}], {"p/a": {"maxOutput": ["4000"]}})
    assert models[0]["maxOutput"] == 8000 and record["p/a"]["maxOutput"] == ["4000", "8000"]


def test_openbot_windows_install_and_switch(homes, monkeypatch, tmp_path) -> None:
    from openprogram.models.gateway.agents import openbot
    from openprogram.models.gateway.agents.model_rows import LISTED_KEY
    assert not openbot.windows_app()
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("ProgramFiles", str(tmp_path / "pf"))
    exe = tmp_path / "pf" / "OpenBot" / "OpenBot.exe"
    exe.parent.mkdir(parents=True)
    exe.write_text("")
    assert openbot.windows_app()
    monkeypatch.undo()
    agent = openbot.agent()
    assert agent.switch and agent.field(LISTED_KEY) is not None


# miniQ (miniq_test.go)

def test_miniq_restart_after_disconnect_and_in_wsl(homes, monkeypatch) -> None:
    from openprogram.models.gateway.agents import miniq
    agent = miniq.agent()
    assert agent.notice_off() == ""  # no daemon on another provider
    monkeypatch.setattr(miniq, "daemon_behind", lambda folder: True)
    assert agent.notice_off is not None and "Restart miniQ" in agent.notice_off()
    inside = miniq.agent_in("Ubuntu", homes / "wsl")
    assert inside.id == "miniq@wsl:Ubuntu" and "WSL Ubuntu" in inside.notice()
    assert str(inside.path()).startswith(str(homes / "wsl" / ".local" / "share" / "miniq"))


# NewMax (newmax_test.go)

def test_newmax_refuses_disconnect_while_it_runs(homes, monkeypatch) -> None:
    from openprogram.models.gateway.agents import engine, newmax
    monkeypatch.setattr(newmax, "_running", lambda: True)
    with pytest.raises(engine.AgentConfigError, match="quit NewMax"):
        newmax._unwire({})


def test_newmax_windows_notice_and_catalog_order(homes, monkeypatch) -> None:
    from openprogram.models.gateway.agents import newmax
    from openprogram.models.gateway.agents.base import Wiring
    from openprogram.models.gateway.agents.model_rows import LISTED_KEY
    monkeypatch.setattr(sys, "platform", "linux")
    assert newmax._notice() == ""
    monkeypatch.setattr(sys, "platform", "win32")
    assert "quit NewMax" in newmax._notice()
    monkeypatch.undo()
    picks = {LISTED_KEY: "openai/gpt-5.5\ndeepseek/deepseek-chat"}
    at = Wiring(agent=newmax.agent(), values=picks, worker=GW, key="k", models=[dict(m) for m in MODELS])
    assert newmax.entry_for(at)["models"] == ["deepseek/deepseek-chat", "openai/gpt-5.5"]
    assert newmax.agent().switch


# Pencil and Paseo: the notice after a Disconnect

def test_pencil_and_paseo_say_so_after_disconnect(homes, monkeypatch) -> None:
    from openprogram.models.gateway.agents import paseo, pencil
    assert pencil.agent().notice_off is not None and pencil.agent().switch
    assert paseo.agent().notice_off is not None and paseo.agent().switch
    monkeypatch.setattr(sys, "platform", "win32")
    assert paseo._notice()


# Raycast (raycast_test.go)

def test_raycast_temperature_off_where_refused(homes, monkeypatch) -> None:
    from openprogram.models.gateway.agents import raycast
    from openprogram.models.providers.catalog.sources import models_dev
    assert raycast.temperature({"id": "a/b", "temperature": False}) is False
    monkeypatch.setattr(models_dev, "lookup", lambda provider, model: {"temperature_param": False})
    assert raycast.temperature({"id": "openai/o3"}) is False
    monkeypatch.setattr(models_dev, "lookup", lambda provider, model: None)
    assert raycast.temperature({"id": "openai/gpt-5.5"}) is True


# OpenCode: the protocol picked (opencode_protocol_test.go)

def test_messages_variants_and_their_recognition() -> None:
    from openprogram.models.gateway.agents import opencode_format as f
    gpt = MODELS[1]
    variants = f.model_variants(gpt, f.MESSAGES)
    assert variants == {"none": {"thinking": {"type": "disabled"}},
                        "high": {"thinking": {"type": "enabled", "budget_tokens": 24000}},
                        "xhigh": {"thinking": {"type": "enabled", "budget_tokens": 31999}}}
    claude = {"id": "anthropic/claude-opus-4.7", "thinking_levels": ["low", "high"]}
    assert f.messages_variant(claude, "high") == {"thinking": {"type": "adaptive", "display": "summarized"},
                                                 "output_config": {"effort": "high"}}
    for name, options in [*variants.items(), ("high", f.messages_variant(claude, "high"))]:
        assert f.messages_own(name, options)
    assert not f.messages_own("high", {"thinking": {"type": "enabled", "budget_tokens": 50000}})
    assert not f.messages_own("turbo", {"thinking": {"type": "enabled", "budget_tokens": 100}})
    assert f.model_variants(gpt, f.RESPONSES) == f.variants(["none", "high", "xhigh"])


def test_opencode2_asks_on_the_protocol_picked(homes, monkeypatch) -> None:
    from openprogram.models.gateway.agents import engine, opencode
    monkeypatch.setattr(opencode, "version", lambda: "2.0.4")
    path = homes / ".config" / "opencode" / "opencode.json"
    assert [value for value, _ in opencode._protocols()] == ["", "openai-responses", "anthropic-messages"]
    engine.connect("opencode", {"model": "openai/gpt-5.5"})
    assert _json(path)["providers"]["openprogram"]["package"] == "aisdk:@ai-sdk/openai-compatible"
    engine.set_kept("opencode", {"protocol": "anthropic-messages"})
    block = _json(path)["providers"]["openprogram"]
    assert block["package"] == "aisdk:@ai-sdk/anthropic"
    assert block["settings"]["baseURL"] == GW + "/gateway/anthropic/v1"
    gpt = block["models"]["openai/gpt-5.5"]
    assert gpt["variants"][1] == {"id": "high", "settings": {},
                                  "body": {"thinking": {"type": "enabled", "budget_tokens": 24000}}}
    engine.set_kept("opencode", {"protocol": "openai-responses"})
    block = _json(path)["providers"]["openprogram"]
    assert block["package"] == "aisdk:@ai-sdk/openai"
    assert block["settings"]["baseURL"] == GW + "/gateway/openai/v1"
    # the Messages variants written before are OpenProgram's, and went
    assert [v["id"] for v in block["models"]["openai/gpt-5.5"]["variants"]] == ["none", "high", "xhigh"]
    assert block["models"]["openai/gpt-5.5"]["variants"][1]["settings"] == {"reasoningEffort": "high"}
    engine.disconnect("opencode")
    assert not path.exists()


def test_opencode1_stays_on_chat(homes) -> None:
    from openprogram.models.gateway.agents import engine, opencode
    assert opencode._protocols() == []
    engine.connect("opencode", {"model": "openai/gpt-5.5", "protocol": "anthropic-messages"})
    block = _json(homes / ".config" / "opencode" / "opencode.json")["provider"]["openprogram"]
    assert block["npm"] == "@ai-sdk/openai-compatible"


def test_served_models_on_a_protocol(homes) -> None:
    from openprogram.models.gateway.agents.opencode_format import served_models
    listed = served_models([dict(m) for m in MODELS], True, "anthropic-messages")
    gpt = next(item["entry"] for item in listed if item["id"] == "openai/gpt-5.5")
    assert gpt["variants"][0] == {"id": "none", "settings": {}, "body": {"thinking": {"type": "disabled"}}}
    assert served_models([dict(m) for m in MODELS], True, "nonsense") == served_models([dict(m) for m in MODELS], True)


def test_plugin_asks_on_the_protocol(homes, monkeypatch) -> None:
    from openprogram.models.gateway.agents import engine, opencode
    monkeypatch.setattr(opencode, "version", lambda: "2.3.2")
    engine.connect("opencode", {"model": "openai/gpt-5.5", "protocol": "anthropic-messages"})
    plugin = (homes / ".config" / "opencode" / "plugins" / "openprogram-models.js").read_text()
    assert '"api": "anthropic-messages"' in plugin
    assert f'"listURL": "{GW}/gateway/openai/v1"' in plugin and "&api=" in plugin


# OpenCode: the effort (opencode_effort_test.go)

def test_opencode2_effort_after_the_model(homes, monkeypatch) -> None:
    from openprogram.models.gateway.agents import engine, opencode
    monkeypatch.setattr(opencode, "version", lambda: "2.0.4")
    path = homes / ".config" / "opencode" / "opencode.json"
    assert opencode.efforts({"model": "deepseek/deepseek-chat"}) == ["low", "medium", "high"]
    engine.connect("opencode", {"model": "deepseek/deepseek-chat", "effort": "high"})
    assert _json(path)["model"] == "openprogram/deepseek/deepseek-chat#high"
    # a level the model doesn't have is left out
    engine.connect("opencode", {"model": "deepseek/deepseek-chat", "effort": "xhigh"})
    assert _json(path)["model"] == "openprogram/deepseek/deepseek-chat"


def test_opencode1_effort_on_its_primary_agents(homes) -> None:
    from openprogram.models.gateway.agents import engine
    path = homes / ".config" / "opencode" / "opencode.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"agent": {"plan": {"model": "anthropic/mine", "temperature": 0.1}}}))
    engine.connect("opencode", {"model": "deepseek/deepseek-chat", "effort": "high"})
    doc = _json(path)
    assert doc["model"] == "openprogram/deepseek/deepseek-chat"
    assert doc["agent"]["build"] == {"model": "openprogram/deepseek/deepseek-chat", "variant": "high"}
    assert doc["agent"]["plan"] == {"model": "anthropic/mine", "temperature": 0.1}  # the user's own model
    engine.connect("opencode", {"model": "openai/gpt-5.5", "effort": "xhigh"})
    assert _json(path)["agent"]["build"] == {"model": "openprogram/openai/gpt-5.5", "variant": "xhigh"}
    engine.connect("opencode", {"model": "openai/gpt-5.5"})
    assert _json(path)["agent"] == {"plan": {"model": "anthropic/mine", "temperature": 0.1}}
    engine.disconnect("opencode")
    assert _json(path) == {"agent": {"plan": {"model": "anthropic/mine", "temperature": 0.1}}}


# OpenChamber (openchamber_test.go)

def test_openchamber_follows_opencodes_protocol_and_says_so_on_windows(homes, monkeypatch) -> None:
    from openprogram.models.gateway.agents import engine, openchamber, opencode
    monkeypatch.setattr(opencode, "version", lambda: "2.0.4")
    engine.set_kept("opencode", {"protocol": "openai-responses"})
    engine.connect("openchamber", {"model": "deepseek/deepseek-chat"})
    block = _json(homes / ".config" / "opencode" / "opencode.json")["providers"]["openprogram"]
    assert block["package"] == "aisdk:@ai-sdk/openai"
    monkeypatch.setattr(sys, "platform", "linux")
    assert openchamber._running_note() == ""
    monkeypatch.setattr(sys, "platform", "win32")
    assert "new sessions" in openchamber._notice() and openchamber.agent().notice_off() == openchamber._running_note()


# OpenMausBot (openmausbot_test.go, openmausbot_bots_test.go)

@pytest.fixture
def omb(homes, monkeypatch):
    from openprogram.models.gateway.agents import openmausbot
    monkeypatch.setattr(openmausbot, "running", lambda: False)
    monkeypatch.setattr(openmausbot, "bots_held", lambda: False)
    monkeypatch.setattr(openmausbot, "claude_cli", lambda doc, folder: True)
    path = homes / ".openmausbot" / "config.json"
    path.parent.mkdir(parents=True)
    return path


def test_openmausbot_claude_endpoint_spells_claude(omb) -> None:
    from openprogram.models.gateway.agents import engine
    engine.connect("openmausbot", {})
    ours = _json(omb)["instances"]["openprogram"]
    assert ours["driver"] == "claudeAgent"
    assert ours["config"]["endpointModels"] == ["deepseek/deepseek-chat", "openai/gpt-5.5",
                                                "anthropic/claude-opus-4-5[1m]", "local/plain"]
    assert ours["environment"]["ANTHROPIC_MODEL"] == "deepseek/deepseek-chat"


def test_openmausbot_keeps_the_model_picked_while_listed(omb) -> None:
    from openprogram.models.gateway.agents import engine
    engine.connect("openmausbot", {})
    doc = _json(omb)
    doc["instances"]["openprogram"]["environment"]["ANTHROPIC_MODEL"] = "openai/gpt-5.5"
    omb.write_text(json.dumps(doc, indent=2))
    engine.sync("openmausbot")
    assert _json(omb)["instances"]["openprogram"]["environment"]["ANTHROPIC_MODEL"] == "openai/gpt-5.5"
    doc = _json(omb)
    doc["instances"]["openprogram"]["environment"]["ANTHROPIC_MODEL"] = "gone/model"
    omb.write_text(json.dumps(doc, indent=2))
    engine.connect("openmausbot", {})
    assert _json(omb)["instances"]["openprogram"]["environment"]["ANTHROPIC_MODEL"] == "deepseek/deepseek-chat"


def test_openmausbot_without_claude_is_openai_compatible(omb, monkeypatch) -> None:
    from openprogram.models.gateway.agents import engine, lifecycle, openmausbot
    engine.connect("openmausbot", {})
    doc = _json(omb)
    doc["instances"]["openprogram"]["displayName"] = "Mine"
    doc["instances"]["openprogram"]["accentColor"] = "red"
    omb.write_text(json.dumps(doc, indent=2))
    monkeypatch.setattr(openmausbot, "claude_cli", lambda doc, folder: False)
    (omb.parent / "bots.json").write_text(
        '[\n  {"id": "a", "modelSelection": {"instanceId": "openprogram", "model": "anthropic/claude-opus-4-5[1m]",'
        ' "effort": "high"}},\n  {"id": "b", "modelSelection": {"instanceId": "claude", "model": "opus",'
        ' "effort": "high"}}\n]\n')
    lifecycle.keep_once()  # a Claude endpoint with no Claude Code to run is written over
    ours = _json(omb)["instances"]["openprogram"]
    assert ours == {"driver": "openai-compat", "displayName": "Mine", "accentColor": "red", "access": "custom",
                    "config": {"url": GW + "/gateway/openai/v1", "key": ours["config"]["key"],
                               "managedModels": [m["id"] for m in MODELS]}}
    assert ours["config"]["key"].startswith("opgw-agent-openmausbot.")
    assert (omb.parent / "bots.json").read_text() == (
        '[\n  {"id": "a", "modelSelection": {"instanceId":"openprogram","model":"anthropic/claude-opus-4.5",'
        '"variant":"high"}},\n  {"id": "b", "modelSelection": {"instanceId": "claude", "model": "opus",'
        ' "effort": "high"}}\n]\n')
    # it stays on the OpenAI-compatible driver once there
    monkeypatch.setattr(openmausbot, "claude_cli", lambda doc, folder: True)
    engine.connect("openmausbot", {})
    assert _json(omb)["instances"]["openprogram"]["driver"] == "openai-compat"
    engine.disconnect("openmausbot")
    assert "instances" not in _json(omb)


def test_openmausbot_bots_wait_while_it_runs(omb, monkeypatch) -> None:
    from openprogram.models.gateway.agents import openmausbot
    text = '{"defaultModelSelection": {"instanceId": "openprogram", "model": "x", "effort": "ultra"}}'
    fixed = openmausbot.bots_fixed("config.json", text, ["x"], {}, [])
    assert fixed == '{"defaultModelSelection": {"instanceId":"openprogram","model":"x"}}'
    assert openmausbot.bots_fixed("config.json", "[1]", ["x"], {}, []) is None
    assert openmausbot.bots_fixed("bots.json", "[{\"modelSelection\": {\"instanceId\": \"openprogram\", "
                                  "\"model\": \"x\"}}]", ["x"], {}, []) is None  # nothing to change
    monkeypatch.undo()
    monkeypatch.setattr(sys, "platform", "win32")
    assert openmausbot.bots_held()


def test_openmausbot_refuses_every_change_while_it_runs(omb, monkeypatch) -> None:
    from openprogram.models.gateway.agents import engine, openmausbot
    engine.connect("openmausbot", {})
    monkeypatch.setattr(openmausbot, "running", lambda: True)
    with pytest.raises(engine.AgentConfigError, match="quit OpenMausBot"):
        engine.disconnect("openmausbot")
    with pytest.raises(engine.AgentConfigError, match="quit OpenMausBot"):
        engine.connect("openmausbot", {"listed_models": "openai/gpt-5.5"})
    monkeypatch.setattr(sys, "platform", "win32")
    assert "quit OpenMausBot" in openmausbot._notice()


def test_claude_code_inside_another_agent() -> None:
    from openprogram.models.gateway.agents.openmausbot import claude_code_inside
    claude = {"user-agent": "claude-cli/2.1.0 (external, sdk-ts)"}
    assert claude_code_inside(claude, "openmausbot")
    assert not claude_code_inside(claude, "claude_code") and not claude_code_inside(claude, "anthropic")
    assert not claude_code_inside({"user-agent": "OpenMausBot/1"}, "openmausbot")
