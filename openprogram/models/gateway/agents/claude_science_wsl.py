"""Claude Science in a WSL distro: its daemon started there through ``wsl.exe``.

After yetone/magpie ``internal/agent/claudescience_wsl.go``, with the pieces
of ``wsl.go`` it stands on (the distro's probe with its ``link:`` lines,
``distro.open``, ``distro.where``, ``distro.host``, ``.wslconfig``'s
settings, ``wslReachScript``) and ``reach.go``'s ``wslFirewallCommand`` (MIT
License, Copyright (c) yetone).

On Windows a distro's Claude Science runs its daemon in the distro, so
OpenProgram starts it there through ``wsl.exe`` with ``ANTHROPIC_BASE_URL``
set, as it does this machine's (``claude_science.py``), and keeps it so from
the keeper while the distro runs; it never starts a stopped distro to. Each
running distro with ``claude-science`` (in ``~/.local/bin``, else on its login
PATH) is a row of its own, ``claude-science@wsl:<distro>``.

The daemon takes http only to a loopback address, and sends its Claude
sign-in as its bearer, so the key it is let in by is in its address's path,
as this machine's is (``Agent.path_keyed``; the row is given Claude Science's
own key, so the gateway serves it as Claude Science). In mirrored (or
consomme) networking the distro's 127.0.0.1 is Windows', and it is given the
gateway's own address. Under NAT it is given 127.0.0.1 at the gateway's port
there, where a relay OpenProgram starts in the distro (socat) leads to
Windows' address on the WSL network; the relay goes again on disconnect.
Under bridged networking the relay leads to Windows' own address on the
bridge's adapter, not the LAN's router the distro's default route names
(``wsl_net.host_at``); under NAT where a firewall keeps WSL off Windows'
address on the WSL network, to the WSL via found in its place: a relay
found shut from the distro starts that search (``wsl_net.find_via``).

Through ``\\wsl.localhost`` Windows can't follow a link the distro has, so
where ``~/.claude-science`` (or its ``skills``) leads elsewhere, the probe
asks the distro where (``readlink -f``) and OpenProgram opens it there: on
one of Windows' drives, there itself; elsewhere in the distro, through
``\\wsl.localhost`` again (:meth:`Distro.open`).
"""
from __future__ import annotations

import ipaddress
import os
import subprocess
import sys
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlsplit, urlunsplit

from openprogram.host._platform.language import explained, tr

from . import claude_science as cs
from . import wsl_net
from .model_rows import provider_field
from .base import Agent, Field, Wiring

#: Runs claude-science in the distro: ``$1`` is the address the daemon is
#: given (``""``: none), the rest its arguments. The program is where its
#: installer puts it (``~/.local/bin``), else on the login PATH.
SCRIPT = ('g=$1; shift; b="$HOME/.local/bin/claude-science"; [ -x "$b" ] || b=$(command -v claude-science 2>/dev/null) '
          '|| { echo "claude-science isn\'t installed"; exit 127; }; '
          'if [ -n "$g" ]; then ANTHROPIC_BASE_URL=$g; export ANTHROPIC_BASE_URL; else unset ANTHROPIC_BASE_URL; fi; '
          'exec "$b" "$@" </dev/null')

#: Starts the relay: ``$1`` is the port it listens on at 127.0.0.1, ``$2``
#: where it leads. One running to the same place is left running; one to
#: another (Windows' address moved with a restart of WSL) is stopped first,
#: with the connections it forked (its own process group, as setsid starts
#: it). Its pid and where it leads are kept in
#: ``~/.claude-science/openprogram-relay``; a pid there is taken for it only
#: while /proc says it is socat.
RELAY_SCRIPT = (
    'port=$1; to=$2; d="$HOME/.claude-science"; pf="$d/openprogram-relay"; '
    'if [ -r "$pf" ]; then read -r pid was < "$pf"; if [ -n "$pid" ] && [ "$(cat /proc/$pid/comm 2>/dev/null)" = socat ]; '
    'then [ "$was" = "$to" ] && exit 0; kill -TERM -"$pid" 2>/dev/null || kill "$pid" 2>/dev/null; sleep 0.3; fi; '
    'rm -f "$pf"; fi; '
    '[ -z "$to" ] && exit 0; '
    'command -v socat >/dev/null 2>&1 || { echo "socat isn\'t installed in the distro (sudo apt install socat)"; exit 3; }; '
    'mkdir -p "$d"; setsid socat TCP-LISTEN:$port,bind=127.0.0.1,reuseaddr,fork TCP:$to </dev/null >/dev/null 2>&1 & '
    'pid=$!; sleep 0.5; '
    'if [ "$(cat /proc/$pid/comm 2>/dev/null)" = socat ]; then echo "$pid $to" > "$pf"; exit 0; fi; '
    'echo "socat couldn\'t listen on 127.0.0.1:$port there (taken by another program?)"; exit 4')

