"""Kun's and OpenHanako's own models beside OpenProgram's, Kun's models
picked for it and its earlier default put back, and both apps found on
Windows and Linux where their installers put them. After yetone/magpie's
``kun.go``, ``hanako.go`` and ``desktopapp.go`` (MIT License, Copyright (c)
yetone), against the fakes of ``test_agents_running_apps_1``."""
from __future__ import annotations

import json
import shutil
import sys

import pytest

from openprogram.models.gateway import stash
from openprogram.models.gateway.agents import engine, find, hanako, kun

from .test_agents_running_apps_1 import (  # noqa: F401 - fixtures
    FakeKun, _chat, _w, hana, kun_dir, state,
)


# Kun

def test_kun_offers_its_own_default_and_picking_it_steps_out(kun_dir) -> None:
    f = FakeKun(kun_dir)
    f.add("deepseek", "https://api.deepseek.com", ["deepseek-chat", "deepseek-reasoner"], True)
    assert kun.own_options() == [("deepseek-chat", "deepseek-chat")]
    agent = find("kun")
    assert agent.field("model").with_catalog
    engine.connect("kun", {"model": "deepseek/pro"})
    assert kun.own_options() == []  # Kun's default is OpenProgram's
    d = f.read()
    d.update(defaultProviderId="deepseek", defaultModel="deepseek-reasoner")  # picked in Kun
    d["revision"] += 1
    f.write(d)
    assert kun.own_options() == [("deepseek-reasoner", "deepseek-reasoner")]
    assert agent.pick_own("deepseek/pro") is False  # one of OpenProgram's
    assert agent.pick_own("deepseek-reasoner") is True
    d = f.read()
    assert "openprogram" not in d["profiles"] and stash.entry("kun") is None
    assert (d["defaultProviderId"], d["defaultModel"]) == ("deepseek", "deepseek-reasoner")
    f.server.close()


def test_kun_own_pick_needs_a_provider_of_kuns_own(kun_dir) -> None:
    f = FakeKun(kun_dir)
    engine.connect("kun", {"model": "deepseek/pro"})  # Kun had no default before
    f.add("mine", "https://example.com/v1", ["m1"], True)
    with pytest.raises(engine.AgentConfigError, match="no provider of its own"):
        find("kun").pick_own("m1")
    assert "openprogram" in f.read()["profiles"] and stash.entry("kun") is not None
    f.server.close()


def test_kun_own_pick_while_off_asks_nothing(kun_dir) -> None:
    f = FakeKun(kun_dir)
    f.add("deepseek", "https://api.deepseek.com", ["deepseek-chat"], True)
    assert find("kun").pick_own("deepseek-chat") is True  # already its default
    assert not [c for c in f.server.calls if c[0] != "GET"]
    f.server.close()


def test_kun_lists_the_models_picked_for_it(kun_dir) -> None:
    f = FakeKun(kun_dir)
    engine.connect("kun", {"model": "deepseek/flash", "listed_models": "deepseek/pro"})
    assert f.made[0]["models"] == ["deepseek/flash", "deepseek/pro"]
    engine.connect("kun", {"model": "deepseek/flash", "listed_models": "deepseek/flash"})
    assert f.read()["profiles"]["openprogram"]["models"] == ["deepseek/flash"]
    assert find("kun").field("listed_models").multi
    f.server.close()


def _windows(monkeypatch, local: str = "") -> dict[str, str]:
    from openprogram.models.gateway.agents import desktop_apps
    reg: dict[str, str] = {}
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(desktop_apps, "windows_registered", lambda guid: (reg.get(guid, ""), ""))
    if local:
        monkeypatch.setenv("LOCALAPPDATA", local)
    else:
        monkeypatch.delenv("LOCALAPPDATA", raising=False)
    return reg


