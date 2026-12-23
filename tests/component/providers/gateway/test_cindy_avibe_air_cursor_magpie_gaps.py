"""Cindy, Avibe, JetBrains Air (and Air in WSL) and Cursor Private Inference
as magpie has them: after yetone/magpie's ``cindy_folder_test.go``,
``avibe_test.go``, ``air_test.go``, ``air_wsl_test.go``,
``cursorlocal_test.go`` and ``appdir/userdirs_test.go`` (MIT)."""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import pytest

from .test_agents_running_apps_2 import V1, avibe, short_dir, state  # noqa: F401 - fixtures

MODELS = [
    {"id": "deepseek/deepseek-chat", "name": "DeepSeek Chat", "provider": "deepseek", "context_window": 128000,
     "max_tokens": 8192, "vision": False, "reasoning": False, "thinking_levels": []},
    {"id": "openai/gpt-5", "name": "GPT-5", "provider": "openai", "context_window": 400000, "max_tokens": 128000,
     "vision": True, "reasoning": True, "thinking_levels": ["low", "medium", "high"]},
]


@pytest.fixture
def home(tmp_path, monkeypatch) -> Path:
    user = tmp_path / "home"
    user.mkdir()
    monkeypatch.setenv("HOME", str(user))
    monkeypatch.setenv("USERPROFILE", str(user))
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "state"))
    for name in ("XDG_CONFIG_HOME", "APPDATA", "OPENCODE_CONFIG_DIR"):
        monkeypatch.delenv(name, raising=False)
    from openprogram.models.gateway import address, conversion
    monkeypatch.setattr(address, "worker_base_url", lambda stable=False: "http://127.0.0.1:18100")
    monkeypatch.setattr(conversion, "enabled_model_refs", lambda: [dict(m) for m in MODELS])
    return user


def _use(monkeypatch, *built):
    from openprogram.models.gateway import agents
    monkeypatch.setattr(agents, "all_agents", lambda: list(built))
    return built[0]


def _json(path: Path):
    return json.loads(path.read_text())


# Cindy: the folder of the build in use (cindy.go cindyDirs, d5cc99fed)

def _db(folder: Path, name: str, at: float) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_text("")
    os.utime(path, (at, at))


def test_cindy_reads_the_folder_holding_its_database(home, monkeypatch) -> None:
    from openprogram.models.gateway.agents import cindy
    monkeypatch.setattr(sys, "platform", "linux")
    cn, glob = home / ".config" / "Cindy", home / ".config" / "CindyGlobal"
    assert cindy.dirs() == [cn, glob]
    glob.mkdir(parents=True)
    assert cindy.dirs() == [glob, cn]  # there before not there
    # the global build makes the cn build's folder too, for what both share:
    # being there says nothing; its database does
    (cn / "shared-system-skills").mkdir(parents=True)
    _db(glob, "cindy-local-v1.db", time.time() - 100)
    assert cindy.dirs()[0] == glob
    # both written: the newest first
    _db(cn, "cindy-acct.db-wal", time.time())
    assert cindy.dirs()[0] == cn
    _db(glob, "cindy-acct.db", time.time() + 50)
    assert cindy.dirs()[0] == glob


def test_cindy_on_a_mac_takes_the_installed_build(home, monkeypatch) -> None:
    from openprogram.models.gateway.agents import base, cindy
    monkeypatch.setattr(sys, "platform", "darwin")
    support = home / "Library" / "Application Support"
    cn, glob = support / "Cindy", support / "CindyGlobal"
    _db(cn, "cindy-local-v1.db", time.time())
    _db(glob, "cindy-local-v1.db", time.time() - 500)
    monkeypatch.setattr(base, "app_bundles", lambda app: [Path("/Applications/Cindy.app")] if app.bundle_id == "com.xd.cindy" else [])
    assert cindy.dirs()[0] == glob  # the global build is installed, though written longer ago
    monkeypatch.setattr(base, "app_bundles", lambda app: [])
    assert cindy.dirs()[0] == cn


# Avibe (avibe.go)

