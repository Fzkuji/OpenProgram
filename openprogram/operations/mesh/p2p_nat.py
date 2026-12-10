"""Serverless P2P NAT traversal helpers: Global IPv6 discovery, dual CN/Global RFC 5389 STUN & NAT-PMP/UPnP."""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor, as_completed
import contextlib
from dataclasses import asdict, dataclass, field
import ipaddress
import os
import secrets
import socket
import struct
import threading
import time
from typing import Any, Callable, Sequence
from urllib.parse import urljoin, urlsplit
from xml.sax.saxutils import escape as _xml_escape

_STUN_MAGIC_COOKIE = 0x2112A442
_STUN_BINDING_REQUEST = 0x0001
_STUN_BINDING_RESPONSE = 0x0101
_STUN_ATTR_MAPPED_ADDRESS = 0x0001
_STUN_ATTR_XOR_MAPPED_ADDRESS = 0x0020

DEFAULT_CN_STUN_SERVERS: tuple[tuple[str, int], ...] = (
    ("stun.miwifi.com", 3478),
    ("stun.qq.com", 3478),
    ("stun.chat.bilibili.com", 3478),
)

DEFAULT_GLOBAL_STUN_SERVERS: tuple[tuple[str, int], ...] = (
    ("stun.cloudflare.com", 3478),
    ("stun.l.google.com", 19302),
)

_IPV6_ROUTE_PROBES: tuple[str, ...] = (
    "2400:3200::1",        # AliDNS IPv6 (Mainland China)
    "240c::6666",          # 114/CNNIC IPv6 (Mainland China)
    "2606:4700:4700::1111",
    "2001:4860:4860::8888",
)
_IPV4_ROUTE_PROBES: tuple[str, ...] = (
    "192.168.0.1",
    "10.0.0.1",
    "223.5.5.5",
    "8.8.8.8",
)
_GLOBAL_UNICAST_V6 = ipaddress.ip_network("2000::/3")


def is_global_unicast_ipv6(addr: str) -> bool:
    """Return True strictly for public global unicast IPv6 addresses (2000::/3, non-tunneled)."""
    raw = str(addr or "").strip().split("%", 1)[0]
    if not raw:
        return False
    try:
        ip = ipaddress.ip_address(raw)
    except ValueError:
        return False
    if ip.version != 6:
        return False
    assert isinstance(ip, ipaddress.IPv6Address)
    if (
        not ip.is_global
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_private
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
        or ip.teredo is not None
        or ip.sixtofour is not None
        or ip.ipv4_mapped is not None
    ):
        return False
    return ip in _GLOBAL_UNICAST_V6


_RFC1918_V4_NETS = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
)


def is_rfc1918_ip(addr: str) -> bool:
    """Return True strictly for IPv4 RFC1918 private router/LAN addresses."""
    try:
        ip = ipaddress.ip_address(str(addr or "").strip())
    except ValueError:
        return False
    return ip.version == 4 and any(ip in net for net in _RFC1918_V4_NETS)


def discover_global_ipv6_addresses() -> list[str]:
    """Discover non-temporary global unicast IPv6 addresses on this host without sending network traffic."""
    candidates: list[str] = []
    seen: set[str] = set()

    def _add(raw: str) -> None:
        clean = str(raw or "").strip().split("%", 1)[0]
        if not clean or clean in seen or not is_global_unicast_ipv6(clean):
            return
        seen.add(clean)
        candidates.append(clean)

    for probe in _IPV6_ROUTE_PROBES:
        try:
            with socket.socket(socket.AF_INET6, socket.SOCK_DGRAM) as sock:
                sock.connect((probe, 53))
                _add(sock.getsockname()[0])
        except OSError:
            continue

    try:
        hostname = socket.gethostname()
        for host in (hostname, f"{hostname.split('.', 1)[0]}.local") if hostname else ():
            try:
                for info in socket.getaddrinfo(host, None, socket.AF_INET6):
                    _add(str(info[4][0]))
            except (OSError, UnicodeError):
                continue
    except OSError:
        pass

    return candidates


def discover_lan_ipv4() -> str:
    """Return best RFC1918 IPv4 address via non-sending UDP route probes."""
    candidates: list[str] = []
    for probe in _IPV4_ROUTE_PROBES:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                sock.connect((probe, 9))
                candidates.append(str(sock.getsockname()[0]))
        except OSError:
            continue
    for cand in candidates:
        if is_rfc1918_ip(cand):
            return cand
    return ""


