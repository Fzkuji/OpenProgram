"""WorkBuddy and WorkBuddy AI, after yetone/magpie ``internal/agent/workbuddy_test.go`` (MIT License)."""
from __future__ import annotations

import json

import pytest

from openprogram.models.gateway.agents import engine
from openprogram.models.gateway.keys import token_for

V1 = "http://127.0.0.1:18100/gateway/openai/v1"
LOCAL = '[{"id":"qwen-local","local":true,"url":"http://127.0.0.1:8080/v1/chat/completions"}]'


@pytest.fixture
def buddy(agent_home, monkeypatch):
    from openprogram.models.gateway import agents
    from openprogram.models.gateway.agents import workbuddy
    monkeypatch.delenv("WORKBUDDY_CONFIG_DIR", raising=False)
    monkeypatch.setattr(agents, "all_agents", lambda: [workbuddy.agent(), *workbuddy.extra_agents()])
    return agent_home


def test_workbuddy_bare_list(buddy, monkeypatch) -> None:
    from openprogram.models.gateway.agents import find
    path = buddy / ".workbuddy" / "models.json"
    path.parent.mkdir()
    path.write_text(LOCAL)  # WorkBuddy's own local model, which stays
    monkeypatch.setattr("sys.platform", "linux")  # found by its folder, as off a Mac
    assert find("workbuddy").installed()

    engine.connect("workbuddy", {})
    models = json.loads(path.read_text())
    assert models[0] == json.loads(LOCAL)[0] and len(models) == 3
    chat = models[1]
    assert (chat["id"], chat["vendor"], chat["apiKey"], chat["url"]) == (
        "deepseek/deepseek-chat", "openprogram", token_for("workbuddy"), V1 + "/chat/completions")
    assert chat["supportsToolCall"] is True and chat["maxInputTokens"] == 128000 and chat["maxOutputTokens"] == 8192
    assert chat["reasoning"] == {"supportedEfforts": ["low", "medium", "high"], "canDisableThinking": False,
                                 "defaultEffort": "medium"}

    # turned off in WorkBuddy, with a default effort of its own: both stay through a sync
    models[1]["disabled"] = True
    models[1]["reasoning"]["defaultEffort"] = "high"
    path.write_text(json.dumps(models))
    engine.sync("workbuddy")
    models = json.loads(path.read_text())
    assert models[1]["disabled"] is True and models[1]["reasoning"]["defaultEffort"] == "high"

    engine.disconnect("workbuddy")
    assert json.loads(path.read_text()) == json.loads(LOCAL)


def test_workbuddy_object_form_keeps_showing_its_models(buddy) -> None:
    path = buddy / ".workbuddy" / "models.json"
    path.parent.mkdir()
    path.write_text('{"models":[{"id":"mine","url":"https://x/v1/chat/completions"}],"availableModels":["mine"],"other":1}')
    engine.connect("workbuddy", {})
    doc = json.loads(path.read_text())
    assert [m["id"] for m in doc["models"]] == ["mine", "deepseek/deepseek-chat", "openai/gpt-5"]
    assert doc["availableModels"] == ["mine", "deepseek/deepseek-chat", "openai/gpt-5"] and doc["other"] == 1
    # a model the user adds after OpenProgram's stays after them on a sync (magpie buddyWriteAt)
    doc["models"].append({"id": "late", "url": "https://y/v1/chat/completions"})
    path.write_text(json.dumps(doc))
    engine.sync("workbuddy")
    assert [m["id"] for m in json.loads(path.read_text())["models"]] == [
        "mine", "deepseek/deepseek-chat", "openai/gpt-5", "late"]
    doc = json.loads(path.read_text())
    doc["models"].pop()
    path.write_text(json.dumps(doc))
    engine.disconnect("workbuddy")
    doc = json.loads(path.read_text())
    assert doc == {"models": [{"id": "mine", "url": "https://x/v1/chat/completions"}], "availableModels": ["mine"],
                   "other": 1}


def test_workbuddy_new_file_is_a_bare_list(buddy) -> None:
    path = buddy / ".workbuddy" / "models.json"
    engine.connect("workbuddy", {})
    assert isinstance(json.loads(path.read_text()), list)
    engine.disconnect("workbuddy")
    assert not path.exists()


def test_workbuddy_ai_writes_its_own_folder(buddy) -> None:
    china = buddy / ".workbuddy" / "models.json"
    china.parent.mkdir()
    china.write_text(LOCAL)
    engine.connect("workbuddy-ai", {})
    models = json.loads((buddy / ".workbuddy-ai" / "models.json").read_text())
    assert all(m["apiKey"] == token_for("workbuddy-ai") for m in models)
    assert china.read_text() == LOCAL


def test_buddy_model_efforts_and_windows() -> None:
    from openprogram.models.gateway.agents.workbuddy import buddy_model
    entry = buddy_model({"id": "x/y", "name": "Y", "max_tokens": 500000, "vision": True,
                         "thinking_levels": ["none", "low", "high"]}, "k", V1)
    assert entry["maxInputTokens"] == 200000 and entry["maxOutputTokens"] == 128000
    assert entry["reasoning"] == {"supportedEfforts": ["low", "high"], "canDisableThinking": True, "defaultEffort": "high"}
    plain = buddy_model({"id": "x/z", "name": "Z", "context_window": 1000}, "k", V1)
    assert "reasoning" not in plain and plain["supportsReasoning"] is False and "maxOutputTokens" not in plain
    # more than 200K: WorkBuddy's context menu, set to the whole window
    big = buddy_model({"id": "x/o", "context_window": 1000000}, "k", V1)
    assert big["contextWindow"] == {"supportedLengths": [200000, 1000000], "defaultLength": 1000000}


