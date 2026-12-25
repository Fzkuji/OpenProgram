"""Claude Science as magpie has it now: a connect always restarts its daemon,
its model menu lists the models picked for it, its row gives the command
that starts it from a shell, and its daemons in WSL distros are started
there. After yetone/magpie's ``internal/agent/claudescience_test.go``,
``claudescience_wsl_test.go`` and ``internal/gateway/science_test.go`` (MIT
License, Copyright (c) yetone)."""
from __future__ import annotations

import os
import subprocess

import pytest

from tests.component.providers.gateway.test_agent_science_t3_maus import (  # noqa: F401 - fixtures
    GW, FakeScience, home, science,
)


def _keyed() -> str:
    from openprogram.models.gateway.keys import path_key, token_for
    return f"{GW}/gateway/agent/{path_key(token_for('claude-science'))}/anthropic"


# A connect always restarts its daemon

def test_connect_cuts_off_a_running_session(science) -> None:
    from openprogram.models.gateway.agents import claude_science as cs
    from openprogram.models.gateway.agents import engine
    science.daemon = {"active_frames": 2, "active_conversations": 1, "launch_context": "app-child"}
    engine.connect(cs.ID, {"model": "gateway-test/m1"})
    assert science.calls == ["status", "stop", "serve --detached --no-browser --port 8123", "status"]
    assert science.base() == _keyed()
    assert "cut off" in engine.status(cs.ID)["notice"]
    # the daemon it started, on this address, is left as it is
    science.calls = []
    cs.on(True, _keyed())
    assert science.calls == ["status"]


# Its model menu: the models picked for it

def test_model_menu_lists_only_the_models_picked(science) -> None:
    from openprogram.models.gateway import science as gw_science
    from openprogram.models.gateway.agents import claude_science as cs
    from openprogram.models.gateway.agents import engine
    from openprogram.models.gateway.agents.model_rows import LISTED_KEY
    row = engine.status(cs.ID)
    assert any(f["key"] == LISTED_KEY and f.get("multi") for f in row["fields"])
    # none picked: every enabled model
    assert len(gw_science.models_list()["data"]) == 2
    engine.connect(cs.ID, {"model": "gateway-test/m1", LISTED_KEY: "gateway-test/deepseek-v4-pro"})
    listed = gw_science.models_list()["data"]
    assert [gw_science.aliased(m["id"]) for m in listed] == ["gateway-test/deepseek-v4-pro"]
    assert listed[0]["display_name"] == "Deepseek-v4-pro"
    # one not listed is still found by its alias, which it may keep
    alias = gw_science.ALIAS + gw_science.alias_number("gateway-test/m1")
    assert gw_science.find_model(alias)["display_name"] == "M One"
    # a model the gateway doesn't serve goes to the one it was connected with
    assert gw_science.turn("claude-opus-5", {}) == "gateway-test/m1"


def test_shown_rows_fall_back_to_the_first_listed(home, monkeypatch) -> None:
    from openprogram.models.gateway import science as gw_science
    monkeypatch.setattr(gw_science, "_connected_values", lambda: {"listed_models": "gateway-test/deepseek-v4-pro"})
    assert gw_science.turn("claude-haiku-4", {}) == "gateway-test/deepseek-v4-pro"


# The command that starts it from a shell

def test_launch_command(science) -> None:
    from openprogram.models.gateway.agents import claude_science as cs
    from openprogram.models.gateway.agents import engine
    assert cs.science_launch("/Applications/Claude Science.app/bin/claude-science", "http://x", windows=False) == (
        "'/Applications/Claude Science.app/bin/claude-science' stop; "
        "ANTHROPIC_BASE_URL=http://x '/Applications/Claude Science.app/bin/claude-science' serve --detached")
    assert cs.science_launch("C:\\it's\\claude-science.exe", "http://x", windows=True) == (
        "& 'C:\\it''s\\claude-science.exe' stop; $env:ANTHROPIC_BASE_URL=\"http://x\"; "
        "& 'C:\\it''s\\claude-science.exe' serve --detached")
    assert engine.status(cs.ID)["launch"] == ""
    engine.connect(cs.ID, {"model": "gateway-test/m1"})
    launch = engine.status(cs.ID)["launch"]
    assert launch == cs.science_launch("/bin/claude-science", _keyed(), windows=os.name == "nt")


# Its daemons in WSL distros

