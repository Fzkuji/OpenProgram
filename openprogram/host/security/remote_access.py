"""Where other devices reach this computer's OpenProgram: the local network and anywhere.

Two ways in, each switched on from Settings → Devices (the third, an own
address, needs nothing here; ``ways_in`` has all of them):

* **Same Wi-Fi.** A second listener on this computer's local-network
  address (``interfaces/server/lan_listener.py``, ``web.lan``). Plain HTTP,
  so only for a network one trusts.
* **Anywhere.** ``openprogram-tailnet`` (``apps/tailnet``), shipped in the
  runtime, embeds Tailscale (tsnet) and publishes the Worker through
  Tailscale Funnel at ``https://<name>.<tailnet>.ts.net``. Nothing else is
  installed: the owner signs in to Tailscale once in a browser, and a phone
  opens the address in its own browser with no app. The Worker runs it as a
  child, reads its state lines, and adds the address to the Origins the
  running server answers (``OwnerAuthState.allow_origins``); the Worker
  keeps listening on loopback only, so it applies at once. ``web.anywhere``
  remembers the switch, and the Worker starts the sidecar with it.

Either way another device still pairs once (``device_access``); reaching
the address is never enough to sign in.
"""
from __future__ import annotations

import ipaddress
import json
import os
import platform
import re
import secrets
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

from openprogram.host._platform.filesystem import PRIVATE_DIRECTORY_MODE
from openprogram.host._platform.processes import console_text
from openprogram.host._platform.runtime_layout import running_base
from openprogram.host._platform.language import tr
from openprogram.host.security import http_proxy