def test_avibe_reads_a_source_added_by_hand_as_connected(avibe, monkeypatch) -> None:  # noqa: F811
    from openprogram.models.gateway import stash
    from openprogram.models.gateway.agents import avibe as module, engine
    fake, server = avibe
    fake.sources.append({"id": "hand-1", "vendor": "custom", "base_url": V1 + "/"})
    fake._save()
    assert module.wired()
    row = engine.connect("avibe", {})
    assert fake.made == 0 and stash.entry("avibe")["live"] == {"source": "hand-1"}
    assert "Models page" in row["notice"]
    # the kept id is lost: the source at the gateway's address is still found and taken out
    stash.update("avibe", live={"source": "gone"})
    engine.disconnect("avibe")
    assert [s["id"] for s in fake.sources] == ["anthropic-1"]
    assert not module.wired()


def test_avibe_disconnect_by_address_without_a_record(avibe) -> None:  # noqa: F811
    from openprogram.models.gateway.agents import avibe as module
    fake, _server = avibe
    module._disconnect({})  # nothing of OpenProgram's there: nothing asked
    fake.sources.append({"id": "hand-2", "vendor": "custom", "base_url": V1})
    fake._save()
    module._disconnect({})
    assert [s["id"] for s in fake.sources] == ["anthropic-1"]


def test_avibe_is_shown_the_models_picked_for_it(avibe) -> None:  # noqa: F811
    from openprogram.models.gateway.agents import avibe as module, engine
    from openprogram.models.gateway.agents.model_rows import LISTED_KEY
    fake, server = avibe
    assert module.agent().field(LISTED_KEY) is not None and module.agent().switch
    engine.connect("avibe", {})
    asked = len(server.seen)
    engine.connect("avibe", {LISTED_KEY: "openai/gpt-5"})
    assert [b["operation"] for _m, _p, b, _h in server.seen[asked:]] == ["list_sources", "refresh_source"]
    asked = len(server.seen)
    engine.connect("avibe", {LISTED_KEY: "openai/gpt-5"})  # the same picks: nothing asked
    assert len(server.seen) == asked
    assert fake.made == 1


# JetBrains Air (air.go)

@pytest.fixture
def air_home(home, monkeypatch):
    from openprogram.models.gateway.agents import air, opencode
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setattr(opencode, "version", lambda: "1.3.9")
    monkeypatch.setattr(air, "find_tool", lambda name: "/opt/bin/opencode")
    return home


def test_air_notice_says_how_to_install_opencode(air_home, monkeypatch) -> None:
    from openprogram.models.gateway.agents import air
    monkeypatch.setattr(air, "find_tool", lambda name: "")
    said = air.agent().notice()
    assert "isn't installed" in said and air.INSTALL in said


def test_air_takes_its_opencode_file_out_whole(air_home) -> None:
    from openprogram.models.gateway.agents import air, engine
    acp = air.config_path()
    acp.parent.mkdir(parents=True)
    acp.write_text('{"agent_servers": {"Mine": {"command": "x"}}}')
    engine.connect("air", {"model": "deepseek/deepseek-chat"})
    oc = acp.parent / air.OPENCODE_FILE
    doc = _json(oc)
    doc["plugin"] = ["something-added"]  # added since, by hand or by OpenCode
    oc.write_text(json.dumps(doc))
    engine.disconnect("air")
    assert not oc.exists()
    assert _json(acp) == {"agent_servers": {"Mine": {"command": "x"}}}


# Air in WSL (air_wsl.go)

PROBE_OUT = ("home:/home/me\nbin:opencode /home/me/.opencode/bin/opencode\n"
             "route:default via 172.20.0.1 dev eth0\nnet:nat\n")


@pytest.fixture
def wsl(air_home, tmp_path, monkeypatch):
    from openprogram.models.gateway.agents import air_wsl, claude_science_wsl as cs_wsl
    root = tmp_path / "distro"
    (root / "home" / "me").mkdir(parents=True)
    distros = {"Ubuntu-24.04": PROBE_OUT}
    ran: list = []
    monkeypatch.setattr(cs_wsl, "wsl_on", lambda: True)
    monkeypatch.setattr(cs_wsl, "distro_names", lambda *flags: list(distros))
    monkeypatch.setattr(cs_wsl, "science_wsl_run", lambda name, timeout, script, *args: distros[name].encode())
    monkeypatch.setattr(cs_wsl, "wsl_run", lambda timeout, *args: ran.append(args) or b"")
    monkeypatch.setattr(cs_wsl, "wsl_config", lambda: "")
    monkeypatch.setattr(cs_wsl.Distro, "local", lambda self, linux: root / self.name / linux.lstrip("/"))
    monkeypatch.setitem(air_wsl._state, "at", 0.0)
    (root / "Ubuntu-24.04" / "home" / "me").mkdir(parents=True)
    return root, distros, ran


