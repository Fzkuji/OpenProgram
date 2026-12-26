"""WSL's networking as OpenProgram on Windows meets it: the networks Windows
has an address on that distros reach it through, the address a distro
reaches Windows at, and the way around a firewall that keeps WSL off
Windows' address on ``vEthernet (WSL)``.

After yetone/magpie ``internal/wslrun/wslrun.go`` (``Nets``, ``HostAt``,
``Via``, ``SetVia``, ``HostLoopback``), ``internal/gateway/wsl.go``
(``OnWSLNet``, ``WSLVia``, ``SetWSLVia``), ``internal/agent/wsl.go``
(``distro.host``, ``wslReachScript``, ``wslReach``, ``wslViaCandidates``,
``wslViaListening``, ``wslFindVia``) and ``internal/agent/reach.go``
(``probed``, ``unreachable``, ``wslFirewallCommand``) (MIT License,
Copyright (c) yetone).

Where a distro reaches Windows (:func:`host_at`): under NAT, the default
route's next hop, which is Windows' own address on ``vEthernet (WSL)``.
Under bridged networking the distro is a peer on the LAN and its next hop is
the LAN's router, not Windows: Windows is at its own address on the
bridge's adapter (``vEthernet (WSL_Bridge_Switch)``), the one whose network
holds that router. In mirrored or consomme networking the distro's
127.0.0.1 is Windows', and there is no address to name.

A firewall that keeps WSL off ``vEthernet (WSL)`` and can't be opened (a
company's endpoint firewall) lets a distro under NAT reach Windows at its
own address on the LAN all the same. Where the gateway's address on the WSL
network (or the via in its place) is found shut from inside a distro under
NAT, OpenProgram has the Worker listen at each of Windows' other addresses
as well (``interfaces/server/wsl_listener.py``, let in only from Windows
itself or WSL), asks from the distro which of them answers, keeps that one
as the via (``<gateway>/wsl-via``, one address a line, one being tried after
``try ``) and lets the others go (:func:`find_via`). Every NAT distro's
agents are then written again to reach it there (:func:`host`). Where the
via is found shut later and the WSL network's address answers again, the
via is dropped. No setting is needed: what answers is found.
"""
from __future__ import annotations

import ipaddress
import json
import logging
import os
import re
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import urlsplit

from openprogram.host._platform.language import tr
from openprogram.host._platform.processes import console_text

_log = logging.getLogger(__name__)

#: WSL's networking modes in which a distro's 127.0.0.1 is Windows' (magpie ``HostLoopback``).
HOST_LOOPBACK = ("mirrored", "consomme", "virtioproxy")
#: How long the via file is taken as read (magpie ``viaAge``).
VIA_AGE = 10.0
#: How long a reach from a distro is taken as it is (magpie ``reachAge``).
REACH_AGE = 20.0
#: How long the Worker is waited for to listen at an address being tried.
LISTEN_WAIT = 15.0

_DOTTED = re.compile(r"(?<![\d.])(\d{1,3}(?:\.\d{1,3}){3})(?![\d.])")


def on() -> bool:
    """WSL's networks are looked for: on Windows only. Tests replace it."""
    return sys.platform == "win32"


def host_loopback(mode: str) -> bool:
    """127.0.0.1 inside a WSL 2 distro reaches Windows' own in networking
    ``mode`` as ``wslinfo --networking-mode`` prints it: mirrored, and
    consomme (WSL 2.9's name for virtioproxy) while localhostForwarding is
    on. Under nat, bridged or none, and for a mode not known, it is the
    distro's own (magpie ``HostLoopback``)."""
    return mode.strip().lower() in HOST_LOOPBACK


# Windows' adapters, from ipconfig

