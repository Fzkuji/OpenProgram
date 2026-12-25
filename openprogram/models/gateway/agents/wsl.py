"""WSL distros on Windows: which run, what an agent's folder there is, a
command run in one. The pieces every agent in a distro stands on.

After yetone/magpie ``internal/agent/wsl.go`` (``distro``, ``place``,
``wslProbeScript``, ``parseProbe``, ``wslRun``, ``wslList``, ``wslSetting``,
``distro.base``, ``distro.host``, ``distro.where``, ``distro.native``,
``distro.open``, ``place.open``, ``wslLinkPaths``, ``below``,
``distro.chmod``) (MIT License, Copyright (c) yetone).

A running distro is probed once a minute in the background (wsl.exe may
take seconds, and the agents' list is read on every request), and never
started to be asked: a stopped one is left as last seen. The probe says the
distro's ``$HOME``, which of the folders and commands the agents look for
it has (:func:`want` adds to them), where Windows' drives are mounted in
it, WSL's networking mode as its ``wslinfo`` says, and its default route,
which is Windows as the distro reaches it under NAT; under bridged
networking that is the LAN's router, and Windows is at its own address on
the bridge's adapter (``wsl_net.host_at``). A command on Windows' drives
(WSL puts Windows' PATH on the distro's) isn't the distro's.

OpenProgram opens a distro's files through ``\\\\wsl.localhost\\<distro>``
(:meth:`Distro.local`); one under a mounted drive (``/mnt/c/…``) is opened
on the drive itself (:meth:`Distro.where`). The gateway, from inside the
distro, is OpenProgram's own address while the distro's 127.0.0.1 is
Windows' (mirrored or consomme networking, or mirrored in ``.wslconfig``
where there is no wslinfo), else Windows' address on the WSL network, where
the Worker also listens for the gateway alone
(``interfaces/server/wsl_listener.py``; :meth:`Distro.base`), or, under NAT
where a firewall keeps WSL off that address, the WSL via found in its place
(``wsl_net.py``; :meth:`Distro.host`).

Through ``\\\\wsl.localhost`` Windows can't follow a link the distro has: a
path below ``~/.claude``, when that leads to ``/mnt/c/Users/me/.claude``, can
be neither made, written, read nor listed. So the probe asks the distro
where each agent's folder (and its ``skills``), and the folders and files the
agents keep beside theirs (:data:`LINK_PATHS`), lead when they are links
(``readlink -f``), and a path at or below one is opened where it leads
(:meth:`Distro.open`): on one of Windows' drives, there itself; elsewhere in
the distro, through ``\\\\wsl.localhost`` again. One the distro couldn't
resolve is not guessed at: nothing is written through it.
"""
from __future__ import annotations

import ipaddress
import os
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlsplit, urlunsplit

from openprogram.host._platform.language import explained, tr

from . import wsl_net

#: WSL's networking modes in which a distro's 127.0.0.1 is Windows' (magpie ``wslrun.HostLoopback``).
HOST_LOOPBACK = wsl_net.HOST_LOOPBACK
#: How long a probe of the running distros is taken as it is.
FRESH = 60.0

#: The folders under $HOME and the commands the probe asks after; an agent
#: in a distro adds its own (:func:`want`).
DIRS: set[str] = set()
BINS: set[str] = set()
#: The paths under $HOME the probe asks where they lead besides each agent's
#: folder and its skills (magpie ``wslLinkPaths``): the folders and files the
#: agents keep beside theirs.
LINK_PATHS = (".config", ".local", ".local/share", ".agents", ".agents/skills", ".gemini", ".gemini/config",
              ".gemini/skills", ".kimi", ".reasonix", ".claude.json", ".slock", ".kimi-code/sessions", ".copilot")


def want(*, dirs: tuple[str, ...] = (), bins: tuple[str, ...] = ()) -> None:
    """Have the probe ask after ``dirs`` (under $HOME) and ``bins`` (commands)."""
    DIRS.update(dirs)
    BINS.update(bins)


def link_paths(dirs: Optional[set[str]] = None) -> list[str]:
    """The paths under $HOME the probe asks where they lead (magpie
    ``wslLinkPaths``): :data:`LINK_PATHS`, and each folder asked after with
    its ``skills``."""
    dirs = DIRS if dirs is None else dirs
    out = set(LINK_PATHS)
    for folder in dirs:
        out.update((folder, folder + "/skills"))
    return sorted(out)