class FakeWSL:
    """A distro's claude-science and its relay, as OpenProgram runs them through wsl.exe."""

    def __init__(self, science: FakeScience) -> None:
        self.science = science
        self.relay: list[str] = []
        self.broken = ""

    def run(self, name, _timeout, script, *args):
        from openprogram.models.gateway.agents import claude_science_wsl as w
        assert name == "Ubuntu"
        if script == w.RELAY_SCRIPT:
            if self.broken:
                raise subprocess.CalledProcessError(3, "wsl.exe", output=(self.broken + "\n").encode())
            self.relay.append(f"{args[0]} {args[1]}")
            return b""
        assert script == w.SCRIPT, script
        env = {"ANTHROPIC_BASE_URL": args[0]} if args[0] else {}
        return self.science.run(env, "claude-science", *args[1:])


@pytest.fixture
def distro(home, monkeypatch, tmp_path):
    from openprogram.models.gateway.agents import claude_science as cs
    from openprogram.models.gateway.agents import claude_science_wsl as w
    root = tmp_path / "wsl"
    found = w.Distro(name="Ubuntu", home="/home/me", root=str(root), bin="/home/me/.local/bin/claude-science",
                     net="nat", gateway="172.17.32.1")
    folder = found.local("/home/me") / ".claude-science"
    folder.mkdir(parents=True)
    fake = FakeWSL(FakeScience(folder))
    fake.science.lock()
    up = {"Ubuntu": found}
    monkeypatch.setattr(w, "wsl_on", lambda: True)
    monkeypatch.setattr(w, "running", lambda: dict(up))
    monkeypatch.setattr(w, "science_wsl_run", fake.run)
    monkeypatch.setattr(w, "reach", lambda _name, _base: (True, True))
    monkeypatch.setattr(w, "_keepers", {})
    monkeypatch.setattr(cs, "WAIT", 1.0)
    # this machine has none: nothing of it may be run
    monkeypatch.setattr(cs, "science_bin", lambda: "")
    monkeypatch.setattr(cs, "science_run", lambda *a: pytest.fail(f"ran here: {a}"))
    fake.up, fake.distro = up, found
    return fake


def test_probe_and_wslconfig() -> None:
    from openprogram.models.gateway.agents import claude_science_wsl as w
    found = w.parse_probe("Ubuntu", "home:/home/me/\nbin:claude-science /home/me/.local/bin/claude-science\n"
                                    "net:nat\nroute:default via 172.20.0.1 dev eth0 proto kernel\n")
    assert (found.home, found.bin, found.net, found.gateway) == (
        "/home/me", "/home/me/.local/bin/claude-science", "nat", "172.20.0.1")
    assert not w.parse_probe("Debian", "home:/root\nroute:default dev eth0\n").bin
    cfg = "[wsl2]\nnetworkingMode = \"mirrored\" # on\n[experimental]\nlocalhostForwarding=false\n"
    assert w.wsl_setting(cfg, "networkingMode") == ("mirrored", True)
    assert w.wsl_setting(cfg, "localhostForwarding") == ("", False)
    assert w.Distro("a", net="").mirrored(cfg) and not w.Distro("a", net="nat").mirrored(cfg)
    assert w.Distro("a", net="consomme").no_relay("[wsl2]\nlocalhostForwarding=0\n")
    assert not w.Distro("a", net="mirrored").no_relay("[wsl2]\nlocalhostForwarding=false\n")
    assert w.mark_path("Ubuntu:24.04/x").name == "claude-science-wsl-Ubuntu_24.04_x.json"
    assert w.decode("Ubuntu\r\n".encode("utf-16-le")).strip() == "Ubuntu"


def test_no_wsl_rows_off_windows(home, monkeypatch) -> None:
    from openprogram.models.gateway.agents import claude_science_wsl as w
    monkeypatch.setattr(w, "wsl_run", lambda *a: pytest.fail("wsl.exe run"))
    assert w.agents() == [] and w.running() == {}