def parse_adapters(text: str) -> list[tuple[str, ipaddress.IPv4Interface]]:
    """Each adapter's IPv4 networks in ``ipconfig``'s output, with the
    adapter's header line. A header starts its line; its address and mask
    are the dotted values under it (their labels are in Windows' language,
    the values are not), link-local and unspecified addresses left out."""
    found: list[tuple[str, ipaddress.IPv4Interface]] = []
    header = ""
    address: Optional[str] = None
    for line in text.splitlines():
        if line and not line[0].isspace():
            header, address = line.strip().rstrip(":").strip(), None
            continue
        for value in _DOTTED.findall(line):
            try:
                ip = ipaddress.IPv4Address(value)
            except ValueError:
                continue
            if value.startswith("255.") and address is not None:
                try:
                    network = ipaddress.IPv4Interface(f"{address}/{value}")
                except ValueError:
                    continue
                if (header, network) not in found:
                    found.append((header, network))
                address = None
            elif not ip.is_link_local and not ip.is_unspecified and not value.startswith("255."):
                address = value
    return found


def parse_ipconfig(text: str) -> list[ipaddress.IPv4Interface]:
    """The IPv4 networks of the ``vEthernet (WSL…)`` adapters: NAT's
    ``vEthernet (WSL)`` or ``vEthernet (WSL (Hyper-V firewall))``, a bridged
    switch's ``vEthernet (WSL_Bridge_Switch)``."""
    out: list[ipaddress.IPv4Interface] = []
    for header, network in parse_adapters(text):
        if "(WSL" in header and network not in out:
            out.append(network)
    return out


_ipconfig_state: dict[str, object] = {"at": 0.0, "text": ""}
_ipconfig_mu = threading.Lock()


def _ipconfig() -> str:
    """``ipconfig``'s output, asked at most every few seconds; ``""`` off Windows."""
    if not on():
        return ""
    with _ipconfig_mu:
        if _ipconfig_state["at"] and time.monotonic() - float(_ipconfig_state["at"]) < 5.0:  # type: ignore[arg-type]
            return str(_ipconfig_state["text"])
    try:
        reply = subprocess.run(["ipconfig"], capture_output=True, timeout=10,
                               creationflags=int(getattr(subprocess, "CREATE_NO_WINDOW", 0)))
        text = console_text(reply.stdout)
    except (OSError, subprocess.SubprocessError):
        text = ""
    with _ipconfig_mu:
        _ipconfig_state["at"], _ipconfig_state["text"] = time.monotonic(), text
    return text


def _nets() -> list[ipaddress.IPv4Interface]:
    return parse_ipconfig(_ipconfig())


#: The networks Windows has an address on that WSL distros reach it
#: through, there while WSL's VM runs; none off Windows (magpie
#: ``wslrun.Nets``). Tests replace it.
nets: Callable[[], list[ipaddress.IPv4Interface]] = _nets


def host_at(mode: str, route: str, networks: list[ipaddress.IPv4Interface]) -> str:
    """The address a distro in networking ``mode`` reaches Windows at, from
    its default route's next hop ``route`` and Windows' WSL networks
    (magpie ``HostAt``): ``""`` where its 127.0.0.1 is Windows'. Under NAT
    the next hop is Windows' address on vEthernet (WSL) itself, and is
    kept. Under bridged networking it is the LAN's router: Windows is at its
    own address on the bridge's adapter, the one whose network holds that
    router. A next hop on no WSL network is kept as it was (NAT's adapter
    can be up beside a bridge on another subnet)."""
    if host_loopback(mode):
        return ""
    try:
        ip = ipaddress.ip_address(route)
    except ValueError:
        return route
    inside = []
    for network in networks:
        if network.ip == ip:
            return route  # Windows' own: NAT's
        if ip in network.network:
            inside.append(network)
    if len(inside) == 1:
        return str(inside[0].ip)
    return route


# The vias

def via_path() -> Path:
    from ..keys import gateway_dir
    return gateway_dir() / "wsl-via"


_via_state: dict[str, object] = {"at": 0.0, "path": "", "via": [], "trying": []}
_via_state_mu = threading.Lock()
#: Called (no arguments) whenever the vias are set: the Worker listens anew.
watchers: list[Callable[[], None]] = []


def _ip_ok(text: str) -> Optional[str]:
    try:
        ip = ipaddress.ip_address(text.strip())
    except ValueError:
        return None
    return None if ip.is_unspecified else str(ip)