def build_stun_binding_request(tx_id: bytes | None = None) -> tuple[bytes, bytes]:
    """Build a minimal RFC 5389 STUN Binding Request packet and return ``(packet, tx_id)``."""
    tid = tx_id if tx_id is not None else secrets.token_bytes(12)
    if len(tid) != 12:
        raise ValueError("STUN transaction ID must be 12 bytes")
    header = struct.pack("!HHI12s", _STUN_BINDING_REQUEST, 0, _STUN_MAGIC_COOKIE, tid)
    return header, tid


def parse_stun_binding_response(packet: bytes, expected_tx_id: bytes) -> tuple[str, int] | None:
    """Parse an RFC 5389 STUN Binding Success Response and return ``(ip, port)`` or None."""
    if len(packet) < 20:
        return None
    msg_type, msg_len, cookie, tx_id = struct.unpack("!HHI12s", packet[:20])
    if msg_type != _STUN_BINDING_RESPONSE or cookie != _STUN_MAGIC_COOKIE or tx_id != expected_tx_id:
        return None
    end = min(len(packet), 20 + msg_len)
    offset = 20
    mapped_fallback: tuple[str, int] | None = None
    cookie_bytes = struct.pack("!I", _STUN_MAGIC_COOKIE)

    while offset + 4 <= end:
        attr_type, attr_len = struct.unpack("!HH", packet[offset : offset + 4])
        offset += 4
        if offset + attr_len > end:
            break
        val = packet[offset : offset + attr_len]
        padded_len = (attr_len + 3) & ~3
        offset += padded_len

        if attr_type == _STUN_ATTR_XOR_MAPPED_ADDRESS and len(val) >= 8:
            family = val[1]
            xport = struct.unpack("!H", val[2:4])[0] ^ (_STUN_MAGIC_COOKIE >> 16)
            if family == 0x01 and len(val) >= 8:
                xip = bytes(b ^ cookie_bytes[i] for i, b in enumerate(val[4:8]))
                return str(ipaddress.IPv4Address(xip)), int(xport)
            if family == 0x02 and len(val) >= 20:
                mask = cookie_bytes + tx_id
                xip = bytes(b ^ mask[i] for i, b in enumerate(val[4:20]))
                return str(ipaddress.IPv6Address(xip)), int(xport)
        elif attr_type == _STUN_ATTR_MAPPED_ADDRESS and len(val) >= 8:
            family = val[1]
            port = struct.unpack("!H", val[2:4])[0]
            if family == 0x01 and len(val) >= 8:
                mapped_fallback = (str(ipaddress.IPv4Address(val[4:8])), int(port))
            elif family == 0x02 and len(val) >= 20:
                mapped_fallback = (str(ipaddress.IPv6Address(val[4:20])), int(port))
    return mapped_fallback


_STUN_HEALTH_LOCK = threading.Lock()
_STUN_SERVER_HEALTH: dict[tuple[str, int], dict[str, float]] = {}
_MAX_STUN_COOLDOWN_S = 600.0


def record_stun_server_outcome(
    host: str,
    port: int,
    *,
    rtt_ms: float | None = None,
    ok: bool,
    now: float | None = None,
) -> None:
    """Track adaptive EWMA RTT and cooldown for GFW-dropped/unreachable STUN servers."""
    key = (str(host or "").strip(), int(port))
    cur_now = float(now if now is not None else time.time())
    with _STUN_HEALTH_LOCK:
        entry = _STUN_SERVER_HEALTH.setdefault(
            key,
            {"ewma_rtt_ms": 120.0, "failures": 0.0, "cooldown_until": 0.0},
        )
        if ok:
            entry["failures"] = 0.0
            entry["cooldown_until"] = 0.0
            if rtt_ms is not None and rtt_ms >= 0.0:
                prev = float(entry.get("ewma_rtt_ms") or rtt_ms)
                entry["ewma_rtt_ms"] = round(0.65 * prev + 0.35 * float(rtt_ms), 2)
        else:
            fails = float(entry.get("failures") or 0.0) + 1.0
            entry["failures"] = fails
            if fails >= 3.0:
                backoff = min(_MAX_STUN_COOLDOWN_S, 60.0 * (2.0 ** min(4.0, fails - 3.0)))
                entry["cooldown_until"] = cur_now + backoff


