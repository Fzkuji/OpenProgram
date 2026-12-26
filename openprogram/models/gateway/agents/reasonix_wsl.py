"""Reasonix's native CLI in a WSL distro, an agent of its own (``reasonix@wsl:<distro>``).

After yetone/magpie ``internal/agent/wsl.go`` (its ``reasonix`` kind, the
distro probe and listing, networking, ``distro.host``, ``wslAgent``'s
``reachFrom``) and ``internal/wslrun/wslrun.go`` (``HostAt``; MIT License,
Copyright (c) yetone).
On Windows, OpenProgram lists the distros (``wsl.exe -l -q``), asks each
running one, never starting a stopped one, for its ``$HOME``, where its
``reasonix`` is (not one on Windows' drives, which WSL puts on its PATH) and
the version it gives (1.39.x or 2.x is the native CLI: the historical npm
client is ``reasonix`` too), where ``~/.reasonix`` leads when it is a link,
Windows' drives, its default route and WSL's networking mode. Reasonix there
keeps Linux's ``~/.reasonix`` (its ``REASONIX_HOME`` isn't read), edited
through ``\\\\wsl.localhost\\<distro>``; a folder that is a link is opened
where it leads, on Windows' drive itself for one there. Its provider names
the gateway at 127.0.0.1 when the distro's 127.0.0.1 is Windows' (mirrored
or consomme networking, as ``wslinfo`` says it, or mirrored in
``.wslconfig`` where there is no ``wslinfo``), else at Windows as the distro
reaches it, with a notice saying so: under NAT its address on the WSL
network, or the WSL via found in its place where a firewall keeps WSL off
that (a connected row asks from the distro whether the gateway answers,
and one shut starts that search), and under bridged networking Windows' own
address on the bridge's adapter, not the LAN's router the distro's default
route names (``wsl_net.py``). What a probe found is kept
(``reasonix-wsl.json``), so a stopped distro's Reasonix is still listed,
its files left unread until something is changed there.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Optional

from openprogram.host._platform.language import tr

from . import wsl_net
from .base import Agent, Wiring

#: How long a probe is trusted before the distros are asked again.
FRESH = 60.0
#: Mount roots WSL puts Windows' drives at unless told otherwise.
_MNT = re.compile(r"^/mnt/([A-Za-z])(/|$)")
_VERSION = re.compile(r"(?:^|[^\w.])v?(\d+\.\d+(?:\.\d+)*(?:-[0-9A-Za-z][0-9A-Za-z.]*)?)")
_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")

RESTART = "Reasonix in WSL {distro} reads its settings at start-up — start a new reasonix process to use this."
RESTART_ZH = "WSL {distro} 中的 Reasonix 在启动时读取设置；请启动新的 reasonix 进程。"
NOT_MIRRORED = ("WSL {distro} is in {net} networking, not mirrored, so its Reasonix was pointed at Windows ({url}) "
                "rather than 127.0.0.1; it reaches OpenProgram there only while the gateway listens beyond 127.0.0.1 "
                "and Windows' firewall lets WSL in. For 127.0.0.1, set networkingMode=mirrored under [wsl2] in "
                "%UserProfile%\\.wslconfig and run wsl --shutdown, then pick the model again.")
NOT_MIRRORED_ZH = ("WSL {distro} 使用 {net} 网络，不是镜像网络，因此其中的 Reasonix 使用 Windows 的地址（{url}），不使用 127.0.0.1；"
                   "只有网关在 127.0.0.1 之外的地址监听，并且 Windows 防火墙允许 WSL 访问时，它才能连接 OpenProgram。要使用 127.0.0.1，"
                   "请在 %UserProfile%\\.wslconfig 的 [wsl2] 下设置 networkingMode=mirrored，运行 wsl --shutdown，然后重新选择模型。")
NO_MODE = ("OpenProgram couldn't ask WSL {distro} its networking mode (it has no wslinfo) and "
           "%UserProfile%\\.wslconfig doesn't set it to mirrored, so its Reasonix was pointed at Windows ({url}) "
           "rather than 127.0.0.1; it reaches OpenProgram there only while the gateway listens beyond 127.0.0.1 "
           "and Windows' firewall lets WSL in. For 127.0.0.1, set networkingMode=mirrored under [wsl2] in "
           "%UserProfile%\\.wslconfig and run wsl --shutdown, then pick the model again.")
NO_MODE_ZH = ("OpenProgram 无法查询 WSL {distro} 的网络模式（其中没有 wslinfo），%UserProfile%\\.wslconfig 也没有把它设为镜像网络，"
              "因此其中的 Reasonix 使用 Windows 的地址（{url}），不使用 127.0.0.1；只有网关在 127.0.0.1 之外的地址监听，"
              "并且 Windows 防火墙允许 WSL 访问时，它才能连接 OpenProgram。要使用 127.0.0.1，"
              "请在 %UserProfile%\\.wslconfig 的 [wsl2] 下设置 networkingMode=mirrored，运行 wsl --shutdown，然后重新选择模型。")
NO_RELAY = ("WSL {distro} is in {net} networking with localhostForwarding=false in %UserProfile%\\.wslconfig, "
            "so 127.0.0.1 there, where its Reasonix was pointed, isn't relayed to Windows, where OpenProgram "
            "listens. Remove localhostForwarding=false under [wsl2] (it is on by default) and run wsl --shutdown.")
NO_RELAY_ZH = ("WSL {distro} 使用 {net} 网络，并在 %UserProfile%\\.wslconfig 中设置了 localhostForwarding=false，"
               "因此其中的 Reasonix 使用的 127.0.0.1 不会转发到 OpenProgram 所在的 Windows。"
               "请删除 [wsl2] 下的 localhostForwarding=false（默认开启），然后运行 wsl --shutdown。")
ASLEEP = "WSL {distro} isn't running: OpenProgram shows what it last saw there, and starts it only to change something."
ASLEEP_ZH = "WSL {distro} 没有运行：OpenProgram 显示上次在其中看到的内容，只在需要更改时启动它。"

#: Where installers put a command a login shell's PATH may not have (magpie ``wslbin``).
_BIN_DIRS = ('"$HOME/.bun/bin" "$HOME/.local/bin" "$HOME/.npm-global/bin" "$HOME/.volta/bin" '
             '"$HOME/.local/share/pnpm" "$HOME/go/bin" "$HOME/.cargo/bin" /home/linuxbrew/.linuxbrew/bin')

#: The probe (magpie ``wslProbeScript``, for Reasonix alone).
PROBE = (
    'wm=$(awk \'$1 ~ /^[A-Za-z]:/ {print $2}\' /proc/mounts 2>/dev/null); '
    'wslwin() { case "$1" in /mnt/[A-Za-z]/*) return 0;; esac; for m in $wm; do case "$1/" in "$m"/*) return 0;; esac; done; return 1; }; '
    'wslcmd() { p=$(command -v "$1" 2>/dev/null) && case "$p" in /*) wslwin "$p" || { echo "$p"; return 0; };; esac; '
    'for d in ' + _BIN_DIRS + '; do [ -x "$d/$1" ] && { echo "$d/$1"; return 0; }; done; return 1; }; '
    'echo "home:$HOME"; '
    'p=$(wslcmd reasonix) && echo "bin:reasonix $p" && case "$p" in /mnt/*) ;; *) echo "ver:reasonix '
    '$(PATH="${p%/*}:$PATH" timeout 10 "$p" --version </dev/null 2>&1 | head -n1)";; esac; '
    'h=$(readlink -f -- "$HOME" 2>/dev/null); p="$HOME/.reasonix"; if [ -e "$p" ] || [ -L "$p" ]; then '
    'if t=$(readlink -f -- "$p" 2>/dev/null) && [ -n "$t" ]; then [ "$t" = "$p" ] || [ "$t" = "$h/.reasonix" ] '
    '|| echo "link:.reasonix $t"; else echo "link:.reasonix"; fi; fi; '
    'awk \'$1 ~ /^[A-Za-z]:/ {print "win:" $2 " " toupper(substr($1,1,1)) ":"}\' /proc/mounts 2>/dev/null; '
    "ip route show default 2>/dev/null | head -n1 | sed 's/^/route:/'; "
    "grep -m1 '^nameserver' /etc/resolv.conf 2>/dev/null | sed 's/^/ns:/'; "
    'command -v wslinfo >/dev/null 2>&1 && echo "net:$(wslinfo --networking-mode 2>/dev/null)"; true'
)


@dataclass
class Distro:
    """One WSL distro, as probed (magpie ``distro``)."""

    name: str
    home: str = ""                                   # $HOME inside it, /home/me
    root: str = ""                                   # where its / is opened, \\wsl.localhost\Ubuntu
    version: str = ""                                # what its reasonix --version said
    bin: str = ""                                    # where its reasonix is
    link: Optional[str] = None                       # where ~/.reasonix leads; "" where that couldn't be told
    drives: dict[str, str] = field(default_factory=dict)  # mount point → drive, /mnt/c → C:
    gateway: str = ""                                # Windows as it reaches it, under NAT
    net: str = ""                                    # wslinfo's networking mode, "" unknown
    running: bool = False


# wsl.exe

def _run(timeout: float, *args: str) -> bytes:
    """``wsl.exe args``: its output, raising ``OSError`` on a failure."""
    try:
        done = subprocess.run(["wsl.exe", *args], capture_output=True, timeout=timeout,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except subprocess.TimeoutExpired as exc:
        raise OSError(f"wsl.exe {' '.join(args[:2])} timed out") from exc
    if done.returncode != 0:
        raise OSError(f"wsl.exe exited {done.returncode}")
    return done.stdout


def decode_wsl(data: bytes) -> str:
    """wsl.exe's output: UTF-16LE (with or without a BOM), or UTF-8 under WSL_UTF8."""
    utf16 = len(data) >= 2 and ((data[0] == 0xFF and data[1] == 0xFE) or (data[1] == 0 and data[0] != 0))
    if not utf16:
        return data.decode("utf-8", "replace")
    if data[:2] == b"\xff\xfe":
        data = data[2:]
    return data[:len(data) // 2 * 2].decode("utf-16-le", "replace")


def decode_text(data: bytes) -> str:
    """A text file: UTF-16 with a BOM (either order), UTF-16LE without one, or UTF-8."""
    if data[:2] == b"\xfe\xff":
        return data[2:len(data) // 2 * 2].decode("utf-16-be", "replace")
    return decode_wsl(data)


def parse_distros(data: bytes) -> list[str]:
    """``wsl.exe -l -q``'s distros; Docker Desktop's own left out."""
    out = []
    for line in decode_wsl(data).split("\n"):
        line = line.strip("\x00\ufeff\r").strip()
        if line and not line.lower().startswith("docker-desktop"):
            out.append(line)
    return out


def parse_version(said: str) -> str:
    found = _VERSION.search(_ANSI.sub(" ", said))
    return found.group(1).rstrip(".") if found else ""


def on_windows_drive(path: str, mounts: list[str]) -> bool:
    if any(path.startswith(mount) for mount in mounts):
        return True
    return bool(re.match(r"^/mnt/[A-Za-z]/", path))


def parse_probe(name: str, out: str) -> Optional[Distro]:
    """The probe's output (magpie ``parseProbe``); ``None`` without a home."""
    d = Distro(name=name)
    ns = ""
    found_bin = ""
    mounts: list[str] = []
    for raw in out.splitlines():
        line = raw.strip()
        key, _, value = line.partition(":")
        if key == "home":
            d.home = value.rstrip("/")
        elif key == "ver":
            ident, _, said = value.partition(" ")
            if ident == "reasonix":
                d.version = parse_version(said)
        elif key == "bin":
            ident, _, where = value.partition(" ")
            if ident == "reasonix":
                found_bin = where.strip()
        elif key == "win":
            fields = value.split()
            if fields and fields[0].rstrip("/").startswith("/"):
                mount = fields[0].rstrip("/")
                mounts.append(mount + "/")
                if len(fields) > 1 and re.match(r"^[A-Za-z]:$", fields[1]):
                    d.drives[mount] = fields[1].upper()
        elif key == "link":
            rel, _, to = value.partition(" ")
            if rel == ".reasonix":
                to = to.strip()
                d.link = to.rstrip("/") if to.startswith("/") else ""
        elif key == "route":
            fields = value.split()
            if len(fields) >= 3 and fields[1] == "via" and _ip(fields[2]):
                d.gateway = fields[2]
        elif key == "ns":
            fields = value.split()
            if len(fields) >= 2 and _ip(fields[1]):
                ns = fields[1]
        elif key == "net":
            mode = value.strip().lower()
            if mode and not any(c in mode for c in " \t"):
                d.net = mode
    if not d.home.startswith("/"):
        return None
    if found_bin and not on_windows_drive(found_bin, mounts):
        d.bin = found_bin
    else:
        d.version = ""
    d.gateway = d.gateway or ns
    # Windows' next hop where 127.0.0.1 is Windows', the LAN's router under
    # bridged networking: Windows as the distro reaches it (magpie wslrun.HostAt)
    d.gateway = wsl_net.host_at(d.net, d.gateway, wsl_net.nets())
    return d


def _ip(text: str) -> bool:
    import ipaddress
    try:
        ipaddress.ip_address(text)
    except ValueError:
        return False
    return True


# .wslconfig

def wsl_config() -> str:
    """%UserProfile%\\.wslconfig, ``""`` if there is none."""
    try:
        return decode_text((Path.home() / ".wslconfig").read_bytes())
    except OSError:
        return ""


def wsl_setting(cfg: str, key: str) -> tuple[str, bool]:
    """``key``'s value under ``[wsl2]``, the last one set (magpie ``wslSetting``)."""
    section, value, found = "", "", False
    for raw in cfg.lstrip("\ufeff").splitlines():
        line = raw.strip()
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
        cut = min([i for i in (rest.find("#"), rest.find(";")) if i >= 0], default=-1)
        if cut >= 0:
            rest = rest[:cut]
        value, found = rest.strip().strip('"'), True
    return value, found


def host_loopback(mode: str) -> bool:
    """WSL's 127.0.0.1 is Windows' in this networking mode (magpie ``wslrun.HostLoopback``)."""
    return wsl_net.host_loopback(mode)


def mirrored(d: Distro, cfg: str) -> bool:
    value, _ = wsl_setting(cfg, "networkingMode")
    return host_loopback(d.net) or (d.net == "" and value.lower() == "mirrored")


def no_relay(d: Distro, cfg: str) -> bool:
    value, found = wsl_setting(cfg, "localhostForwarding")
    return d.net != "mirrored" and host_loopback(d.net) and found and value.lower() in ("false", "0")


def accepts(d: Distro) -> bool:
    """The native CLI is there: 1.39.x or 2.x."""
    return bool(d.bin) and (d.version.startswith("2.") or d.version.startswith("1.39."))


# Paths in the distro

def local(d: Distro, linux: str) -> Path:
    """A path in the distro as OpenProgram opens it (magpie ``distro.where``):
    on one of Windows' drives, the drive itself; elsewhere through its root."""
    drives = dict(d.drives)
    if not drives:
        found = _MNT.match(linux)
        if found:
            drives = {"/mnt/" + found.group(1): found.group(1).upper() + ":"}
    best = max((mount for mount in drives if linux == mount or linux.startswith(mount + "/")), key=len, default="")
    if best:
        rest = [part for part in linux[len(best):].split("/") if part]
        return Path(drives[best] + "\\", *rest)
    return Path(d.root, *[part for part in linux.split("/") if part])


def reasonix_dir(d: Distro) -> Path:
    """~/.reasonix as OpenProgram opens it: where it leads, when it is a link."""
    if d.link:
        return local(d, d.link)
    return local(d, d.home.rstrip("/") + "/.reasonix")


# The kept probe

def _state_path() -> Path:
    from ..keys import gateway_dir
    return gateway_dir() / "reasonix-wsl.json"


_lock = threading.Lock()
_known: Optional[list[Distro]] = None
_asked = 0.0
_asking = False


def _load() -> list[Distro]:
    try:
        raw = json.loads(_state_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    out = []
    for item in raw if isinstance(raw, list) else []:
        if isinstance(item, dict) and isinstance(item.get("name"), str):
            fields = {k: v for k, v in item.items() if k in Distro.__dataclass_fields__ and k != "running"}
            out.append(Distro(**fields))
    return out


def _save(distros: list[Distro]) -> None:
    path = _state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = [{k: v for k, v in asdict(d).items() if k != "running"} for d in distros]
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(rows, indent=2), encoding="utf-8")
    from openprogram.host._platform.filesystem import replace_file
    replace_file(tmp, path)


def _root(name: str) -> str:
    """``\\\\wsl.localhost\\<distro>``, or ``\\\\wsl$\\<distro>`` before Windows 11."""
    for root in ("\\\\wsl.localhost\\" + name, "\\\\wsl$\\" + name):
        try:
            if os.path.isdir(root + "\\"):
                return root
        except OSError:
            continue
    return "\\\\wsl$\\" + name


def refresh() -> list[Distro]:
    """Ask wsl.exe again: every distro it lists, those running probed now,
    those stopped as last seen. One that no longer has Reasonix goes."""
    global _known, _asked
    try:
        names = parse_distros(_run(10, "-l", "-q"))
        running = set(parse_distros(_run(10, "-l", "--running", "-q")))
    except OSError:
        with _lock:
            _asked = time.time()
        return list(_known or [])
    before = {d.name: d for d in (_known if _known is not None else _load())}
    found: list[Distro] = []
    for name in names:
        if name not in running:
            if name in before:
                kept = before[name]
                kept.running = False
                found.append(kept)
            continue
        try:
            out = decode_wsl(_run(30, "-d", name, "-e", "sh", "-lc", PROBE))
        except OSError:
            if name in before:
                found.append(before[name])
            continue
        d = parse_probe(name, out)
        if d is None or not accepts(d):
            continue
        d.root, d.running = _root(name), True
        found.append(d)
    with _lock:
        _known, _asked = found, time.time()
    try:
        _save(found)
    except OSError:
        pass
    return found


def distros() -> list[Distro]:
    """The distros with Reasonix, as last probed; a probe older than
    :data:`FRESH` is asked again in the background (never on the caller's time)."""
    global _known, _asking
    if sys.platform != "win32":
        return []
    with _lock:
        if _known is None:
            _known = _load()
        stale = time.time() - _asked > FRESH and not _asking
        if stale:
            _asking = True
        known = list(_known)
    if stale:
        def ask() -> None:
            global _asking
            try:
                refresh()
            finally:
                _asking = False
        threading.Thread(target=ask, name="reasonix-wsl-probe", daemon=True).start()
    return known


# The agents

def agent_id(d: Distro) -> str:
    return f"reasonix@wsl:{d.name}"


def gateway_url(d: Distro, at: Wiring, cfg: str) -> str:
    """The gateway's /v1 from inside the distro (magpie ``distro.base``)."""
    return _v1_at(d, at.base("openai-chat"), cfg)


def notice(d: Distro, cfg: str, url: str) -> str:
    """What is said after a change: start a new process; how the distro
    reaches the gateway when it isn't at 127.0.0.1; that it is stopped."""
    said = [tr(RESTART, RESTART_ZH).format(distro=d.name)]
    if no_relay(d, cfg):
        said.append(tr(NO_RELAY, NO_RELAY_ZH).format(distro=d.name, net=d.net))
    elif not mirrored(d, cfg) and d.gateway:
        said.append((tr(NO_MODE, NO_MODE_ZH) if d.net == "" else tr(NOT_MIRRORED, NOT_MIRRORED_ZH)).format(distro=d.name, net=d.net, url=url))
    if not d.running:
        said.append(tr(ASLEEP, ASLEEP_ZH).format(distro=d.name))
    return " ".join(said)


def agent_for(d: Distro) -> Agent:
    from . import reasonix
    cfg_text = wsl_config()

    def v1(at: Wiring) -> str:
        return gateway_url(d, at, cfg_text)

    def said() -> str:
        from .engine import wiring
        try:
            url = v1(wiring(found, {}))
        except Exception:  # noqa: BLE001 - the address is said only when it can be told
            url = "Windows"
        return notice(d, cfg_text, url)

    place = reasonix.Place(id=agent_id(d), name=f"Reasonix (WSL {d.name})", dir=lambda: reasonix_dir(d),
                           v1=v1, cold=not d.running,
                           unreached=None if d.link != "" else (
                               f"~/.reasonix in WSL {d.name} is a link OpenProgram couldn't follow "
                               "(readlink -f there failed), so nothing is written through it; check where "
                               "it points from a shell there",
                               f"WSL {d.name} 中的 ~/.reasonix 是 OpenProgram 无法跟随的链接（在其中运行 readlink -f 失败），"
                               "因此不通过它写入任何内容；请在那里的 Shell 中检查它指向哪里"))
    found = reasonix.agent_at(place, detect=lambda: True, notice=said)
    own = found.check

    def check() -> str:
        said = own() if own is not None else ""
        if said or not d.running or mirrored(d, cfg_text) or not d.gateway:
            return said
        # nothing answering at the gateway from inside the distro (magpie
        # wslAgent's reachFrom); shut under NAT, a via is looked for
        from ..address import worker_base_url
        return wsl_net.check(found.name, d.name, _v1_at(d, worker_base_url(), cfg_text),
                             gateway=d.gateway, net=d.net, ask=reach)

    found.check = check
    return found


def _v1_at(d: Distro, url: str, cfg: str) -> str:
    """``url``, an address of the gateway on this machine, as the distro reaches it."""
    if mirrored(d, cfg) or not d.gateway:
        return url
    from urllib.parse import urlsplit, urlunsplit
    parts = urlsplit(url)
    to = wsl_net.host(d.gateway, d.net)
    host = f"[{to}]" if ":" in to else to
    return urlunsplit((parts.scheme, f"{host}:{parts.port}" if parts.port else host, parts.path, "", ""))


def reach(name: str, base: str) -> tuple[bool, bool]:
    """Whether ``base`` answers from inside the running distro ``name``, and
    whether that could be told (magpie ``wslReach``)."""
    return wsl_net.reach(lambda timeout, *args: _run(timeout, *args), name, base)


def agents() -> list[Agent]:
    """Reasonix in each WSL distro that has its native CLI, on Windows."""
    return [agent_for(d) for d in distros() if accepts(d)]
