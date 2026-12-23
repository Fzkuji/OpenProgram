"""Alma as magpie has it: its own models beside OpenProgram's, a lead of the
user's own kept connected, the default and image model put back to none,
pricing and the preset's icon told, and installed meaning the app (after
yetone/magpie's ``alma_test.go``, ``alma_caps_test.go``,
``own_lead_joined_test.go`` and ``desktopapp_test.go``, MIT), against a fake
of Alma's local API."""
from __future__ import annotations

import os
import sys
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from .test_agents_running_apps_2 import V1, FakeAlma, _handler, _registry, _serve, state  # noqa: F401 - fixtures

PRICED = [
    {"id": "deepseek/deepseek-chat", "name": "DeepSeek Chat", "provider": "deepseek", "context_window": 128000,
     "max_tokens": 8192, "vision": False, "reasoning": False, "thinking_levels": [],
     "price": {"input": 2, "output": 8, "cache_read": 0.5, "cache_write": 2.5}},
    {"id": "openai/gpt-5", "name": "GPT-5", "provider": "openai", "context_window": 400000, "max_tokens": 128000,
     "vision": True, "reasoning": True, "thinking_levels": ["low", "medium", "high"], "price": None},
]


class FakeAlmaModels(FakeAlma):
    """Alma with ``GET /api/models``: every model it reaches, by provider."""

    def __init__(self) -> None:
        super().__init__()
        self.providers.append({"id": "openai-x", "name": "My OpenAI", "type": "openai",
                               "baseURL": "https://api.openai.com/v1", "enabled": True,
                               "models": ["gpt-4o"], "availableModels": []})

    def route(self, method: str, path: str, body: Any) -> tuple[int, Any]:
        if path == "/api/models":
            out = []
            for p in self.providers:
                for model in p.get("models") or []:
                    out.append({"id": f"{p['id']}:{model}", "name": model, "provider": p["name"],
                                "providerId": p["id"]})
            return 200, out
        return super().route(method, path, body)


@pytest.fixture
def alma(state, monkeypatch):  # noqa: F811 - the shared state fixture
    from openprogram.models.gateway import conversion
    from openprogram.models.gateway.agents import alma as module
    monkeypatch.setattr(conversion, "enabled_model_refs", lambda: [dict(m) for m in PRICED])
    monkeypatch.setattr(module, "READ_FOR", 0.0)  # every look sees the fake's latest
    fake = FakeAlmaModels()
    server = _serve(ThreadingHTTPServer(("127.0.0.1", 0), _handler(fake.route)))
    monkeypatch.setattr(module, "API", f"http://127.0.0.1:{server.server_address[1]}")
    _registry(monkeypatch, module)
    yield fake
    server.shutdown()


def _mine(fake: FakeAlma) -> dict[str, Any]:
    return next(p for p in fake.providers if p.get("name") == "openprogram")


def test_the_model_field_offers_almas_own_models_beside_openprograms(alma) -> None:
    from openprogram.models.gateway.agents import engine
    [row] = [f for f in engine.status("alma")["fields"] if f["key"] == "model"]
    assert row["withCatalog"] is True
    assert row["options"] == [{"value": "openai-x:gpt-4o", "label": "gpt-4o · My OpenAI"}]
    engine.connect("alma", {"model": "openai/gpt-5"})
    # OpenProgram's own provider is not offered among Alma's own
    [row] = [f for f in engine.status("alma")["fields"] if f["key"] == "model"]
    assert [o["value"] for o in row["options"]] == ["openai-x:gpt-4o"]


def test_a_lead_of_the_users_own_keeps_alma_connected_and_survives_disconnect(alma) -> None:
    from openprogram.models.gateway.agents import alma as module, engine
    engine.connect("alma", {"model": "openai/gpt-5"})
    assert alma.settings["chat"]["defaultModel"] == "magpie:openai/gpt-5"
    status = engine.connect("alma", {"model": "openai-x:gpt-4o"})
    assert status["config"]["applied"] and status["values"]["model"] == "openai-x:gpt-4o"
    assert alma.settings["chat"]["defaultModel"] == "openai-x:gpt-4o"
    assert _mine(alma)["models"] == ["deepseek/deepseek-chat", "openai/gpt-5"]  # still offered to Alma
    assert engine.status("alma")["config"]["drift"] == []
    at = engine.wiring(module.agent(), {"model": "openai-x:gpt-4o"})
    assert module.current(at) == "openai-x:gpt-4o"
    engine.disconnect("alma")
    assert [p["id"] for p in alma.providers] == ["openai-x"]
    assert alma.settings["chat"]["defaultModel"] == "openai-x:gpt-4o"  # the user's lead stays


