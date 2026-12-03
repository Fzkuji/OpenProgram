"""WSL's networking as OpenProgram meets it on Windows: Windows' address on a
bridged distro's LAN, the WSL via found where a firewall keeps WSL off
vEthernet (WSL), and Claude Science's folder followed where a link leads,
after yetone/magpie ``internal/wslrun/hostat_test.go``, ``wslrun_test.go``,
``internal/agent/wsl_bridged_test.go``, ``wsl_net_test.go``,
``wsl_nat_test.go``, ``wsl_links_test.go`` and ``claudescience_wsl_test.go``
(MIT License, Copyright (c) yetone). wsl.exe and ipconfig are faked."""
from __future__ import annotations

import asyncio
import ipaddress
import json
import time
from pathlib import Path

import pytest

WSL_NET = ipaddress.IPv4Interface("172.17.32.1/20")      # NAT's vEthernet (WSL)
BRIDGE = ipaddress.IPv4Interface("192.168.9.23/24")      # vEthernet (WSL_Bridge_Switch)

IPCONFIG = """
Windows IP Configuration


Wireless LAN adapter WLAN:

   IPv4 Address. . . . . . . . . . . : 192.168.1.20
   Subnet Mask . . . . . . . . . . . : 255.255.255.0
   Default Gateway . . . . . . . . . : 192.168.1.1

Ethernet adapter vEthernet (Default Switch):

   IPv4 Address. . . . . . . . . . . : 172.29.0.1
   Subnet Mask . . . . . . . . . . . : 255.255.240.0

Ethernet adapter Bluetooth Network Connection:

   Media State . . . . . . . . . . . : Media disconnected

Ethernet adapter vEthernet (WSL (Hyper-V firewall)):

   Link-local IPv6 Address . . . . . : fe80::1%45
   IPv4-Adresse  . . . . . . . . . . : 172.17.32.1(Bevorzugt)
   Subnetzmaske  . . . . . . . . . . : 255.255.240.0
   Autoconfiguration IPv4 Address. . : 169.254.3.4
   Subnet Mask . . . . . . . . . . . : 255.255.0.0
"""


@pytest.fixture
def net(tmp_path, monkeypatch):
    """Windows on its WSL networks, with the via kept under a test's state."""
    from openprogram.models.gateway.agents import wsl_net
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(wsl_net, "on", lambda: True)
    monkeypatch.setattr(wsl_net, "nets", lambda: [WSL_NET])
    monkeypatch.setattr(wsl_net, "_ipconfig", lambda: IPCONFIG)
    monkeypatch.setattr(wsl_net, "_via_state", {"at": 0.0, "path": "", "via": [], "trying": []})
    monkeypatch.setattr(wsl_net, "_answers", {})
    monkeypatch.setattr(wsl_net, "watchers", [])
    monkeypatch.setattr("openprogram.models.gateway.address.worker_base_url",
                        lambda stable=False: "http://127.0.0.1:18100")
    return wsl_net


# Where a distro reaches Windows (wslrun.HostAt)

def test_host_at_follows_the_networking_mode() -> None:
    from openprogram.models.gateway.agents import wsl_net
    nets = [WSL_NET, BRIDGE]
    # NAT: the next hop is Windows' own address on vEthernet (WSL)
    assert wsl_net.host_at("nat", "172.17.32.1", nets) == "172.17.32.1"
    # bridged: the LAN's router; Windows is at its address on the bridge
    assert wsl_net.host_at("bridged", "192.168.9.1", nets) == "192.168.9.23"
    assert wsl_net.host_at("", "192.168.9.1", nets) == "192.168.9.23"
    # where 127.0.0.1 is Windows', there is no address to name
    for mode in ("mirrored", "consomme", "VirtioProxy"):
        assert wsl_net.host_at(mode, "198.18.0.2", nets) == ""
    # a next hop on no WSL network, or on two, is kept
    assert wsl_net.host_at("bridged", "10.0.0.1", nets) == "10.0.0.1"
    twice = [BRIDGE, ipaddress.IPv4Interface("192.168.9.40/24")]
    assert wsl_net.host_at("bridged", "192.168.9.1", twice) == "192.168.9.1"
    assert wsl_net.host_at("nat", "", nets) == "" and wsl_net.host_at("nat", "not-an-ip", nets) == "not-an-ip"


