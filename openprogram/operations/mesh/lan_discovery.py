"""Zero-config local-network (mDNS/UDP) peer auto-discovery and automatic DHCP route healing."""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import ipaddress
import json
import logging
import socket
import struct
import threading
import time
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from openprogram.host._platform import background_passes
from openprogram.operations.mesh.coordinator import MeshCoordinatorError, validate_mesh_route

if TYPE_CHECKING:
    from openprogram.operations.mesh.coordinator import MeshCoordinator

_log = logging.getLogger(__name__)

DEFAULT_LAN_MCAST_GROUP = "224.0.0.251"
DEFAULT_LAN_MCAST_GROUP_V6 = "ff02::fb"
DEFAULT_LAN_PORT = 18199
_MAX_BEACON_BYTES = 2048
_MAX_DISCOVERED_PEERS = 256
_MAX_WAITING_BEACONS = 32
_MAX_CLOCK_SKEW_S = 120.0
_ANSWER_EVERY_S = 1.0
_DEFAULT_CAPABILITIES = ("turn_stream", "relay_e2ee", "file_mesh", "gpu_inference")


def _normalize_ip(raw_ip: str, *, preserve_scope: bool = False) -> str:
    txt = str(raw_ip or "").strip().strip("[]")
    base, sep, scope = txt.partition("%")
    if not base:
        return ""
    try:
        ip_obj = ipaddress.ip_address(base)
        canon = str(ip_obj)
        if preserve_scope and sep and scope and isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.is_link_local:
            return f"{canon}%{scope}"
        return canon
    except ValueError:
        return base.lower()


def _ipv6_mcast_ifindexes() -> list[int]:
    """Return non-loopback OS interface indices for IPv6 link-local multicast, plus fallback 0."""
    out: list[int] = []
    if hasattr(socket, "if_nameindex"):
        try:
            for idx, name in socket.if_nameindex():
                lname = str(name or "").lower()
                if lname in {"lo", "lo0"} or lname.startswith("loopback"):
                    continue
                if idx > 0 and idx not in out:
                    out.append(int(idx))
        except OSError:
            pass
    if 0 not in out:
        out.append(0)
    return out


def _is_link_local_v6_ip(raw_ip: str) -> bool:
    base = str(raw_ip or "").strip().strip("[]").split("%", 1)[0]
    try:
        ip_obj = ipaddress.ip_address(base)
        return isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.is_link_local
    except ValueError:
        return False


def _route_matches_source_ip(route_origin: str, source_ip: str) -> bool:
    """Ensure a beacon's advertised route host matches the UDP packet's actual sender IP."""
    src = _normalize_ip(source_ip)
    if not src:
        return False
    host = (urlsplit(route_origin).hostname or "").strip("[]").lower()
    if not host:
        return False
    try:
        src_ip = ipaddress.ip_address(src)
    except ValueError:
        return host == src
    if src_ip.is_loopback and (host in {"127.0.0.1", "::1", "localhost"} or host.endswith(".localhost")):
        return True
    try:
        route_ip = ipaddress.ip_address(host.split("%", 1)[0])
        return route_ip == src_ip
    except ValueError:
        return False