#: Asks, inside a distro, whether anything answers at ``$1`` (http://host:port)
#: on host ``$2``, port ``$3``: "ok" when it does, "no" when the connection is
#: refused or times out, "?" when the distro has nothing to ask with.
REACH_SCRIPT = wsl_net.REACH_SCRIPT

#: The folders under $HOME the probe asks where they lead (magpie
#: ``wslLinkPaths`` for Claude Science's kind: its folder and its skills).
LINK_PATHS = (".claude-science", ".claude-science/skills")

#: What a distro is asked: its home, where claude-science is, where its
#: folders lead when they are links ("link:.claude-science /mnt/c/…", or the
#: path alone where readlink -f couldn't say; a $HOME that is itself through
#: a link is left as it is), where Windows' drives are mounted, WSL's
#: networking mode as wslinfo says it, its default route (Windows as the
#: distro reaches it under NAT) and nameserver.
PROBE_SCRIPT = ('echo "home:$HOME"; b="$HOME/.local/bin/claude-science"; '
                '[ -x "$b" ] || b=$(command -v claude-science 2>/dev/null); [ -n "$b" ] && echo "bin:claude-science $b"; '
                'h=$(readlink -f -- "$HOME" 2>/dev/null); for r in ' + " ".join(LINK_PATHS) + '; do p="$HOME/$r"; '
                '{ [ -e "$p" ] || [ -L "$p" ]; } || continue; '
                'if t=$(readlink -f -- "$p" 2>/dev/null) && [ -n "$t" ]; then [ "$t" = "$p" ] || [ "$t" = "$h/$r" ] '
                '|| echo "link:$r $t"; else echo "link:$r"; fi; done; '
                "awk '$1 ~ /^[A-Za-z]:/ {print \"win:\" $2 \" \" toupper(substr($1,1,1)) \":\"}' /proc/mounts 2>/dev/null; "
                'command -v wslinfo >/dev/null 2>&1 && echo "net:$(wslinfo --networking-mode 2>/dev/null)"; '
                'r=$(ip route show default 2>/dev/null | head -n 1); [ -n "$r" ] && echo "route:$r"; '
                "grep -m1 '^nameserver' /etc/resolv.conf 2>/dev/null | sed 's/^/ns:/'; true")

#: How long a probe of the running distros is taken as it is.
FRESH = 60.0
#: WSL's networking modes in which a distro's 127.0.0.1 is Windows'.
HOST_LOOPBACK = wsl_net.HOST_LOOPBACK


def wsl_on() -> bool:
    """WSL distros are looked for: on Windows only. Tests replace it."""
    return sys.platform == "win32"


def wsl_run(timeout: float, *args: str) -> bytes:
    """``wsl.exe`` run with ``args``; what it printed. Raises
    ``subprocess.CalledProcessError`` (its output in ``output``) when it
    fails. Tests replace it."""
    env = dict(os.environ, WSL_UTF8="1")  # wsl.exe speaks UTF-16 unless told otherwise
    return subprocess.run(["wsl.exe", *args], env=env, capture_output=True, timeout=timeout, check=True).stdout


def science_wsl_run(name: str, timeout: float, script: str, *args: str) -> bytes:
    """``script`` run in distro ``name`` with ``args``. Tests replace it."""
    return wsl_run(timeout, "-d", name, "-e", "sh", "-lc", script, "sh", *args)