def test_adapters_and_the_addresses_a_via_is_looked_for_among(net) -> None:
    adapters = net.parse_adapters(IPCONFIG)
    assert [str(n) for _, n in adapters] == ["192.168.1.20/24", "172.29.0.1/20", "172.17.32.1/20"]
    assert net.parse_ipconfig(IPCONFIG) == [WSL_NET]
    # the LAN first, other vEthernet adapters last, never WSL's own
    assert net._candidates() == ["192.168.1.20", "172.29.0.1"]


def test_a_bridged_distro_is_pointed_at_windows_on_the_bridge(net, monkeypatch) -> None:
    from openprogram.models.gateway.agents import claude_science_wsl, reasonix_wsl, wsl
    monkeypatch.setattr(net, "nets", lambda: [WSL_NET, BRIDGE])
    probe = "home:/home/me\nroute:default via 192.168.9.1 dev eth0\nnet:bridged\n"
    distro = wsl.parse_probe("Ubuntu", probe)
    assert distro.gateway == "192.168.9.23"
    assert distro.base("http://127.0.0.1:18100/gateway/anthropic", "") == "http://192.168.9.23:18100/gateway/anthropic"
    assert claude_science_wsl.parse_probe("Ubuntu", probe).gateway == "192.168.9.23"
    found = reasonix_wsl.parse_probe("Ubuntu", probe)
    assert found.gateway == "192.168.9.23"
    assert reasonix_wsl._v1_at(found, "http://127.0.0.1:18100/gateway/openai/v1", "") == \
        "http://192.168.9.23:18100/gateway/openai/v1"
    # consomme's default route is Windows' next hop, never Windows
    assert reasonix_wsl.parse_probe("U", "home:/root\nroute:default via 198.18.0.2 dev eth0\nnet:consomme\n").gateway == ""
    assert claude_science_wsl.parse_probe("U", "home:/root\nns:nameserver 172.17.32.1\n").gateway == "172.17.32.1"


# The WSL via (wslrun.Via, gateway.WSLVia, distro.host)

def test_the_via_is_kept_and_taken_under_nat_alone(net) -> None:
    from openprogram.models.gateway.agents import wsl
    woken = []
    net.watchers.append(lambda: woken.append(1))
    assert net.via() == ([], [])
    net.set_via(["192.168.1.20", "0.0.0.0", "bad"], ["172.29.0.1", "172.29.0.1"])
    assert net.via_path().read_text() == "192.168.1.20\ntry 172.29.0.1\n" and woken == [1]
    net._via_state["at"] = 0.0
    assert net.via() == (["192.168.1.20"], ["172.29.0.1"])
    assert net.on_wsl_net("http://172.17.32.1:18100/gateway") and net.on_wsl_net("http://192.168.1.20:18100")
    assert not net.on_wsl_net("http://172.29.0.1:18100") and not net.on_wsl_net("http://example.com")
    nat = wsl.parse_probe("Ubuntu", "home:/home/me\nroute:default via 172.17.32.1 dev eth0\nnet:nat\n")
    assert nat.host() == "192.168.1.20"
    assert nat.base("http://127.0.0.1:18100/gateway/x", "") == "http://192.168.1.20:18100/gateway/x"
    bridged = wsl.Distro(name="B", home="/root", net="bridged", gateway="172.17.32.1")
    assert bridged.host() == "172.17.32.1"
    # a next hop on no WSL network is the user's own
    assert wsl.Distro(name="O", home="/root", net="nat", gateway="10.1.1.1").host() == "10.1.1.1"
    net.set_via([], [])
    assert not net.via_path().exists() and nat.host() == "172.17.32.1"


def _asker(answers: dict[str, bool], asked: list[str]):
    def ask(name: str, base: str) -> tuple[bool, bool]:
        asked.append(base)
        return answers.get(base, False), True
    return ask


