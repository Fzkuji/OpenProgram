"""Where other devices reach this computer's OpenProgram: the local network and anywhere.

Two ways in, each switched on from Settings → Devices:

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
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

from openprogram.host.security import http_proxy

#: Home and office networks. A VPN or proxy tunnel (198.18.0.0/15) and Tailscale (100.64.0.0/10) are not
#: the local network.
_LAN_NETWORKS = tuple(ipaddress.ip_network(net) for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))


def _lan(text: str) -> bool:
    try:
        address = ipaddress.ip_address(text)
    except ValueError:
        return False
    return address.version == 4 and any(address in net for net in _LAN_NETWORKS)


def lan_address() -> str:
    """This computer's address on its local network, or "" when it has none.

    The route a datagram would take picks the interface (nothing is sent);
    when a tunnel holds that route, the addresses this computer's own name
    resolves to locally (``<name>.local`` included) are asked instead.
    """
    candidates: list[str] = []
    for probe in ("192.168.0.1", "10.0.0.1", "223.5.5.5", "114.114.114.114", "8.8.8.8"):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                sock.connect((probe, 9))
                candidates.append(sock.getsockname()[0])
        except OSError:
            continue
    try:
        name = socket.gethostname()
    except OSError:
        name = ""
    for host in (name, f"{name.split('.', 1)[0]}.local") if name else ():
        try:
            candidates += [item[4][0] for item in socket.getaddrinfo(host, None, socket.AF_INET)]
        except (OSError, UnicodeError):
            continue
    return next((address for address in candidates if _lan(address)), "")


def lan_origin(port: int) -> str:
    address = lan_address()
    return f"http://{address}:{port}" if address else ""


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
        try:
            with socket.socket(socket.AF_INET6, socket.SOCK_DGRAM) as sock:
                sock.connect((probe, 53))
                addr = str(sock.getsockname()[0]).split("%", 1)[0]
                if addr not in found and _global_v6(addr):
                    found.append(addr)
        except OSError:
            continue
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
    """The sidecar: ``OPENPROGRAM_TAILNET_BIN``, the runtime's ``bin/``, or a source build."""
    override = os.environ.get("OPENPROGRAM_TAILNET_BIN", "").strip()
    candidates = [Path(override)] if override else []
    candidates += [root / "bin" / _exe(BINARY) for root in _runtime_roots()]
    # A version-store install: the sealed version's bin/, beside its venv.
    candidates.append(Path(sys.prefix).parent / "bin" / _exe(BINARY))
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
    return {"state": data["state"], **text}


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
        # When the current sidecar started, until it first reports anything past "starting".
        self._waiting_since: float | None = None

    def status(self) -> dict[str, Any]:
        """The ``anywhere`` object of ``GET /api/auth/remote-access``."""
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
            "login_url": state.get("login_url") if name == "needs_login" else None,
            "enable_url": state.get("enable_url") if name == "needs_funnel" else None,
            "message": state.get("message"),
        }

    def address(self) -> str:
        """The public address while it answers, else ""."""
        with self._lock:
            return self._address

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
                folder.mkdir(parents=True, exist_ok=True, mode=0o700)
                command = [str(binary), "--state-dir", str(folder), "--hostname", node_name(),
                           "--target", f"http://127.0.0.1:{int(port)}"]
                options: dict[str, Any] = {}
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


__all__ = ["Anywhere", "anywhere", "anywhere_configured", "binary_path", "child_env", "global_ipv6_addresses",
           "go_target", "ipv6_origins", "lan_address", "lan_origin", "node_name", "parse_line",
           "set_anywhere_configured", "start_anywhere_if_configured", "state_dir"]