def via() -> tuple[list[str], list[str]]:
    """Windows' own addresses off the WSL networks that a distro under NAT
    reaches it at instead of its address on vEthernet (WSL), and those being
    tried for it (listened at while a distro is asked, never written into an
    agent) (magpie ``wslrun.Via``). Read again after :data:`VIA_AGE`; a file
    that can't be read keeps the last read."""
    path = str(via_path())
    with _via_state_mu:
        if _via_state["path"] == path and time.monotonic() - float(_via_state["at"]) < VIA_AGE:  # type: ignore[arg-type]
            return list(_via_state["via"]), list(_via_state["trying"])  # type: ignore[call-overload]
        try:
            text = Path(path).read_text(encoding="utf-8")
        except FileNotFoundError:
            text = ""
        except OSError:
            return list(_via_state["via"]), list(_via_state["trying"])  # type: ignore[call-overload]
        found: list[str] = []
        trying: list[str] = []
        for line in text.splitlines():
            line, to = line.strip(), found
            if line.startswith("try "):
                line, to = line[4:].strip(), trying
            ip = _ip_ok(line)
            if ip and ip not in to:
                to.append(ip)
        _via_state.update(at=time.monotonic(), path=path, via=found, trying=trying)
        return list(found), list(trying)


def set_via(found: list[str], trying: list[str]) -> None:
    """Make ``found`` the vias and ``trying`` those tried (:func:`via`);
    none of either removes the file. The Worker listens at them at once in
    this process (:data:`watchers`), within its next look in another."""
    path = via_path()
    lines: list[str] = []

    def parse(values: list[str], prefix: str) -> list[str]:
        out: list[str] = []
        for value in values:
            ip = _ip_ok(value)
            if ip and ip not in out:
                out.append(ip)
                lines.append(prefix + ip)
        return out

    kept, tried = parse(found, ""), parse(trying, "try ")
    if not lines:
        path.unlink(missing_ok=True)
    else:
        from ..edit import write_atomic
        path.parent.mkdir(parents=True, exist_ok=True)
        write_atomic(path, "\n".join(lines) + "\n", keep_mode=False)
    with _via_state_mu:
        _via_state.update(at=time.monotonic(), path=str(path), via=kept, trying=tried)
    for watcher in list(watchers):
        try:
            watcher()
        except Exception:  # noqa: BLE001 - the Worker looks again on its own round
            _log.debug("a WSL via watcher failed", exc_info=True)


def vias() -> list[str]:
    """The WSL vias (magpie ``gateway.WSLVia``); none off Windows."""
    return via()[0] if on() else []


def _host_of(base: str) -> str:
    text = base
    if "://" in text:
        text = text.split("://", 1)[1]
    for mark in "/?#":
        text = text.split(mark, 1)[0]
    if text.startswith("["):
        return text[1:text.find("]")] if "]" in text else text[1:]
    if text.count(":") == 1:
        text = text.split(":", 1)[0]
    return text


def on_wsl_net(base: str) -> bool:
    """``base`` (an agent's gateway URL, or a bare address) names an address
    Windows has on a WSL network, or a via: where a distro under NAT reaches
    the gateway (magpie ``OnWSLNet``)."""
    try:
        ip = ipaddress.ip_address(_host_of(base))
    except ValueError:
        return False
    return any(network.ip == ip for network in nets()) or str(ip) in vias()


def host(gateway: str, net: str) -> str:
    """Windows as a distro reaches it (magpie ``distro.host``): its probed
    ``gateway``, or, under NAT, the WSL via where a firewall keeps WSL off
    ``gateway`` (:func:`find_via`)."""
    if not gateway or net.lower() == "bridged" or host_loopback(net) or not on_wsl_net(gateway):
        return gateway
    found = vias()
    return found[0] if found else gateway


def join(host_: str, port: object) -> str:
    return f"[{host_}]:{port}" if ":" in host_ else f"{host_}:{port}"


# Asking from inside a distro