def decode(raw: bytes) -> str:
    """wsl.exe's output: UTF-16 (with or without a BOM) or UTF-8."""
    if raw.startswith(b"\xff\xfe") or raw.startswith(b"\xfe\xff"):
        return raw.decode("utf-16", errors="replace")
    if len(raw) >= 2 and raw[1:2] == b"\x00":
        return raw.decode("utf-16-le", errors="replace")
    return raw.decode("utf-8", errors="replace")


def wsl_config() -> str:
    """``%UserProfile%\\.wslconfig``, ``""`` when there is none."""
    try:
        return decode((Path.home() / ".wslconfig").read_bytes()).lstrip("\ufeff")
    except OSError:
        return ""


def wsl_setting(cfg: str, key: str) -> tuple[str, bool]:
    """``key``'s value under ``[wsl2]`` in a .wslconfig, the last one set,
    unquoted and without a trailing comment (magpie ``wslSetting``)."""
    section, value, found = "", "", False
    for line in cfg.splitlines():
        line = line.strip()
        if not line or line[0] in "#;":
            continue
        if line.startswith("["):
            end = line.find("]")
            if end > 0:
                section = line[1:end].strip().lower()
                continue
        name, eq, rest = line.partition("=")
        if not eq or section != "wsl2" or name.strip().lower() != key.lower():
            continue
        for mark in "#;":
            if mark in rest:
                rest = rest[:rest.index(mark)]
        value, found = rest.strip().strip('"'), True
    return value, found


@dataclass
class Distro:
    """One running WSL distro, as probed."""

    name: str
    home: str = ""
    root: str = ""        # where OpenProgram opens its / from: \\wsl.localhost\<name>
    bin: str = ""         # claude-science there, "" for none
    net: str = ""         # WSL's networking mode as wslinfo says it, "" when it couldn't
    gateway: str = ""     # Windows as the distro reaches it, when not at 127.0.0.1
    # its folders under $HOME that lead elsewhere, by their path under it
    # (".claude-science"): where readlink -f there says, "" where it couldn't
    links: dict[str, str] = field(default_factory=dict)
    drives: dict[str, str] = field(default_factory=dict)  # Windows' drives by mount point: "/mnt/c": "C:"

    def local(self, linux: str) -> Path:
        """A path inside the distro as OpenProgram opens it."""
        return Path(self.root + linux.replace("/", os.sep))

    def where(self, linux: str) -> Path:
        """``linux`` as OpenProgram opens it: on one of Windows' drives, the
        drive's own path; anywhere else, through the distro's root (magpie
        ``distro.where``)."""
        drives = dict(self.drives)
        if not drives and linux.startswith("/mnt/") and len(linux) >= 6 and linux[5].isalpha() \
                and (len(linux) == 6 or linux[6] == "/"):
            drives = {linux[:6]: linux[5].upper() + ":"}
        best = ""
        for mount in drives:
            if (linux == mount or linux.startswith(mount + "/")) and len(mount) > len(best):
                best = mount
        if not best:
            return self.local(linux)
        return Path(drives[best] + os.sep + linux[len(best):].lstrip("/").replace("/", os.sep))

    def open(self, local: Path) -> Path:
        """``local``, a path in the distro as OpenProgram opens it, where it
        can be opened (magpie ``distro.open``): one at or below a folder that
        leads elsewhere is opened where it leads. Raises ``ValueError`` for a
        link the distro couldn't resolve: where it leads isn't guessed."""
        home = str(self.local(self.home))
        text = str(local)
        best, rest = "", ""
        for rel in self.links:
            at = home + os.sep + rel.replace("/", os.sep)
            if len(text) >= len(at) and text[:len(at)].lower() == at.lower() \
                    and (len(text) == len(at) or text[len(at)] == os.sep) and len(rel) > len(best):
                best, rest = rel, text[len(at):]
        if not best:
            return Path(local)
        to = self.links[best]
        if not to:
            raise explained(ValueError(f"~/{best} in WSL {self.name} is a link OpenProgram couldn't follow (readlink -f there "
                                       "failed), so nothing is written through it; check where it points from a shell there"),
                            f"WSL {self.name} 中的 ~/{best} 是 OpenProgram 无法跟随的链接（在其中运行 readlink -f 失败），因此不通过它写入任何内容；请在那里的 Shell 中检查它指向哪里")
        return Path(str(self.where(to)) + rest)

    def host(self) -> str:
        """Windows as the distro reaches it: :attr:`gateway`, or under NAT
        the WSL via where a firewall keeps WSL off it (magpie ``distro.host``)."""
        return wsl_net.host(self.gateway, self.net)

    def mirrored(self, cfg: str) -> bool:
        """Its 127.0.0.1 is Windows': mirrored or consomme networking, or,
        with no wslinfo to say, .wslconfig setting mirrored (magpie ``mirror``)."""
        if self.net.lower() in HOST_LOOPBACK:
            return True
        return self.net == "" and wsl_setting(cfg, "networkingMode")[0].lower() == "mirrored"

    def no_relay(self, cfg: str) -> bool:
        """Consomme with localhostForwarding=false: its 127.0.0.1 is its own after all."""
        value, found = wsl_setting(cfg, "localhostForwarding")
        off = found and (value.lower() == "false" or value == "0")
        return self.net.lower() != "mirrored" and self.net.lower() in HOST_LOOPBACK and off

    def relay(self, cfg: str) -> bool:
        """Its daemon reaches the gateway through OpenProgram's relay there."""
        return not self.mirrored(cfg) and bool(self.gateway)