def rank_stun_servers(
    servers: Sequence[tuple[str, int]],
    *,
    now: float | None = None,
) -> list[tuple[str, int]]:
    """Order STUN servers by health, non-cooldown status, and lowest EWMA RTT."""
    cur_now = float(now if now is not None else time.time())
    indexed = list(enumerate((str(h), int(p)) for h, p in servers))
    with _STUN_HEALTH_LOCK:
        snapshot = {k: dict(v) for k, v in _STUN_SERVER_HEALTH.items()}

    active: list[tuple[float, float, int, tuple[str, int]]] = []
    cooled: list[tuple[float, int, tuple[str, int]]] = []
    for idx, srv in indexed:
        st = snapshot.get(srv)
        if st is None:
            active.append((100.0, 0.0, idx, srv))
            continue
        cd_until = float(st.get("cooldown_until") or 0.0)
        if cd_until > cur_now:
            cooled.append((cd_until, idx, srv))
        else:
            active.append((float(st.get("ewma_rtt_ms") or 120.0), float(st.get("failures") or 0.0), idx, srv))

    if active:
        active.sort(key=lambda item: (item[1] > 0, item[0], item[2]))
        return [item[3] for item in active]
    cooled.sort(key=lambda item: (item[0], item[1]))
    return [item[2] for item in cooled]


def _stun_query_once_sync(
    host: str,
    port: int,
    *,
    local_port: int = 0,
    timeout_s: float = 2.0,
) -> tuple[str, int, float] | None:
    req, tid = build_stun_binding_request()
    t0 = time.monotonic()
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.settimeout(max(0.2, float(timeout_s)))
        if local_port > 0:
            try:
                sock.bind(("0.0.0.0", int(local_port)))
            except OSError:
                sock.bind(("0.0.0.0", 0))
        try:
            sock.sendto(req, (host, int(port)))
            while True:
                data, _addr = sock.recvfrom(2048)
                parsed = parse_stun_binding_response(data, tid)
                if parsed is not None:
                    rtt_ms = (time.monotonic() - t0) * 1000.0
                    return parsed[0], parsed[1], round(rtt_ms, 2)
        except OSError:
            return None


def estimate_port_stride(observations: Sequence[tuple[str, int]]) -> int | None:
    """Estimate consistent external NAT port allocation stride across STUN observations.

    Returns a non-zero step delta in ``[-64, 64]`` when at least two observations
    share the same mapped IP with distinct valid ports; otherwise returns ``None``.
    """
    by_ip: dict[str, list[int]] = {}
    for raw_ip, raw_port in observations:
        ip = str(raw_ip or "").strip()
        try:
            port = int(raw_port)
        except (TypeError, ValueError):
            continue
        if not ip or not (1 <= port <= 65535):
            continue
        ports = by_ip.setdefault(ip, [])
        if port not in ports:
            ports.append(port)

    deltas: dict[int, int] = {}
    for ports in by_ip.values():
        if len(ports) < 2:
            continue
        ordered = sorted(ports)
        for prev_p, next_p in zip(ordered, ordered[1:]):
            diff = next_p - prev_p
            if 0 < abs(diff) <= 64:
                deltas[diff] = deltas.get(diff, 0) + 1
    if not deltas:
        return None
    best_delta, _freq = max(deltas.items(), key=lambda kv: (kv[1], -abs(kv[0])))
    return int(best_delta)