def test_an_own_pick_from_off_puts_openprograms_provider_in_too(alma) -> None:
    from openprogram.models.gateway.agents import engine
    engine.connect("alma", {"model": "openai-x:gpt-4o"})
    assert _mine(alma)["enabled"] and alma.settings["chat"]["defaultModel"] == "openai-x:gpt-4o"
    with pytest.raises(engine.AgentConfigError, match="providerId"):
        engine.connect("alma", {"model": "nonsense"})


def test_disconnect_sets_the_default_to_none_not_the_one_before(alma) -> None:
    from openprogram.models.gateway.agents import engine
    assert alma.settings["chat"]["defaultModel"] == "openai-x:gpt-4o"
    engine.connect("alma", {"model": "openai/gpt-5"})
    engine.disconnect("alma")
    assert alma.settings["chat"]["defaultModel"] == ""
    assert [p["id"] for p in alma.providers] == ["openai-x"]


def test_reads_back_almas_current_default(alma, monkeypatch) -> None:
    from openprogram.models.gateway.agents import alma as module, engine
    engine.connect("alma", {"model": "openai/gpt-5"})
    at = engine.wiring(module.agent(), {"model": "openai/gpt-5"})
    assert module.current(at) == "openai/gpt-5"
    alma.settings["chat"]["defaultModel"] = "magpie:deepseek/deepseek-chat"  # picked in Alma
    assert module.current(at) == "deepseek/deepseek-chat"
    alma.settings["chat"]["defaultModel"] = "openai-x:gpt-4o"
    assert module.current(at) == "openai-x:gpt-4o"
    monkeypatch.setattr(module, "API", "http://127.0.0.1:9")
    assert module.current(at) == "openai/gpt-5"  # not running: what OpenProgram set


def test_alma_is_told_pricing_and_the_presets_icon(alma) -> None:
    from openprogram.models.gateway.agents import engine
    engine.connect("alma", {"model": "deepseek/deepseek-chat"})
    p = _mine(alma)
    assert p["icon"] == "magpie" and p["id"] == "magpie"
    known = {k["id"]: k["capabilityOverrides"] for k in p["availableModels"]}
    assert known["deepseek/deepseek-chat"]["pricing"] == {"input": 2, "output": 8, "cacheRead": 0.5,
                                                          "cacheWrite": 2.5}
    assert "pricing" not in known["openai/gpt-5"]


def test_the_model_the_gateway_draws_with_becomes_almas_image_model(alma, monkeypatch) -> None:
    from openprogram.models.gateway.agents import alma as module, engine
    monkeypatch.setattr(module, "drawer", lambda: "openai/gpt-image-1")
    engine.connect("alma", {"model": "openai/gpt-5"})
    p = _mine(alma)
    assert p["models"][-1] == "openai/gpt-image-1"
    assert p["availableModels"][-1] == {"id": "openai/gpt-image-1", "name": "gpt-image-1",
                                        "capabilityOverrides": {"imageOutput": True}}
    assert alma.settings["imageGen"]["model"] == "magpie:openai/gpt-image-1"
    # one the user picked is theirs; a sync leaves an Auto the user went back to
    alma.settings["imageGen"]["model"] = ""
    engine.sync("alma")
    assert alma.settings["imageGen"]["model"] == ""
    alma.settings["imageGen"]["model"] = "openai-x:dall-e-3"
    engine.connect("alma", {"model": "deepseek/deepseek-chat"})
    assert alma.settings["imageGen"]["model"] == "openai-x:dall-e-3"
    # one of OpenProgram's no longer offered moves to the one it draws with
    alma.settings["imageGen"]["model"] = "magpie:openai/gone"
    engine.sync("alma")
    assert alma.settings["imageGen"]["model"] == "magpie:openai/gpt-image-1"
    engine.disconnect("alma")
    assert alma.settings["imageGen"]["model"] == ""