def below(path: str, folder: str) -> Optional[str]:
    """What follows ``folder`` in ``path`` when ``path`` is it or under it,
    letters' case aside (magpie ``below``); ``None`` when it isn't."""
    if len(path) < len(folder) or path[:len(folder)].lower() != folder.lower():
        return None
    rest = path[len(folder):]
    if rest and rest[0] not in ("/", "\\"):
        return None
    return rest


def on() -> bool:
    """WSL distros are looked for: on Windows only. Tests replace it."""
    return sys.platform == "win32"


def run(timeout: float, *args: str) -> bytes:
    """``wsl.exe`` run with ``args``; what it printed. Raises
    ``subprocess.CalledProcessError`` (its output in ``output``) when it
    fails. Tests replace it."""
    env = dict(os.environ, WSL_UTF8="1")  # wsl.exe speaks UTF-16 unless told otherwise
    return subprocess.run(["wsl.exe", *args], env=env, capture_output=True, timeout=timeout, check=True).stdout


def run_in(name: str, timeout: float, script: str, *args: str) -> bytes:
    """``script`` run by a login sh in distro ``name``, ``args`` its ``$1``…"""
    return run(timeout, "-d", name, "-e", "sh", "-lc", script, "sh", *args)


def decode(raw: bytes) -> str:
    """wsl.exe's output: UTF-16 (with or without a BOM) or UTF-8 (magpie ``decodeWSL``)."""
    if raw.startswith(b"\xff\xfe") or raw.startswith(b"\xfe\xff"):
        return raw.decode("utf-16", errors="replace")
    if len(raw) >= 2 and raw[1:2] == b"\x00":
        return raw.decode("utf-16-le", errors="replace")
    return raw.decode("utf-8", errors="replace")


def config() -> str:
    """``%UserProfile%\\.wslconfig``, ``""`` when there is none."""
    try:
        return decode((Path.home() / ".wslconfig").read_bytes()).lstrip("\ufeff")
    except OSError:
        return ""


