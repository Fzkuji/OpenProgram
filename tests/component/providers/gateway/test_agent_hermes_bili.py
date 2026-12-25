"""Hermes keeps billion-context's lane in front of the gateway through a moved
port, and says to restart open sessions after a disconnect, after
yetone/magpie's ``hermes.go`` and ``reach.go`` (``biliToMagpie``; MIT)."""
from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from .conftest import HERMES_FOLDER

MODELS = [{"id": "deepseek/pro", "name": "Pro", "provider": "deepseek"}]


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    for name in ("HERMES_HOME", "LOCALAPPDATA", "APPDATA"):
        monkeypatch.delenv(name, raising=False)
    from openprogram.models.gateway import address, agents, conversion
    from openprogram.models.gateway.agents import hermes
    port = {"n": 18100}
    monkeypatch.setattr(address, "worker_base_url", lambda stable=False: f"http://127.0.0.1:{port['n']}")
    monkeypatch.setattr(conversion, "enabled_model_refs", lambda: [dict(m) for m in MODELS])
    monkeypatch.setattr(agents, "all_agents", lambda: [hermes.agent()])
    (tmp_path / "home").mkdir()
    return tmp_path / "home", port


def test_bili_lane() -> None:
    from openprogram.models.gateway.agents.hermes import bili_to_gateway
    lane = "http://127.0.0.1:8787/bili/"
    assert bili_to_gateway(lane + "http://127.0.0.1:18100/gateway/openai/v1") == lane
    assert bili_to_gateway("http://localhost:8787/bili/anthropic/http://localhost:9/x") == "http://localhost:8787/bili/anthropic/"
    assert bili_to_gateway(lane + "https://api.anthropic.com") == ""
    assert bili_to_gateway(lane + "http://10.0.0.2:18100/v1") == ""
    assert bili_to_gateway("http://127.0.0.1:18100/gateway/openai/v1") == ""


def test_a_lane_to_an_old_port_follows_the_gateway(home) -> None:
    from openprogram.models.gateway.agents import engine, hermes
    folder, port = home
    path = folder / HERMES_FOLDER / "config.yaml"
    path.parent.mkdir(parents=True)
    path.write_text("model:\n  default: kimi\n  provider: moonshot\n")
    engine.connect("hermes", {"model": "deepseek/pro"})
    old = yaml.safe_load(path.read_text())["providers"]["openprogram"]["base_url"]
    hermes.through("http://127.0.0.1:8787/bili/")
    assert yaml.safe_load(path.read_text())["providers"]["openprogram"]["base_url"] == "http://127.0.0.1:8787/bili/" + old
    port["n"] = 18200  # the Worker moved: connecting again keeps the lane before the new address
    engine.connect("hermes", {"model": "deepseek/pro"})
    base = yaml.safe_load(path.read_text())["providers"]["openprogram"]["base_url"]
    assert base == "http://127.0.0.1:8787/bili/" + old.replace("18100", "18200")
    engine.disconnect("hermes")
    assert "providers" not in yaml.safe_load(Path(path).read_text())


def test_notice_after_disconnect(home, monkeypatch) -> None:
    from openprogram.models.gateway.agents import find, running
    monkeypatch.setattr(running, "any_running", lambda *patterns: True)
    assert "restart open Hermes sessions" in find("hermes").notice_off()
    monkeypatch.setattr(running, "any_running", lambda *patterns: False)
    assert find("hermes").notice_off() == ""