#: Asks, inside a distro, whether anything answers at ``$1`` (http://host:port)
#: on host ``$2``, port ``$3``: "ok" when it does, "no" when the connection is
#: refused or times out, "?" when the distro has nothing to ask with
#: (magpie ``wslReachScript``).
REACH_SCRIPT = """u="$1"; h="$2"; p="$3"
if command -v curl >/dev/null 2>&1; then
  curl -s -o /dev/null -m 3 "$u/v1/models"; c=$?
  case $c in 0) echo ok;; 7|28) echo no;; *) echo '?';; esac; exit 0
fi
if command -v wget >/dev/null 2>&1; then
  wget -q -O /dev/null -T 3 -t 1 "$u/v1/models"; c=$?
  case $c in 0|8) echo ok;; 4) echo no;; *) echo '?';; esac; exit 0
fi
if command -v bash >/dev/null 2>&1 && command -v timeout >/dev/null 2>&1; then
  if timeout 3 bash -c 'exec 3<>/dev/tcp/'"$h"'/'"$p" 2>/dev/null; then echo ok; else echo no; fi; exit 0
fi
echo '?'"""


def _port(base: str) -> str:
    parts = urlsplit(base)
    try:
        port = parts.port
    except ValueError:
        port = None
    return str(port or (443 if parts.scheme == "https" else 80))


def _decode(raw: bytes) -> str:
    if raw.startswith(b"\xff\xfe") or raw.startswith(b"\xfe\xff"):
        return raw.decode("utf-16", errors="replace")
    if len(raw) >= 2 and raw[1:2] == b"\x00":
        return raw.decode("utf-16-le", errors="replace")
    return raw.decode("utf-8", errors="replace")


def reach(run: Callable[..., bytes], name: str, base: str) -> tuple[bool, bool]:
    """Whether ``base`` answers from inside the running distro ``name``, and
    whether that could be told (magpie ``wslReach``); ``run`` runs wsl.exe
    with its arguments after a timeout."""
    parts = urlsplit(base)
    if not parts.hostname:
        return False, False
    try:
        out = run(10, "-d", name, "-e", "sh", "-c", REACH_SCRIPT, "sh", base.rstrip("/"), parts.hostname, _port(base))
    except (OSError, subprocess.SubprocessError):
        return False, False
    said = _decode(out or b"").strip()
    return said == "ok", said in ("ok", "no")


Reach = Callable[[str, str], "tuple[bool, bool]"]


# Finding a via

def _candidates() -> list[str]:
    """Windows' own IPv4 addresses off the WSL networks: its LAN's first,
    other vEthernet adapters' (Hyper-V's Default Switch) last (magpie
    ``wslViaCandidates``); none off Windows."""
    if not on():
        return []
    first: list[str] = []
    last: list[str] = []
    for header, network in parse_adapters(_ipconfig()):
        ip = network.ip
        if "(WSL" in header or ip.is_loopback or ip.is_link_local or on_wsl_net(str(ip)):
            continue
        (last if "vEthernet" in header else first).append(str(ip))
    return [*dict.fromkeys(first), *dict.fromkeys(last)]


#: Windows' addresses a via may be found among. Tests replace it.
via_candidates: Callable[[], list[str]] = _candidates


def _worker_port() -> str:
    from ..address import worker_base_url
    return _port(worker_base_url())


def _listening(ip: str) -> bool:
    port = int(_worker_port())
    deadline = time.monotonic() + LISTEN_WAIT
    while time.monotonic() < deadline:
        try:
            with socket.create_connection((ip, port), timeout=1.0):
                return True
        except OSError:
            time.sleep(0.25)
    return False


#: Waits until the Worker listens at an address, as told from here (a
#: connection from Windows itself is let in there) (magpie
#: ``wslViaListening``). Tests replace it.
via_listening: Callable[[str], bool] = _listening

_find_mu = threading.Lock()


def _hosts_in(record: dict, hosts: set[str]) -> bool:
    text = json.dumps(record.get("files") or {})
    return any(f"//{join(h, '')}" in text for h in hosts)