def test_air_ide_adds_an_agent_per_wsl_distro(wsl, air_home, monkeypatch) -> None:
    from openprogram.models.gateway.agents import air_ide, air_wsl, engine
    root, distros, ran = wsl
    _use(monkeypatch, air_ide.agent())
    acp = air_ide.config_path()
    acp.parent.mkdir(parents=True)
    acp.write_text('{"agent_servers": {"Goose": {"command": "goose", "args": ["acp"]}}}')
    engine.connect("air_ide", {"model": "deepseek/deepseek-chat"})
    servers = _json(acp)["agent_servers"]
    entry = servers["OpenProgram (WSL Ubuntu-24.04)"]
    distro = root / "Ubuntu-24.04"
    assert servers["OpenProgram"]["command"] == os.path.abspath("/opt/bin/opencode") and servers["Goose"]["command"] == "goose"
    assert entry == {"command": str(distro / "home/me/.opencode/bin/opencode"), "args": ["acp"],
                     "env": {"OPENCODE_CONFIG": "/home/me/.jetbrains/openprogram-opencode.json"}}
    cfg = distro / "home" / "me" / ".jetbrains" / "openprogram-opencode.json"
    doc = _json(cfg)
    options = doc["provider"]["openprogram"]["options"]
    assert options["baseURL"] == "http://172.20.0.1:18100/gateway/openai/v1"
    assert doc["model"] == doc["small_model"] == "openprogram/deepseek/deepseek-chat"
    assert doc["enabled_providers"] == ["openprogram"]
    assert any(args[-3:] == ("chmod", "go-rwx", "/home/me/.jetbrains/openprogram-opencode.json") for args in ran)
    assert engine.status("air_ide")["config"]["drift"] == []

    # the gateway's address in the distro changes: the row says so, a sync follows it
    doc["provider"]["openprogram"]["options"]["baseURL"] = "http://10.9.9.9:1/gateway/openai/v1"
    cfg.write_text(json.dumps(doc))
    assert engine.status("air_ide")["config"]["drift"] == ["WSL Ubuntu-24.04: provider.openprogram.options.baseURL"]
    engine.sync("air_ide")
    assert _json(cfg)["provider"]["openprogram"]["options"]["baseURL"] == "http://172.20.0.1:18100/gateway/openai/v1"

    # a distro found since gets its entry once, at a sync
    distros["Debian"] = PROBE_OUT
    (root / "Debian" / "home" / "me").mkdir(parents=True)
    monkeypatch.setitem(air_wsl._state, "at", 0.0)
    engine.sync("air_ide")
    assert "OpenProgram (WSL Debian)" in _json(acp)["agent_servers"]

    # off: every distro's entry and config go, the user's agent stays
    engine.disconnect("air_ide")
    assert _json(acp) == {"agent_servers": {"Goose": {"command": "goose", "args": ["acp"]}}}
    assert not cfg.exists() and not (root / "Debian" / "home/me/.jetbrains/openprogram-opencode.json").exists()


def test_air_wsl_addresses(wsl, air_home, monkeypatch) -> None:
    from openprogram.models.gateway.agents import air_ide, air_wsl, claude_science_wsl as cs_wsl, engine
    _use(monkeypatch, air_ide.agent())
    [place] = air_wsl.places()
    at = engine.wiring(air_ide.agent(), {"model": "deepseek/deepseek-chat"})
    own = "http://127.0.0.1:18100/gateway/openai/v1"
    assert air_wsl.base(place, at, "") == "http://172.20.0.1:18100/gateway/openai/v1"
    # wslinfo said nat: .wslconfig doesn't change that; with no wslinfo it says
    assert air_wsl.base(place, at, "[wsl2]\nnetworkingMode=mirrored\n") != own
    unknown = cs_wsl.parse_probe("X", "home:/home/me\nroute:default via 172.20.0.1 dev eth0\n")
    assert air_wsl.base(air_wsl.Place(unknown, "/usr/bin/opencode"), at, "[wsl2]\nnetworkingMode=mirrored\n") == own
    mirrored = cs_wsl.parse_probe("X", "home:/home/me\nnet:mirrored\nroute:default via 172.20.0.1 dev eth0\n")
    assert air_wsl.base(air_wsl.Place(mirrored, "/usr/bin/opencode"), at, "") == own
    # no OpenCode there, or a name an entry can't have: no entry
    distro, opencode = air_wsl.parse("X", "home:/home/me\n")
    assert opencode == "" and distro.home == "/home/me"
    assert air_wsl.Place(distro, "").bin == "opencode"


