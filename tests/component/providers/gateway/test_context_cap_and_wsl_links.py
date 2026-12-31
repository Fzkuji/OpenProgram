"""The longest context told of every model, folders in WSL that are links,
and the model picker's rows that an agent's own list already has.

After yetone/magpie ``internal/settings/settings.go`` (``ContextCap``,
``Capped``), ``internal/provider/models.go`` (``WindowOf``),
``internal/agent/route.go`` (``unknownWindow``), and
``internal/agent/wsl.go`` (``wslLinkPaths``, ``parseProbe``'s ``link:``,
``distro.open``, ``distro.native``, ``place.join``) with ``wsl_link_test.go``
(MIT License, Copyright (c) yetone)."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

GW = "http://127.0.0.1:18100"
KNOWN = {"id": "deepseek/pro", "name": "Pro", "provider": "deepseek", "context_window": 1000000,
         "max_tokens": 200000, "vision": False, "thinking_levels": [], "default_thinking_level": None}
UNKNOWN = {"id": "x/unknown", "name": "Unknown", "provider": "x", "context_window": None, "max_tokens": None,
           "vision": False, "thinking_levels": [], "default_thinking_level": None}


@pytest.fixture
def state(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setattr("openprogram.models.gateway.address.worker_base_url", lambda stable=False: GW)
    return home


def _cap(n: int) -> None:
    from openprogram.state.settings import set_setting
    assert "error" not in (set_setting("harnesses.context_cap", n) or {})


# The setting (magpie ContextCap, Capped)

def test_setting_defaults_to_no_cap(state) -> None:
    """magpie's ContextCap is 0 until the user sets one: nothing is lowered."""
    from openprogram.models.gateway.agents import context_cap
    from openprogram.state.settings import setting_value
    assert setting_value("harnesses.context_cap") == 0
    assert context_cap.cap() == 0
    assert context_cap.capped(1000000) == 1000000
    assert context_cap.unknown_window(200000) == 200000


def test_capped_only_lowers(state) -> None:
    """Capped: no longer than the cap; a shorter window and an unknown one (0)
    are told as they are (magpie Settings.Capped)."""
    from openprogram.models.gateway.agents import context_cap
    from openprogram.state.settings import set_setting
    set_setting("harnesses.context_cap", 128000)
    assert context_cap.capped(1000000) == 128000
    assert context_cap.capped(64000) == 64000
    assert context_cap.capped(0) == 0
    assert context_cap.unknown_window(200000) == 128000


def test_setting_refuses_a_negative_cap(state) -> None:
    from openprogram.state.settings import set_setting, setting_value
    assert "error" in set_setting("harnesses.context_cap", -1)
    assert setting_value("harnesses.context_cap") == 0


# The cap where the gateway's rows are made (magpie Provider.WindowOf)

def test_enabled_rows_carry_the_capped_window(state, monkeypatch) -> None:
    from openprogram.models import listing
    from openprogram.models.gateway import conversion
    listed = [{"provider": "deepseek", "id": "pro", "name": "Pro", "context_window": 1000000, "max_tokens": 200000},
              {"provider": "deepseek", "id": "flash", "name": "Flash", "context_window": 64000, "max_tokens": 8000},
              {"provider": "x", "id": "unknown", "name": "Unknown", "context_window": 0, "max_tokens": 0}]
    monkeypatch.setattr(listing, "list_enabled_models", lambda: [dict(row) for row in listed])
    windows = lambda: {row["id"]: row["context_window"] for row in conversion.enabled_model_refs()}  # noqa: E731
    assert windows() == {"deepseek/pro": 1000000, "deepseek/flash": 64000, "x/unknown": 0}
    _cap(128000)
    assert windows() == {"deepseek/pro": 128000, "deepseek/flash": 64000, "x/unknown": 0}
    # an output above the capped window is cut to it where agents are told one
    from openprogram.models.gateway.agents import model_rows
    pro = next(row for row in conversion.enabled_model_refs() if row["id"] == "deepseek/pro")
    assert model_rows.max_tokens(pro) == 128000


def test_model_rows_window_holds_known_and_unknown_to_the_cap(state) -> None:
    from openprogram.models.gateway.agents import model_rows
    assert model_rows.window(KNOWN) == 1000000 and model_rows.window(UNKNOWN, 200000) == 200000
    assert model_rows.window(UNKNOWN) == 0
    _cap(100000)
    assert model_rows.window(KNOWN) == 100000 and model_rows.window(UNKNOWN, 200000) == 100000
    assert model_rows.window(UNKNOWN, 64000) == 64000 and model_rows.window(UNKNOWN) == 0


# WSL: an agent's folder that is a link in the distro

PROBE = ("home:/home/me\ndir:.claude\nbin:claude /home/me/.local/bin/claude\n"
         "link:.claude /data/claude/\nlink:.claude.json /data/claude.json\nlink:.gemini/skills\nlink:.nope /x\n"
         "win:/mnt/c C:\nroute:default via 172.20.0.1 dev eth0\nnet:nat\n")