def rewire(left: set[str]) -> list[str]:
    """Write again the connected WSL agents whose files name one of the
    addresses ``left`` (the way to Windows moved off it), as OpenProgram
    still owns them; the names of those moved (magpie ``wslFindVia``'s
    ``keep`` with ``Rewire``). Claude Science's relay follows on its
    keeper's next round, Air's entries on its next sync."""
    from .. import stash
    from . import find
    from .engine import AgentConfigError, connect, owned
    from .lifecycle import options_for
    moved: list[str] = []
    try:
        records = stash.connected()
    except stash.StashUnreadable:
        return moved
    for agent_id, record in records.items():
        if "@wsl:" not in agent_id or not _hosts_in(record or {}, left):
            continue
        agent = find(agent_id)
        values = dict((record or {}).get("values") or {})
        if agent is None or not owned(agent_id) or (agent.field("model") is not None and not values.get("model")):
            continue
        try:
            connect(agent_id, values, options=options_for(agent_id))
            moved.append(agent.name)
        except AgentConfigError as exc:
            _log.info("%s not moved to its new way to OpenProgram: %s", agent.name, exc)
    return moved


def find_via(name: str, gateway: str, shut: str, ask: Reach) -> None:
    """Look for a way from distro ``name`` (under NAT, reaching Windows at
    ``gateway`` on the WSL network) to the gateway, once ``shut``, the
    address it found shut (magpie ``wslFindVia``): the WSL network's again,
    else another of Windows' addresses, tried one by one while the Worker
    listens at all of them. The one that answers is kept; the agents of
    every NAT distro are then written again to reach it there. ``ask`` is
    the distro's reach (:func:`reach`)."""
    with _find_mu:
        port = _worker_port()

        def url(ip: str) -> str:
            return "http://" + join(ip, port)

        old, _ = via()

        def keep(found: list[str]) -> None:
            if found == old:
                try:
                    set_via(old, [])
                except OSError as exc:
                    _log.warning("can't keep the way to OpenProgram from WSL: %s", exc)
                return
            try:
                set_via(found, [])
            except OSError as exc:
                _log.warning("can't keep the way to OpenProgram from WSL: %s", exc)
                return
            left = (set(old) | {gateway}) - set(found or [gateway])
            moved = rewire(left)
            if moved:
                _log.info("set again to reach OpenProgram from WSL: %s", ", ".join(moved))

        if old and shut != url(old[0]):
            # found already, by another agent's ask
            ok, told = ask(name, url(old[0]))
            if ok and told:
                return
        if old and shut != url(gateway):
            # the via shut: the WSL network's address may answer again
            ok, told = ask(name, url(gateway))
            if ok and told:
                _log.info("WSL %s reaches OpenProgram at %s again", name, url(gateway))
                keep([])
                return
        candidates = [c for c in via_candidates() if url(c) != shut]
        if not candidates:
            return
        try:
            set_via(old, candidates)
        except OSError as exc:
            _log.warning("can't listen for WSL beyond its network: %s", exc)
            return
        for candidate in candidates:
            if not via_listening(candidate):
                continue
            ok, told = ask(name, url(candidate))
            if ok and told:
                _log.info("WSL %s can't reach OpenProgram at %s; it reaches it at %s", name, shut, candidate)
                keep([candidate])
                return
        keep(old)


_finding: set[str] = set()
_finding_mu = threading.Lock()


def find_via_later(name: str, gateway: str, shut: str, ask: Reach) -> None:
    """:func:`find_via` on a thread of its own, one per distro at a time:
    asking and listening take seconds, and a status never waits on them."""
    with _finding_mu:
        if name in _finding:
            return
        _finding.add(name)

    def run() -> None:
        try:
            find_via(name, gateway, shut, ask)
        except Exception:  # noqa: BLE001 - looked for again on the next failed reach
            _log.exception("looking for a way to OpenProgram from WSL %s failed", name)
        finally:
            with _finding_mu:
                _finding.discard(name)
    threading.Thread(target=run, name="wsl-via", daemon=True).start()


def shut_from(name: str, base: str, gateway: str, net: str, ok: bool, told: bool, ask: Reach) -> None:
    """After a reach from distro ``name``: ``base`` shut from WSL, on a WSL
    network, in a distro under NAT (not bridged), starts the search for
    another of Windows' addresses (magpie ``reachFrom``)."""
    if told and not ok and gateway and net.lower() != "bridged" and not host_loopback(net) and on_wsl_net(base):
        find_via_later(name, gateway, base, ask)


# Telling it on an agent's row