def test_installed_is_the_app_not_the_data_folder(state, tmp_path, monkeypatch) -> None:  # noqa: F811
    from openprogram.models.gateway.agents import alma as module
    home = tmp_path / "home"
    (home / ".config" / "alma").mkdir(parents=True)
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(home))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_DATA_DIRS", str(tmp_path / "sys"))
    monkeypatch.setenv("PATH", str(tmp_path / "bin"))
    monkeypatch.setattr(module, "find_tool", lambda name: "")
    monkeypatch.setattr(module, "LINUX_DIRS", (str(tmp_path / "opt" / "alma"),))
    monkeypatch.setattr(sys, "platform", "linux")
    assert module.data_dir().is_dir()
    assert not module.installed() and module.detected()  # its data left behind: still shown, not installed
    # alma-server on PATH
    monkeypatch.setattr(module, "find_tool", lambda name: "/usr/bin/alma-server" if name == "alma-server" else "")
    assert module.installed()
    monkeypatch.setattr(module, "find_tool", lambda name: "")
    # the native package's folder
    opt = tmp_path / "opt" / "alma"
    (opt / "resources").mkdir(parents=True)
    (opt / "alma").write_text("")
    assert not module.installed()  # no Electron resources: not the app
    (opt / "resources" / "app.asar").write_text("")
    assert module.installed()


def test_an_appimages_desktop_entry_is_alma_installed(state, tmp_path, monkeypatch) -> None:  # noqa: F811
    from openprogram.models.gateway.agents import alma as module
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(module, "find_tool", lambda name: "")
    monkeypatch.setattr(module, "LINUX_DIRS", ())
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_DATA_DIRS", str(tmp_path / "sys"))
    apps = tmp_path / "data" / "applications"
    apps.mkdir(parents=True)
    image = tmp_path / "Alma.AppImage"
    entry = ("[Desktop Entry]\nName=Alma\nType=Application\n"
             f"Exec=env APPIMAGELAUNCHER_DISABLE=1 {image} %U\nMimeType=x-scheme-handler/alma;\n")
    (apps / "alma.desktop").write_text(entry)
    assert module.entry_program(entry) == str(image)
    assert not module.installed()  # its program is gone
    image.write_text("")
    os.chmod(image, 0o755)
    assert module.installed()
    (apps / "alma.desktop").write_text(entry.replace("x-scheme-handler/alma", "x-scheme-handler/other"))
    assert not module.installed()
    assert module.entry_program(entry.replace("Name=Alma", "Name=Other")) == ""
    assert module.entry_program(entry + "Hidden=true\n") == ""


def test_alma_on_windows_by_its_folder_or_its_registration(state, tmp_path, monkeypatch) -> None:  # noqa: F811
    from openprogram.models.gateway.agents import alma as module
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(module, "find_tool", lambda name: "/usr/bin/alma-server")  # never read on Windows
    local = tmp_path / "Local"
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    values: dict[tuple[str, str, str], str] = {}
    monkeypatch.setattr(module, "read_registry", lambda hive, path, name: values.get((hive, path, name), ""))
    assert not module.installed()
    exe = local / "Programs" / "Alma" / "Alma.exe"
    exe.parent.mkdir(parents=True)
    exe.write_text("")
    assert module.installed()
    exe.unlink()
    uninstall = "Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\" + module.WIN_GUID
    values[("HKLM", uninstall, "DisplayIcon")] = "D:\\tools\\Alma\\Alma.exe,0"
    assert module.installed()
    assert module.registered(module.WIN_GUID, lambda h, p, n: values.get((h, p, n), "")) == "D:\\tools\\Alma"
    assert module.registered_exe_dir('"C:\\x\\Uninstall Alma.exe" /currentuser') == "C:\\x"
    assert module.registered_exe_dir("nothing") == ""


def test_uninstalled_with_its_data_left_defers_taking_openprogram_out(alma, tmp_path, monkeypatch) -> None:
    """The data folder Alma leaves doesn't make it installed: a disconnect
    while it is gone is put off until Alma answers again (magpie
    TestAlmaOffUninstalled)."""
    from openprogram.models.gateway import stash
    from openprogram.models.gateway.agents import alma as module, engine, lifecycle
    engine.connect("alma", {"model": "deepseek/deepseek-chat"})
    monkeypatch.setattr(module, "data_dir", lambda: tmp_path)  # its data still here
    monkeypatch.setattr(module, "app_installed", lambda: False)
    monkeypatch.setattr(module, "find_tool", lambda name: "")
    api = module.API
    monkeypatch.setattr(module, "API", "http://127.0.0.1:9")
    engine.disconnect("alma")
    assert stash.entry("alma") is None and "alma" in stash.take_outs()
    monkeypatch.setattr(module, "API", api)
    assert lifecycle.take_out() == ["alma"]
    assert [p["id"] for p in alma.providers] == ["openai-x"] and alma.settings["chat"]["defaultModel"] == ""