def _beacon_signing_bytes(payload_without_tags: dict[str, Any]) -> bytes:
    clean = {k: v for k, v in payload_without_tags.items() if k != "peer_tags"}
    return json.dumps(clean, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _compute_peer_tag(token_sha256_hex: str, canonical: bytes) -> str:
    return hmac.new(token_sha256_hex.encode("ascii"), canonical, hashlib.sha256).hexdigest()[:32]


class MeshLanDiscoveryService:
    """Publishes token-free LAN discovery beacons, lists nearby peers & heals changed peer IPs."""

    def __init__(
        self,
        *,
        mcast_group: str = DEFAULT_LAN_MCAST_GROUP,
        mcast_group_v6: str = DEFAULT_LAN_MCAST_GROUP_V6,
        port: int = DEFAULT_LAN_PORT,
    ) -> None:
        self.mcast_group = mcast_group
        self.mcast_group_v6 = mcast_group_v6
        self.port = int(port)
        self._lock = threading.Lock()
        self._discovered: dict[str, dict[str, Any]] = {}
        self._transport: asyncio.DatagramTransport | None = None
        self._transport_v6: asyncio.DatagramTransport | None = None
        self._coord: MeshCoordinator | None = None
        self._answered = 0.0

    @staticmethod
    def build_announcement(coord: MeshCoordinator, *, capabilities: tuple[str, ...] = _DEFAULT_CAPABILITIES) -> bytes:
        """Build a compact, zero-secret LAN announcement JSON datagram."""
        st = coord.store()
        ident = st.get_identity()
        routes = [r for r in coord.local_routes() if isinstance(r, str) and r.strip()][:4]
        rpc = coord.get_relay_rpc() if hasattr(coord, "get_relay_rpc") else None
        p2p = rpc.get_p2p_transport() if rpc is not None and hasattr(rpc, "get_p2p_transport") else None
        payload: dict[str, Any] = {
            "proto": "openprogram-lan-v1",
            "node_id": ident.node_id,
            "mesh_id": ident.mesh_id,
            "display_name": str(ident.display_name or ident.node_id)[:64],
            "routes": routes,
            "capabilities": [str(c)[:32] for c in capabilities[:8]],
            "ts": round(time.time(), 3),
        }
        if p2p is not None:
            v4p = int(getattr(p2p, "local_ipv4_port", 0) or 0)
            v6p = int(getattr(p2p, "local_ipv6_port", 0) or 0)
            if v4p > 0:
                payload["udp_port"] = v4p
            if v6p > 0:
                payload["udp6_port"] = v6p
        if rpc is not None and hasattr(rpc, "crypto"):
            pub = str(getattr(rpc.crypto, "public_key_b64", "") or "").strip()
            if pub:
                payload["pubkey_b64"] = pub
        canonical = _beacon_signing_bytes(payload)
        peer_tags: dict[str, str] = {}
        for p in st.list_peers()[:32]:
            if p.status == "revoked" or not p.outbound_token:
                continue
            tok_sha = hashlib.sha256(p.outbound_token.encode("utf-8")).hexdigest()
            peer_tags[p.node_id] = _compute_peer_tag(tok_sha, canonical)
        if peer_tags:
            payload["peer_tags"] = peer_tags
        encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(encoded) > _MAX_BEACON_BYTES:
            payload["routes"] = routes[:1]
            canonical = _beacon_signing_bytes(payload)
            if peer_tags:
                trimmed_tags: dict[str, str] = {}
                for p in st.list_peers()[:16]:
                    if p.node_id in peer_tags and p.outbound_token:
                        tok_sha = hashlib.sha256(p.outbound_token.encode("utf-8")).hexdigest()
                        trimmed_tags[p.node_id] = _compute_peer_tag(tok_sha, canonical)
                payload["peer_tags"] = trimmed_tags
            encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(encoded) > _MAX_BEACON_BYTES and "peer_tags" in payload:
            payload.pop("peer_tags", None)
            encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        return encoded[:_MAX_BEACON_BYTES]

    def process_beacon(
        self,
        raw: bytes,
        source_ip: str,
        *,
        coord: MeshCoordinator,
        now: float | None = None,
    ) -> dict[str, Any] | None:
        """Validate a LAN beacon, record discovered peer, and heal changed DHCP routes if paired."""
        if not isinstance(raw, (bytes, bytearray)) or len(raw) == 0 or len(raw) > _MAX_BEACON_BYTES:
            return None
        try:
            doc = json.loads(bytes(raw).decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return None
        if not isinstance(doc, dict) or doc.get("proto") != "openprogram-lan-v1":
            return None

        ts = doc.get("ts")
        if isinstance(ts, bool) or not isinstance(ts, (int, float)):
            return None
        cur_now = float(now if now is not None else time.time())
        if abs(cur_now - float(ts)) > _MAX_CLOCK_SKEW_S:
            return None

        nid = str(doc.get("node_id") or "").strip()
        if not nid:
            return None
        st = coord.store()
        ident = st.get_identity()
        if nid == ident.node_id or st.is_revoked(nid):
            return None

        raw_routes = doc.get("routes")
        if not isinstance(raw_routes, list):
            return None
        parsed_routes: list[str] = []
        valid_routes: list[str] = []
        for raw_r in raw_routes[:6]:
            try:
                clean_origin = validate_mesh_route(str(raw_r or ""))
            except MeshCoordinatorError:
                continue
            if clean_origin not in parsed_routes:
                parsed_routes.append(clean_origin)
            if _route_matches_source_ip(clean_origin, source_ip) and clean_origin not in valid_routes:
                valid_routes.append(clean_origin)

        peer = st.get_peer(nid)
        if peer is not None and peer.status == "revoked":
            return None

        can_heal = False
        if peer is not None and peer.inbound_token_hash:
            raw_tags = doc.get("peer_tags")
            got_tag = str(raw_tags.get(ident.node_id) or "") if isinstance(raw_tags, dict) else ""
            if got_tag:
                expected_tag = _compute_peer_tag(peer.inbound_token_hash, _beacon_signing_bytes(doc))
                can_heal = hmac.compare_digest(got_tag, expected_tag)

        if not valid_routes:
            # Authenticated IPv6 link-local multicast peers may advertise LAN IPv4/ULA routes over ff02::fb.
            if can_heal and _is_link_local_v6_ip(source_ip) and parsed_routes:
                valid_routes = parsed_routes
            else:
                return None

        healed = False
        if peer is not None and can_heal:
            merged_routes = list(dict.fromkeys([*valid_routes, *peer.routes]))
            if peer.active_route != valid_routes[0] or list(peer.routes) != merged_routes or peer.status != "online":
                try:
                    st.upsert_peer(
                        node_id=peer.node_id,
                        mesh_id=peer.mesh_id,
                        display_name=str(doc.get("display_name") or peer.display_name),
                        routes=merged_routes,
                        active_route=valid_routes[0],
                        capabilities=peer.capabilities,
                        status="online",
                    )
                    healed = True
                except Exception:
                    _log.debug("failed LAN route healing for peer %s", nid, exc_info=True)
            else:
                healed = True

        raw_udp = doc.get("udp_port")
        raw_udp6 = doc.get("udp6_port")
        udp_port = (
            int(raw_udp)
            if not isinstance(raw_udp, bool) and isinstance(raw_udp, int) and 1 <= raw_udp <= 65535
            else 0
        )
        udp6_port = (
            int(raw_udp6)
            if not isinstance(raw_udp6, bool) and isinstance(raw_udp6, int) and 1 <= raw_udp <= 65535 and 1 <= raw_udp6 <= 65535
            else (
                int(raw_udp6)
                if not isinstance(raw_udp6, bool) and isinstance(raw_udp6, int) and 1 <= raw_udp6 <= 65535
                else 0
            )
        )
        pub_b64 = str(doc.get("pubkey_b64") or "").strip()[:128]
        norm_src = _normalize_ip(source_ip, preserve_scope=True)

        if peer is not None and can_heal and (udp_port > 0 or udp6_port > 0):
            rpc = coord.get_relay_rpc() if hasattr(coord, "get_relay_rpc") else None
            p2p = rpc.get_p2p_transport() if rpc is not None and hasattr(rpc, "get_p2p_transport") else None
            if p2p is not None and norm_src:
                lan_cands: list[tuple[str, int]] = []
                if udp_port > 0 and ":" not in norm_src:
                    lan_cands.append((norm_src, udp_port))
                if udp6_port > 0 and ":" in norm_src:
                    lan_cands.append((norm_src, udp6_port))
                if lan_cands:
                    p2p.register_peer_candidates(nid, lan_cands, merge=True)

        caps = [
            str(c).strip()
            for c in (doc.get("capabilities") or ())[:8]
            if isinstance(c, str) and c.strip()
        ]
        record = {
            "node_id": nid,
            "mesh_id": str(doc.get("mesh_id") or "").strip(),
            "display_name": str(doc.get("display_name") or nid)[:64],
            "routes": valid_routes,
            "source_ip": norm_src,
            "udp_port": udp_port if 1 <= udp_port <= 65535 else 0,
            "udp6_port": udp6_port if 1 <= udp6_port <= 65535 else 0,
            "pubkey_b64": pub_b64 if healed else "",
            "capabilities": caps,
            "paired": peer is not None,
            "route_healed": healed,
            "authenticated": bool(healed),
            "last_seen_at": cur_now,
        }
        entry_key = nid if (peer is not None and healed) else f"{nid}@{norm_src}"
        with self._lock:
            existing_rec = self._discovered.get(nid)
            if peer is not None and not healed and existing_rec is not None and existing_rec.get("authenticated"):
                return dict(existing_rec)
            if entry_key not in self._discovered and len(self._discovered) >= _MAX_DISCOVERED_PEERS:
                oldest = min(self._discovered.items(), key=lambda item: float(item[1].get("last_seen_at") or 0.0))[0]
                self._discovered.pop(oldest, None)
            self._discovered[entry_key] = record
        return dict(record)

    def list_discovered_peers(self, *, max_age_s: float = 180.0, now: float | None = None) -> list[dict[str, Any]]:
        cur_now = float(now if now is not None else time.time())
        cutoff = cur_now - max(1.0, float(max_age_s))
        with self._lock:
            fresh = {nid: dict(rec) for nid, rec in self._discovered.items() if float(rec.get("last_seen_at") or 0.0) >= cutoff}
            self._discovered = fresh
        return sorted(fresh.values(), key=lambda item: float(item.get("last_seen_at") or 0.0), reverse=True)

    def announce_once(self, coord: MeshCoordinator) -> bool:
        """Best-effort send of a single UDP LAN multicast + broadcast beacon (IPv4 + IPv6 ff02::fb)."""
        data = self.build_announcement(coord)
        sent_any = False
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        try:
            sock.settimeout(0.2)
            with contextlib.suppress(OSError):
                sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 1)
                sock.sendto(data, (self.mcast_group, self.port))
                sent_any = True
            with contextlib.suppress(OSError):
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                sock.sendto(data, ("255.255.255.255", self.port))
                sent_any = True
        except OSError:
            _log.debug("IPv4 LAN discovery beacon send unavailable in this network environment", exc_info=True)
        finally:
            with contextlib.suppress(OSError):
                sock.close()

        with contextlib.suppress(OSError):
            sock6 = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
            try:
                sock6.settimeout(0.2)
                sock6.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_MULTICAST_HOPS, 1)
                mgroup6 = getattr(self, "mcast_group_v6", DEFAULT_LAN_MCAST_GROUP_V6)
                for ifidx in _ipv6_mcast_ifindexes():
                    with contextlib.suppress(OSError):
                        sock6.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_MULTICAST_IF, struct.pack("I", ifidx))
                        sock6.sendto(data, (mgroup6, self.port, 0, ifidx))
                        sent_any = True
            finally:
                with contextlib.suppress(OSError):
                    sock6.close()
        return sent_any

    def heard(self, raw: bytes, source_ip: str, *, coord: MeshCoordinator) -> dict[str, Any] | None:
        """Record a beacon; a computer not heard of before is answered with this one's.

        It found nobody yet, and this computer's next beacon is up to a whole
        synchronisation interval away. Both answer at most once per
        ``_ANSWER_EVERY_S``, since any computer can send beacons.
        """
        with self._lock:
            before = {rec["node_id"] for rec in self._discovered.values()}
        found = self.process_beacon(raw, source_ip, coord=coord)
        now = time.monotonic()
        if found is not None and found["node_id"] not in before and now - self._answered >= _ANSWER_EVERY_S:
            self._answered = now
            self.announce_once(coord)
        return found

    async def start(self, coord: MeshCoordinator) -> bool:
        """Start UDP multicast listeners (IPv4 224.0.0.251 + IPv6 ff02::fb); degrades gracefully in sandboxes."""
        self._coord = coord
        with self._lock:
            if self._transport is not None or getattr(self, "_transport_v6", None) is not None:
                return True
        loop = asyncio.get_running_loop()
        started_any = False
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            if hasattr(socket, "SO_REUSEPORT"):
                with contextlib.suppress(OSError):
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
            sock.bind(("", self.port))
            mreq = struct.pack("4sl", socket.inet_aton(self.mcast_group), socket.INADDR_ANY)
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
            sock.setblocking(False)
            transport, _proto = await loop.create_datagram_endpoint(
                lambda: _LanBeaconProtocol(self, coord),
                sock=sock,
            )
            with self._lock:
                self._transport = transport
            started_any = True
        except OSError:
            with contextlib.suppress(OSError):
                sock.close()
            _log.debug("IPv4 LAN discovery UDP listener unavailable in this network environment", exc_info=True)

        # Best-effort IPv6 link-local multicast listener (ff02::fb).
        try:
            sock6 = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
            try:
                sock6.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                if hasattr(socket, "SO_REUSEPORT"):
                    with contextlib.suppress(OSError):
                        sock6.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
                if hasattr(socket, "IPV6_V6ONLY"):
                    with contextlib.suppress(OSError):
                        sock6.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
                sock6.bind(("::", self.port))
                mgroup6 = getattr(self, "mcast_group_v6", DEFAULT_LAN_MCAST_GROUP_V6)
                joined = False
                for ifidx in _ipv6_mcast_ifindexes():
                    with contextlib.suppress(OSError):
                        mreq6 = struct.pack("16sI", socket.inet_pton(socket.AF_INET6, mgroup6), ifidx)
                        sock6.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_JOIN_GROUP, mreq6)
                        joined = True
                if not joined:
                    raise OSError("no interface accepted IPv6 multicast group join")
                sock6.setblocking(False)
                t6, _p6 = await loop.create_datagram_endpoint(
                    lambda: _LanBeaconProtocol(self, coord),
                    sock=sock6,
                )
                with self._lock:
                    self._transport_v6 = t6
                started_any = True
            except OSError:
                with contextlib.suppress(OSError):
                    sock6.close()
        except OSError:
            _log.debug("IPv6 LAN discovery UDP listener unavailable in this network environment", exc_info=True)
        return started_any

    def stop(self) -> None:
        with self._lock:
            tr, self._transport = self._transport, None
            tr6 = getattr(self, "_transport_v6", None)
            self._transport_v6 = None
            self._discovered.clear()  # Not heard while nobody listens: none of them is known to be there.
        for transport in (tr, tr6):
            if transport is None:
                continue
            with contextlib.suppress(Exception):
                # Closing only asks the event loop, which may be gone already.
                transport.get_protocol().close()
            with contextlib.suppress(Exception):
                transport.close()