_answers: dict[str, tuple[float, bool, bool]] = {}
_answers_mu = threading.Lock()


def probed(key: str, probe: Callable[[], bool]) -> tuple[bool, bool]:
    """``probe``'s last answer under ``key`` and whether there is one; a new
    one started in the background when that is older than :data:`REACH_AGE`,
    never waited for (magpie ``probed``)."""
    with _answers_mu:
        at, ok, busy = _answers.get(key, (0.0, False, False))
        if not busy and (not at or time.monotonic() - at > REACH_AGE):
            _answers[key] = (at, ok, True)

            def run() -> None:
                try:
                    answer = probe()
                except Exception:  # noqa: BLE001 - taken as answering: nothing told
                    answer = True
                with _answers_mu:
                    _answers[key] = (time.monotonic(), answer, False)
            threading.Thread(target=run, name="wsl-reach", daemon=True).start()
        return ok, bool(at)


def firewall_command() -> str:
    """Lets OpenProgram in from WSL's networks through Windows' firewall, for
    an administrator's PowerShell (magpie ``wslFirewallCommand``). WSL's
    network is a Public one, so a rule for Private networks only doesn't do."""
    exe = sys.executable or "python.exe"
    return ("New-NetFirewallRule -DisplayName 'OpenProgram (WSL)' -Direction Inbound -Action Allow -Profile Any "
            "-InterfaceAlias 'vEthernet (WSL*)' -Program '" + exe.replace("'", "''") + "'")


def unreachable_detail(agent: str, distro: str, addr: str) -> str:
    """What an agent's row says when nothing answers at ``addr`` from its
    distro (magpie ``unreachable``'s WSL detail)."""
    return tr(f"{agent} is pointed at OpenProgram at {addr}, where OpenProgram listens for WSL, but nothing answers "
              f"there from WSL {distro}: Windows' firewall keeps WSL out. Allow OpenProgram in when Windows asks, or, "
              f"in PowerShell as administrator: {firewall_command()}. On Windows 11, networkingMode=mirrored under "
              "[wsl2] in %UserProfile%\\.wslconfig lets WSL reach OpenProgram at 127.0.0.1 instead.",
              f"{agent} 使用的 OpenProgram 地址是 {addr}，OpenProgram 在该地址为 WSL 监听，但从 WSL {distro} 访问没有响应：Windows 防火墙阻止了 WSL。"
              f"请在 Windows 询问时允许 OpenProgram，或在管理员 PowerShell 中运行：{firewall_command()}。在 Windows 11 上，也可以在 "
              "%UserProfile%\\.wslconfig 的 [wsl2] 下设置 networkingMode=mirrored，让 WSL 通过 127.0.0.1 访问 OpenProgram。")


def _off_loopback(addr: str) -> bool:
    parts = urlsplit(addr)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return False
    if parts.hostname == "localhost":
        return False
    try:
        return not ipaddress.ip_address(parts.hostname).is_loopback
    except ValueError:
        return True


def check(agent: str, distro: str, addr: str, *, gateway: str, net: str, ask: Reach) -> str:
    """What keeps a connected agent in a running distro off the gateway at
    ``addr``: nothing answering there from the distro (asked in the
    background, :func:`probed`), ``""`` for nothing or not known yet. A shut
    address under NAT starts the search for a via (:func:`shut_from`)."""
    if not addr or not _off_loopback(addr):
        return ""

    def probe() -> bool:
        ok, told = ask(distro, addr)
        shut_from(distro, addr, gateway, net, ok, told, ask)
        return ok or not told  # can't tell: taken as answering

    ok, known = probed(f"wsl {distro} {addr}", probe)
    if ok or not known:
        return ""
    return unreachable_detail(agent, distro, addr)


__all__ = ["HOST_LOOPBACK", "REACH_SCRIPT", "check", "find_via", "find_via_later", "firewall_command", "host",
           "host_at", "host_loopback", "nets", "on", "on_wsl_net", "parse_adapters", "parse_ipconfig", "probed",
           "reach", "rewire", "set_via", "shut_from", "unreachable_detail", "via", "via_candidates", "via_listening",
           "vias", "watchers"]