def test_kun_found_on_windows_before_its_data_folder(state, tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("KUN_DATA_DIR", str(tmp_path / "nothing"))
    reg = _windows(monkeypatch)
    assert not kun.agent().installed()
    folder = tmp_path / "D" / "tools" / "Kun"
    _w(folder / "Kun.exe", "")
    reg[kun.APP.guid] = str(folder)
    assert kun.agent().installed()
    reg.clear()
    assert not kun.agent().installed()
    _w(tmp_path / "local" / "Programs" / "Kun" / "Kun.exe", "")
    _windows(monkeypatch, str(tmp_path / "local"))
    assert kun.agent().installed()


@pytest.mark.skipif(sys.platform == "win32", reason="the folders and the execute bit of Linux programs")
def test_kun_found_on_linux(state, tmp_path, monkeypatch) -> None:
    from openprogram.models.gateway.agents import desktop_apps
    monkeypatch.setenv("KUN_DATA_DIR", str(tmp_path / "nothing"))
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(desktop_apps, "SYSTEM_ROOT", str(tmp_path / "root"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "share"))
    monkeypatch.setenv("XDG_DATA_DIRS", "/none")
    desktop_apps._entries.clear()
    assert not kun.agent().installed()
    # its deb's /opt/Kun
    deb = tmp_path / "root" / "opt" / "Kun"
    _w(deb / "kun-gui", "")
    _w(deb / "resources" / "app.asar", "")
    assert kun.agent().installed()
    shutil.rmtree(deb)
    # an AppImage's desktop entry of its kun:// scheme
    program = tmp_path / "apps" / "kun-gui"
    _w(program, "#!/bin/sh\n", 0o755)
    _w(tmp_path / "share" / "applications" / "kun.desktop",
       f"[Desktop Entry]\nName=Kun\nType=Application\nExec={program} %U\nMimeType=x-scheme-handler/kun;\n")
    desktop_apps._entries.clear()
    assert kun.agent().installed()


# OpenHanako

def test_hanako_offers_its_own_providers_models(hana) -> None:
    _w(hana / "provider-catalog.json", json.dumps({"catalogVersion": 2, "providers": {
        "deepseek": {"base_url": "https://x/v1", "api_key": "k", "models": ["pro", {"id": "flash"}]},
        "openprogram": {"models": [{"id": "deepseek/pro"}]}}}), 0o600)
    _w(hana / "provider-plugins" / "zai" / "providers" / "zai.json", json.dumps({"id": "zai", "models": [{"id": "glm"}]}))
    _w(hana / "user" / "preferences.json", '{"primaryAgent":"hana"}')
    _w(hana / "agents" / "hana" / "config.yaml", "models:\n  chat:\n    id: x\n    provider: mine\n")
    assert [value for value, _label in hanako.own_options()] == [
        "deepseek:pro", "deepseek:flash", "mine:x", "zai:glm"]
    assert find("hanako").field("model").with_catalog
    # a sealed catalog is read for nothing: its plugins still are
    _w(hana / "provider-catalog.json", "HANA-SECRET-1.AES-256-GCM.x\n", 0o600)
    assert [value for value, _label in hanako.own_options()] == ["mine:x", "zai:glm"]


def test_hanako_own_pick_steps_out(hana) -> None:
    catalog = hana / "provider-catalog.json"
    _w(catalog, json.dumps({"catalogVersion": 2, "providers": {
        "deepseek": {"base_url": "https://x/v1", "api_key": "k", "models": ["pro"]}}}), 0o600)
    _w(hana / "user" / "preferences.json", '{"primaryAgent":"hana"}')
    cfg = hana / "agents" / "hana" / "config.yaml"
    _w(cfg, "models:\n  chat:\n    id: gpt-5\n    provider: openai\n")
    engine.connect("hanako", {"model": "deepseek/pro"})
    agent = find("hanako")
    assert agent.pick_own("deepseek/pro") is False  # OpenProgram's, of the same name
    assert agent.pick_own("deepseek:pro") is True
    assert _chat(cfg) == {"id": "pro", "provider": "deepseek"}
    assert hanako.current(hana) is None and stash.entry("hanako") is None


def test_hanako_found_where_its_installer_registered_it(state, tmp_path, monkeypatch) -> None:
    reg = _windows(monkeypatch)
    assert not hanako._installed()
    folder = tmp_path / "E" / "Hana"
    _w(folder / "HanaAgent.exe", "")
    reg[hanako.APP.guid] = str(folder)
    assert hanako._installed()


def test_hanako_sealed_and_closed_asks_to_open_it_where_installed(hana, tmp_path, monkeypatch) -> None:
    """Installed outside %LOCALAPPDATA%\\Programs, OpenHanako can still be
    opened: a disconnect with its catalog sealed asks for that, nothing changed."""
    from openprogram.models.gateway.agents import desktop_apps
    _w(hana / "provider-catalog.json", "HANA-SECRET-1.AES-256-GCM.x\n", 0o600)
    _w(hana / "provider-plugins" / "openprogram" / "providers" / "openprogram.json",
       json.dumps({"id": "openprogram", "models": []}), 0o600)
    cfg = hana / "agents" / "hana" / "config.yaml"
    _w(cfg, "models:\n  chat:\n    id: deepseek/pro\n    provider: openprogram\n")
    stash.put("hanako", {"files": {}, "values": {"model": "deepseek/pro"}, "live": {}})
    monkeypatch.setattr(desktop_apps, "windows_registered", lambda guid: ("", ""))
    monkeypatch.setattr(desktop_apps, "installed", lambda app: app is hanako.APP)
    with pytest.raises(engine.AgentConfigError, match="open OpenHanako"):
        engine.disconnect("hanako")
    assert _chat(cfg) == {"id": "deepseek/pro", "provider": "openprogram"} and stash.entry("hanako")
