"""ZCode under the longest context set for every model, after yetone/magpie
``internal/agent/zcode.go`` (``unknownWindow(200000)``) and
``internal/settings/settings.go`` (``ContextCap``, ``Capped``) (MIT License,
Copyright (c) yetone)."""
from __future__ import annotations

import json

import pytest

GW = "http://127.0.0.1:18100"
ROWS = [
    {"id": "deepseek/pro", "name": "Pro", "provider": "deepseek", "context_window": 1000000, "max_tokens": 200000,
     "vision": False, "thinking_levels": [], "default_thinking_level": None},
    {"id": "deepseek/flash", "name": "Flash", "provider": "deepseek", "context_window": 64000, "max_tokens": 8000,
     "vision": False, "thinking_levels": [], "default_thinking_level": None},
    {"id": "x/unknown", "name": "Unknown", "provider": "x", "context_window": None, "max_tokens": None,
     "vision": False, "thinking_levels": [], "default_thinking_level": None},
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


def _models(home):
    v2 = home / ".zcode" / "v2"
    config = json.loads((v2 / "config.json").read_text())["provider"]["openprogram"]["models"]
    rules = json.loads((v2 / "provider_config.json").read_text())
    ruled = {r["modelId"]: r["config"]["properties"] for r in rules["config"]["modelConfigRules"]["providerModelRules"]
             if r["providerId"] == "openprogram"}
    return config, ruled


def test_setting_defaults_to_no_cap(home) -> None:
    """magpie's ContextCap is 0 until the user sets one: nothing is lowered."""
    from openprogram.models.gateway.agents import context_cap
    from openprogram.state.settings import setting_value
    assert setting_value("harnesses.context_cap") == 0
    assert context_cap.cap() == 0
    assert context_cap.capped(1000000) == 1000000
    assert context_cap.unknown_window(200000) == 200000


def test_capped_only_lowers(home) -> None:
    """Capped: no longer than the cap; a shorter window and an unknown one (0)
    are told as they are (magpie Settings.Capped)."""
    from openprogram.models.gateway.agents import context_cap
    from openprogram.state.settings import set_setting
    set_setting("harnesses.context_cap", 128000)
    assert context_cap.capped(1000000) == 128000
    assert context_cap.capped(64000) == 64000
    assert context_cap.capped(0) == 0
    assert context_cap.unknown_window(200000) == 128000


def test_setting_refuses_a_negative_cap(home) -> None:
    from openprogram.state.settings import set_setting, setting_value
    assert "error" in set_setting("harnesses.context_cap", -1)
    assert setting_value("harnesses.context_cap") == 0


def test_zcode_unknown_window_is_200k_with_no_cap(home) -> None:
    from openprogram.models.gateway.agents import engine
    engine.connect("zcode", {"provider": "openprogram"})
    config, ruled = _models(home)
    assert config["x/unknown"]["limit"] == {"context": 200000}
    assert config["deepseek/pro"]["limit"] == {"context": 1000000, "output": 128000}
    assert ruled["deepseek/pro"]["contextWindow"] == 1000000
    # a window the catalog doesn't know isn't written into ZCode's rule
    assert "contextWindow" not in ruled["x/unknown"]


def test_zcode_windows_held_to_the_cap(home) -> None:
    """With a cap, the 200000 told of an unknown window and every longer known
    window are the cap, in both files, and a reply limit stays within it; a
    shorter window is as it was (magpie unknownWindow, sharedModels)."""
    from openprogram.models.gateway.agents import engine
    from openprogram.state.settings import set_setting
    set_setting("harnesses.context_cap", 100000)
    engine.connect("zcode", {"provider": "openprogram"})
    config, ruled = _models(home)
    assert config["x/unknown"]["limit"] == {"context": 100000}
    assert config["deepseek/pro"]["limit"] == {"context": 100000, "output": 100000}
    assert config["deepseek/flash"]["limit"] == {"context": 64000, "output": 8000}
    assert ruled["deepseek/pro"]["contextWindow"] == 100000
    assert ruled["deepseek/flash"]["contextWindow"] == 64000
    assert "contextWindow" not in ruled["x/unknown"]


def test_zcode_follows_a_cap_set_later(home) -> None:
    """The cap is read at each write: a sync after it changes tells ZCode the new one."""
    from openprogram.models.gateway.agents import engine
    from openprogram.state.settings import set_setting
    engine.connect("zcode", {"provider": "openprogram"})
    set_setting("harnesses.context_cap", 32000)
    engine.sync("zcode")
    config, _ = _models(home)
    assert config["x/unknown"]["limit"] == {"context": 32000}
    set_setting("harnesses.context_cap", 0)
    engine.sync("zcode")
    config, _ = _models(home)
    assert config["x/unknown"]["limit"] == {"context": 200000}