class _LanBeaconProtocol(asyncio.DatagramProtocol):
    """Hands each beacon to a thread of its own.

    Recording one reads and writes the peer store, which must not hold up the
    server's event loop. Any computer of the network can send beacons, so only
    ``_MAX_WAITING_BEACONS`` wait at a time; a peer sends its next one soon.
    """

    def __init__(self, service: MeshLanDiscoveryService, coord: MeshCoordinator) -> None:
        self._service = service
        self._coord = coord
        self._room = threading.BoundedSemaphore(_MAX_WAITING_BEACONS)
        self._lock = threading.Lock()
        self._worker: background_passes.Executor | None = None
        self._closed = False

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        if len(data) > _MAX_BEACON_BYTES or not self._room.acquire(blocking=False):
            return
        with self._lock:
            if self._closed:
                return
            if self._worker is None:  # The first beacon makes the thread.
                self._worker = background_passes.Executor(max_workers=1, thread_name_prefix="lan-beacons")
            with background_passes.measured("lan-discovery", "datagram"):
                self._worker.submit(self._record, data, str(addr[0]) if addr else "")

    def connection_lost(self, exc: Exception | None) -> None:
        self.close()

    def close(self) -> None:
        with self._lock:
            self._closed = True
            if self._worker is not None:
                self._worker.shutdown(wait=False, cancel_futures=True)

    def _record(self, data: bytes, source_ip: str) -> None:
        try:
            self._service.heard(data, source_ip, coord=self._coord)
        except Exception:
            _log.debug("LAN beacon parse ignored from %s", source_ip, exc_info=True)
        finally:
            self._room.release()


_DEFAULT_LAN_DISCOVERY: MeshLanDiscoveryService | None = None
_LAN_LOCK = threading.Lock()


def get_mesh_lan_discovery() -> MeshLanDiscoveryService:
    global _DEFAULT_LAN_DISCOVERY
    with _LAN_LOCK:
        if _DEFAULT_LAN_DISCOVERY is None:
            _DEFAULT_LAN_DISCOVERY = MeshLanDiscoveryService()
        return _DEFAULT_LAN_DISCOVERY


def reset_mesh_lan_discovery() -> None:
    global _DEFAULT_LAN_DISCOVERY
    with _LAN_LOCK:
        if _DEFAULT_LAN_DISCOVERY is not None:
            _DEFAULT_LAN_DISCOVERY.stop()
            _DEFAULT_LAN_DISCOVERY = None


__all__ = [
    "DEFAULT_LAN_MCAST_GROUP",
    "DEFAULT_LAN_MCAST_GROUP_V6",
    "DEFAULT_LAN_PORT",
    "MeshLanDiscoveryService",
    "get_mesh_lan_discovery",
    "reset_mesh_lan_discovery",
]
