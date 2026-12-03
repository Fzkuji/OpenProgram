"""Reasonix Studio's two roles, its own models, detection and WSL, after
yetone/magpie's ``reasonix_test.go``, ``reasonix_roles_test.go``,
``reasonix_planner_native_test.go`` and ``wsl_test.go`` (MIT)."""
from __future__ import annotations

import json
import os
import shutil
import struct
import subprocess
import tomllib
from pathlib import Path

import pytest

from openprogram.models.gateway import edit

MODELS = [
    {"id": "deepseek/pro", "name": "Pro", "provider": "deepseek", "context_window": 128000, "max_tokens": 384000,
     "vision": False, "reasoning": True, "thinking_levels": ["off", "high", "max"]},
    {"id": "deepseek/flash", "name": "flash", "provider": "deepseek", "context_window": 0, "max_tokens": 0,
     "vision": True, "reasoning": False, "thinking_levels": []},
]

NATIVE = """# configuration I wrote
default_model = "native/old" # keep this comment

[agent]
planner_model = "native/other"

[desktop]
provider_access = ["native"]

[[providers]]
name = "native"
kind = "openai"
base_url = "https://native.example/v1"
api_key_env = "NATIVE_API_KEY"
models = ["old", "other"]
"""
ENV = "# original key\nNATIVE_API_KEY=native-secret\n"


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    for name in ("REASONIX_HOME", "APPDATA", "OPENPROGRAM_REASONIX_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    from openprogram.models.gateway import address, conversion
    monkeypatch.setattr(address, "worker_base_url", lambda stable=False: "http://127.0.0.1:18100")
    monkeypatch.setattr(conversion, "enabled_model_refs", lambda: [dict(m) for m in MODELS])
    (tmp_path / "home").mkdir()
    return tmp_path / "home"


@pytest.fixture
def registry(monkeypatch):
    from openprogram.models.gateway import agents
    from openprogram.models.gateway.agents import reasonix, reasonix_wsl
    monkeypatch.setattr(agents, "all_agents", lambda: [reasonix.agent(), *reasonix_wsl.agents()])


def write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def files(home: Path) -> tuple[Path, Path]:
    return (write(home / ".reasonix" / "config.toml", NATIVE), write(home / ".reasonix" / ".env", ENV))


def cfg(path: Path) -> dict:
    return tomllib.loads(path.read_text())


def own(ref: str) -> str:
    from openprogram.models.gateway.agents.reasonix import own_value
    return own_value(ref)


def test_own_picks_never_read_as_openprograms() -> None:
    from openprogram.models.gateway.agents.reasonix import own_ref, own_value
    for ref in ("native/old", "openrouter/anthropic/claude", "deepseek-flash", "a%2Fb"):
        value = own_value(ref)
        assert "/" not in value and own_ref(value) == ref
    assert own_ref("deepseek/pro") is None


def test_executor_and_planner_list_reasonix_own_models(home, registry) -> None:
    from openprogram.models.gateway.agents import engine, reasonix
    files(home)
    row = engine.status("reasonix")
    model = next(f for f in row["fields"] if f["key"] == "model")
    assert model["withCatalog"] and [o["value"] for o in model["options"]] == [own("native/old"), own("native/other")]
    planner = [value for value, _label in reasonix.planner_options()]
    assert planner[:3] == ["off", own("native/old"), own("native/other")]
    assert planner[3:] == ["deepseek/pro", "deepseek/flash"]


def test_independent_roles_and_restore(home, registry) -> None:
    from openprogram.models.gateway.agents import engine, reasonix
    from openprogram.models.gateway.keys import token_for
    path, env = files(home)
    engine.connect("reasonix", {"model": own("native/old"), "planner": "deepseek/pro"})
    doc = cfg(path)
    assert doc["default_model"] == "native/old" and doc["agent"]["planner_model"] == "openprogram/deepseek/pro"
    assert [p["name"] for p in doc["providers"]] == ["native", "openprogram"]
    assert doc["providers"][1]["default"] == "deepseek/pro"

    engine.connect("reasonix", {"model": "deepseek/flash", "planner": "deepseek/pro"})
    doc = cfg(path)
    assert doc["default_model"] == "openprogram/deepseek/flash"
    assert doc["agent"]["planner_model"] == "openprogram/deepseek/pro"

    # the Executor on Reasonix's own model keeps the Planner's connection
    engine.connect("reasonix", {"model": own("native/other"), "planner": "deepseek/pro"})
    doc = cfg(path)
    assert doc["default_model"] == "native/other" and doc["providers"][1]["name"] == "openprogram"
    assert reasonix._check() == "" and engine.status("reasonix")["config"]["drift"] == []

    # neither role on OpenProgram: its provider, access and key go
    engine.connect("reasonix", {"model": own("native/other"), "planner": ""})
    doc = cfg(path)
    assert [p["name"] for p in doc["providers"]] == ["native"]
    assert doc["default_model"] == "native/other" and doc["agent"]["planner_model"] == "native/other"
    assert doc["desktop"]["provider_access"] == ["native"]
    assert "OPENPROGRAM_REASONIX_API_KEY" not in edit.load("dotenv", env.read_text())

    engine.disconnect("reasonix")
    doc = cfg(path)
    assert doc["default_model"] == "native/other" and doc["agent"]["planner_model"] == "native/other"
    assert [p["name"] for p in doc["providers"]] == ["native"]
    assert env.read_text() == ENV
    assert token_for("reasonix") not in env.read_text()


def test_planner_off_stays_off_and_sync_writes_nothing(home, registry) -> None:
    from openprogram.models.gateway.agents import engine, reasonix
    path, _env = files(home)
    engine.connect("reasonix", {"model": "deepseek/pro"})
    engine.connect("reasonix", {"model": "deepseek/pro", "planner": "deepseek/flash"})
    assert cfg(path)["agent"]["planner_model"] == "openprogram/deepseek/flash"
    engine.connect("reasonix", {"model": "deepseek/pro", "planner": "off"})
    doc = cfg(path)
    assert "planner_model" not in doc.get("agent", {}) and doc["default_model"] == "openprogram/deepseek/pro"
    assert reasonix._check() == "" and engine.status("reasonix")["config"]["drift"] == []
    before, stamp = path.read_text(), path.stat().st_mtime_ns
    for _ in range(3):
        engine.sync("reasonix")
    assert path.read_text() == before and path.stat().st_mtime_ns == stamp
    engine.disconnect("reasonix")
    doc = cfg(path)
    # off is Reasonix's own setting: never put back
    assert doc["default_model"] == "native/old" and "planner_model" not in doc.get("agent", {})


def test_planner_default_puts_back_the_planner_from_before(home, registry) -> None:
    from openprogram.models.gateway.agents import engine
    path, _env = files(home)
    engine.connect("reasonix", {"model": "deepseek/pro", "planner": "deepseek/flash"})
    engine.connect("reasonix", {"model": "deepseek/pro", "planner": ""})
    assert cfg(path)["agent"]["planner_model"] == "native/other"
    engine.disconnect("reasonix")
    assert cfg(path)["agent"]["planner_model"] == "native/other"


def test_native_planner_selections(home, registry) -> None:
    from openprogram.models.gateway.agents import engine, reasonix
    path = write(home / ".reasonix" / "config.toml",
                 'default_model = "deepseek-flash"\n[agent]\nplanner_model = "deepseek-pro"\n')
    engine.connect("reasonix", {"model": own("deepseek-flash"), "planner": "deepseek/pro"})
    assert cfg(path)["agent"]["planner_model"] == "openprogram/deepseek/pro"
    offered = [value for value, _label in reasonix.planner_options()]
    assert own("deepseek-pro") in offered and own("deepseek-flash") in offered
    engine.connect("reasonix", {"model": own("deepseek-flash"), "planner": own("deepseek-pro")})
    doc = cfg(path)
    assert doc["agent"]["planner_model"] == "deepseek-pro" and not doc.get("providers")
    with pytest.raises(engine.AgentConfigError, match="no planner model"):
        engine.connect("reasonix", {"model": own("deepseek-flash"), "planner": own("unknown")})


def test_unknown_own_model_is_refused(home, registry) -> None:
    from openprogram.models.gateway.agents import engine
    path, _env = files(home)
    with pytest.raises(engine.AgentConfigError, match="no model"):
        engine.connect("reasonix", {"model": own("native/missing")})
    assert path.read_text() == NATIVE


def test_key_already_in_env_is_refused(home, registry) -> None:
    from openprogram.models.gateway.agents import engine
    path, env = files(home)
    env.write_text(ENV + "OPENPROGRAM_REASONIX_API_KEY=someone-else\n")
    with pytest.raises(engine.AgentConfigError, match="not created by OpenProgram"):
        engine.connect("reasonix", {"model": "deepseek/pro"})
    assert path.read_text() == NATIVE and env.read_text().endswith("someone-else\n")


def test_repeated_key_blocks_check_and_disconnect(home, registry) -> None:
    from openprogram.models.gateway.agents import engine, reasonix
    path, env = files(home)
    engine.connect("reasonix", {"model": "deepseek/pro"})
    before = path.read_text()
    env.write_text(env.read_text() + "\nexport OPENPROGRAM_REASONIX_API_KEY = later-user-credential\n")
    held = env.read_text()
    assert "repeat" in reasonix._check()
    with pytest.raises(engine.AgentConfigError):
        engine.disconnect("reasonix")
    assert path.read_text() == before and env.read_text() == held


def test_capabilities() -> None:
    from openprogram.models.gateway.agents.reasonix import provider_entry
    entry = provider_entry([
        {"id": "a/vision", "context_window": 128000, "max_tokens": 384000, "vision": True,
         "thinking_levels": ["off", "none", "minimal", "high", "xhigh", "unknown"]},
        {"id": "a/text", "context_window": 32768, "max_tokens": 8192, "vision": False, "input": ["text"]},
        {"id": "a/unknown", "vision": False},
    ], "a/vision", "xhigh", "http://x/v1")
    vision, text, unknown = (entry["model_overrides"][k] for k in ("a/vision", "a/text", "a/unknown"))
    assert vision["supported_efforts"] == ["none", "minimal", "high", "xhigh"] and entry["effort"] == "xhigh"
    assert vision["vision"] is True and vision["max_output_tokens"] == 128000
    assert text == {"reasoning_protocol": "none", "vision": False, "context_window": 32768, "max_output_tokens": 8192}
    assert "vision" not in unknown


# Detection

def _asar(name: str, version: str) -> bytes:
    metadata = json.dumps({"name": name, "version": version}).encode()
    header = json.dumps({"files": {"package.json": {"size": len(metadata), "offset": "0"}}}).encode()
    header_size = (8 + len(header) + 3) & ~3
    archive = bytearray(8 + header_size)
    struct.pack_into("<IIII", archive, 0, 4, header_size, header_size - 4, len(header))
    archive[16:16 + len(header)] = header
    return bytes(archive) + metadata


def test_native_cli_is_asked_again_after_a_failed_probe(tmp_path, monkeypatch) -> None:
    from openprogram.models.gateway.agents import reasonix
    binary = tmp_path / "reasonix"
    binary.write_bytes(b"binary")
    monkeypatch.setattr(reasonix, "go_main_path", lambda path: "reasonix/cmd/reasonix")
    calls = []

    def run(args, **kwargs):
        calls.append(args)
        if len(calls) == 1:
            raise subprocess.TimeoutExpired(args, 2)
        return subprocess.CompletedProcess(args, 0, "reasonix v2.24.0\n", "")
    monkeypatch.setattr(reasonix.subprocess, "run", run)
    assert not reasonix.native_cli(str(binary))
    assert reasonix.native_cli(str(binary)) and reasonix.native_cli(str(binary))
    assert len(calls) == 2  # a confirmed version is kept


def test_native_cli_is_never_run_unless_a_reasonix_go_program(tmp_path, monkeypatch) -> None:
    from openprogram.models.gateway.agents import reasonix
    script = tmp_path / "reasonix.js"
    script.write_text("throw new Error('do not execute npm wrapper')")
    monkeypatch.setattr(reasonix.subprocess, "run", lambda *a, **k: pytest.fail("ran a program that isn't Reasonix's"))
    assert reasonix.go_main_path(str(script)) is None and not reasonix.native_cli(str(script))


@pytest.mark.skipif(shutil.which("go") is None, reason="needs a Go toolchain")
def test_native_cli_requires_a_supported_version(tmp_path) -> None:
    from openprogram.models.gateway.agents import reasonix
    (tmp_path / "cmd" / "reasonix").mkdir(parents=True)
    (tmp_path / "go.mod").write_text("module reasonix\n\ngo 1.21\n")
    for version, want in (("1.18.0", False), ("1.39.4", True), ("2.24.0", True)):
        (tmp_path / "cmd" / "reasonix" / "main.go").write_text(
            'package main\nimport "fmt"\nfunc main() { fmt.Println("reasonix v' + version + '") }\n')
        binary = tmp_path / f"reasonix-{version}"
        subprocess.run(["go", "build", "-buildvcs=false", "-o", str(binary), "./cmd/reasonix"], cwd=tmp_path,
                       check=True, capture_output=True, env={**os.environ, "GOWORK": "off", "GOFLAGS": ""},
                       timeout=300)
        assert reasonix.go_main_path(str(binary)) == "reasonix/cmd/reasonix"
        assert reasonix.native_cli(str(binary)) is want


def test_windows_studio_needs_its_exe(tmp_path, monkeypatch) -> None:
    from openprogram.models.gateway.agents import reasonix
    folder = tmp_path / "Reasonix Studio"
    write(folder / "resources" / "app.asar", "").write_bytes(_asar("reasonix-studio-electron", "2.24.0"))
    monkeypatch.setattr(reasonix.sys, "platform", "win32")
    monkeypatch.setattr(reasonix, "_registry_dirs", lambda: [folder])
    monkeypatch.setattr(reasonix, "find_tool", lambda name: "")
    assert not reasonix.detected()
    (folder / "Reasonix Studio.exe").write_bytes(b"MZ")
    assert reasonix.detected()


def test_studio_dir_from_its_uninstall_entry() -> None:
    from openprogram.models.gateway.agents.reasonix import studio_dir
    assert studio_dir("Reasonix Studio", "2.1.0", "", '"C:\\Apps\\Reasonix Studio\\Reasonix Studio.exe",0') \
        == Path("C:\\Apps\\Reasonix Studio")
    assert studio_dir("Reasonix Studio", "2.1.0", "D:\\Reasonix", "") == Path("D:\\Reasonix")
    assert studio_dir("Reasonix Studio", "1.9.0", "D:\\Reasonix", "") is None


# WSL

PROBE_OUT = """home:/home/me
bin:reasonix /home/me/.local/bin/reasonix
ver:reasonix reasonix v2.24.0
win:/mnt/c C:
route:default via 172.20.0.1 dev eth0 proto kernel
ns:nameserver 10.255.255.254
net:nat
"""


def test_wsl_listing_and_probe() -> None:
    from openprogram.models.gateway.agents import reasonix_wsl as wsl
    listing = "\ufeffUbuntu\r\ndocker-desktop\r\nDebian\r\n".encode("utf-16-le")
    assert wsl.parse_distros(listing) == ["Ubuntu", "Debian"]
    assert wsl.parse_distros(b"Ubuntu\n") == ["Ubuntu"]
    d = wsl.parse_probe("Ubuntu", PROBE_OUT)
    assert (d.home, d.version, d.bin, d.gateway, d.net) == ("/home/me", "2.24.0", "/home/me/.local/bin/reasonix",
                                                             "172.20.0.1", "nat")
    assert wsl.accepts(d)
    # the npm client, and a reasonix on Windows' drive, are not the native CLI
    assert not wsl.accepts(wsl.parse_probe("Ubuntu", PROBE_OUT.replace("v2.24.0", "v1.21.3")))
    windows = PROBE_OUT.replace("/home/me/.local/bin/reasonix", "/mnt/c/Users/me/AppData/Roaming/npm/reasonix")
    assert not wsl.accepts(wsl.parse_probe("Ubuntu", windows))
    assert wsl.parse_probe("Ubuntu", "home:\n") is None


def test_wsl_reasonix_folder_through_a_link() -> None:
    from openprogram.models.gateway.agents import reasonix_wsl as wsl
    d = wsl.parse_probe("Ubuntu", PROBE_OUT + "link:.reasonix /mnt/c/Users/me/.reasonix\n")
    d.root = "\\\\wsl.localhost\\Ubuntu"
    assert str(wsl.reasonix_dir(d)).startswith("C:\\") and wsl.reasonix_dir(d).parts[-1] == ".reasonix"
    assert wsl.parse_probe("Ubuntu", PROBE_OUT + "link:.reasonix\n").link == ""


def test_wsl_networking() -> None:
    from openprogram.models.gateway.agents import reasonix_wsl as wsl
    d = wsl.Distro(name="Ubuntu", net="nat", gateway="172.20.0.1")
    assert not wsl.mirrored(d, "")
    assert wsl.mirrored(wsl.Distro(name="U", net="mirrored"), "")
    assert wsl.mirrored(wsl.Distro(name="U"), "[wsl2]\nnetworkingMode = mirrored # on\n")
    consomme = wsl.Distro(name="U", net="consomme")
    assert wsl.no_relay(consomme, "[wsl2]\nlocalhostForwarding=false\n") and not wsl.no_relay(consomme, "")
    assert "nat networking" in wsl.notice(d, "", "http://172.20.0.1:18100/gateway/openai/v1")
    assert "isn't running" in wsl.notice(wsl.Distro(name="U", net="mirrored"), "", "")


def test_wsl_reasonix_connects_at_its_distro(home, monkeypatch, tmp_path) -> None:
    from openprogram.models.gateway import agents
    from openprogram.models.gateway.agents import engine, reasonix, reasonix_wsl as wsl
    d = wsl.parse_probe("Ubuntu", PROBE_OUT)
    d.root, d.running = str(tmp_path / "wsl"), True
    monkeypatch.setattr(wsl, "distros", lambda: [d])
    monkeypatch.setattr(agents, "all_agents", lambda: [reasonix.agent(), *wsl.agents()])
    engine.connect("reasonix@wsl:Ubuntu", {"model": "deepseek/pro"})
    path = tmp_path / "wsl" / "home" / "me" / ".reasonix" / "config.toml"
    ours = cfg(path)["providers"][0]
    assert ours["base_url"] == "http://172.20.0.1:18100/gateway/openai/v1"
    assert not (home / ".reasonix").exists()
    row = engine.status("reasonix@wsl:Ubuntu")
    assert "WSL Ubuntu" in row["notice"] and "nat networking" in row["notice"]
    engine.disconnect("reasonix@wsl:Ubuntu")
    assert not path.exists()


def test_wsl_refresh_probes_running_distros_only(home, monkeypatch) -> None:
    from openprogram.models.gateway.agents import reasonix_wsl as wsl
    asked = []

    def run(timeout, *args):
        asked.append(args)
        if args == ("-l", "-q"):
            return "Ubuntu\r\nStopped\r\n".encode("utf-16-le")
        if args == ("-l", "--running", "-q"):
            return "Ubuntu\r\n".encode("utf-16-le")
        return PROBE_OUT.encode()
    monkeypatch.setattr(wsl, "_run", run)
    monkeypatch.setattr(wsl, "_root", lambda name: "\\\\wsl.localhost\\" + name)
    monkeypatch.setattr(wsl, "_known", None)
    found = wsl.refresh()
    assert [d.name for d in found] == ["Ubuntu"] and found[0].running
    assert not any("Stopped" in args for args in asked)
    assert [d.name for d in wsl._load()] == ["Ubuntu"]