def test_air_wsl_nothing_off_windows(air_home, monkeypatch) -> None:
    from openprogram.models.gateway.agents import air_wsl, claude_science_wsl as cs_wsl
    monkeypatch.setattr(cs_wsl, "wsl_on", lambda: False)
    assert air_wsl.places() == []


# Cursor Private Inference (cursorlocal.go)

def test_cursor_local_looks_in_the_desktops_downloads_folder(home, monkeypatch) -> None:
    from openprogram.models.gateway.agents import cursor_local
    monkeypatch.setattr(sys, "platform", "linux")
    (home / ".config").mkdir()
    (home / ".config" / "user-dirs.dirs").write_text('XDG_DOWNLOAD_DIR="$HOME/下载"\n')
    roots = cursor_local.roots()
    assert roots.index(home / "下载") < roots.index(home / "Downloads")
    found = home / "下载" / "Cursor_Private_Inference-3.24.9-x86_64.AppImage"
    found.parent.mkdir()
    found.write_text("")
    assert cursor_local.find_app(roots) == str(found)


def test_user_folders(home, monkeypatch) -> None:
    from openprogram.models.gateway.agents import user_folders as uf
    assert uf.xdg_value(home, '"$HOME/Téléchargements"') == str(home / "Téléchargements")
    assert uf.xdg_value(home, '"/data/dl"') == str(Path("/data/dl"))
    assert uf.xdg_value(home, '"$HOME"') == str(home)
    assert uf.xdg_value(home, '"/a\\"b"') == str(Path('/a"b'))
    for bad in ("$HOME/x", '"x/y"', '"$XDG/x"', '"'):
        assert uf.xdg_value(home, bad) == ""
    monkeypatch.setattr(sys, "platform", "linux")
    assert uf.downloads(home) == home / "Downloads"
    cfg = home / "cfg"
    cfg.mkdir()
    monkeypatch.setenv("XDG_CONFIG_HOME", str(cfg))
    (cfg / "user-dirs.dirs").write_text('# x\nXDG_DOWNLOAD_DIR="$HOME/a"\nXDG_DOWNLOAD_DIR="$HOME/b"\n')
    assert uf.downloads(home) == home / "b"  # the last one wins
    monkeypatch.setattr(sys, "platform", "darwin")
    assert uf.downloads(home) == home / "Downloads"
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(uf, "known_folder", lambda kind: (r"D:\Downloads", str(home)))
    assert uf.downloads(home) == Path(r"D:\Downloads")
    monkeypatch.setattr(uf, "known_folder", lambda kind: (r"D:\Downloads", r"C:\Users\other"))
    assert uf.downloads(home) == home / "Downloads"  # another profile's


def test_cursor_local_launch_notice_and_effort(home, monkeypatch) -> None:
    from openprogram.models.gateway.agents import cursor_local, engine, userenv
    from openprogram.models.gateway.agents.model_rows import LISTED_KEY
    from openprogram.models.gateway.keys import token_for
    agent = _use(monkeypatch, cursor_local.agent())
    monkeypatch.setattr(cursor_local, "installed_app", lambda: "/Applications/CPI.app/Contents/MacOS/Cursor")
    monkeypatch.setattr(userenv, "set_user_env", lambda names, env, file: None)
    base = "http://127.0.0.1:18100/gateway/openai/v1"
    at = engine.wiring(agent, {})
    assert agent.launch(at) == cursor_local.launch_command("/Applications/CPI.app/Contents/MacOS/Cursor", base,
                                                           token_for("cursor_local"))
    assert agent.field(LISTED_KEY) is not None
    assert cursor_local.effort_choices() == []  # off: none offered
    engine.connect("cursor_local", {})
    said = agent.notice()
    assert f"set the base URL to {base} and the key to {token_for('cursor_local')}" in said
    assert cursor_local.effort_choices() == [("", "default"), ("low", "low"), ("medium", "medium"), ("high", "high")]
    engine.connect("cursor_local", {LISTED_KEY: "deepseek/deepseek-chat"})
    assert cursor_local.effort_choices() == []  # no model its list shows reasons
    monkeypatch.setattr(cursor_local, "installed_app", lambda: "")
    assert agent.launch(at) == ""