def _ip(value: str) -> bool:
    try:
        ipaddress.ip_address(value)
    except ValueError:
        return False
    return True


def parse_probe(name: str, out: str) -> Distro:
    """A distro as :data:`PROBE_SCRIPT` describes it (magpie ``parseProbe``)."""
    found = Distro(name=name, root="\\\\wsl.localhost\\" + name)
    ns = ""
    for line in out.splitlines():
        key, _, value = line.strip().partition(":")
        if key == "home":
            found.home = value.rstrip("/")
        elif key == "bin":
            command, _, path = value.partition(" ")
            if command == "claude-science":
                found.bin = path.strip() or command
        elif key == "net":
            found.net = value.strip().lower()
        elif key == "link":
            # link:.claude-science /mnt/c/Users/me/.claude-science; the path
            # alone where it couldn't be resolved
            rel, _, to = value.partition(" ")
            if rel in LINK_PATHS:
                to = to.strip()
                found.links[rel] = to.rstrip("/") if to.startswith("/") else ""
        elif key == "win":
            words = value.split()
            if words and words[0].rstrip("/").startswith("/"):
                mount = words[0].rstrip("/")
                if len(words) > 1 and len(words[1]) == 2 and words[1][1] == ":" and words[1][0].isalpha():
                    found.drives[mount] = words[1].upper()
        elif key == "route":
            # default via 172.20.0.1 dev eth0 …
            words = value.split()
            if len(words) >= 3 and words[1] == "via" and _ip(words[2]):
                found.gateway = words[2]
        elif key == "ns":
            words = value.split()
            if len(words) >= 2 and _ip(words[1]):
                ns = words[1]
    found.gateway = found.gateway or ns
    # a bridged distro's next hop is the LAN's router: Windows is at its
    # address on the bridge's adapter (magpie wslrun.HostAt)
    found.gateway = wsl_net.host_at(found.net, found.gateway, wsl_net.nets())
    return found


def _distro(data: Any) -> Distro:
    """A distro as kept in a JSON file."""
    if not isinstance(data, dict):
        raise TypeError("not a distro")
    kept: dict[str, Any] = {}
    for key, value in data.items():
        if key not in Distro.__dataclass_fields__:
            continue
        if key in ("links", "drives"):
            kept[key] = {str(k): str(v) for k, v in value.items()} if isinstance(value, dict) else {}
        else:
            kept[key] = str(value)
    return Distro(**kept)


# The running distros, probed in the background

_state: dict[str, Any] = {"at": 0.0, "distros": {}, "busy": False}
_state_mu = threading.Lock()


def distro_names(*flags: str) -> Optional[list[str]]:
    """The distros ``wsl.exe -l -q`` lists (with ``--running``: those
    running now), ``None`` when it couldn't say."""
    try:
        out = decode(wsl_run(10, "-l", "-q", *flags))
    except (OSError, subprocess.SubprocessError):
        return None
    return [line.strip().strip("\x00") for line in out.splitlines() if line.strip().strip("\x00")]


