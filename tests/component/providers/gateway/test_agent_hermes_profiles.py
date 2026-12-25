"""Each Hermes profile besides the connected one is a row of its own,
``hermes#<name>``, after yetone/magpie's ``hermes.go``
(``hermesProfileAgents``, ``hermesProfileField``; MIT)."""
from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from .conftest import HERMES_FOLDER

MODELS = [
    {"id": "deepseek/pro", "name": "Pro", "provider": "deepseek"},
    {"id": "deepseek/flash", "name": "flash", "provider": "deepseek"},
]


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    for name in ("HERMES_HOME", "LOCALAPPDATA", "APPDATA"):
        monkeypatch.delenv(name, raising=False)
    from openprogram.models.gateway import address, agents, conversion
    from openprogram.models.gateway.agents import base, hermes
    monkeypatch.setattr(address, "worker_base_url", lambda stable=False: "http://127.0.0.1:18100")
    monkeypatch.setattr(conversion, "enabled_model_refs", lambda: [dict(m) for m in MODELS])
    monkeypatch.setattr(base, "find_tool", lambda name: "/usr/local/bin/hermes" if name == "hermes" else "")
    monkeypatch.setattr(agents, "all_agents", lambda: [hermes.agent(), *hermes.extra_agents()])
    (tmp_path / "home").mkdir()
    return tmp_path / "home"


def write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def load(path: Path) -> dict:
    return yaml.safe_load(path.read_text())


def test_rows(home, monkeypatch) -> None:
    from openprogram.models.gateway.agents import base, hermes
    root = home / HERMES_FOLDER
    write(root / "config.yaml", "model:\n  default: kimi-k3\n  provider: moonshot\n")
    write(root / "profiles" / "coder" / "config.yaml", "model:\n  default: gpt-9\n")
    write(root / "profiles" / "coder" / "profile.yaml", "display_name: Coder Bot\n")
    write(root / "profiles" / "u5c0f-u52a9-u624b" / "config.yaml", "model:\n  default: x\n")
    rows = hermes.extra_agents()
    assert [(a.id, a.name) for a in rows] == [("hermes#coder", "Hermes · Coder Bot"),
                                             ("hermes#u5c0f-u52a9-u624b", "Hermes · 小助手")]
    assert rows[0].path() == root / "profiles" / "coder" / "config.yaml" and rows[0].installed()
    # Hermes itself gone: a leftover folder is no agent
    monkeypatch.setattr(base, "find_tool", lambda name: "")
    assert hermes.extra_agents() == []


def test_a_row_alone(home) -> None:
    from openprogram.models.gateway.agents import engine
    root = home / HERMES_FOLDER
    main = write(root / "config.yaml", "model:\n  default: kimi-k3\n  provider: moonshot\n")
    coder = write(root / "profiles" / "coder" / "config.yaml", "model:\n  default: gpt-9\n  provider: openai\n")
    before = coder.read_text()
    engine.connect("hermes#coder", {"model": "deepseek/flash"})
    doc = load(coder)
    assert doc["model"] == {"default": "deepseek/flash", "provider": "openprogram"}
    assert doc["providers"]["openprogram"]["models"] == ["deepseek/pro", "deepseek/flash"]
    assert load(main) == {"model": {"default": "kimi-k3", "provider": "moonshot"}}
    engine.disconnect("hermes#coder")
    assert coder.read_text() == before


def test_a_row_beside_hermes(home) -> None:
    from openprogram.models.gateway import stash
    from openprogram.models.gateway.agents import engine
    root = home / HERMES_FOLDER
    main = write(root / "config.yaml", "model:\n  default: kimi-k3\n  provider: moonshot\n")
    coder = write(root / "profiles" / "coder" / "config.yaml", "model:\n  default: gpt-9\n  provider: openai\n")
    before = coder.read_text()
    engine.connect("hermes", {"model": "deepseek/pro"})
    assert load(coder)["providers"]["openprogram"]
    # the row takes the bot over: Hermes's record no longer names its file
    engine.connect("hermes#coder", {"model": "deepseek/flash"})
    assert load(coder)["model"] == {"default": "deepseek/flash", "provider": "openprogram"}
    assert not any("coder" in path for path in stash.entry("hermes")["files"])
    assert engine.status("hermes")["config"]["drift"] == []
    # Hermes's new pick and sync leave the row's bot alone
    engine.connect("hermes", {"model": "deepseek/flash"})
    engine.connect("hermes", {"model": "deepseek/pro"})
    assert load(coder)["model"] == {"default": "deepseek/flash", "provider": "openprogram"}
    # off on its row: back to its own model, still offered the gateway's models
    engine.disconnect("hermes#coder")
    doc = load(coder)
    assert doc["model"] == {"default": "gpt-9", "provider": "openai"} and doc["providers"]["openprogram"]
    engine.disconnect("hermes")
    assert coder.read_text() == before
    assert load(main) == {"model": {"default": "kimi-k3", "provider": "moonshot"}}


def test_hermes_off_leaves_the_row(home) -> None:
    from openprogram.models.gateway.agents import engine
    root = home / HERMES_FOLDER
    write(root / "config.yaml", "model:\n  default: kimi-k3\n  provider: moonshot\n")
    coder = write(root / "profiles" / "coder" / "config.yaml", "model:\n  default: gpt-9\n  provider: openai\n")
    before = coder.read_text()
    engine.connect("hermes#coder", {"model": "deepseek/flash"})
    engine.connect("hermes", {"model": "deepseek/pro"})
    engine.disconnect("hermes")
    assert load(coder)["model"] == {"default": "deepseek/flash", "provider": "openprogram"}
    assert engine.status("hermes#coder")["config"]["drift"] == []
    engine.disconnect("hermes#coder")
    assert coder.read_text() == before


def test_row_notice_after_disconnect(home, monkeypatch) -> None:
    from openprogram.models.gateway.agents import find, running
    root = home / HERMES_FOLDER
    write(root / "config.yaml", "model:\n  default: x\n")
    write(root / "profiles" / "coder" / "config.yaml", "model:\n  default: y\n")
    monkeypatch.setattr(running, "any_running", lambda *patterns: True)
    assert "restart open Hermes sessions" in find("hermes#coder").notice_off()