def _list(path):
    return json.loads(path.read_text())


def test_workbuddy_is_a_switch_listing_the_models_picked_for_it(buddy) -> None:
    from openprogram.models.gateway.agents import find
    from openprogram.models.gateway.agents.model_rows import LISTED_KEY
    agent = find("workbuddy")
    assert agent.switch and agent.field(LISTED_KEY).multi
    path = buddy / ".workbuddy" / "models.json"
    engine.connect("workbuddy", {LISTED_KEY: "openai/gpt-5"})
    assert [m["id"] for m in _list(path)] == ["openai/gpt-5"]
    engine.connect("workbuddy", {})
    assert [m["id"] for m in _list(path)] == ["deepseek/deepseek-chat", "openai/gpt-5"]


def test_workbuddy_entry_saved_under_custom_is_still_ours(buddy) -> None:
    """WorkBuddy's model settings save an edited entry under "Custom" and may
    encrypt its key: still OpenProgram's, not drift, never added twice
    (magpie workbuddyMine by key)."""
    path = buddy / ".workbuddy" / "models.json"
    path.parent.mkdir()
    path.write_text(LOCAL)
    engine.connect("workbuddy", {})
    models = _list(path)
    models[1]["vendor"] = "Custom"
    path.write_text(json.dumps(models))
    assert engine.status("workbuddy")["config"]["drift"] == [] and engine.owned("workbuddy")
    engine.sync("workbuddy")
    engine.connect("workbuddy", {})
    assert [m["id"] for m in _list(path)] == ["qwen-local", "deepseek/deepseek-chat", "openai/gpt-5"]
    models = _list(path)
    models[1]["vendor"], models[1]["apiKey"] = "Custom", "enc:v1:abcdef"  # its credential policy
    path.write_text(json.dumps(models))
    assert engine.status("workbuddy")["config"]["drift"] == [] and engine.owned("workbuddy")
    engine.disconnect("workbuddy")
    assert _list(path) == json.loads(LOCAL)


def test_workbuddy_keeps_a_reply_limit_typed_into_the_file(buddy, models) -> None:
    from .conftest import MODELS
    path = buddy / ".workbuddy" / "models.json"
    engine.connect("workbuddy", {})
    assert _list(path)[0]["maxOutputTokens"] == 8192
    typed = _list(path)
    typed[0]["maxOutputTokens"] = 4000
    path.write_text(json.dumps(typed))
    assert engine.status("workbuddy")["config"]["drift"] == []
    models([*MODELS, {"id": "later/m1", "name": "m1", "max_tokens": 1000}])
    engine.sync("workbuddy")
    assert [m.get("maxOutputTokens") for m in _list(path)] == [4000, None, 1000]
    # a value OpenProgram wanted before is still its own: the new one goes in
    raised = [dict(m) for m in MODELS]
    raised[0]["max_tokens"] = 16000
    engine.disconnect("workbuddy")
    engine.connect("workbuddy", {})
    assert _list(path)[0]["maxOutputTokens"] == 8192
    models(raised)
    engine.sync("workbuddy")
    assert _list(path)[0]["maxOutputTokens"] == 16000


def test_workbuddy_keeps_a_remote_address(buddy, models) -> None:
    from .conftest import MODELS
    path = buddy / ".workbuddy" / "models.json"
    engine.connect("workbuddy", {})

    def point(url: str, key: str) -> None:
        listed = _list(path)
        for m in listed:
            m["url"], m["apiKey"] = url, key
        path.write_text(json.dumps(listed))

    nas = "http://192.168.1.20:3425/v1/chat/completions"
    point(nas, "nas-key")
    assert engine.owned("workbuddy")
    models([*MODELS, {"id": "later/m1", "name": "m1"}])
    engine.sync("workbuddy")
    listed = _list(path)
    assert len(listed) == 3 and all((m["url"], m["apiKey"]) == (nas, "nas-key") for m in listed)
    # an address on this machine is OpenProgram's own and follows the gateway
    point("http://localhost:9999/v1/chat/completions", "old")
    models(MODELS)
    engine.sync("workbuddy")
    assert all((m["url"], m["apiKey"]) == (V1 + "/chat/completions", token_for("workbuddy")) for m in _list(path))


def test_workbuddy_leaves_the_users_entry_of_the_same_id(buddy) -> None:
    path = buddy / ".workbuddy" / "models.json"
    path.parent.mkdir()
    mine = {"id": "openai/gpt-5", "url": "https://api.openai.com/v1/chat/completions", "apiKey": "sk-mine"}
    path.write_text(json.dumps([mine]))
    engine.connect("workbuddy", {})
    assert [m["id"] for m in _list(path)] == ["openai/gpt-5", "deepseek/deepseek-chat"]
    assert _list(path)[0] == mine
    engine.disconnect("workbuddy")
    assert _list(path) == [mine]