def seen_path() -> Path:
    """The distros with claude-science as last probed (magpie's ``wsl.json``):
    a stopped one keeps its row without being started to be asked."""
    from ..keys import gateway_dir
    return gateway_dir() / "claude-science-wsl.json"


def seen() -> dict[str, Distro]:
    import json
    try:
        data = json.loads(seen_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    found: dict[str, Distro] = {}
    for item in data if isinstance(data, list) else []:
        try:
            distro = _distro(item)
        except (TypeError, AttributeError):
            continue
        if distro.name:
            found[distro.name] = distro
    return found


def refresh() -> dict[str, Distro]:
    """Probe the running distros now; what was found, by name. Those with
    claude-science are kept in :func:`seen_path`, less a distro no longer
    installed."""
    import json
    found: dict[str, Distro] = {}
    for name in distro_names("--running") or []:
        try:
            out = decode(science_wsl_run(name, 30, PROBE_SCRIPT))
        except (OSError, subprocess.SubprocessError):
            continue
        found[name] = parse_probe(name, out)
    kept = seen()
    installed = distro_names()
    for name in list(kept):
        if name in found or installed is not None and name not in installed:
            kept.pop(name)
    kept.update({name: distro for name, distro in found.items() if distro.bin})
    try:
        from ..edit import write_atomic
        write_atomic(seen_path(), json.dumps([asdict(d) for d in kept.values()]), keep_mode=False)
    except OSError:
        pass
    with _state_mu:
        _state["distros"], _state["at"], _state["busy"] = found, time.monotonic(), False
    return found


def running() -> dict[str, Distro]:
    """The running distros as last probed, by name; a probe older than
    :data:`FRESH` is done again in the background (the agents' list is read
    on every request, and wsl.exe may take seconds)."""
    if not wsl_on():
        return {}
    with _state_mu:
        stale = time.monotonic() - _state["at"] > FRESH or not _state["at"]
        if stale and not _state["busy"]:
            _state["busy"] = True
            threading.Thread(target=_refresh_quietly, name="claude-science-wsl-probe", daemon=True).start()
        return dict(_state["distros"])


def _refresh_quietly() -> None:
    try:
        refresh()
    except Exception:  # noqa: BLE001 - tried again after FRESH
        with _state_mu:
            _state["busy"], _state["at"] = False, time.monotonic()


# A distro's Claude Science

def safe(name: str) -> str:
    """A distro's name as part of a file name."""
    return "".join(c if c in "-_." or c.isascii() and c.isalnum() else "_" for c in name)


def mark_path(name: str) -> Path:
    """The connection's record for distro ``name`` (the engine writes it)."""
    from ..keys import gateway_dir
    return gateway_dir() / f"claude-science-wsl-{safe(name)}.json"


def note_path(name: str) -> Path:
    """The daemon OpenProgram started in distro ``name``."""
    from ..keys import gateway_dir
    return gateway_dir() / f"claude-science-wsl-{safe(name)}.daemon.json"


def noted() -> dict[str, Distro]:
    """The distros of a daemon OpenProgram started, as noted then, by name: a
    connected distro's row stays while the distro is stopped."""
    from ..keys import gateway_dir
    import json
    found: dict[str, Distro] = {}
    try:
        notes = sorted(gateway_dir().glob("claude-science-wsl-*.daemon.json"))
    except OSError:
        return found
    for path in notes:
        try:
            data = json.loads(path.read_text(encoding="utf-8")).get("distro") or {}
            distro = _distro(data)
        except (OSError, ValueError, TypeError, AttributeError):
            continue
        if distro.name:
            found[distro.name] = distro
    return found


_keepers: dict[str, cs.Keeper] = {}
_locks: dict[str, threading.Lock] = {}
_keepers_mu = threading.Lock()


def _gateway_port(base: str) -> str:
    parts = urlsplit(base)
    return str(parts.port or (443 if parts.scheme == "https" else 80))


def _join(host: str, port: str) -> str:
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


def relay(name: str, port: str, to: str) -> None:
    """Start the relay in distro ``name`` on ``port`` to ``to``, or stop it for ``""``."""
    try:
        science_wsl_run(name, 30, RELAY_SCRIPT, port, to)
    except subprocess.CalledProcessError as exc:
        said = decode(exc.output or b"").strip()
        raise cs.ScienceError(f"the relay to OpenProgram's gateway in WSL {name}: {said or exc}",
                              zh=f"WSL {name} 中到 OpenProgram 网关的转发：{said or exc}") from exc
    except (OSError, subprocess.SubprocessError) as exc:
        raise cs.ScienceError(f"the relay to OpenProgram's gateway in WSL {name}: {exc}",
                              zh=f"WSL {name} 中到 OpenProgram 网关的转发：{exc}") from exc


def host(distro: Distro, cfg: Optional[str] = None) -> cs.Host:
    """The Claude Science of ``distro`` (magpie ``scienceInWSL``)."""
    cfg = wsl_config() if cfg is None else cfg
    with _keepers_mu:
        keeper = _keepers.setdefault(distro.name, cs.Keeper())
        mu = _locks.setdefault(distro.name, threading.Lock())

    def run(_bin: str, gw: str, *args: str) -> bytes:
        try:
            return science_wsl_run(distro.name, 90, SCRIPT, gw, *args)
        except subprocess.CalledProcessError as exc:
            said = decode(exc.output or b"").strip()
            raise subprocess.SubprocessError(f"{exc}: {said}" if said else str(exc)) from exc

    found = cs.Host(
        id=f"{cs.ID}@wsl:{distro.name}",
        # found by the probe: the script finds it again where it runs
        bin=lambda: "claude-science" if distro.bin else "",
        run=run,
        dir=lambda: _dir(distro),
        stat=lambda _bin: os.stat(distro.local(distro.home) / ".local" / "bin" / "claude-science"),
        mark=lambda: mark_path(distro.name), note=lambda: note_path(distro.name),
        keeper=lambda: keeper, mu=mu, note_extra={"distro": asdict(distro)},
    )
    if distro.relay(cfg):
        def ready() -> None:
            port = _gateway_port(found.gateway_url() or _worker())
            relay(distro.name, port, _join(distro.host(), port))

        def unready() -> None:
            relay(distro.name, _gateway_port(_worker()), "")
        found.ready, found.unready = ready, unready
    return found


def _dir(distro: Distro) -> Path:
    """``~/.claude-science`` as OpenProgram opens it: where it leads, when it
    is a link (magpie ``scienceInWSL``'s ``dir``); a link that couldn't be
    resolved leaves it as it is."""
    folder = distro.local(distro.home) / ".claude-science"
    try:
        return distro.open(folder)
    except ValueError:
        return folder


def _worker() -> str:
    from ..address import worker_base_url
    return worker_base_url()


def address(distro: Distro, at: Wiring, cfg: Optional[str] = None) -> str:
    """The address the distro's daemon is given: the gateway's own, or, under
    NAT, 127.0.0.1 at the gateway's port there, where the relay listens."""
    base = at.base("anthropic")
    cfg = wsl_config() if cfg is None else cfg
    if not distro.relay(cfg):
        return base
    parts = urlsplit(base)
    return urlunsplit((parts.scheme, f"127.0.0.1:{_gateway_port(base)}", parts.path, parts.query, parts.fragment))


def reach(name: str, base: str) -> tuple[bool, bool]:
    """Whether ``base`` answers from inside the running distro ``name``, and
    whether that could be told (magpie ``wslReach``)."""
    return wsl_net.reach(lambda timeout, *args: wsl_run(timeout, *args), name, base)


firewall_command = wsl_net.firewall_command


_reached: dict[str, tuple[float, bool]] = {}


def agent_in(distro: Distro, live: bool = True, cfg: Optional[str] = None) -> Agent:
    """The row of ``distro``'s Claude Science (magpie ``scienceIn``); ``live``
    False for a stopped distro whose daemon OpenProgram started: shown, and
    disconnected without starting the distro."""
    cfg = wsl_config() if cfg is None else cfg
    at_host = host(distro, cfg)
    notice = cs.notice_for(at_host)

    def on_route(folder: Path, connected: bool, record: dict[str, Any]) -> None:
        if not live and not connected:
            # its daemon went with the distro: only OpenProgram's note goes
            at_host.note().unlink(missing_ok=True)
            return
        cs.route_for(at_host)(folder, connected, record)

    def check() -> str:
        said = at_host.check()
        if said or not live or not distro.relay(cfg) or not at_host.wired():
            return said
        # the relay leads to Windows' address on the WSL network, where the
        # gateway listens and Windows' firewall may keep WSL out
        port = _gateway_port(at_host.gateway_url())
        target = f"http://{_join(distro.host(), port)}"
        seen = _reached.get(target)
        if seen is None or time.monotonic() - seen[0] > 60:
            ok, known = reach(distro.name, target)
            seen = _reached[target] = (time.monotonic(), ok or not known)
            # shut from WSL under NAT: another of Windows' addresses may answer
            wsl_net.shut_from(distro.name, target, distro.gateway, distro.net, ok, known,
                              lambda name, base: reach(name, base))
        if seen[1]:
            return ""
        return tr(f"{cs.NAME} in WSL {distro.name} reaches OpenProgram's gateway through a relay to {target}, where "
                  "nothing answers from WSL: OpenProgram must listen there, and Windows' firewall may keep WSL out "
                  f"(in an administrator's PowerShell: {firewall_command()}). On Windows 11, networkingMode=mirrored "
                  "under [wsl2] in %UserProfile%\\.wslconfig lets WSL reach it at 127.0.0.1 instead.",
                  f"WSL {distro.name} 中的 {cs.NAME} 通过到 {target} 的中继连接 OpenProgram 的网关，但从 WSL 访问该地址没有响应："
                  "OpenProgram 必须在该地址监听，而且 Windows 防火墙可能阻止了 WSL"
                  f"（在管理员 PowerShell 中运行：{firewall_command()}）。在 Windows 11 上，也可以在 %UserProfile%\\.wslconfig "
                  "的 [wsl2] 下设置 networkingMode=mirrored，让 WSL 通过 127.0.0.1 访问。")

    def said() -> str:
        if distro.no_relay(cfg):
            return tr(f"WSL {distro.name} is in {distro.net} networking with localhostForwarding=false in "
                      f"%UserProfile%\\.wslconfig, so 127.0.0.1 there, where its {cs.NAME} was pointed, isn't relayed "
                      "to Windows, where OpenProgram listens. Remove localhostForwarding=false under [wsl2] (it is on "
                      "by default) and run wsl --shutdown.",
                      f"WSL {distro.name} 使用 {distro.net} 网络，并在 %UserProfile%\\.wslconfig 中设置了 localhostForwarding=false，"
                      f"因此 {cs.NAME} 使用的 127.0.0.1 不会转发到 OpenProgram 所在的 Windows。"
                      "请删除 [wsl2] 下的 localhostForwarding=false（默认开启），然后运行 wsl --shutdown。")
        return notice()

    return Agent(
        id=at_host.id, name=f"{cs.NAME} · WSL {distro.name}", icon="anthropic", kind="app",
        protocol="anthropic", detect=lambda: bool(distro.bin), detect_only=True, path=lambda: mark_path(distro.name),
        fields=[Field("model", "Model"), provider_field(cs.PROVIDER_NOTE, cs.PROVIDER_NOTE_ZH)],
        # Claude Science's own key in its path: the gateway serves it as
        # Claude Science (magpie's WSL requests are known by its header)
        named_key=True, key_of=cs.ID, path_keyed=True,
        wire=cs.wire_for(at_host, lambda at: address(distro, at, cfg)),
        on_route=on_route, notice=said, check=check, keep=at_host.keep_once if live else None,
    )


def agents() -> list[Agent]:
    """The rows of the distros that have claude-science, running or as last
    seen, and of those OpenProgram started its daemon in (none off Windows)."""
    if not wsl_on():
        return []
    cfg = wsl_config()
    now = running()
    rows = [agent_in(distro, True, cfg) for distro in now.values() if distro.bin]
    asleep = {**seen(), **noted()}
    for name, distro in asleep.items():
        if name not in now:
            rows.append(agent_in(distro, False, cfg))
        elif not now[name].bin and name in noted():
            rows.append(agent_in(now[name], True, cfg))
    return rows


__all__ = ["SCRIPT", "RELAY_SCRIPT", "REACH_SCRIPT", "PROBE_SCRIPT", "Distro", "parse_probe", "wsl_setting",
           "host", "address", "agent_in", "agents", "mark_path", "note_path", "refresh", "running"]