def test_claude_science_in_wsl_under_nat(distro, monkeypatch) -> None:
    from openprogram.models.gateway.agents import claude_science as cs
    from openprogram.models.gateway.agents import claude_science_wsl as w
    from openprogram.models.gateway.agents import engine
    row_id = "claude-science@wsl:Ubuntu"
    row = engine.status(row_id)
    assert row["installed"] and not row["config"]["applied"] and row["label"] == "Claude Science · WSL Ubuntu"
    engine.connect(row_id, {"model": "gateway-test/m1"})
    # the relay's end in the distro, the key Claude Science's own, in its path
    assert distro.science.base() == _keyed()
    assert distro.relay == ["18100 172.17.32.1:18100"]
    assert distro.science.calls == ["status", "stop", "serve --detached --no-browser --port 8123", "status"]
    row = engine.status(row_id)
    assert row["config"]["applied"] and "Claude account" in row["notice"] and not row["config"]["error"]
    assert row["launch"] == "" and w.note_path("Ubuntu").exists() and not cs.daemon_path().exists()

    # WSL restarted: no daemon and no relay; the keeper starts both
    distro.science.running, distro.science.calls, distro.relay = False, [], []
    distro.science.lock()
    w.host(distro.distro, "").keep_once()
    assert distro.science.running and distro.science.base() == _keyed() and len(distro.relay) == 1
    # its own daemon running: the relay is readied each time status is asked
    distro.science.calls, distro.relay = [], []
    w._keepers["Ubuntu"].asked = 0.0
    w.host(distro.distro, "").keep_once()
    assert distro.science.calls == ["status"] and len(distro.relay) == 1

    # the firewall keeps WSL out: said, with the rule that lets it in
    w._reached.clear()
    monkeypatch.setattr(w, "reach", lambda _name, _base: (False, True))
    assert "New-NetFirewallRule" in engine.status(row_id)["config"]["error"]
    w._reached.clear()
    monkeypatch.setattr(w, "reach", lambda _name, _base: (True, True))
    assert not engine.status(row_id)["config"]["error"]

    # disconnected: running without the variable, the relay stopped
    distro.science.calls, distro.relay = [], []
    engine.disconnect(row_id)
    assert distro.science.running and distro.science.base() is None
    assert distro.relay == ["18100 "] and not w.note_path("Ubuntu").exists()


def test_claude_science_in_wsl_without_socat(distro) -> None:
    from openprogram.models.gateway.agents import engine
    distro.broken = "socat isn't installed in the distro (sudo apt install socat)"
    with pytest.raises(engine.AgentConfigError, match="socat isn't installed"):
        engine.connect("claude-science@wsl:Ubuntu", {"model": "gateway-test/m1"})
    assert not engine.status("claude-science@wsl:Ubuntu")["config"]["applied"]


def test_claude_science_in_wsl_mirrored(distro) -> None:
    from openprogram.models.gateway.agents import engine
    distro.distro.net = "mirrored"
    engine.connect("claude-science@wsl:Ubuntu", {"model": "gateway-test/m1"})
    assert distro.science.base() == _keyed() and distro.relay == []


def test_claude_science_in_a_stopped_wsl(distro) -> None:
    """A distro stopped since its daemon was started keeps its row, and is
    disconnected without being started."""
    from openprogram.models.gateway.agents import claude_science_wsl as w
    from openprogram.models.gateway.agents import engine
    import dataclasses
    import json
    engine.connect("claude-science@wsl:Ubuntu", {"model": "gateway-test/m1"})
    distro.up.clear()
    distro.science.calls, distro.relay = [], []
    assert [(a.id, a.keep) for a in w.agents()] == [("claude-science@wsl:Ubuntu", None)]
    w.seen_path().write_text(json.dumps([dataclasses.asdict(distro.distro)]))
    engine.disconnect("claude-science@wsl:Ubuntu")
    assert distro.science.calls == [] and distro.relay == [] and not w.note_path("Ubuntu").exists()
    assert not engine.status("claude-science@wsl:Ubuntu")["config"]["applied"]


def test_probe_keeps_the_distros_seen(home, monkeypatch) -> None:
    """The running distros are probed through wsl.exe; one with claude-science
    keeps its row while it is stopped, and goes once it is uninstalled."""
    from openprogram.models.gateway.agents import claude_science_wsl as w
    installed = ["Ubuntu", "Debian"]
    up = ["Ubuntu", "Debian"]

    def run(_timeout, *args):
        if args[:2] == ("-l", "-q"):
            names = up if "--running" in args else installed
            return "\r\n".join(names).encode("utf-16-le")
        name = args[1]
        if name == "Ubuntu":
            return b"home:/home/me\nbin:claude-science /home/me/.local/bin/claude-science\nnet:nat\n"
        return b"home:/root\n"
    monkeypatch.setattr(w, "wsl_run", run)
    monkeypatch.setattr(w, "wsl_on", lambda: True)
    monkeypatch.setattr(w, "_state", {"at": 0.0, "distros": {}, "busy": False})
    found = w.refresh()
    assert set(found) == {"Ubuntu", "Debian"} and found["Ubuntu"].bin and not found["Debian"].bin
    assert [a.id for a in w.agents()] == ["claude-science@wsl:Ubuntu"]
    up.clear()
    w.refresh()
    assert [a.id for a in w.agents()] == ["claude-science@wsl:Ubuntu"]
    installed.remove("Ubuntu")
    w.refresh()
    assert w.agents() == []