def test_a_via_is_found_where_the_firewall_keeps_wsl_out(net, monkeypatch) -> None:
    listened, moved = [], []
    monkeypatch.setattr(net, "via_listening", lambda ip: listened.append((ip, net.via())) or True)
    monkeypatch.setattr(net, "rewire", lambda left: moved.append(left) or [])
    asked: list[str] = []
    # vEthernet (WSL) shut, the Default Switch's shut too, the LAN's open
    ask = _asker({"http://192.168.1.20:18100": True}, asked)
    net.find_via("Ubuntu", "172.17.32.1", "http://172.17.32.1:18100", ask)
    assert net.via() == (["192.168.1.20"], [])
    # every candidate is listened at while one is asked after
    assert listened[0] == ("192.168.1.20", ([], ["192.168.1.20", "172.29.0.1"]))
    assert asked == ["http://192.168.1.20:18100"] and moved == [{"172.17.32.1"}]

    # another agent's ask finds the via answering: nothing changes
    asked.clear(), moved.clear()
    net.find_via("Ubuntu", "172.17.32.1", "http://172.17.32.1:18100", ask)
    assert asked == ["http://192.168.1.20:18100"] and moved == [] and net.via()[0] == ["192.168.1.20"]

    # the via shut, the WSL network's address answers again: the via goes
    asked.clear()
    ask = _asker({"http://172.17.32.1:18100": True}, asked)
    net.find_via("Ubuntu", "172.17.32.1", "http://192.168.1.20:18100", ask)
    assert asked == ["http://172.17.32.1:18100"] and net.via() == ([], []) and moved == [{"192.168.1.20"}]
    assert not net.via_path().exists()

    # nothing answers anywhere: the vias stay as they were, nothing tried
    moved.clear()
    net.find_via("Ubuntu", "172.17.32.1", "http://172.17.32.1:18100", _asker({}, []))
    assert net.via() == ([], []) and moved == []


def test_a_shut_reach_starts_the_search_only_under_nat(net, monkeypatch) -> None:
    started = []
    monkeypatch.setattr(net, "find_via_later", lambda *a: started.append(a[:3]))
    ask = _asker({}, [])
    shut = "http://172.17.32.1:18100"
    net.shut_from("Ubuntu", shut, "172.17.32.1", "nat", False, True, ask)
    net.shut_from("Ubuntu", shut, "172.17.32.1", "nat", False, False, ask)       # couldn't tell
    net.shut_from("Ubuntu", shut, "172.17.32.1", "nat", True, True, ask)        # answers
    net.shut_from("Ubuntu", shut, "172.17.32.1", "bridged", False, True, ask)   # Windows on the bridge
    net.shut_from("Ubuntu", "http://10.0.0.5:18100", "10.0.0.5", "nat", False, True, ask)  # not WSL's
    assert started == [("Ubuntu", "172.17.32.1", shut)]


def test_a_connected_row_says_the_firewall_and_looks_for_a_via(net, monkeypatch) -> None:
    from openprogram.models.gateway.agents import wsl
    started = []
    monkeypatch.setattr(net, "find_via_later", lambda *a: started.append(a[:3]))
    monkeypatch.setattr(wsl, "reach", lambda name, base: (False, True))
    distro = wsl.Distro(name="Ubuntu", home="/home/me", net="nat", gateway="172.17.32.1")
    monkeypatch.setattr(wsl, "config", lambda: "")
    assert wsl.check(distro, "Claude Code · WSL Ubuntu", "http://127.0.0.1:18100") == ""  # asked in the background
    for _ in range(200):
        if net._answers.get("wsl Ubuntu http://172.17.32.1:18100", (0, 0, True))[2] is False:
            break
        time.sleep(0.01)
    said = wsl.check(distro, "Claude Code · WSL Ubuntu", "http://127.0.0.1:18100")
    assert "nothing answers there from WSL Ubuntu" in said and "New-NetFirewallRule" in said
    assert started == [("Ubuntu", "172.17.32.1", "http://172.17.32.1:18100")]
    # mirrored: 127.0.0.1 is Windows', nothing to ask
    assert wsl.check(wsl.Distro(name="M", home="/root", net="mirrored"), "x", "http://127.0.0.1:18100") == ""


# Agents written again once the via moves (wslFindVia's keep with Rewire)

PROBE = "home:/home/me\ndir:.claude\nbin:claude /home/me/.local/bin/claude\nroute:default via 172.17.32.1 dev eth0\nnet:nat\n"