def setting(cfg: str, key: str) -> tuple[str, bool]:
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
    """One WSL distro, as probed (magpie ``distro``)."""

    name: str
    home: str = ""                                    # $HOME inside it
    root: str = ""                                    # where its / is opened: \\wsl.localhost\<name>
    has: list[str] = field(default_factory=list)      # "dir:.claude", "bin:claude": what the probe found
    paths: dict[str, str] = field(default_factory=dict)   # where each command found is
    drives: dict[str, str] = field(default_factory=dict)  # Windows' drives by mount point: "/mnt/c": "C:"
    net: str = ""                                     # WSL's networking mode as wslinfo says, "" for none
    gateway: str = ""                                 # Windows as the distro reaches it, when not at 127.0.0.1
    running: bool = True
    # the agents' folders (and files) under $HOME that lead elsewhere, by
    # their path under it (".claude"): where readlink -f there says they
    # lead, "" where it couldn't say
    links: dict[str, str] = field(default_factory=dict)

    def found(self, dir: str = "", bin: str = "") -> bool:
        """The probe found the folder ``dir`` under $HOME or the command ``bin``."""
        return bool(dir) and f"dir:{dir}" in self.has or bool(bin) and f"bin:{bin}" in self.has

    def local(self, linux: str) -> Path:
        """A path inside the distro as OpenProgram opens it (magpie ``distro.local``)."""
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

    def native(self, local: Any) -> str:
        """A path OpenProgram opens as the distro spells it (magpie
        ``distro.native``): one opened where a link leads is spelt through
        the link, as the agent there knows it."""
        text = str(local)
        best, spelt = "", ""
        for rel, to in self.links.items():
            if not to:
                continue
            at = str(self.where(to))
            rest = below(text, at)
            if rest is not None and len(at) > len(best):
                best, spelt = at, self.home.rstrip("/") + "/" + rel + rest.replace("\\", "/")
        if best:
            return spelt
        rel = text[len(self.root):] if text.lower().startswith(self.root.lower()) else text
        rel = rel.replace("\\", "/")
        return rel if rel.startswith("/") else "/" + rel

    def open(self, local: Any) -> Path:
        """``local``, a path in the distro as OpenProgram opens it, where it
        can be opened (magpie ``distro.open``): one at or below a folder that
        leads elsewhere is opened where it leads. Raises ``ValueError`` for a
        link the distro couldn't resolve: where it leads isn't guessed."""
        home = str(self.local(self.home))
        text = str(local)
        best, rest = "", ""
        for rel in self.links:
            after = below(text, home + os.sep + rel.replace("/", os.sep))
            if after is not None and len(rel) > len(best):
                best, rest = rel, after
        if not best:
            return Path(local)
        to = self.links[best]
        if not to:
            raise explained(ValueError(f"~/{best} in WSL {self.name} is a link OpenProgram couldn't follow (readlink -f there "
                                       "failed), so nothing is written through it; check where it points from a shell there"),
                            f"WSL {self.name} 中的 ~/{best} 是 OpenProgram 无法跟随的链接（在其中运行 readlink -f 失败），因此不通过它写入任何内容；请在那里的 Shell 中检查它指向哪里")
        return Path(str(self.where(to)) + rest)

    def join(self, *parts: str) -> Path:
        """``~/<parts>`` where OpenProgram can open it (magpie ``place.join``):
        through a link of the distro's, where it leads; below one the distro
        couldn't resolve, as it is (:meth:`require_reach` says why)."""
        local = self.local(self.home).joinpath(*parts)
        try:
            return self.open(local)
        except ValueError:
            return local

    def require_reach(self, *parts: str) -> None:
        """Raise ``AgentConfigError`` when ``~/<parts>`` can't be opened: a
        link on the way the distro couldn't resolve."""
        from .engine import AgentConfigError
        try:
            self.open(self.local(self.home).joinpath(*parts))
        except ValueError as exc:
            raise AgentConfigError(str(exc)) from exc

    def mirrored(self, cfg: Optional[str] = None) -> bool:
        """Its 127.0.0.1 is Windows': wslinfo says mirrored or consomme, or,
        with no wslinfo to say, .wslconfig sets mirrored (magpie ``mirror``)."""
        if self.net.lower() in HOST_LOOPBACK:
            return True
        cfg = config() if cfg is None else cfg
        return self.net == "" and setting(cfg, "networkingMode")[0].lower() == "mirrored"

    def no_relay(self, cfg: Optional[str] = None) -> bool:
        """Consomme with localhostForwarding=false: its 127.0.0.1 is its own after all."""
        cfg = config() if cfg is None else cfg
        value, found = setting(cfg, "localhostForwarding")
        off = found and (value.lower() == "false" or value == "0")
        return self.net.lower() != "mirrored" and self.net.lower() in HOST_LOOPBACK and off

    def host(self) -> str:
        """Windows as the distro reaches it: :attr:`gateway`, or under NAT
        the WSL via where a firewall keeps WSL off it (magpie ``distro.host``)."""
        return wsl_net.host(self.gateway, self.net)

    def base(self, url: str, cfg: Optional[str] = None) -> str:
        """``url``, an address of the gateway on this machine, as the distro
        reaches it (magpie ``distro.base``): itself while the distro's
        127.0.0.1 is Windows' or no route to Windows is known, else at
        Windows' address as the distro reaches it (:meth:`host`)."""
        if self.mirrored(cfg) or not self.gateway:
            return url
        parts = urlsplit(url)
        to = self.host()
        host = f"[{to}]" if ":" in to else to
        port = parts.port or (443 if parts.scheme == "https" else 80)
        return urlunsplit((parts.scheme, f"{host}:{port}", parts.path, parts.query, parts.fragment))

    def chmod(self, local: Path) -> None:
        """The group's and others' bits taken off a file of the distro from
        inside it (magpie ``distro.chmod``): written through
        \\\\wsl.localhost it is 0644 there whatever mode is asked for."""
        if not self.running or not Path(local).exists():
            return
        try:
            run(30, "-d", self.name, "-e", "chmod", "go-rwx", self.native(local))
        except (OSError, subprocess.SubprocessError):
            pass  # the next write tries again