def test_the_probe_asks_where_agent_folders_lead() -> None:
    from openprogram.models.gateway.agents import wsl
    script = wsl.probe_script({".claude", ".local/share/miniq"}, {"claude"})
    assert 'readlink -f -- "$p"' in script
    for rel in (".claude", ".claude/skills", ".claude.json", ".local/share/miniq", ".local/share/miniq/skills",
                ".gemini", ".config", ".reasonix"):
        assert f" {rel} " in script or f" {rel};" in script
    wsl.want(dirs=(".claude",))
    found = wsl.parse_probe("Debian", PROBE)
    # a path the probe wasn't asked about is no link of the agents'
    assert found.links == {".claude": "/data/claude", ".claude.json": "/data/claude.json", ".gemini/skills": ""}


def test_open_and_native_follow_a_link(tmp_path) -> None:
    import os
    from openprogram.models.gateway.agents import wsl
    from openprogram.models.gateway.agents.engine import AgentConfigError
    root = str(tmp_path / "distro")
    d = wsl.Distro(name="U", home="/home/me", root=root,
                   links={".claude": "/data/claude", ".gemini": "/mnt/c/Users/me/.gemini", ".kimi": ""})
    inside = d.local("/home/me/.claude/settings.json")
    assert d.open(inside) == Path(root + "/data/claude/settings.json".replace("/", os.sep))
    assert d.native(d.open(inside)) == "/home/me/.claude/settings.json"
    on_c = d.join(".gemini", "antigravity-cli")
    assert str(on_c).replace("\\", "/").endswith("C:/Users/me/.gemini/antigravity-cli")
    assert d.native(on_c) == "/home/me/.gemini/antigravity-cli"
    # a folder that isn't a link is opened as it is; .claudex isn't below .claude
    assert d.join(".claudex") == d.local("/home/me/.claudex")
    assert d.native(d.local("/home/me/.bashrc")) == "/home/me/.bashrc"
    # a link the distro couldn't resolve: nothing is opened through it
    with pytest.raises(ValueError, match="couldn't follow"):
        d.open(d.local("/home/me/.kimi/config.toml"))
    d.require_reach(".claude")
    with pytest.raises(AgentConfigError, match="couldn't follow") as refused:
        d.require_reach(".kimi", "config.toml")
    assert "链接" in refused.value.zh
    assert d.join(".kimi", "config.toml") == d.local("/home/me/.kimi/config.toml")


@pytest.fixture
def linked(state, tmp_path, monkeypatch):
    """A running distro whose ~/.claude and ~/.claude.json lead to /data."""
    from openprogram.models.gateway.agents import wsl
    monkeypatch.setattr("openprogram.models.gateway.conversion.enabled_model_refs", lambda: [
        {"id": "deepseek/deepseek-chat", "name": "DeepSeek Chat", "provider": "deepseek", "context_window": 128000,
         "max_tokens": 64000, "thinking_levels": []}])
    monkeypatch.setattr("openprogram.models.gateway.agents.base.app_bundles", lambda app: [])
    root = tmp_path / "distro"
    (root / "home" / "me").mkdir(parents=True)
    (root / "data" / "claude").mkdir(parents=True)
    wsl.want(dirs=(".claude",))
    found = wsl.parse_probe("Debian", PROBE)
    found.root = str(root)
    monkeypatch.setattr(wsl, "on", lambda: True)
    monkeypatch.setattr(wsl, "running", lambda: {"Debian": found})
    monkeypatch.setattr(wsl, "config", lambda: "")
    monkeypatch.setattr(wsl, "reach", lambda name, base: (True, True))
    chmods: list[str] = []
    monkeypatch.setattr(wsl.Distro, "chmod", lambda self, local: chmods.append(self.native(local)))
    found.chmods = chmods
    return found


def test_claude_code_in_wsl_is_written_where_its_links_lead(linked) -> None:
    from openprogram.models.gateway.agents import claude_code as cc
    from openprogram.models.gateway.agents import engine, find
    row = find("claude_code@wsl:Debian")
    settings = linked.local("/data/claude/settings.json")
    assert row is not None and Path(row.path()) == settings
    engine.connect(row.id, {"model": "deepseek/deepseek-chat"})
    assert json.loads(settings.read_text())["env"]["ANTHROPIC_BASE_URL"].startswith("http://172.20.0.1:18100/")
    assert json.loads(linked.local("/data/claude.json").read_text()) == {cc.ONBOARD_MARK: True}
    assert not linked.local("/home/me/.claude").exists()
    # the file is made the owner's from inside the distro, by the name the agent knows it by
    assert "/home/me/.claude/settings.json" in linked.chmods
    engine.disconnect(row.id)
    assert not settings.exists()


def test_claude_code_in_wsl_refuses_a_link_it_cant_follow(linked) -> None:
    from openprogram.models.gateway.agents import engine
    linked.links[".claude"] = ""
    with pytest.raises(engine.AgentConfigError, match="couldn't follow"):
        engine.connect("claude_code@wsl:Debian", {"model": "deepseek/deepseek-chat"})


def test_desktops_code_tab_finds_a_distros_linked_claude_code(linked, monkeypatch) -> None:
    from openprogram.models.gateway.agents import claude_desktop as cd
    assert cd._distros_code() == [linked.local("/data/claude/settings.json")]


def test_the_picker_drops_gateway_rows_the_field_already_offers() -> None:
    """harness-models.tsx folds a value the model field offers as its own out
    of the "Through OpenProgram" groups (Grok's rows for its own account)."""
    source = (Path(__file__).resolve().parents[4] / "apps" / "web" / "components" / "settings"
              / "third-party-harnesses" / "harness-models.tsx").read_text()
    assert "offered.has(o.value)" in source and "[...beside, ...through]" in source