@pytest.fixture
def claude_in_wsl(net, tmp_path, monkeypatch):
    from openprogram.models.gateway.agents import wsl
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setattr("openprogram.models.gateway.conversion.enabled_model_refs", lambda: [
        {"id": "deepseek/deepseek-chat", "name": "DeepSeek Chat", "provider": "deepseek", "context_window": 128000,
         "max_tokens": 64000, "thinking_levels": []}])
    monkeypatch.setattr("openprogram.models.gateway.agents.base.app_bundles", lambda app: [])
    root = tmp_path / "distro"
    (root / "home" / "me" / ".claude").mkdir(parents=True)
    found = wsl.parse_probe("Ubuntu", PROBE)
    found.root = str(root)
    monkeypatch.setattr(wsl, "on", lambda: True)
    monkeypatch.setattr(wsl, "running", lambda: {"Ubuntu": found})
    monkeypatch.setattr(wsl, "config", lambda: "")
    monkeypatch.setattr(wsl, "reach", lambda name, base: (True, True))
    monkeypatch.setattr(wsl.Distro, "chmod", lambda self, local: None)
    return found


def test_agents_are_moved_to_the_via_found(claude_in_wsl, monkeypatch) -> None:
    from openprogram.models.gateway.agents import engine, wsl_net
    row = "claude_code@wsl:Ubuntu"
    engine.connect(row, {"model": "deepseek/deepseek-chat"})
    settings = claude_in_wsl.local("/home/me/.claude/settings.json")
    assert json.loads(settings.read_text())["env"]["ANTHROPIC_BASE_URL"].startswith("http://172.17.32.1:18100/")
    monkeypatch.setattr(wsl_net, "via_listening", lambda ip: True)
    wsl_net.find_via("Ubuntu", "172.17.32.1", "http://172.17.32.1:18100",
                     _asker({"http://192.168.1.20:18100": True}, []))
    assert json.loads(settings.read_text())["env"]["ANTHROPIC_BASE_URL"].startswith("http://192.168.1.20:18100/")
    assert engine.status(row)["config"]["applied"]
    # the WSL network's address answers again: moved back
    wsl_net.find_via("Ubuntu", "172.17.32.1", "http://192.168.1.20:18100",
                     _asker({"http://172.17.32.1:18100": True}, []))
    assert json.loads(settings.read_text())["env"]["ANTHROPIC_BASE_URL"].startswith("http://172.17.32.1:18100/")
    engine.disconnect(row)


# Claude Science: its folder through a link, its relay to the via

def test_claude_sciences_folder_is_opened_where_its_link_leads(net, tmp_path) -> None:
    from openprogram.models.gateway.agents import claude_science_wsl as w
    out = ("home:/home/me\nbin:claude-science /home/me/.local/bin/claude-science\n"
           "link:.claude-science /data/science/\nlink:.claude-science/skills\nlink:.other /x\n"
           "win:/mnt/c C:\nnet:nat\nroute:default via 172.17.32.1 dev eth0\n")
    found = w.parse_probe("Ubuntu", out)
    assert found.links == {".claude-science": "/data/science", ".claude-science/skills": ""}
    assert found.drives == {"/mnt/c": "C:"}
    found.root = str(tmp_path / "distro")
    home = found.local("/home/me")
    assert w._dir(found) == found.local("/data/science")
    assert found.open(home / ".claude-science" / "state.json") == found.local("/data/science") / "state.json"
    with pytest.raises(ValueError, match="couldn't follow"):
        found.open(home / ".claude-science" / "skills" / "a")
    assert found.open(home / ".claude-science-x") == home / ".claude-science-x"
    found.links = {".claude-science": "/mnt/c/Users/me/.claude-science"}
    assert str(w._dir(found)).replace("\\", "/") == "C:/Users/me/.claude-science"
    found.links = {".claude-science": ""}
    assert w._dir(found) == home / ".claude-science"  # where it leads isn't guessed
    # kept and read back with its links, for a stopped distro's row
    import dataclasses
    w.seen_path().parent.mkdir(parents=True, exist_ok=True)
    found.links = {".claude-science": "/data/science"}
    w.seen_path().write_text(json.dumps([dataclasses.asdict(found)]))
    assert w.seen()["Ubuntu"].links == {".claude-science": "/data/science"}
    assert "readlink -f" in w.PROBE_SCRIPT and "link:$r" in w.PROBE_SCRIPT