def probe_script(dirs: Optional[set[str]] = None, bins: Optional[set[str]] = None) -> str:
    """What a running distro is asked (magpie ``wslProbeScript``): its home,
    each folder and command asked after (a command with where it is, never
    one on Windows' drives), where Windows' drives are mounted, its default
    route and nameserver, WSL's networking mode, and where each of
    :func:`link_paths` leads when it is a link ("link:.claude /mnt/c/…", or
    the path alone where readlink -f couldn't say; a $HOME that is itself
    through a link is left as it is)."""
    dirs = DIRS if dirs is None else dirs
    bins = BINS if bins is None else bins
    script = ("wm=$(awk '$1 ~ /^[A-Za-z]:/ {print $2}' /proc/mounts 2>/dev/null); "
              'wslwin() { case "$1" in /mnt/[A-Za-z]/*) return 0;; esac; for m in $wm; do case "$1/" in "$m"/*) return 0;; esac; done; return 1; }; '
              'wslbin() { for d in "$HOME/.local/bin" "$HOME/.bun/bin" "$HOME/.npm-global/bin" "$HOME/.volta/bin" "$HOME/.claude/local"; do [ -x "$d/$1" ] && { echo "$d/$1"; return 0; }; done; return 1; }; '
              'wslcmd() { p=$(command -v "$1" 2>/dev/null) && case "$p" in /*) wslwin "$p" || { echo "$p"; return 0; };; esac; wslbin "$1"; }; '
              'echo "home:$HOME"; ')
    for folder in sorted(dirs):
        script += f'[ -d "$HOME/{folder}" ] && echo dir:{folder}; '
    for command in sorted(bins):
        script += f'p=$(wslcmd {command}) && echo "bin:{command} $p"; '
    script += ('h=$(readlink -f -- "$HOME" 2>/dev/null); for r in ' + " ".join(link_paths(dirs)) + '; do p="$HOME/$r"; '
               '{ [ -e "$p" ] || [ -L "$p" ]; } || continue; '
               'if t=$(readlink -f -- "$p" 2>/dev/null) && [ -n "$t" ]; then [ "$t" = "$p" ] || [ "$t" = "$h/$r" ] '
               '|| echo "link:$r $t"; else echo "link:$r"; fi; done; ')
    script += ("awk '$1 ~ /^[A-Za-z]:/ {print \"win:\" $2 \" \" toupper(substr($1,1,1)) \":\"}' /proc/mounts 2>/dev/null; "
               "ip route show default 2>/dev/null | head -n1 | sed 's/^/route:/'; "
               "grep -m1 '^nameserver' /etc/resolv.conf 2>/dev/null | sed 's/^/ns:/'; "
               'command -v wslinfo >/dev/null 2>&1 && echo "net:$(wslinfo --networking-mode 2>/dev/null)"; true')
    return script


def _ip(value: str) -> bool:
    try:
        ipaddress.ip_address(value)
    except ValueError:
        return False
    return True


def parse_probe(name: str, out: str) -> Optional[Distro]:
    """A distro as :func:`probe_script` describes it (magpie ``parseProbe``);
    ``None`` for one that named no home."""
    found = Distro(name=name, root="\\\\wsl.localhost\\" + name)
    bins: dict[str, str] = {}
    win: list[str] = []
    ns = ""
    for line in out.splitlines():
        line = line.strip()
        key, _, value = line.partition(":")
        if key == "home":
            found.home = value.rstrip("/")
        elif key == "dir":
            found.has.append(line)
        elif key == "bin":
            command, _, path = value.partition(" ")
            bins[command] = path.strip()
        elif key == "win":
            words = value.split()
            if words and words[0].startswith("/"):
                mount = words[0].rstrip("/")
                win.append(mount + "/")
                if len(words) > 1 and len(words[1]) == 2 and words[1][1] == ":" and words[1][0].isalpha():
                    found.drives[mount] = words[1].upper()
        elif key == "route":
            words = value.split()
            if len(words) >= 3 and words[1] == "via" and _ip(words[2]):
                found.gateway = words[2]
        elif key == "ns":
            words = value.split()
            if len(words) >= 2 and _ip(words[1]):
                ns = words[1]
        elif key == "net":
            mode = value.strip().lower()
            if mode and not any(c in mode for c in " \t"):
                found.net = mode
        elif key == "link":
            # link:.claude /mnt/c/Users/me/.claude; the path alone where it
            # couldn't be resolved
            rel, _, to = value.partition(" ")
            if rel in link_paths():
                to = to.strip()
                found.links[rel] = to.rstrip("/") if to.startswith("/") else ""
    if not found.home.startswith("/"):
        return None
    for command, path in bins.items():
        on_windows = path.startswith("/mnt/") and len(path) > 6 and path[5].isalpha() and path[6] == "/" \
            or any(path.startswith(mount) for mount in win)
        if not on_windows:
            found.has.append(f"bin:{command}")
            if path.startswith("/"):
                found.paths[command] = path
    if not found.gateway:
        found.gateway = ns
    # the default route of a distro whose 127.0.0.1 is Windows' is Windows'
    # own next hop, not Windows; a bridged distro's is the LAN's router, and
    # Windows is at its address on the bridge's adapter (magpie wslrun.HostAt)
    found.gateway = wsl_net.host_at(found.net, found.gateway, wsl_net.nets())
    return found