#: Home and office networks. A VPN or proxy tunnel (198.18.0.0/15) and Tailscale (100.64.0.0/10) are not
#: the local network.
_LAN_NETWORKS = tuple(ipaddress.ip_network(net) for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
_DOTTED_IPV4_RE = re.compile(r"(?<![\d.])(\d{1,3}(?:\.\d{1,3}){3})(?![\d.])")
_VIRTUAL_ADAPTER_MARKERS = (
    "vethernet",
    "wsl",
    "hyper-v",
    "default switch",
    "virtualbox",
    "vbox",
    "vmware",
    "vmnet",
    "docker",
    "tailscale",
    "wireguard",
    "zerotier",
    "openvpn",
    "wintun",
    "tap-",
    "tap ",
    "tun",
    "clash",
    "mihomo",
    "sing-box",
    "v2ray",
    "shadowsocks",
    "radmin",
    "hamachi",
    "npcap",
    "bluetooth",
    "teredo",
    "isatap",
    "loopback",
    "km-test",
    "virtual",
    "vpn",
    "tunnel",
    "虚拟",
    "蓝牙",
    "环回",
)
_PHYSICAL_LAN_MARKERS = (
    "wi-fi",
    "wifi",
    "wlan",
    "wireless",
    "无线",
    "ethernet",
    "以太网",
    "local area connection",
    "本地连接",
)
_FIREWALL_CACHE_TTL_S = 60.0
_firewall_cache: dict[tuple[int, str], tuple[float, tuple[str, ...]]] = {}
_firewall_cache_lock = threading.Lock()


def _lan(text: str) -> bool:
    try:
        address = ipaddress.ip_address(text)
    except ValueError:
        return False
    return address.version == 4 and any(address in net for net in _LAN_NETWORKS)


def _is_virtual_adapter(header: str) -> bool:
    lowered = header.lower()
    return any(marker in lowered for marker in _VIRTUAL_ADAPTER_MARKERS)


def _is_physical_lan_adapter(header: str) -> bool:
    if _is_virtual_adapter(header):
        return False
    lowered = header.lower()
    return any(marker in lowered for marker in _PHYSICAL_LAN_MARKERS)


def parse_windows_ipconfig_lan_candidates(text: str) -> tuple[list[str], set[str]]:
    """Rank physical Windows LAN IPv4 addresses from ``ipconfig`` output.

    Returns ``(ranked_lan_ips, virtual_or_tunnel_ips)`` so virtual adapters
    (WSL ``vEthernet``, Hyper-V, VirtualBox, VMware, Docker, TUN/VPN) are
    never selected ahead of real Wi-Fi/Ethernet adapters.
    """
    adapters: list[tuple[str, str, bool]] = []
    header = ""
    current_ip: str | None = None
    saw_mask = False
    has_gateway = False

    def _flush() -> None:
        nonlocal current_ip, saw_mask, has_gateway
        if header and current_ip and saw_mask:
            adapters.append((header, current_ip, has_gateway))
        current_ip = None
        saw_mask = False
        has_gateway = False

    for line in text.splitlines():
        if line and not line[0].isspace():
            _flush()
            header = line.strip().rstrip(":").strip()
            continue
        if not header:
            continue
        for value in _DOTTED_IPV4_RE.findall(line):
            try:
                addr = ipaddress.IPv4Address(value)
            except ValueError:
                continue
            if value.startswith("255.") and current_ip is not None and not saw_mask:
                saw_mask = True
                continue
            if saw_mask and current_ip is not None:
                if not addr.is_unspecified and not value.startswith("255."):
                    has_gateway = True
                continue
            if not addr.is_unspecified and not addr.is_link_local and not value.startswith("255."):
                current_ip = value
    _flush()

    virtual_ips: set[str] = set()
    tiers: tuple[list[str], list[str], list[str], list[str]] = ([], [], [], [])
    for adapter_header, ip_text, gateway in adapters:
        if _is_virtual_adapter(adapter_header):
            virtual_ips.add(ip_text)
            continue
        if not _lan(ip_text):
            continue
        physical = _is_physical_lan_adapter(adapter_header)
        if physical and gateway:
            tier = 0
        elif gateway:
            tier = 1
        elif physical:
            tier = 2
        else:
            tier = 3
        if ip_text not in tiers[tier]:
            tiers[tier].append(ip_text)

    ranked: list[str] = []
    for bucket in tiers:
        for ip_text in bucket:
            if ip_text not in ranked:
                ranked.append(ip_text)
    return ranked, virtual_ips


def _windows_ipconfig_text() -> str:
    if sys.platform != "win32":
        return ""
    try:
        reply = subprocess.run(
            ["ipconfig"],
            capture_output=True,
            timeout=5,
            creationflags=int(getattr(subprocess, "CREATE_NO_WINDOW", 0)),
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return console_text(reply.stdout)


def own_address(peer: str) -> str | None:
    """The address this computer now sends from to the numeric address ``peer``; None without a route.

    Pointing a UDP socket at it asks the system for the route; nothing is sent.
    """
    try:
        with socket.socket(socket.AF_INET6 if ":" in peer else socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect((peer, 9))
            return str(sock.getsockname()[0])
    except OSError:
        return None


def _socket_lan_candidates(*, include_hostname: bool = True) -> list[str]:
    candidates: list[str] = []
    # Probe public/default-route destinations before private-range probes so a
    # real Wi-Fi/Ethernet default route wins over secondary virtual/VPN subnets.
    for probe in ("223.5.5.5", "114.114.114.114", "8.8.8.8", "192.168.0.1", "10.0.0.1"):
        addr = own_address(probe)
        if addr is not None and addr not in candidates:
            candidates.append(addr)
    if include_hostname:
        try:
            name = socket.gethostname()
        except OSError:
            name = ""
        for host in (name, f"{name.split('.', 1)[0]}.local") if name else ():
            try:
                for item in socket.getaddrinfo(host, None, socket.AF_INET):
                    addr = item[4][0]
                    if addr not in candidates:
                        candidates.append(addr)
            except (OSError, UnicodeError):
                continue
    return candidates


def _windows_addresses() -> tuple[str, ...]:
    """All that Windows answers about this computer's addresses without a process."""
    found = _socket_lan_candidates(include_hostname=False)
    try:
        found += sorted({str(item[4][0]) for item in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)})
    except (OSError, UnicodeError):
        pass
    return tuple(found)


# These addresses, and which of them ``ipconfig`` named: asked every minute, it is run again only when they change.
_windows_lan: tuple[tuple[str, ...], str] | None = None


def lan_address() -> str:
    """This computer's address on its local network, or "" when it has none.

    On Windows, parses ``ipconfig`` adapter metadata first so virtual/tunnel
    adapters (WSL ``vEthernet``, Hyper-V, VirtualBox, VMware, Docker, TUN)
    are never chosen ahead of a real Wi-Fi/Ethernet interface, using default
    route probes only to break ties among physical gateway interfaces.
    """
    global _windows_lan
    if sys.platform == "win32":
        now = _windows_addresses()
        if _windows_lan is not None and _windows_lan[0] == now:
            return _windows_lan[1]
        ipconfig_text = _windows_ipconfig_text()
        if ipconfig_text:
            ranked, virtual_ips = parse_windows_ipconfig_lan_candidates(ipconfig_text)
            if ranked:
                default_candidates = _socket_lan_candidates(include_hostname=False)
                for candidate in default_candidates:
                    if candidate in ranked and candidate not in virtual_ips:
                        break
                else:
                    candidate = ranked[0]
            else:
                # ipconfig reported adapters, none of them a non-virtual LAN interface.
                candidate = ""
            _windows_lan = now, candidate
            return candidate
    candidates = _socket_lan_candidates(include_hostname=True)
    return next((address for address in candidates if _lan(address)), "")


def lan_origin(port: int) -> str:
    address = lan_address()
    return f"http://{address}:{port}" if address else ""


def lan_firewall_command(port: int) -> str:
    """PowerShell command to allow inbound LAN TCP traffic to ``port`` on Windows."""
    clean_port = int(port)
    return (
        f"New-NetFirewallRule -DisplayName 'OpenProgram (LAN {clean_port})' "
        f"-Direction Inbound -Action Allow -Protocol TCP -LocalPort {clean_port} "
        "-Profile Private,Public"
    )


def lan_firewall_warning(port: int) -> str | None:
    """An actionable Windows Defender Firewall warning, in the reader's language, when inbound LAN access is likely blocked."""
    if sys.platform != "win32":
        return None
    clean_port = int(port)
    blocked = _blocked_profiles(clean_port)
    if not blocked:
        return None
    cmd, profiles = lan_firewall_command(clean_port), "/".join(blocked)
    en = (f"Windows Firewall is blocking inbound connections on TCP port {clean_port} "
          f"(active network profile: {profiles}). ")
    zh = f"Windows 防火墙阻止了 TCP 端口 {clean_port} 的入站连接（当前网络配置文件：{profiles}）。"
    if "Public" in blocked:
        return tr(f"{en}Switch your Wi-Fi network to Private in Windows Settings or run in Administrator PowerShell: {cmd}",
                  f"{zh}请在 Windows 设置中把 Wi-Fi 网络改为“专用”，或在管理员 PowerShell 中运行：{cmd}")
    return tr(f"{en}Allow it in Administrator PowerShell: {cmd}", f"{zh}请在管理员 PowerShell 中允许它：{cmd}")


def _blocked_profiles(clean_port: int) -> tuple[str, ...]:
    """The active network profiles in which the Windows firewall lets nobody reach the port."""
    exe = str(sys.executable or "")
    key = (clean_port, exe)
    now = time.monotonic()
    with _firewall_cache_lock:
        cached = _firewall_cache.get(key)
        if cached is not None and now - cached[0] < _FIREWALL_CACHE_TTL_S:
            return cached[1]

    script = (
        "$ErrorActionPreference='SilentlyContinue';"
        "$cats=@(Get-NetConnectionProfile | Where-Object {$_.IPv4Connectivity -ne 'Disconnected'} "
        "| ForEach-Object {$_.NetworkCategory.ToString()});"
        "if(-not $cats){$cats=@(Get-NetConnectionProfile | ForEach-Object {$_.NetworkCategory.ToString()})};"
        "if(-not $cats){exit 0};"
        "$profs=Get-NetFirewallProfile -PolicyStore ActiveStore;"
        "$blocked=@();"
        "foreach($c in ($cats | Select-Object -Unique)){"
        "$p=$profs | Where-Object {$_.Name -eq $c};"
        "if($p -and $p.Enabled -and $p.DefaultInboundAction -eq 'Block'){$blocked+=$c}"
        "};"
        "if(-not $blocked){exit 0};"
        "$exe=$env:OPENPROGRAM_FW_EXE;$port=[string]$env:OPENPROGRAM_FW_PORT;"
        "$ids=@();"
        "if($exe){$ids+=@(Get-NetFirewallApplicationFilter -PolicyStore ActiveStore "
        "| Where-Object {$_.Program -and $_.Program -ieq $exe} | ForEach-Object {$_.InstanceID})};"
        "$ids+=@(Get-NetFirewallPortFilter -PolicyStore ActiveStore "
        "| Where-Object {$_.Protocol -eq 'TCP' -and ($_.LocalPort -contains $port)} | ForEach-Object {$_.InstanceID});"
        "$allowed=$false;"
        "foreach($id in ($ids | Select-Object -Unique)){"
        "$r=Get-NetFirewallRule -Name $id;"
        "if(-not $r -or $r.Enabled -ne 'True' -or $r.Direction -ne 'Inbound' -or $r.Action -ne 'Allow'){continue};"
        "$rp=$r.Profile.ToString();"
        "if(($rp -match 'Any') -or (@($blocked | Where-Object {$rp -match $_}).Count -eq $blocked.Count)){"
        "$pf=$r | Get-NetFirewallPortFilter;$af=$r | Get-NetFirewallApplicationFilter;"
        "$portOk=($pf.Protocol -eq 'Any') -or ($pf.Protocol -eq 'TCP' -and ($pf.LocalPort -contains 'Any' -or $pf.LocalPort -contains $port));"
        "$appOk=(-not $af.Program) -or ($af.Program -eq 'Any') -or ($exe -and $af.Program -ieq $exe);"
        "if($portOk -and $appOk){$allowed=$true;break}"
        "}"
        "};"
        "if(-not $allowed){Write-Output ($blocked -join ',')}"
    )
    blocked: tuple[str, ...] = ()
    try:
        env = dict(os.environ)
        env["OPENPROGRAM_FW_PORT"] = str(clean_port)
        env["OPENPROGRAM_FW_EXE"] = exe
        system_root = os.environ.get("SystemRoot") or r"C:\Windows"
        ps_candidate = os.path.join(system_root, "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
        ps_exe = ps_candidate if os.path.isfile(ps_candidate) else "powershell"
        reply = subprocess.run(
            [ps_exe, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            env=env,
            creationflags=int(getattr(subprocess, "CREATE_NO_WINDOW", 0)),
        )
        if reply.returncode == 0:
            blocked = tuple(p.strip() for p in reply.stdout.strip().split(",") if p.strip())
    except (OSError, subprocess.SubprocessError):
        blocked = ()

    with _firewall_cache_lock:
        _firewall_cache[key] = (now, blocked)
    return blocked


def _global_v6(text: str) -> bool:
    clean = str(text or "").strip().split("%", 1)[0]
    try:
        addr = ipaddress.ip_address(clean)
    except ValueError:
        return False
    if addr.version != 6 or not addr.is_global or addr.is_loopback or addr.is_link_local or addr.is_private:
        return False
    return addr in ipaddress.ip_network("2000::/3") and addr.teredo is None and addr.sixtofour is None


def global_ipv6_addresses() -> list[str]:
    """Global unicast IPv6 addresses reachable without NAT or VPN."""
    found: list[str] = []
    for probe in ("2400:3200::1", "240c::6666", "2606:4700:4700::1111"):
        addr = (own_address(probe) or "").split("%", 1)[0]
        if addr and addr not in found and _global_v6(addr):
            found.append(addr)
    return found


def ipv6_origins(port: int) -> list[str]:
    return [f"http://[{addr}]:{int(port)}" for addr in global_ipv6_addresses()]


# ---------------------------------------------------------------------------
# Anywhere: the embedded Tailscale sidecar
# ---------------------------------------------------------------------------

#: The states the sidecar reports, plus "off" when it is not wanted.
STATES = ("off", "starting", "needs_login", "needs_funnel", "running", "error")
BINARY = "openprogram-tailnet"
_STOP_SECONDS = 5.0
#: The header the sidecar puts on a request that came from a device of the tailnet, not through Funnel. Its value
#: is made for each sidecar and handed over in the variable, so nobody outside can send it.
TAILNET_HEADER = "x-openprogram-tailnet"
_TAILNET_MARK_VARIABLE = "OPENPROGRAM_TAILNET_MARK"
#: How long the sidecar may sit at "starting" before it is told it cannot reach Tailscale. A first sign-in
#: link normally comes within a few seconds.
_REACH_SECONDS = 30.0
_UNREACHABLE = ("Can't reach Tailscale from this computer. If it goes online through a proxy or VPN, "
                "check that it is running.")


def _exe(name: str) -> str:
    return f"{name}.exe" if os.name == "nt" else name


def go_target() -> str:
    """This machine as Go names it: ``darwin-arm64``, ``windows-amd64``..."""
    system = {"darwin": "darwin", "win32": "windows"}.get(sys.platform, "linux")
    machine = platform.machine().lower()
    arch = {"x86_64": "amd64", "amd64": "amd64", "arm64": "arm64", "aarch64": "arm64"}.get(machine, machine)
    return f"{system}-{arch}"


def _runtime_roots() -> list[Path]:
    """Runtimes this Worker runs from: directories with a ``runtime-manifest.json``."""
    found: list[Path] = []
    for start in (Path(sys.executable), Path(sys.prefix), Path(__file__)):
        try:
            start = start.resolve()
        except OSError:
            continue
        for parent in (start.parent, *start.parents):
            if (parent / "runtime-manifest.json").is_file():
                if parent not in found:
                    found.append(parent)
                break
    return found


def binary_path() -> Path | None:
    """The sidecar: ``OPENPROGRAM_TAILNET_BIN``, the ``bin/`` of what this runs from, or a source build."""
    override = os.environ.get("OPENPROGRAM_TAILNET_BIN", "").strip()
    candidates = [Path(override)] if override else []
    candidates += [root / "bin" / _exe(BINARY) for root in _runtime_roots()]
    # A version-store install: the version's own copy, beside its venv, if it has
    # one; else the base's, which serves every version on that base.
    candidates.append(Path(sys.prefix).parent / "bin" / _exe(BINARY))
    base = running_base()
    if base is not None:
        candidates.append(base / "bin" / _exe(BINARY))
    # Running from a checkout: scripts/release/build-tailnet.py writes here.
    repo = Path(__file__).resolve().parents[3]
    candidates.append(repo / "apps" / "tailnet" / "dist" / go_target() / _exe(BINARY))
    return next((path for path in candidates if path.is_file()), None)


def state_dir() -> Path:
    """This profile's Tailscale identity, beside the rest of its state."""
    from openprogram.state.paths import get_state_dir

    return get_state_dir() / "tailnet"


def node_name() -> str:
    """The name this computer asks for on the tailnet: ``openprogram-<host>``.

    A named profile adds its name, so the development instance and the
    stable one never ask for the same name.
    """
    from openprogram.state.paths import get_active_profile

    try:
        host = socket.gethostname().split(".", 1)[0]
    except OSError:
        host = ""
    parts = ["openprogram", get_active_profile() or "", host]
    name = re.sub(r"[^a-z0-9-]+", "-", "-".join(part for part in parts if part).lower())
    return re.sub(r"-{2,}", "-", name).strip("-")[:63].strip("-") or "openprogram"


def anywhere_configured() -> bool:
    from openprogram.state.user.config import read_config

    web = read_config().get("web") or {}
    return isinstance(web, dict) and web.get("anywhere") is True


def set_anywhere_configured(on: bool) -> None:
    from openprogram.state.user.config import update_config

    def mutate(cfg: dict) -> None:
        web = cfg.get("web") if isinstance(cfg.get("web"), dict) else {}
        web["anywhere"] = bool(on)
        cfg["web"] = web

    update_config(mutate)


_PROXY_ENV_KEYS = http_proxy.PROXY_ENV_KEYS
_PROXY_CHECK_SECONDS = 5.0
_PROXY_DEBOUNCE_TICKS = 2


def _proxy_signature(env: dict[str, str]) -> tuple[tuple[str, str], ...]:
    return tuple((key, env[key]) for key in _PROXY_ENV_KEYS if env.get(key))


def child_env() -> dict[str, str]:
    """The Worker's environment, plus this computer's live proxy via the shared proxy resolver."""
    return http_proxy.subprocess_proxy_env()


def parse_line(line: str) -> dict[str, Any] | None:
    """One state line from the sidecar, or ``None`` for anything else."""
    try:
        data = json.loads(line)
    except ValueError:
        return None
    if not isinstance(data, dict) or data.get("state") not in STATES or data.get("state") == "off":
        return None
    text = {key: (data[key] if isinstance(data.get(key), str) and data[key] else None)
            for key in ("url", "login_url", "enable_url", "message")}
    expires = str(data.get("expires"))
    # A sidecar of an earlier version does not mark what comes from the tailnet, and does not say so either.
    return {"state": data["state"], **text, "expires": int(expires) if re.fullmatch(r"[0-9]{1,12}", expires) else None,
            **({"marks_tailnet": True} if data.get("marks_tailnet") == "yes" else {})}


class Anywhere:
    """The sidecar as a child of this Worker, and the latest state it reported.

    ``allow`` changes the Origins the running server answers:
    ``allow(added=[...])`` when an address starts answering,
    ``allow(removed=[...])`` when it stops.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._process: subprocess.Popen | None = None
        self._allow: Callable[..., None] | None = None
        self._port: int | None = None
        self._proxy: tuple[tuple[str, str], ...] | None = None
        self._stop_watch: threading.Event | None = None
        self._state: dict[str, Any] = {"state": "off"}
        self._address = ""
        self._mark = ""
        # Since when the current sidecar is at "starting", None while it is past that.
        self._waiting_since: float | None = None

    def status(self) -> dict[str, Any]:
        """The ``anywhere`` object of ``GET /api/auth/remote-access``.

        ``expires`` is when the sign-in to Tailscale runs out; while it still runs, ``login_url`` then renews it."""
        on = anywhere_configured()
        with self._lock:
            state = dict(self._state)
            alive = self._process is not None and self._process.poll() is None
            waiting = self._waiting_since
        if alive and state.get("state") == "starting" and waiting is not None \
                and time.monotonic() - waiting > _REACH_SECONDS:
            state = {"state": "error", "message": _UNREACHABLE}
        if not on and not alive:
            state = {"state": "off"}
        name = state.get("state", "off")
        return {
            "on": on,
            "state": name,
            "address": state.get("url") if name == "running" else None,
            "login_url": state.get("login_url") if name in ("needs_login", "running") else None,
            "enable_url": state.get("enable_url") if name == "needs_funnel" else None,
            "message": state.get("message"),
            "expires": state.get("expires"),
        }

    def address(self) -> str:
        """The public address while it answers, else ""."""
        with self._lock:
            return self._address

    def tailnet_address(self) -> str:
        """The address while it answers and requests from the tailnet can be told from the internet's, else ""."""
        with self._lock:
            return self._address if self._address and self._mark and self._state.get("marks_tailnet") else ""

    def from_tailnet(self, value: str) -> bool:
        """Whether ``value`` of :data:`TAILNET_HEADER` is what the running sidecar sends for a device of the tailnet."""
        with self._lock:
            mark = self._mark if self._process is not None else ""
        return bool(mark) and secrets.compare_digest(mark.encode(), value.encode("utf-8", "replace"))

    @staticmethod
    def _terminate(process: subprocess.Popen) -> None:
        try:
            if process.stdin is not None:
                process.stdin.close()
        except OSError:
            pass
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=_STOP_SECONDS)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=_STOP_SECONDS)

    def start(self, port: int, allow: Callable[..., None]) -> None:
        """Run the sidecar for the Worker on ``port``; a running one is kept unless proxy settings changed."""
        env = child_env()
        proxy = _proxy_signature(env)
        stale: subprocess.Popen | None = None
        with self._lock:
            if self._process is not None and self._process.poll() is None:
                self._port = int(port)
                self._allow = allow
                if self._proxy == proxy:
                    return
                stale = self._process
            if stale is None:
                self._port = int(port)
                self._allow = allow
                binary = binary_path()
                if binary is None:
                    self._state = {"state": "error", "message": f"{BINARY} is not part of this installation."}
                    return
                folder = state_dir()
                folder.mkdir(parents=True, exist_ok=True, mode=PRIVATE_DIRECTORY_MODE)
                command = [str(binary), "--state-dir", str(folder), "--hostname", node_name(),
                           "--target", f"http://127.0.0.1:{int(port)}"]
                options: dict[str, Any] = {}
                self._mark = secrets.token_urlsafe(32)
                env = {**env, _TAILNET_MARK_VARIABLE: self._mark}
                if os.name == "nt":
                    options["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                try:
                    process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                               stderr=subprocess.DEVNULL, text=True, encoding="utf-8",
                                               errors="replace", bufsize=1, env=env, **options)
                except OSError as exc:
                    self._state = {"state": "error", "message": str(exc)}
                    return
                stop_watch = threading.Event()
                self._process = process
                self._proxy = proxy
                self._stop_watch = stop_watch
                self._state = {"state": "starting"}
                self._waiting_since = time.monotonic()
        if stale is not None:
            self._restart_for_proxy(stale, require_configured=False)
            return
        threading.Thread(target=self._read, args=(process,), daemon=True, name=BINARY).start()
        threading.Thread(target=self._watch_proxy, args=(process, stop_watch), daemon=True,
                         name=f"{BINARY}-proxy").start()

    def stop(self) -> None:
        """Stop the sidecar and stop answering at its address."""
        with self._lock:
            process, self._process = self._process, None
            stop_watch, self._stop_watch = self._stop_watch, None
            self._proxy = None
            self._state = {"state": "off"}
        if stop_watch is not None:
            stop_watch.set()
        if process is not None:
            self._terminate(process)
        self._set_address("")

    def _watch_proxy(self, process: subprocess.Popen, stop_event: threading.Event) -> None:
        pending_proxy: tuple[tuple[str, str], ...] | None = None
        streak = 0
        ticks_needed = max(1, int(_PROXY_DEBOUNCE_TICKS))
        while not stop_event.wait(_PROXY_CHECK_SECONDS):
            with self._lock:
                if self._process is not process or process.poll() is not None:
                    return
                current_proxy = self._proxy
            observed = _proxy_signature(child_env())
            if observed == current_proxy:
                pending_proxy = None
                streak = 0
                continue
            if observed == pending_proxy:
                streak += 1
            else:
                pending_proxy = observed
                streak = 1
            if streak >= ticks_needed:
                self._restart_for_proxy(process)
                return

    def _restart_for_proxy(self, process: subprocess.Popen, *, require_configured: bool = True) -> None:
        with self._lock:
            if self._process is not process or process.poll() is not None:
                return
            port, allow = self._port, self._allow
            stop_watch, self._stop_watch = self._stop_watch, None
            self._process = None
            self._proxy = None
            self._state = {"state": "starting"}
            self._waiting_since = time.monotonic()
        if stop_watch is not None:
            stop_watch.set()
        self._terminate(process)
        self._set_address("")
        if port is not None and allow is not None and (not require_configured or anywhere_configured()):
            self.start(port, allow)

    def _read(self, process: subprocess.Popen) -> None:
        stream = process.stdout
        if stream is not None:
            for line in stream:
                self.apply(line, process)
        process.wait()
        stop_watch: threading.Event | None = None
        with self._lock:
            current = self._process is process
            if current:
                self._process = None
                self._proxy = None
                stop_watch, self._stop_watch = self._stop_watch, None
                if self._state.get("state") != "error":
                    self._state = {"state": "error",
                                   "message": f"{BINARY} stopped (exit code {process.returncode})."}
        if stop_watch is not None:
            stop_watch.set()
        if current:
            self._set_address("")

    def apply(self, line: str, process: subprocess.Popen | None = None) -> None:
        """Take one state line from ``process``; a line from a replaced process is ignored."""
        state = parse_line(line)
        if state is None:
            return
        with self._lock:
            if process is not None and self._process is not process:
                return
            self._state = state
            if state["state"] != "starting":
                self._waiting_since = None
            elif self._waiting_since is None:
                self._waiting_since = time.monotonic()
        self._set_address(state["url"] if state["state"] == "running" and state["url"] else "")

    def _set_address(self, address: str) -> None:
        with self._lock:
            previous, self._address = self._address, address
            allow = self._allow
        if previous == address or allow is None:
            return
        if previous:
            allow(removed=[previous])
        if address:
            allow(added=[address])


#: The one sidecar of this Worker.
anywhere = Anywhere()


def start_anywhere_if_configured(port: int, allow: Callable[..., None]) -> None:
    """Called as the Worker starts: bring back the sidecar the owner left on."""
    if anywhere_configured():
        anywhere.start(port, allow)


__all__ = ["TAILNET_HEADER", "Anywhere", "anywhere", "anywhere_configured", "binary_path", "child_env", "global_ipv6_addresses",
           "go_target", "ipv6_origins", "lan_address", "lan_firewall_command", "lan_firewall_warning", "lan_origin",
           "node_name", "parse_line", "parse_windows_ipconfig_lan_candidates", "set_anywhere_configured",
           "start_anywhere_if_configured", "state_dir"]