def test_claude_sciences_relay_leads_to_the_via(net, monkeypatch) -> None:
    from openprogram.models.gateway.agents import claude_science_wsl as w
    relays, started = [], []
    monkeypatch.setattr(w, "science_wsl_run", lambda name, timeout, script, *args: relays.append(args) or b"")
    monkeypatch.setattr(w, "_keepers", {})
    found = w.Distro(name="Ubuntu", home="/home/me", root="/r", bin="claude-science", net="nat", gateway="172.17.32.1")
    net.set_via(["192.168.1.20"], [])
    host = w.host(found, "")
    host.ready()
    assert relays == [("18100", "192.168.1.20:18100")]
    # a relay found shut from the distro starts the search
    monkeypatch.setattr(net, "find_via_later", lambda *a: started.append(a[:3]))
    monkeypatch.setattr(w, "reach", lambda name, base: (False, True))
    monkeypatch.setattr(w, "_reached", {})
    monkeypatch.setattr(host, "check", lambda: "")
    monkeypatch.setattr(host, "wired", lambda: True)
    monkeypatch.setattr(host, "gateway_url", lambda: "http://127.0.0.1:18100/gateway/anthropic")
    monkeypatch.setattr(w, "host", lambda distro, cfg=None: host)
    row = w.agent_in(found, True, "")
    assert "New-NetFirewallRule" in row.check()
    assert started == [("Ubuntu", "172.17.32.1", "http://192.168.1.20:18100")]


# The Worker listens at the vias (gateway/wsl.go serveWSL, viaListener)

def test_the_worker_listens_at_a_via_this_computer_has(monkeypatch) -> None:
    from openprogram.interfaces.server import wsl_listener

    class Server:
        def __init__(self):
            self.started, self.should_exit = False, False

        async def serve(self):
            self.started = True
            while not self.should_exit:
                await asyncio.sleep(0.01)

    class Auth:
        port = 18100

        def __init__(self):
            self.origins: set[str] = set()

        def allow_origins(self, added=(), removed=()):
            self.origins = (self.origins | set(added)) - set(removed)

    vias = [["192.168.1.20", "10.9.9.9"]]
    monkeypatch.setattr(wsl_listener, "on", lambda: True)
    monkeypatch.setattr(wsl_listener, "nets", lambda: [WSL_NET])
    monkeypatch.setattr(wsl_listener, "vias", lambda: vias[0])
    monkeypatch.setattr(wsl_listener, "own_ip", lambda ip: ip != "10.9.9.9")
    monkeypatch.setattr(wsl_listener, "make_server", lambda app, address, port: Server())
    auth = Auth()

    async def run():
        assert await wsl_listener.apply(auth, object()) == ["172.17.32.1", "192.168.1.20"]
        assert auth.origins == {"http://172.17.32.1:18100", "http://192.168.1.20:18100"}
        vias[0] = []
        assert await wsl_listener.apply(auth, object()) == ["172.17.32.1"]
        await wsl_listener.stop(auth)
    asyncio.run(run())
    # a via's own address (a NATed distro) and WSL's networks are let in, the LAN isn't
    assert wsl_listener.peer_allowed("192.168.1.20", "192.168.1.20", [WSL_NET])
    assert wsl_listener.peer_allowed("172.17.38.240", "192.168.1.20", [WSL_NET])
    assert not wsl_listener.peer_allowed("192.168.1.30", "192.168.1.20", [WSL_NET])


def test_a_new_via_wakes_the_watcher(monkeypatch) -> None:
    from openprogram.interfaces.server import wsl_listener
    from openprogram.models.gateway.agents import wsl_net
    rounds = []

    async def apply(auth, app):
        rounds.append(time.monotonic())
        return []
    monkeypatch.setattr(wsl_listener, "on", lambda: True)
    monkeypatch.setattr(wsl_listener, "apply", apply)
    monkeypatch.setattr(wsl_listener, "WATCH", 30.0)
    monkeypatch.setattr(wsl_net, "watchers", [])

    async def run():
        wsl_listener.start(object(), object())
        await asyncio.sleep(0.05)
        assert len(rounds) == 1 and wsl_listener.look_now in wsl_net.watchers
        for watcher in wsl_net.watchers:
            watcher()
        await asyncio.sleep(0.05)
        assert len(rounds) == 2
        await wsl_listener.stop(None)
    asyncio.run(run())