def names(*flags: str) -> Optional[list[str]]:
    """The distros ``wsl.exe -l -q`` lists (``--running``: those running
    now), ``None`` when it couldn't say (magpie ``wslList``)."""
    try:
        out = decode(run(10, "-l", "-q", *flags))
    except (OSError, subprocess.SubprocessError):
        return None
    return [line.strip().strip("\x00") for line in out.splitlines() if line.strip().strip("\x00")]


# The running distros, probed in the background

_state: dict[str, Any] = {"at": 0.0, "distros": {}, "busy": False}
_mu = threading.Lock()


def look(name: str) -> Optional[Distro]:
    """Probe the distro ``name`` now, which starts a stopped one; ``None`` when it did not answer."""
    try:
        return parse_probe(name, decode(run_in(name, 30, probe_script())))
    except (OSError, subprocess.SubprocessError):
        return None


def refresh() -> dict[str, Distro]:
    """Probe the running distros now; what was found, by name."""
    found: dict[str, Distro] = {}
    for name in names("--running") or []:
        distro = look(name)
        if distro is not None:
            found[name] = distro
    with _mu:
        _state["distros"], _state["at"], _state["busy"] = found, time.monotonic(), False
    return found


def _refresh_quietly() -> None:
    try:
        refresh()
    except Exception:  # noqa: BLE001 - tried again after FRESH
        with _mu:
            _state["busy"], _state["at"] = False, time.monotonic()


def running() -> dict[str, Distro]:
    """The running distros as last probed, by name; a probe older than
    :data:`FRESH` is done again in the background. None off Windows."""
    if not on():
        return {}
    with _mu:
        stale = not _state["at"] or time.monotonic() - _state["at"] > FRESH
        if stale and not _state["busy"]:
            _state["busy"] = True
            threading.Thread(target=_refresh_quietly, name="wsl-probe", daemon=True).start()
        return dict(_state["distros"])


def reach(name: str, base: str) -> tuple[bool, bool]:
    """Whether ``base`` answers from inside the running distro ``name``, and
    whether that could be told (magpie ``wslReach``)."""
    return wsl_net.reach(lambda timeout, *args: run(timeout, *args), name, base)


def check(distro: Distro, agent: str, url: str) -> str:
    """What keeps ``agent``, connected in the running ``distro``, off the
    gateway at ``url`` (an address of it on this machine) as the distro
    reaches it: nothing answering there from WSL, ``""`` for nothing or not
    known yet (magpie ``unreachable``). A shut address under NAT starts the
    search for a WSL via (``wsl_net.find_via``)."""
    if not distro.running or distro.mirrored() or not distro.gateway:
        return ""
    return wsl_net.check(agent, distro.name, distro.base(url), gateway=distro.gateway, net=distro.net,
                         ask=lambda name, base: reach(name, base))


def not_mirrored(distro: Distro, agent: str, url: str) -> str:
    """The notice of an agent in a distro not known to be in mirrored
    networking (magpie ``noticeWSLNotMirrored`` / ``noticeWSLNoMode``)."""
    said = tr(f"WSL {distro.name} is in {distro.net} networking", f"WSL {distro.name} 使用 {distro.net} 网络") if distro.net else \
        tr(f"WSL {distro.name} doesn't say its networking mode, and %UserProfile%\\.wslconfig doesn't set mirrored",
           f"WSL {distro.name} 没有说明它的网络模式，%UserProfile%\\.wslconfig 也没有设置镜像网络")
    return tr(f"{said}, so {agent} there reaches OpenProgram's gateway at {url}, Windows' address on the WSL "
              "network: OpenProgram must listen there, and Windows' firewall may keep WSL out. On Windows 11, "
              "networkingMode=mirrored under [wsl2] in %UserProfile%\\.wslconfig lets it reach 127.0.0.1 instead.",
              f"{said}，因此其中的 {agent} 通过 {url}（Windows 在 WSL 网络中的地址）访问 OpenProgram 的网关：OpenProgram 必须在该地址监听，"
              "而且 Windows 防火墙可能阻止 WSL。在 Windows 11 上，也可以在 %UserProfile%\\.wslconfig 的 [wsl2] 下设置 "
              "networkingMode=mirrored，让它访问 127.0.0.1。")


__all__ = ["Distro", "HOST_LOOPBACK", "LINK_PATHS", "below", "check", "link_paths", "config", "decode", "look", "names", "not_mirrored", "on", "parse_probe",
           "probe_script", "reach", "refresh", "run", "run_in", "running", "setting", "want"]