@dataclass(frozen=True)
class NatProfile:
    """Serverless NAT & IPv6 reachability summary for P2P hole-punching and endpoint gossip."""

    local_port: int
    lan_ipv4: str = ""
    global_ipv6: tuple[str, ...] = ()
    local_ipv6_port: int | None = None
    mapped_ip: str = ""
    mapped_port: int = 0
    nat_type: str = "unknown"
    upnp_external_ip: str = ""
    upnp_external_port: int = 0
    stun_rtt_ms: float | None = None
    stun_observations: tuple[tuple[str, int], ...] = ()
    port_stride: int | None = None
    probed_at: float = field(default_factory=time.time)

    def predicted_symmetric_ports(self, count: int = 8) -> list[tuple[str, int]]:
        """Predict next likely external NAT ports for symmetric-NAT peer coordination."""
        if not self.mapped_ip or self.mapped_port <= 0 or self.nat_type != "symmetric":
            return []
        stride = int(self.port_stride) if self.port_stride else 1
        if stride == 0 or abs(stride) > 64:
            return []
        same_ip_ports = [
            int(p) for ip, p in self.stun_observations if ip == self.mapped_ip and 1 <= int(p) <= 65535
        ]
        anchor = (
            max(same_ip_ports, default=int(self.mapped_port))
            if stride > 0
            else min(same_ip_ports, default=int(self.mapped_port))
        )
        out: list[tuple[str, int]] = []
        n = max(1, min(32, int(count)))
        for idx in range(1, n + 1):
            cand = anchor + stride * idx
            if 1 <= cand <= 65535:
                out.append((self.mapped_ip, int(cand)))
        return out

    def endpoint_candidates(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        seen: set[tuple[str, int]] = set()

        def _push(ip: str, port: int, kind: str) -> None:
            clean = str(ip or "").strip()
            if not clean or port <= 0 or (clean, port) in seen:
                return
            seen.add((clean, port))
            out.append({"ip": clean, "port": int(port), "kind": kind})

        if self.lan_ipv4 and self.local_port > 0:
            _push(self.lan_ipv4, self.local_port, "lan_ipv4")
        v6_port = self.local_port if self.local_ipv6_port is None else int(self.local_ipv6_port)
        if v6_port > 0:
            for v6 in self.global_ipv6:
                _push(v6, v6_port, "global_ipv6")
        if self.upnp_external_ip and self.upnp_external_port > 0:
            _push(self.upnp_external_ip, self.upnp_external_port, "upnp_ipv4")
        if self.mapped_ip and self.mapped_port > 0:
            _push(self.mapped_ip, self.mapped_port, "stun_ipv4")
        if self.nat_type == "symmetric" and self.port_stride:
            for ip, pred_p in self.predicted_symmetric_ports(count=4):
                _push(ip, pred_p, "stun_stride")
        return out

    def to_dict(self) -> dict[str, Any]:
        return {
            **asdict(self),
            "global_ipv6": list(self.global_ipv6),
            "candidates": self.endpoint_candidates(),
        }


StunProbeFn = Callable[[str, int, int, float], tuple[str, int, float] | None]


def classify_nat_type(
    *,
    lan_ipv4: str,
    local_port: int,
    stun_results: list[tuple[str, int, float]],
    global_ipv6: tuple[str, ...],
) -> str:
    """Classify NAT behavior across >=2 STUN responses and IPv6 availability."""
    if not stun_results:
        return "ipv6_direct" if global_ipv6 else "unknown"
    mapped_ips = {r[0] for r in stun_results}
    mapped_ports = {r[1] for r in stun_results}
    if lan_ipv4 and lan_ipv4 in mapped_ips and local_port in mapped_ports:
        return "open"
    if len(stun_results) >= 2:
        if len(mapped_ports) == 1:
            return "cone"
        return "symmetric"
    return "cone"


def default_stun_servers() -> tuple[tuple[str, int], ...]:
    """Return STUN server pool (CN domestic + Global, overridable via OPENPROGRAM_STUN_SERVERS)."""
    env_raw = os.environ.get("OPENPROGRAM_STUN_SERVERS", "").strip()
    if env_raw:
        out: list[tuple[str, int]] = []
        for item in env_raw.split(","):
            entry = item.strip()
            if not entry:
                continue
            if ":" in entry:
                h, p_str = entry.rsplit(":", 1)
                try:
                    out.append((h.strip(), max(1, min(65535, int(p_str)))))
                except ValueError:
                    continue
            else:
                out.append((entry, 3478))
        if out:
            return tuple(out)
    return DEFAULT_CN_STUN_SERVERS + DEFAULT_GLOBAL_STUN_SERVERS


def probe_nat_profile(
    *,
    local_port: int = 0,
    stun_servers: tuple[tuple[str, int], ...] | list[tuple[str, int]] | None = None,
    timeout_s: float = 2.0,
    probe_fn: StunProbeFn | None = None,
) -> NatProfile:
    """Parallel early-quorum NAT + global IPv6 discovery across ranked CN + Global STUN servers."""
    lan_v4 = discover_lan_ipv4()
    global_v6 = tuple(discover_global_ipv6_addresses())
    raw_servers = tuple(stun_servers) if stun_servers is not None else default_stun_servers()
    servers = rank_stun_servers(raw_servers)
    eff_probe = probe_fn or (lambda h, p, lp, to: _stun_query_once_sync(h, p, local_port=lp, timeout_s=to))

    results: list[tuple[str, int, float]] = []
    if servers:
        max_workers = min(len(servers), 6)
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            fut_map = {
                pool.submit(eff_probe, host, int(port), int(local_port), float(timeout_s)): (host, int(port))
                for host, port in servers
            }
            quorum_deadline: float | None = None
            for fut in as_completed(fut_map, timeout=max(0.3, float(timeout_s) + 0.2)):
                host, port = fut_map[fut]
                try:
                    res = fut.result()
                except Exception:
                    res = None
                if res is not None:
                    results.append(res)
                    record_stun_server_outcome(host, port, rtt_ms=res[2], ok=True)
                    if len(results) >= 2 and quorum_deadline is None:
                        quorum_deadline = time.monotonic() + 0.15
                else:
                    record_stun_server_outcome(host, port, ok=False)
                if len(results) >= 3 or (quorum_deadline is not None and time.monotonic() >= quorum_deadline):
                    break

    nat_type = classify_nat_type(
        lan_ipv4=lan_v4,
        local_port=int(local_port),
        stun_results=results,
        global_ipv6=global_v6,
    )
    best = min(results, key=lambda item: item[2]) if results else None
    obs = tuple((str(r[0]), int(r[1])) for r in results)
    return NatProfile(
        local_port=int(local_port),
        lan_ipv4=lan_v4,
        global_ipv6=global_v6,
        mapped_ip=best[0] if best else "",
        mapped_port=int(best[1]) if best else 0,
        nat_type=nat_type,
        stun_rtt_ms=best[2] if best else None,
        stun_observations=obs,
        port_stride=estimate_port_stride(obs),
        probed_at=time.time(),
    )


async def probe_nat_profile_async(
    *,
    local_port: int = 0,
    stun_servers: tuple[tuple[str, int], ...] | list[tuple[str, int]] | None = None,
    timeout_s: float = 2.0,
    probe_fn: StunProbeFn | None = None,
) -> NatProfile:
    """Async early-quorum NAT + global IPv6 discovery avoiding stalls on blackholed STUN servers."""
    if probe_fn is not None:
        return await asyncio.to_thread(
            probe_nat_profile,
            local_port=local_port,
            stun_servers=stun_servers,
            timeout_s=timeout_s,
            probe_fn=probe_fn,
        )
    lan_v4, global_v6 = await asyncio.gather(
        asyncio.to_thread(discover_lan_ipv4),
        asyncio.to_thread(discover_global_ipv6_addresses),
    )
    raw_servers = tuple(stun_servers) if stun_servers is not None else default_stun_servers()
    servers = rank_stun_servers(raw_servers)
    results: list[tuple[str, int, float]] = []

    if servers:
        async def _probe_one(host: str, port: int) -> tuple[str, int, tuple[str, int, float] | None]:
            res = await asyncio.to_thread(
                _stun_query_once_sync,
                host,
                int(port),
                local_port=int(local_port),
                timeout_s=timeout_s,
            )
            return host, int(port), res

        pending = {asyncio.create_task(_probe_one(h, p)) for h, p in servers}
        quorum_deadline: float | None = None
        try:
            while pending:
                wait_timeout = (
                    max(0.02, quorum_deadline - time.monotonic())
                    if quorum_deadline is not None
                    else max(0.3, float(timeout_s) + 0.2)
                )
                done, pending = await asyncio.wait(
                    pending,
                    timeout=wait_timeout,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if not done:
                    break
                for task in done:
                    try:
                        host, port, res = task.result()
                    except Exception:
                        continue
                    if res is not None:
                        results.append(res)
                        record_stun_server_outcome(host, port, rtt_ms=res[2], ok=True)
                        if len(results) >= 2 and quorum_deadline is None:
                            quorum_deadline = time.monotonic() + 0.15
                    else:
                        record_stun_server_outcome(host, port, ok=False)
                if len(results) >= 3 or (quorum_deadline is not None and time.monotonic() >= quorum_deadline):
                    break
        finally:
            for rem in pending:
                rem.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)

    nat_type = classify_nat_type(
        lan_ipv4=lan_v4,
        local_port=int(local_port),
        stun_results=results,
        global_ipv6=tuple(global_v6),
    )
    best = min(results, key=lambda item: item[2]) if results else None
    obs = tuple((str(r[0]), int(r[1])) for r in results)
    return NatProfile(
        local_port=int(local_port),
        lan_ipv4=lan_v4,
        global_ipv6=tuple(global_v6),
        mapped_ip=best[0] if best else "",
        mapped_port=int(best[1]) if best else 0,
        nat_type=nat_type,
        stun_rtt_ms=best[2] if best else None,
        stun_observations=obs,
        port_stride=estimate_port_stride(obs),
        probed_at=time.time(),
    )


# ---------------------------------------------------------------------------
# RFC 6886 NAT-PMP & UPnP IGD local router port mapping (strictly RFC1918)
# ---------------------------------------------------------------------------


def build_nat_pmp_request(
    internal_port: int,
    external_port: int = 0,
    *,
    protocol: str = "udp",
    lifetime_s: int = 3600,
) -> bytes:
    """Build RFC 6886 NAT-PMP v0 UDP/TCP mapping request bytes."""
    proto = str(protocol or "udp").strip().lower()
    if proto not in {"udp", "tcp"}:
        raise ValueError(f"unsupported NAT-PMP protocol: {protocol!r}")
    opcode = 1 if proto == "udp" else 2
    int_p = max(1, min(65535, int(internal_port)))
    ext_p = max(0, min(65535, int(external_port)))
    life = max(0, int(lifetime_s))
    return struct.pack("!BBHHHI", 0, opcode, 0, int_p, ext_p, life)


def parse_nat_pmp_response(packet: bytes) -> dict[str, int] | None:
    """Parse RFC 6886 NAT-PMP mapping response."""
    if len(packet) < 16:
        return None
    ver, opcode, result_code, _epoch, int_p, ext_p, life = struct.unpack("!BBHIHHI", packet[:16])
    if ver != 0 or result_code != 0 or opcode not in {129, 130}:
        return None
    return {
        "internal_port": int(int_p),
        "external_port": int(ext_p),
        "lifetime_s": int(life),
    }


def map_nat_pmp(
    gateway_ip: str,
    internal_port: int,
    external_port: int = 0,
    *,
    protocol: str = "udp",
    lifetime_s: int = 3600,
    timeout_s: float = 1.0,
) -> dict[str, int] | None:
    """Request an ephemeral NAT-PMP port mapping from an RFC1918 local router gateway."""
    gw = str(gateway_ip or "").strip()
    if not is_rfc1918_ip(gw):
        raise ValueError(f"NAT-PMP gateway must be an RFC1918 LAN IP: {gateway_ip!r}")
    req = build_nat_pmp_request(internal_port, external_port, protocol=protocol, lifetime_s=lifetime_s)
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.settimeout(max(0.2, float(timeout_s)))
            sock.sendto(req, (gw, 5351))
            resp, _addr = sock.recvfrom(256)
            return parse_nat_pmp_response(resp)
    except OSError:
        return None


def parse_upnp_location(ssdp_response: bytes) -> str | None:
    """Extract and SSRF-validate an RFC1918 UPnP LOCATION URL from an SSDP M-SEARCH reply."""
    text = ssdp_response.decode("utf-8", errors="ignore")
    for line in text.splitlines():
        if ":" not in line:
            continue
        k, v = line.split(":", 1)
        if k.strip().lower() != "location":
            continue
        loc = v.strip()
        parts = urlsplit(loc)
        host = (parts.hostname or "").strip()
        if parts.scheme.lower() == "http" and is_rfc1918_ip(host):
            return loc
        raise PermissionError(f"UPnP LOCATION rejected non-RFC1918 target: {loc!r}")
    return None


def build_upnp_add_port_mapping_xml(
    internal_client: str,
    internal_port: int,
    external_port: int,
    *,
    protocol: str = "UDP",
    lease_s: int = 3600,
    description: str = "OpenProgram P2P",
) -> str:
    """Build XML-escaped UPnP IGD WANIPConnection AddPortMapping SOAP envelope."""
    proto = str(protocol or "UDP").strip().upper()
    if proto not in {"UDP", "TCP"}:
        raise ValueError(f"unsupported UPnP protocol: {protocol!r}")
    if not is_rfc1918_ip(internal_client):
        raise ValueError(f"internal_client must be RFC1918 IP: {internal_client!r}")
    int_p = max(1, min(65535, int(internal_port)))
    ext_p = max(1, min(65535, int(external_port)))
    life = max(0, int(lease_s))
    desc = _xml_escape(str(description or "OpenProgram P2P")[:64])
    return (
        '<?xml version="1.0"?>'
        '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
        's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">'
        "<s:Body>"
        '<u:AddPortMapping xmlns:u="urn:schemas-upnp-org:service:WANIPConnection:1">'
        "<NewRemoteHost></NewRemoteHost>"
        f"<NewExternalPort>{ext_p}</NewExternalPort>"
        f"<NewProtocol>{proto}</NewProtocol>"
        f"<NewInternalPort>{int_p}</NewInternalPort>"
        f"<NewInternalClient>{_xml_escape(internal_client)}</NewInternalClient>"
        "<NewEnabled>1</NewEnabled>"
        f"<NewPortMappingDescription>{desc}</NewPortMappingDescription>"
        f"<NewLeaseDuration>{life}</NewLeaseDuration>"
        "</u:AddPortMapping>"
        "</s:Body>"
        "</s:Envelope>"
    )


def discover_default_gateway_ipv4(lan_ipv4: str = "") -> str:
    """Return likely RFC1918 router gateway IPv4 address for NAT-PMP probes."""
    if os.path.isfile("/proc/net/route"):
        try:
            with open("/proc/net/route", encoding="utf-8", errors="ignore") as fh:
                for line in fh.readlines()[1:]:
                    parts = line.split()
                    if len(parts) >= 3 and parts[1] == "00000000":
                        raw_hex = parts[2].strip()
                        if len(raw_hex) == 8:
                            gw = str(ipaddress.IPv4Address(int(raw_hex, 16).to_bytes(4, "little")))
                            if is_rfc1918_ip(gw):
                                return gw
        except OSError:
            pass
    eff_lan = str(lan_ipv4 or discover_lan_ipv4()).strip()
    if is_rfc1918_ip(eff_lan):
        octets = eff_lan.split(".")
        if len(octets) == 4:
            cand = f"{octets[0]}.{octets[1]}.{octets[2]}.1"
            if is_rfc1918_ip(cand):
                return cand
    return ""


def _discover_ssdp_upnp_locations_sync(*, timeout_s: float = 0.6) -> list[str]:
    req = (
        "M-SEARCH * HTTP/1.1\r\n"
        "HOST: 239.255.255.250:1900\r\n"
        'MAN: "ssdp:discover"\r\n'
        "MX: 1\r\n"
        "ST: urn:schemas-upnp-org:device:InternetGatewayDevice:1\r\n\r\n"
    ).encode("ascii")
    locs: list[str] = []
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.settimeout(max(0.2, float(timeout_s)))
        with contextlib.suppress(OSError):
            sock.sendto(req, ("239.255.255.250", 1900))
            deadline = time.monotonic() + float(timeout_s)
            while time.monotonic() < deadline and len(locs) < 4:
                try:
                    data, _addr = sock.recvfrom(4096)
                except OSError:
                    break
                with contextlib.suppress(PermissionError):
                    loc = parse_upnp_location(data)
                    if loc and loc not in locs:
                        locs.append(loc)
    return locs


def _extract_upnp_control_url(desc_xml: str, base_url: str) -> tuple[str, str] | None:
    import xml.etree.ElementTree as ET

    try:
        root = ET.fromstring(desc_xml)
    except ET.ParseError:
        return None
    for svc in root.iter():
        if not svc.tag.endswith("service"):
            continue
        svc_type = ""
        ctrl_url = ""
        for ch in svc:
            if ch.tag.endswith("serviceType") and ch.text:
                svc_type = ch.text.strip()
            elif ch.tag.endswith("controlURL") and ch.text:
                ctrl_url = ch.text.strip()
        if ctrl_url and (
            "WANIPConnection" in svc_type or "WANPPPConnection" in svc_type
        ):
            abs_url = urljoin(base_url, ctrl_url)
            parts = urlsplit(abs_url)
            if parts.scheme.lower() == "http" and is_rfc1918_ip((parts.hostname or "").strip()):
                return abs_url, svc_type
    return None


async def map_upnp_igd_async(
    internal_ip: str,
    internal_port: int,
    external_port: int = 0,
    *,
    protocol: str = "UDP",
    lease_s: int = 3600,
    timeout_s: float = 0.8,
) -> tuple[str, int] | None:
    """Discover an RFC1918 UPnP IGD router via SSDP and map an ephemeral UDP port."""
    if not is_rfc1918_ip(internal_ip) or int(internal_port) <= 0:
        return None
    locs = await asyncio.to_thread(_discover_ssdp_upnp_locations_sync, timeout_s=min(0.5, timeout_s))
    if not locs:
        return None
    import httpx

    ext_p = int(external_port) if int(external_port) > 0 else int(internal_port)
    soap = build_upnp_add_port_mapping_xml(
        internal_ip,
        int(internal_port),
        ext_p,
        protocol=protocol,
        lease_s=lease_s,
    )
    async def _read_bounded_text(resp: httpx.Response, max_bytes: int = 262_144) -> str | None:
        buf = bytearray()
        async for chunk in resp.aiter_bytes():
            if not chunk:
                continue
            if len(buf) + len(chunk) > max_bytes:
                return None
            buf.extend(chunk)
        return bytes(buf).decode("utf-8", errors="replace")

    async with httpx.AsyncClient(timeout=max(0.3, float(timeout_s)), trust_env=False, follow_redirects=False) as cli:
        for loc in locs[:3]:
            try:
                async with cli.stream("GET", loc, headers={"Accept-Encoding": "identity"}) as desc_resp:
                    if desc_resp.status_code != 200:
                        continue
                    desc_text = await _read_bounded_text(desc_resp)
                if not desc_text:
                    continue
                parsed = _extract_upnp_control_url(desc_text, loc)
                if parsed is None:
                    continue
                ctrl_url, svc_type = parsed
                async with cli.stream(
                    "POST",
                    ctrl_url,
                    content=soap.encode("utf-8"),
                    headers={
                        "Accept-Encoding": "identity",
                        "Content-Type": 'text/xml; charset="utf-8"',
                        "SOAPAction": f'"{svc_type}#AddPortMapping"',
                    },
                ) as r:
                    _ = await _read_bounded_text(r)
                    if r.status_code == 200:
                        return "", ext_p
            except (httpx.HTTPError, OSError, ValueError):
                continue
    return None


async def auto_map_router_port_async(
    lan_ipv4: str,
    internal_port: int,
    *,
    external_port: int = 0,
    timeout_s: float = 0.8,
) -> tuple[str, int] | None:
    """Attempt best-effort NAT-PMP then UPnP IGD port opening on local RFC1918 router."""
    if not is_rfc1918_ip(lan_ipv4) or int(internal_port) <= 0:
        return None
    gw = await asyncio.to_thread(discover_default_gateway_ipv4, lan_ipv4)
    if gw:
        pmp_res = await asyncio.to_thread(
            map_nat_pmp,
            gw,
            int(internal_port),
            int(external_port),
            timeout_s=min(0.4, float(timeout_s)),
        )
        if isinstance(pmp_res, dict) and int(pmp_res.get("external_port") or 0) > 0:
            return "", int(pmp_res["external_port"])
    return await map_upnp_igd_async(
        lan_ipv4,
        int(internal_port),
        external_port=int(external_port),
        timeout_s=timeout_s,
    )


async def renew_port_mapping_async(
    lan_ipv4: str,
    internal_port: int,
    *,
    external_port: int = 0,
    lease_duration_s: int = 3600,
    timeout_s: float = 1.2,
) -> dict[str, Any]:
    """Refresh an active NAT-PMP or UPnP IGD UDP port lease on a local router."""
    int_p = int(internal_port)
    ext_p = int(external_port)
    if not is_rfc1918_ip(lan_ipv4) or not (1 <= int_p <= 65535) or not (0 <= ext_p <= 65535):
        return {"ok": False, "protocol": "", "external_ip": "", "external_port": 0, "lease_s": 0}
    lease_s = max(60, min(86400, int(lease_duration_s)))
    gw = await asyncio.to_thread(discover_default_gateway_ipv4, lan_ipv4)
    if gw:
        pmp_res = await asyncio.to_thread(
            map_nat_pmp,
            gw,
            int(internal_port),
            int(external_port),
            lifetime_s=lease_s,
            timeout_s=min(0.6, float(timeout_s)),
        )
        if isinstance(pmp_res, dict) and int(pmp_res.get("external_port") or 0) > 0:
            return {
                "ok": True,
                "protocol": "nat_pmp",
                "external_ip": "",
                "external_port": int(pmp_res["external_port"]),
                "lease_s": int(pmp_res.get("lifetime_s") or lease_s),
            }
    upnp_res = await map_upnp_igd_async(
        lan_ipv4,
        int(internal_port),
        external_port=int(external_port),
        lease_s=lease_s,
        timeout_s=timeout_s,
    )
    if upnp_res is not None:
        return {
            "ok": True,
            "protocol": "upnp_igd",
            "external_ip": str(upnp_res[0] or ""),
            "external_port": int(upnp_res[1] or 0),
            "lease_s": lease_s,
        }
    return {"ok": False, "protocol": "", "external_ip": "", "external_port": 0, "lease_s": 0}


__all__ = [
    "DEFAULT_CN_STUN_SERVERS",
    "DEFAULT_GLOBAL_STUN_SERVERS",
    "NatProfile",
    "auto_map_router_port_async",
    "build_nat_pmp_request",
    "build_stun_binding_request",
    "build_upnp_add_port_mapping_xml",
    "classify_nat_type",
    "default_stun_servers",
    "discover_default_gateway_ipv4",
    "discover_global_ipv6_addresses",
    "discover_lan_ipv4",
    "estimate_port_stride",
    "map_upnp_igd_async",
    "rank_stun_servers",
    "record_stun_server_outcome",
    "is_global_unicast_ipv6",
    "is_rfc1918_ip",
    "map_nat_pmp",
    "parse_nat_pmp_response",
    "parse_stun_binding_response",
    "parse_upnp_location",
    "probe_nat_profile",
    "probe_nat_profile_async",
    "renew_port_mapping_async",
]
