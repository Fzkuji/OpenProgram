"""Serverless P2P E2EE UDP hole-punching, reliable MTU-safe framing & 1-hop Peer-Hop bounce transport."""
from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable
import asyncio
import base64
import contextlib
from dataclasses import dataclass, field, replace
import hashlib
import hmac
import ipaddress
import json
import logging
import math
import os
from pathlib import Path
import secrets
import socket
import struct
import tempfile
import threading
import time
from typing import TYPE_CHECKING, Any

from openprogram.operations.mesh import p2p_nat as _p2p_nat
from openprogram.operations.mesh.p2p_nat import (
    NatProfile,
    _derive_nat_diagnostics,
    build_stun_binding_request,
    classify_nat_type,
    default_stun_servers,
    estimate_port_stride,
    parse_stun_binding_response,
)

_ORIG_STUN_QUERY_FN = _p2p_nat._stun_query_once_sync

if TYPE_CHECKING:
    from openprogram.operations.mesh.relay_rpc import MeshRelayRpcChannel
    from openprogram.state.mesh_state import MeshStateStore

_log = logging.getLogger(__name__)

_MAGIC = b"OP2P"
_VERSION = 1
_PKT_PUNCH = 0x01
_PKT_PUNCH_ACK = 0x02
_PKT_DATA = 0x03
_PKT_ACK = 0x04
_PKT_KEEPALIVE = 0x05
_PKT_PAIR_HELLO = 0x06
_PKT_PAIR_WELCOME = 0x07
_PKT_KEEPALIVE_ACK = 0x08
_PKT_HOP_NACK = 0x09
_PKT_DATA_BIN = 0x0A
_PKT_STREAM_DATA = 0x0B
_PKT_STREAM_SACK = 0x0C
_BIN_DATA_HDR_STRUCT = struct.Struct("!BBBBHHdI")
_STREAM_DATA_HDR_STRUCT = struct.Struct("!BBBBQQBdI")
_STREAM_SACK_HDR_STRUCT = struct.Struct("!BBBBQQQdI")
_BIN_MAC_LEN = 16

MAX_CHUNK_BYTES = 1024
_MAX_PENDING_REASSEMBLY = 128
_MAX_MSG_BYTES = 2 * 1024 * 1024
_MAX_STREAM_BYTES = 64 * 1024 * 1024
_MAX_ACTIVE_STREAMS = 32
_STREAM_TTL_S = 120.0
_STREAM_CHUNK_BYTES = MAX_CHUNK_BYTES
_STREAM_FLAG_FIN = 0x01
_STREAM_FLAG_AEAD = 0x02
_STREAM_AEAD_OVERHEAD = 28
_STREAM_SPILL_THRESHOLD_BYTES = 1024 * 1024  # 1 MiB
_MAX_STREAM_SPILL_BYTES = _MAX_STREAM_BYTES * 4  # 256 MiB disk spill cap
_ROAM_DEBOUNCE_S = 2.0
_REASSEMBLY_TTL_S = 30.0
_MAX_INFLIGHT_TASKS = 256
_MAX_PUNCH_NONCES = 256
_MAX_KA_NONCES = 256
_MAX_PAIR_PENDING = 64
_MAX_CANDIDATE_PEERS = 256
_MAX_CANDIDATES_PER_PEER = 32
_MAX_DCUTR_PENDING = 64
_MAX_DCUTR_CANDIDATES = 8
_DCUTR_COOLDOWN_S = 15.0
_DIRECT_ROUTE_MAX_FAILURES = 2
_DIRECT_ROUTE_STALE_S = 90.0
_PUNCH_TS_MAX_SKEW_S = 60.0
_MIN_CWND = 8
_INITIAL_CWND = 24
_MAX_CWND = 64
_MIN_RTO_S = 0.15
_MAX_RTO_S = 2.0
_MULTIPATH_IMPROVEMENT_RATIO = 0.75
_MULTIPATH_MIN_GAIN_MS = 5.0
_GOSSIP_INBOUND_COOLDOWN_S = 5.0
_MAX_GOSSIP_PEERS = 8
_MAX_GOSSIP_CANDS = 6
_MULTIPATH_PROBE_COOLDOWN_S = 30.0
_STUN_MAGIC_BYTES = b"\x21\x12\xa4\x42"
_DEFAULT_CRDT_NS = "p2p_endpoints"
PRIORITY_CONTROL = 0
PRIORITY_INTERACTIVE = 1
PRIORITY_BULK = 2
_BLOCKED_CANDIDATE_NETS = (
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("100.100.100.200/32"),
    ipaddress.ip_network("fd00:ec2::/32"),
)


def _sanitize_candidates(raw_candidates: Any) -> list[tuple[str, int]]:
    """Validate and deduplicate (ip, port) endpoint candidates (no DNS, blocks metadata/unspecified/multicast)."""
    if not isinstance(raw_candidates, (list, tuple)):
        return []
    cleaned: list[tuple[str, int]] = []
    seen: set[tuple[str, int]] = set()
    for item in raw_candidates:
        if isinstance(item, dict):
            raw_host = item.get("ip")
            raw_port = item.get("port")
        elif isinstance(item, (list, tuple)) and len(item) == 2:
            raw_host, raw_port = item[0], item[1]
        else:
            continue
        if isinstance(raw_port, bool):
            continue
        try:
            port = int(raw_port)
        except (TypeError, ValueError):
            continue
        if port < 1 or port > 65535:
            continue
        host = str(raw_host or "").strip().split("%", 1)[0]
        if not host:
            continue
        try:
            ip_obj = ipaddress.ip_address(host)
        except ValueError:
            continue
        canon = ip_obj.ipv4_mapped if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None else ip_obj
        if canon.is_unspecified or canon.is_multicast:
            continue
        if any(canon in net for net in _BLOCKED_CANDIDATE_NETS):
            continue
        cand = (str(canon), port)
        if cand in seen:
            continue
        seen.add(cand)
        cleaned.append(cand)
        if len(cleaned) >= _MAX_CANDIDATES_PER_PEER:
            break
    return cleaned


def _is_loopback_ip(host: str) -> bool:
    clean = str(host or "").strip().split("%", 1)[0]
    if not clean:
        return False
    try:
        ip_obj = ipaddress.ip_address(clean)
    except ValueError:
        return False
    canon = (
        ip_obj.ipv4_mapped
        if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None
        else ip_obj
    )
    return bool(canon.is_loopback)


def _filter_gossip_candidates(raw_candidates: Any, *, allow_loopback: bool) -> list[tuple[str, int]]:
    sanitized = _sanitize_candidates(raw_candidates)
    if not allow_loopback:
        sanitized = [(ip, port) for ip, port in sanitized if not _is_loopback_ip(ip)]
    return sanitized[:_MAX_GOSSIP_CANDS]


def _nat_endpoint_signature(profile: NatProfile | None) -> tuple[Any, ...] | None:
    if profile is None:
        return None
    return (
        str(profile.mapped_ip or ""),
        int(profile.mapped_port or 0),
        str(profile.upnp_external_ip or ""),
        int(profile.upnp_external_port or 0),
        str(profile.lan_ipv4 or ""),
        int(profile.local_port or 0),
        int(profile.local_ipv6_port or 0),
        tuple(str(ip) for ip in (profile.global_ipv6 or ())),
    )


def _local_interface_fingerprint() -> tuple[str | None, tuple[str, ...]]:
    lan_v4 = _p2p_nat.discover_lan_ipv4()
    global_v6 = tuple(sorted(str(ip) for ip in _p2p_nat.discover_global_ipv6_addresses()))
    return (lan_v4, global_v6)


def _canonical_packet_bytes(pkt_type: int, body: dict[str, Any]) -> bytes:
    clean = {k: v for k, v in body.items() if k != "mac"}
    clean["_pkt_type"] = int(pkt_type)
    return json.dumps(clean, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _encode_packet(pkt_type: int, body: dict[str, Any]) -> bytes:
    raw = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return _MAGIC + struct.pack("!BB", _VERSION, pkt_type) + raw


def _reject_json_constant(val: str) -> Any:
    raise ValueError(f"non-finite JSON constant: {val}")


def _json_loads_strict(raw: str | bytes) -> Any:
    text = raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else raw
    return json.loads(text, parse_constant=_reject_json_constant)


def _decode_packet(data: bytes) -> tuple[int, dict[str, Any]] | None:
    if len(data) < 6 or data[:4] != _MAGIC:
        return None
    ver, pkt_type = struct.unpack("!BB", data[4:6])
    if ver != _VERSION:
        return None
    if pkt_type == _PKT_DATA_BIN:
        return _decode_binary_data_packet(data)
    if pkt_type == _PKT_STREAM_DATA:
        return _decode_stream_data_packet(data)
    if pkt_type == _PKT_STREAM_SACK:
        return _decode_stream_sack_packet(data)
    try:
        body = _json_loads_strict(data[6:])
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None
    if not isinstance(body, dict):
        return None
    return pkt_type, body


def _encode_binary_data_packet(
    *,
    from_node_id: str,
    to_node_id: str,
    mesh_id: str,
    msg_id: str,
    chunk_idx: int,
    total_chunks: int,
    chunk: bytes,
    mac_key: bytes | None,
    ts: float | None = None,
) -> bytes:
    """Pack a raw binary UDP data chunk frame without base64/JSON overhead."""
    fb = from_node_id.encode("utf-8")
    tb = to_node_id.encode("utf-8")
    mb = mesh_id.encode("utf-8")
    midb = msg_id.encode("utf-8")
    if any(len(x) > 255 or len(x) == 0 for x in (fb, tb, mb, midb)):
        raise ValueError("binary packet identifier length out of [1, 255]")
    if chunk_idx < 0 or total_chunks <= 0 or total_chunks > 65535 or chunk_idx >= total_chunks:
        raise ValueError("binary packet chunk indices out of uint16 range")
    eff_ts = round(time.time() if ts is None else float(ts), 6)
    prefix = (
        _MAGIC
        + struct.pack("!BB", _VERSION, _PKT_DATA_BIN)
        + _BIN_DATA_HDR_STRUCT.pack(len(fb), len(tb), len(mb), len(midb), int(chunk_idx), int(total_chunks), eff_ts, len(chunk))
        + fb
        + tb
        + mb
        + midb
    )
    if mac_key is not None:
        tag = hmac.new(mac_key, prefix + chunk, hashlib.sha256).digest()[:_BIN_MAC_LEN]
    else:
        tag = b"\x00" * _BIN_MAC_LEN
    return prefix + tag + chunk


def _decode_binary_data_packet(data: bytes) -> tuple[int, dict[str, Any]] | None:
    hdr_end = 6 + _BIN_DATA_HDR_STRUCT.size
    if len(data) < hdr_end + _BIN_MAC_LEN:
        return None
    fl, tl, ml, midl, chunk_idx, total_chunks, pkt_ts, chunk_len = _BIN_DATA_HDR_STRUCT.unpack(data[6:hdr_end])
    if fl == 0 or tl == 0 or ml == 0 or midl == 0:
        return None
    ids_end = hdr_end + fl + tl + ml + midl
    if len(data) != ids_end + _BIN_MAC_LEN + chunk_len:
        return None
    if chunk_len > MAX_CHUNK_BYTES * 2:
        return None
    if not math.isfinite(pkt_ts):
        return None
    pos = hdr_end
    try:
        from_nid = data[pos : pos + fl].decode("utf-8")
        pos += fl
        to_nid = data[pos : pos + tl].decode("utf-8")
        pos += tl
        mesh_id = data[pos : pos + ml].decode("utf-8")
        pos += ml
        mid = data[pos : pos + midl].decode("utf-8")
    except UnicodeDecodeError:
        return None
    mac_tag = data[ids_end : ids_end + _BIN_MAC_LEN]
    chunk = data[ids_end + _BIN_MAC_LEN :]
    signed_bytes = data[:ids_end] + chunk
    return _PKT_DATA_BIN, {
        "from_node_id": from_nid,
        "to_node_id": to_nid,
        "mesh_id": mesh_id,
        "msg_id": mid,
        "chunk_idx": int(chunk_idx),
        "total_chunks": int(total_chunks),
        "ts": float(pkt_ts),
        "chunk_bytes": chunk,
        "mac_tag": mac_tag,
        "signed_bytes": signed_bytes,
    }


def _encode_stream_data_packet(
    *,
    from_node_id: str,
    to_node_id: str,
    mesh_id: str,
    stream_id: str,
    offset: int,
    total_len: int,
    flags: int,
    chunk: bytes,
    mac_key: bytes,
    ts: float | None = None,
) -> bytes:
    """Pack an authenticated binary stream data chunk (_PKT_STREAM_DATA)."""
    fb = from_node_id.encode("utf-8")
    tb = to_node_id.encode("utf-8")
    mb = mesh_id.encode("utf-8")
    sidb = stream_id.encode("utf-8")
    if any(len(x) > 255 or len(x) == 0 for x in (fb, tb, mb, sidb)):
        raise ValueError("stream packet identifier length out of [1, 255]")
    if offset < 0 or total_len < 0 or total_len > _MAX_STREAM_BYTES:
        raise ValueError("stream offset/total_len out of bounds")
    if len(chunk) > MAX_CHUNK_BYTES * 2:
        raise ValueError("stream chunk length exceeds max")
    eff_ts = round(time.time() if ts is None else float(ts), 6)
    prefix = (
        _MAGIC
        + struct.pack("!BB", _VERSION, _PKT_STREAM_DATA)
        + _STREAM_DATA_HDR_STRUCT.pack(
            len(fb),
            len(tb),
            len(mb),
            len(sidb),
            int(offset),
            int(total_len),
            int(flags) & 0xFF,
            eff_ts,
            len(chunk),
        )
        + fb
        + tb
        + mb
        + sidb
    )
    tag = hmac.new(mac_key, prefix + chunk, hashlib.sha256).digest()[:_BIN_MAC_LEN]
    return prefix + tag + chunk


def _decode_stream_data_packet(data: bytes) -> tuple[int, dict[str, Any]] | None:
    hdr_end = 6 + _STREAM_DATA_HDR_STRUCT.size
    if len(data) < hdr_end + _BIN_MAC_LEN:
        return None
    fl, tl, ml, sidl, offset, total_len, flags, pkt_ts, chunk_len = _STREAM_DATA_HDR_STRUCT.unpack(data[6:hdr_end])
    if fl == 0 or tl == 0 or ml == 0 or sidl == 0:
        return None
    ids_end = hdr_end + fl + tl + ml + sidl
    if len(data) != ids_end + _BIN_MAC_LEN + chunk_len:
        return None
    if chunk_len > MAX_CHUNK_BYTES * 2 or total_len > _MAX_STREAM_BYTES:
        return None
    if not math.isfinite(pkt_ts):
        return None
    overhead = _STREAM_AEAD_OVERHEAD if (flags & _STREAM_FLAG_AEAD) != 0 else 0
    if total_len == 0:
        if offset != 0 or chunk_len != overhead or (flags & _STREAM_FLAG_FIN) == 0:
            return None
    else:
        if offset >= total_len or offset + (chunk_len - overhead) > total_len:
            return None
        if offset % _STREAM_CHUNK_BYTES != 0:
            return None
        expected_plain = min(_STREAM_CHUNK_BYTES, total_len - offset)
        if chunk_len != expected_plain + overhead:
            return None
    pos = hdr_end
    try:
        from_nid = data[pos : pos + fl].decode("utf-8")
        pos += fl
        to_nid = data[pos : pos + tl].decode("utf-8")
        pos += tl
        mesh_id = data[pos : pos + ml].decode("utf-8")
        pos += ml
        stream_id = data[pos : pos + sidl].decode("utf-8")
    except UnicodeDecodeError:
        return None
    mac_tag = data[ids_end : ids_end + _BIN_MAC_LEN]
    chunk = data[ids_end + _BIN_MAC_LEN :]
    signed_bytes = data[:ids_end] + chunk
    return _PKT_STREAM_DATA, {
        "from_node_id": from_nid,
        "to_node_id": to_nid,
        "mesh_id": mesh_id,
        "stream_id": stream_id,
        "offset": int(offset),
        "total_len": int(total_len),
        "flags": int(flags),
        "ts": float(pkt_ts),
        "chunk_bytes": chunk,
        "mac_tag": mac_tag,
        "signed_bytes": signed_bytes,
    }


def _encode_stream_sack_packet(
    *,
    from_node_id: str,
    to_node_id: str,
    mesh_id: str,
    stream_id: str,
    ack_offset: int,
    sack_bitmap: int,
    rwnd_bytes: int,
    mac_key: bytes,
    flags: int = 0,
    ts: float | None = None,
) -> bytes:
    """Pack an authenticated binary selective ACK packet (_PKT_STREAM_SACK)."""
    fb = from_node_id.encode("utf-8")
    tb = to_node_id.encode("utf-8")
    mb = mesh_id.encode("utf-8")
    sidb = stream_id.encode("utf-8")
    if any(len(x) > 255 or len(x) == 0 for x in (fb, tb, mb, sidb)):
        raise ValueError("stream sack identifier length out of [1, 255]")
    eff_ts = round(time.time() if ts is None else float(ts), 6)
    prefix = (
        _MAGIC
        + struct.pack("!BB", _VERSION, _PKT_STREAM_SACK)
        + _STREAM_SACK_HDR_STRUCT.pack(
            len(fb),
            len(tb),
            len(mb),
            len(sidb),
            max(0, int(ack_offset)),
            int(sack_bitmap) & 0xFFFFFFFFFFFFFFFF,
            max(0, int(rwnd_bytes)),
            eff_ts,
            int(flags) & 0xFFFFFFFF,
        )
        + fb
        + tb
        + mb
        + sidb
    )
    tag = hmac.new(mac_key, prefix, hashlib.sha256).digest()[:_BIN_MAC_LEN]
    return prefix + tag


def _decode_stream_sack_packet(data: bytes) -> tuple[int, dict[str, Any]] | None:
    hdr_end = 6 + _STREAM_SACK_HDR_STRUCT.size
    if len(data) < hdr_end + _BIN_MAC_LEN:
        return None
    fl, tl, ml, sidl, ack_offset, sack_bitmap, rwnd_bytes, pkt_ts, flags = _STREAM_SACK_HDR_STRUCT.unpack(data[6:hdr_end])
    if fl == 0 or tl == 0 or ml == 0 or sidl == 0:
        return None
    ids_end = hdr_end + fl + tl + ml + sidl
    if len(data) != ids_end + _BIN_MAC_LEN:
        return None
    if ack_offset > _MAX_STREAM_BYTES or not math.isfinite(pkt_ts):
        return None
    pos = hdr_end
    try:
        from_nid = data[pos : pos + fl].decode("utf-8")
        pos += fl
        to_nid = data[pos : pos + tl].decode("utf-8")
        pos += tl
        mesh_id = data[pos : pos + ml].decode("utf-8")
        pos += ml
        stream_id = data[pos : pos + sidl].decode("utf-8")
    except UnicodeDecodeError:
        return None
    mac_tag = data[ids_end : ids_end + _BIN_MAC_LEN]
    signed_bytes = data[:ids_end]
    return _PKT_STREAM_SACK, {
        "from_node_id": from_nid,
        "to_node_id": to_nid,
        "mesh_id": mesh_id,
        "stream_id": stream_id,
        "ack_offset": int(ack_offset),
        "sack_bitmap": int(sack_bitmap),
        "rwnd_bytes": int(rwnd_bytes),
        "flags": int(flags),
        "ts": float(pkt_ts),
        "mac_tag": mac_tag,
        "signed_bytes": signed_bytes,
    }


@dataclass
class _DirectPeerRoute:
    node_id: str
    addr: tuple[str, int]
    rtt_ms: float
    last_seen_at: float
    punched_at: float = field(default_factory=time.time)
    consecutive_failures: int = 0
    last_auth_ts: float = 0.0
    rttvar_ms: float = 25.0
    rtt_samples: int = 0
    cwnd: int = _INITIAL_CWND
    ssthresh: int = 32
    ca_accum: float = 0.0

    def update_rtt(self, sample_ms: float) -> None:
        """Update smoothed RTT/RTTVAR using RFC 6298 EWMA gain factors (1/8 and 1/4)."""
        raw_s = float(sample_ms)
        if not math.isfinite(raw_s):
            return
        s = max(0.1, min(10_000.0, raw_s))
        if self.rtt_samples == 0:
            self.rtt_ms = round(s, 2)
            self.rttvar_ms = round(max(5.0, s * 0.5), 2)
            self.rtt_samples = 1
            return
        err = abs(s - self.rtt_ms)
        self.rttvar_ms = round(max(1.0, 0.75 * self.rttvar_ms + 0.25 * err), 2)
        self.rtt_ms = round(0.875 * self.rtt_ms + 0.125 * s, 2)
        self.rtt_samples += 1

    def compute_rto_s(self) -> float:
        """Compute bounded adaptive retransmission timeout in seconds."""
        if self.rtt_samples == 0:
            return 0.25
        rto_ms = self.rtt_ms + max(50.0, 4.0 * self.rttvar_ms)
        return max(_MIN_RTO_S, min(_MAX_RTO_S, rto_ms / 1000.0))


@dataclass
class _ReassemblySlot:
    msg_id: str
    sender_node_id: str
    total_chunks: int
    chunks: dict[int, bytes] = field(default_factory=dict)
    total_bytes: int = 0
    created_at: float = field(default_factory=time.monotonic)


@dataclass
class _StreamRxSlot:
    stream_id: str
    sender_node_id: str
    total_len: int
    ack_offset: int = 0
    first_chunk_sig: bytes = b""
    ooo: dict[int, bytes] = field(default_factory=dict)
    assembled_chunks: list[bytes] = field(default_factory=list)
    pending_spill: list[bytes] = field(default_factory=list)
    spill_path: Path | None = None
    spill_lock: asyncio.Lock | None = None
    evicted: bool = False
    total_buffered: int = 0
    spilled_bytes: int = 0
    fin_seen: bool = False
    created_at: float = field(default_factory=time.monotonic)
    updated_at: float = field(default_factory=time.monotonic)


def _append_spill_chunks(
    spill_path: Path | None,
    chunks: list[bytes],
    *,
    created_ref: list[Path] | None = None,
) -> Path:
    """Create or append ordered chunks to an owner-only spill file on disk."""
    target = spill_path
    if target is None:
        fd, raw_path = tempfile.mkstemp(prefix="op_p2p_stream_", suffix=".bin")
        target = Path(raw_path)
        if created_ref is not None:
            created_ref.append(target)
        if os.name == "posix":
            with contextlib.suppress(OSError):
                os.chmod(target, 0o600)
        with os.fdopen(fd, "wb") as fh:
            for piece in chunks:
                fh.write(piece)
        return target
    flags = os.O_WRONLY | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(target, flags, 0o600)
    with os.fdopen(fd, "ab") as fh:
        for piece in chunks:
            fh.write(piece)
    return target


def _read_and_cleanup_spill(spill_path: Path) -> bytes:
    """Read completed stream bytes from disk and remove the spill file."""
    try:
        return spill_path.read_bytes()
    finally:
        with contextlib.suppress(OSError):
            spill_path.unlink(missing_ok=True)


def _unlink_spill_paths(paths: list[Path]) -> None:
    """Remove expired or aborted spill files safely."""
    for p in paths:
        with contextlib.suppress(OSError):
            p.unlink(missing_ok=True)


class _P2PDatagramProtocol(asyncio.DatagramProtocol):
    def __init__(self, owner: P2PUDPTransport, *, is_ipv6: bool = False) -> None:
        self._owner = owner
        self._is_ipv6 = is_ipv6
        self._transport: asyncio.DatagramTransport | None = None

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self._transport = transport if isinstance(transport, asyncio.DatagramTransport) else None

    def datagram_received(self, data: bytes, addr: tuple[Any, ...]) -> None:
        if len(data) >= 20 and data[:4] != _MAGIC and data[4:8] == _STUN_MAGIC_BYTES:
            self._owner._handle_stun_datagram(data)
            return
        if len(addr) < 2:
            return
        clean_addr = (str(addr[0]), int(addr[1]))
        self._owner._on_datagram(data, clean_addr, is_ipv6=self._is_ipv6, transport=self._transport)

    def error_received(self, exc: Exception) -> None:
        _log.debug("P2P UDP socket error: %s", exc)


def _is_ipv6_host(host: str) -> bool:
    clean = str(host or "").strip().split("%", 1)[0]
    try:
        return ipaddress.ip_address(clean).version == 6
    except ValueError:
        return ":" in clean


class P2PUDPTransport:
    """Serverless P2P encrypted UDP transport supporting IPv6 direct, UDP hole punching & 1-hop peer bounce."""

    def __init__(
        self,
        channel: MeshRelayRpcChannel,
        *,
        keepalive_interval_s: float = 15.0,
        enable_ipv6: bool | None = None,
        dcutr_cooldown_s: float = _DCUTR_COOLDOWN_S,
        auto_dcutr: bool = True,
        gossip_cooldown_s: float = _GOSSIP_INBOUND_COOLDOWN_S,
        multipath_probe_cooldown_s: float = _MULTIPATH_PROBE_COOLDOWN_S,
    ) -> None:
        self.channel = channel
        self.node_id = channel.node_id
        self.mesh_id = channel.mesh_id
        self._keepalive_interval_s = max(5.0, float(keepalive_interval_s))
        if enable_ipv6 is None:
            self._enable_ipv6 = (
                os.environ.get("OPENPROGRAM_P2P_DISABLE_IPV6", "").strip().lower()
                not in {"1", "true", "yes", "on"}
            )
        else:
            self._enable_ipv6 = bool(enable_ipv6)
        self._dcutr_cooldown_s = max(0.0, float(dcutr_cooldown_s))
        self._auto_dcutr = bool(auto_dcutr)
        self._gossip_cooldown_s = max(0.0, float(gossip_cooldown_s))
        self._multipath_probe_cooldown_s = max(0.0, float(multipath_probe_cooldown_s))

        self._lock = threading.Lock()
        self._start_lock: asyncio.Lock | None = None
        self._start_lock_loop: asyncio.AbstractEventLoop | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._transport4: asyncio.DatagramTransport | None = None
        self._transport6: asyncio.DatagramTransport | None = None
        self._port4: int = 0
        self._port6: int = 0
        self._bound_host4: str = ""
        self._bound_host6: str = ""

        self._candidates: dict[str, list[tuple[str, int]]] = {}
        self._direct_peers: dict[str, _DirectPeerRoute] = {}
        self._addr_transports: dict[tuple[str, int], asyncio.DatagramTransport] = {}
        self._ephemeral_transports: set[asyncio.DatagramTransport] = set()
        self._punch_nonces: dict[str, tuple[str, float]] = {}
        self._punch_events: dict[str, set[asyncio.Event]] = {}
        self._ka_nonces: dict[str, tuple[str, float, tuple[str, int], asyncio.Event | None]] = {}
        self._ack_events: dict[tuple[str, str, int], asyncio.Event] = {}
        self._hop_nack_events: dict[tuple[str, str], tuple[str, asyncio.Event]] = {}
        self._peer_neighbors: dict[str, tuple[float, set[str]]] = {}
        self._reassembly: dict[str, _ReassemblySlot] = {}
        self._stun_pending: dict[bytes, tuple[asyncio.AbstractEventLoop, asyncio.Future[tuple[str, int]]]] = {}
        self._pair_pending: dict[str, list[Any]] = {}
        self._dcutr_pending: dict[str, list[Any]] = {}
        self._dcutr_last_attempt: dict[str, float] = {}
        self._dcutr_inbound_last: dict[str, float] = {}
        self._gossip_inbound_last: dict[str, float] = {}
        self._multipath_last_probe: dict[str, float] = {}
        self._tasks: set[asyncio.Task[Any]] = set()
        self._keepalive_task: asyncio.Task[None] | None = None
        self._last_nat_profile: NatProfile | None = None
        self._last_published_nat_sig: tuple[Any, ...] | None = None
        self._on_peer_reachable: Callable[[str, str], None] | None = None

        self._pkts_sent = 0
        self._pkts_received = 0
        self._peer_hop_forwards = 0
        self._dcutr_attempts = 0
        self._dcutr_upgrades = 0
        self._dcutr_throttled = 0
        self._route_migrations = 0
        self._endpoint_changes = 0
        self._stale_routes_evicted = 0
        self._retransmits = 0
        self._multipath_upgrades = 0
        self._gossip_sent = 0
        self._gossip_received = 0
        self._gossip_throttled = 0
        self._gossip_candidates_merged = 0
        self._birthday_last_attempt: dict[str, float] = {}
        self._birthday_cooldown_s = 15.0
        self._birthday_punches_attempted = 0
        self._birthday_punches_succeeded = 0
        self._peer_rwnd: dict[str, int] = {}
        self._peer_bin_capable: set[str] = set()
        self._completed_msg_ids: OrderedDict[tuple[str, str], float] = OrderedDict()
        self._priority_sent: dict[int, int] = {PRIORITY_CONTROL: 0, PRIORITY_INTERACTIVE: 0, PRIORITY_BULK: 0}
        self._backpressure_yields = 0
        self._last_nat_renewal_at = time.monotonic()
        self._nat_renewal_interval_s = 900.0
        self._nat_renewals_attempted = 0
        self._nat_renewals_succeeded = 0
        self._last_iface_fingerprint: tuple[str | None, tuple[str, ...]] | None = None
        self._roam_events = 0
        self._last_roam_at = 0.0
        self._last_roam_monotonic = -1e9
        self._stream_rx: dict[tuple[str, str], _StreamRxSlot] = {}
        self._stream_rx_total_bytes = 0
        self._stream_rx_spilled_bytes = 0
        self._stream_tx: dict[tuple[str, str], dict[str, Any]] = {}
        self._completed_streams: OrderedDict[tuple[str, str], tuple[int, bytes, float]] = OrderedDict()
        self._seen_punch_nonces: OrderedDict[tuple[str, str], float] = OrderedDict()
        self._roam_lock: asyncio.Lock | None = None
        self._roam_lock_loop: asyncio.AbstractEventLoop | None = None
        self._stream_handlers: list[Callable[[str, str, bytes], Any]] = []
        self._streams_sent = 0
        self._streams_received = 0
        self._stream_bytes_sent = 0
        self._stream_bytes_received = 0

    @property
    def local_port(self) -> int:
        with self._lock:
            return self._port4 or self._port6

    @property
    def local_ipv4_port(self) -> int:
        with self._lock:
            return self._port4

    @property
    def local_ipv6_port(self) -> int:
        with self._lock:
            return self._port6

    def _get_start_lock(self, loop: asyncio.AbstractEventLoop) -> asyncio.Lock:
        with self._lock:
            if self._start_lock is None or self._start_lock_loop is not loop:
                self._start_lock = asyncio.Lock()
                self._start_lock_loop = loop
            return self._start_lock

    def _get_roam_lock(self, loop: asyncio.AbstractEventLoop) -> asyncio.Lock:
        with self._lock:
            if self._roam_lock is None or self._roam_lock_loop is not loop:
                self._roam_lock = asyncio.Lock()
                self._roam_lock_loop = loop
            return self._roam_lock

    def has_direct_peer(self, peer_node_id: str) -> bool:
        with self._lock:
            return peer_node_id in self._direct_peers

    def has_peer_hop_path(self, peer_node_id: str) -> bool:
        pid = str(peer_node_id or "").strip()
        if not pid or pid == self.node_id:
            return False
        with self._lock:
            return any(nid != pid for nid in self._direct_peers)

    def can_reach_peer(self, peer_node_id: str) -> str | None:
        """Return ``'p2p_udp'`` for direct hole-punched/IPv6 peer, ``'peer_hop'`` if relay peer exists, else None."""
        pid = str(peer_node_id or "").strip()
        if not pid or pid == self.node_id:
            return None
        with self._lock:
            if pid in self._direct_peers:
                return "p2p_udp"
            if any(nid != pid for nid in self._direct_peers):
                return "peer_hop"
        return None

    async def start(self, *, host: str = "0.0.0.0", port: int = 0) -> int:
        """Bind UDP socket(s) and start NAT pinhole keepalive loop; returns bound port."""
        loop = asyncio.get_running_loop()
        async with self._get_start_lock(loop):
            with self._lock:
                prev_loop = self._loop
                already = self._port4 or self._port6
                active_t4 = self._transport4 is not None and not self._transport4.is_closing()
                active_t6 = self._transport6 is not None and not self._transport6.is_closing()
                if already > 0 and prev_loop is loop and not loop.is_closed() and (active_t4 or active_t6):
                    return already
                stale_t4 = self._transport4
                stale_t6 = self._transport6
                stale_ka = self._keepalive_task
                self._transport4 = None
                self._transport6 = None
                self._port4 = 0
                self._port6 = 0
                self._bound_host4 = ""
                self._bound_host6 = ""
                self._keepalive_task = None
                self._direct_peers.clear()
                self._loop = loop

            def _close_stale() -> None:
                if stale_ka is not None and not stale_ka.done():
                    stale_ka.cancel()
                if stale_t4 is not None:
                    with contextlib.suppress(Exception):
                        stale_t4.close()
                if stale_t6 is not None:
                    with contextlib.suppress(Exception):
                        stale_t6.close()

            if prev_loop is not None and prev_loop is not loop and prev_loop.is_running() and not prev_loop.is_closed():
                with contextlib.suppress(RuntimeError):
                    prev_loop.call_soon_threadsafe(_close_stale)
            else:
                _close_stale()

            async def _bind_v6(bind_host: str, bind_port: int):
                sock = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
                try:
                    if hasattr(socket, "IPV6_V6ONLY"):
                        with contextlib.suppress(OSError):
                            sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
                    sock.bind((bind_host, int(bind_port)))
                    sock.setblocking(False)
                    t6, _ = await loop.create_datagram_endpoint(
                        lambda: _P2PDatagramProtocol(self, is_ipv6=True),
                        sock=sock,
                    )
                    return t6
                except BaseException:
                    with contextlib.suppress(OSError):
                        sock.close()
                    raise

            if _is_ipv6_host(host):
                t6 = await _bind_v6(host, int(port))
                sn6 = t6.get_extra_info("sockname")
                h6, p6 = str(sn6[0]).split("%", 1)[0], int(sn6[1])
                with self._lock:
                    self._transport6 = t6
                    self._port6 = p6
                    self._bound_host6 = h6
            else:
                t4, _ = await loop.create_datagram_endpoint(
                    lambda: _P2PDatagramProtocol(self, is_ipv6=False),
                    local_addr=(host, int(port)),
                    family=socket.AF_INET,
                )
                sn4 = t4.get_extra_info("sockname")
                h4, p4 = str(sn4[0]).split("%", 1)[0], int(sn4[1])
                with self._lock:
                    self._transport4 = t4
                    self._port4 = p4
                    self._bound_host4 = h4
                if self._enable_ipv6:
                    v6_host = "::1" if _is_loopback_ip(host) else "::"
                    t6 = None
                    try:
                        t6 = await _bind_v6(v6_host, p4)
                    except OSError:
                        if p4 > 0:
                            with contextlib.suppress(OSError):
                                t6 = await _bind_v6(v6_host, 0)
                    if t6 is not None:
                        sn6 = t6.get_extra_info("sockname")
                        h6, p6 = str(sn6[0]).split("%", 1)[0], int(sn6[1])
                        with self._lock:
                            self._transport6 = t6
                            self._port6 = p6
                            self._bound_host6 = h6
                    else:
                        _log.debug("IPv6 P2P UDP bind skipped on this host")

            with self._lock:
                if self._keepalive_task is None or self._keepalive_task.done():
                    self._keepalive_task = loop.create_task(self._keepalive_loop())
                return self._port4 or self._port6

    async def stop(self) -> None:
        """Cancel background tasks and close bound UDP sockets."""
        cur_loop = asyncio.get_running_loop()
        with self._lock:
            owner_loop = self._loop
            self._loop = None
            ka = self._keepalive_task
            self._keepalive_task = None
            tasks = list(self._tasks)
            self._tasks.clear()
            t4 = self._transport4
            t6 = self._transport6
            self._transport4 = None
            self._transport6 = None
            self._port4 = 0
            self._port6 = 0
            self._bound_host4 = ""
            self._bound_host6 = ""
            self._direct_peers.clear()
            self._addr_transports.clear()
            eph_transports = list(self._ephemeral_transports)
            self._ephemeral_transports.clear()
            self._reassembly.clear()
            self._completed_msg_ids.clear()
            spill_paths: list[Path] = []
            for slot in self._stream_rx.values():
                slot.evicted = True
                if slot.spill_path is not None:
                    spill_paths.append(slot.spill_path)
                    slot.spill_path = None
            self._stream_rx.clear()
            self._stream_rx_total_bytes = 0
            self._stream_rx_spilled_bytes = 0
            for tx_rec in self._stream_tx.values():
                tx_ev = tx_rec.get("event")
                if tx_ev is not None:
                    tx_ev.set()
            self._stream_tx.clear()
            self._completed_streams.clear()
            self._seen_punch_nonces.clear()
            self._last_iface_fingerprint = None
            self._punch_nonces.clear()
            self._punch_events.clear()
            self._ka_nonces.clear()
            self._ack_events.clear()
            self._hop_nack_events.clear()
            self._peer_neighbors.clear()
            self._peer_rwnd.clear()
            self._pair_pending.clear()
            self._dcutr_pending.clear()
            self._dcutr_last_attempt.clear()
            self._dcutr_inbound_last.clear()
            self._gossip_inbound_last.clear()
            self._multipath_last_probe.clear()
            stun_pending = list(self._stun_pending.values())
            self._stun_pending.clear()
        same_loop = owner_loop is None or owner_loop is cur_loop
        if same_loop:
            try:
                for _lp, fut in stun_pending:
                    if not fut.done():
                        fut.cancel()
                if ka is not None and not ka.done():
                    ka.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await ka
                for t in tasks:
                    if not t.done():
                        t.cancel()
                        with contextlib.suppress(asyncio.CancelledError):
                            await t
            finally:
                if t4 is not None:
                    with contextlib.suppress(Exception):
                        t4.close()
                if t6 is not None:
                    with contextlib.suppress(Exception):
                        t6.close()
                for et in eph_transports:
                    with contextlib.suppress(Exception):
                        et.close()
            if spill_paths:
                await asyncio.to_thread(_unlink_spill_paths, spill_paths)
            return

        def _cleanup_on_owner() -> None:
            for _lp, fut in stun_pending:
                if not fut.done():
                    fut.cancel()
            if ka is not None and not ka.done():
                ka.cancel()
            for t in tasks:
                if not t.done():
                    t.cancel()
            if t4 is not None:
                t4.close()
            if t6 is not None:
                t6.close()
            for et in eph_transports:
                with contextlib.suppress(Exception):
                    et.close()
            if spill_paths:
                _unlink_spill_paths(spill_paths)

        if owner_loop.is_running():
            with contextlib.suppress(RuntimeError):
                owner_loop.call_soon_threadsafe(_cleanup_on_owner)
                return
        _cleanup_on_owner()

    def register_peer_candidates(
        self,
        peer_node_id: str,
        endpoints: list[tuple[str, int]],
        *,
        merge: bool = False,
    ) -> None:
        pid = str(peer_node_id or "").strip()
        if not pid or pid == self.node_id:
            return
        cleaned: list[tuple[str, int]] = []
        seen: set[tuple[str, int]] = set()
        for host, port in endpoints:
            h = str(host or "").strip().split("%", 1)[0]
            p = int(port)
            if not h or p <= 0 or p > 65535 or (h, p) in seen:
                continue
            seen.add((h, p))
            cleaned.append((h, p))
            if len(cleaned) >= _MAX_CANDIDATES_PER_PEER:
                break
        with self._lock:
            if pid not in self._candidates and len(self._candidates) >= _MAX_CANDIDATE_PEERS:
                oldest_pid = next(iter(self._candidates))
                self._candidates.pop(oldest_pid, None)
            if merge:
                merged = list(cleaned)
                for item in self._candidates.get(pid, ()):
                    if item not in seen:
                        seen.add(item)
                        merged.append(item)
                        if len(merged) >= _MAX_CANDIDATES_PER_PEER:
                            break
                self._candidates[pid] = merged
            else:
                self._candidates[pid] = cleaned

    def evict_peer(self, peer_node_id: str) -> None:
        """Remove all P2P routes and pending reassembly state for a revoked peer."""
        pid = str(peer_node_id or "").strip()
        if not pid:
            return
        stale_eph: asyncio.DatagramTransport | None = None
        with self._lock:
            self._candidates.pop(pid, None)
            route = self._direct_peers.pop(pid, None)
            if route is not None:
                cand_tx = self._addr_transports.pop(route.addr, None)
                if (
                    cand_tx is not None
                    and cand_tx in self._ephemeral_transports
                    and cand_tx not in self._addr_transports.values()
                ):
                    self._ephemeral_transports.discard(cand_tx)
                    stale_eph = cand_tx
            self._dcutr_last_attempt.pop(pid, None)
            self._dcutr_inbound_last.pop(pid, None)
            self._gossip_inbound_last.pop(pid, None)
            self._multipath_last_probe.pop(pid, None)
            self._peer_rwnd.pop(pid, None)
            self._peer_bin_capable.discard(pid)
            for kan in [k for k, rec in self._ka_nonces.items() if rec[0] == pid]:
                self._ka_nonces.pop(kan, None)
            for cid in [k for k, slot in self._dcutr_pending.items() if slot[0] == pid]:
                self._dcutr_pending.pop(cid, None)
            for mid in [k for k, slot in self._reassembly.items() if slot.sender_node_id == pid]:
                self._reassembly.pop(mid, None)
            for ck in [k for k in self._completed_msg_ids if k[0] == pid]:
                self._completed_msg_ids.pop(ck, None)
            spill_paths: list[Path] = []
            for sk in [k for k in self._stream_rx if k[0] == pid]:
                evicted = self._stream_rx.pop(sk)
                evicted.evicted = True
                if evicted.spill_path is not None:
                    spill_paths.append(evicted.spill_path)
                    evicted.spill_path = None
                self._stream_rx_total_bytes = max(0, self._stream_rx_total_bytes - evicted.total_buffered)
                self._stream_rx_spilled_bytes = max(0, self._stream_rx_spilled_bytes - evicted.spilled_bytes)
            for sk in [k for k in self._stream_tx if k[0] == pid]:
                tx_rec = self._stream_tx.pop(sk)
                tx_ev = tx_rec.get("event")
                if tx_ev is not None:
                    tx_ev.set()
            for sk in [k for k in self._completed_streams if k[0] == pid]:
                self._completed_streams.pop(sk, None)
            for pn in [k for k in self._seen_punch_nonces if k[0] == pid]:
                self._seen_punch_nonces.pop(pn, None)
        if stale_eph is not None:
            with contextlib.suppress(Exception):
                stale_eph.close()
        if spill_paths:
            try:
                running_loop = asyncio.get_running_loop()
            except RuntimeError:
                _unlink_spill_paths(spill_paths)
            else:
                running_loop.run_in_executor(None, _unlink_spill_paths, spill_paths)

    def local_candidates(self) -> list[tuple[str, int]]:
        """Return sanitized local/external IP:port candidates for hole-punch & DCUtR coordination."""
        raw: list[tuple[str, int]] = []
        with self._lock:
            prof = self._last_nat_profile
            p4, p6 = self._port4, self._port6
            h4, h6 = self._bound_host4, self._bound_host6
        if prof is not None:
            for item in prof.endpoint_candidates():
                if isinstance(item, dict) and item.get("ip") and item.get("port"):
                    raw.append((str(item["ip"]), int(item["port"])))
        if p6 > 0 and h6 and h6 not in ("::", ""):
            raw.append((h6, p6))
        if p4 > 0 and h4 and h4 not in ("0.0.0.0", ""):
            raw.append((h4, p4))
        return _sanitize_candidates(raw)

    def set_on_peer_reachable(self, cb: Callable[[str, str], None] | None) -> None:
        with self._lock:
            self._on_peer_reachable = cb

    def _notify_peer_reachable(
        self,
        peer_node_id: str,
        reason: str,
        *,
        prev_seen_at: float | None,
        prev_failures: int,
        now_w: float | None = None,
    ) -> None:
        ts_now = time.time() if now_w is None else now_w
        if prev_seen_at is not None and (ts_now - prev_seen_at) <= 15.0 and prev_failures <= 0:
            return
        with self._lock:
            cb = self._on_peer_reachable
        if cb is not None:
            with contextlib.suppress(Exception):
                cb(peer_node_id, reason)

    def _record_authenticated_peer_addr(
        self,
        sender: str,
        addr: tuple[str, int],
        *,
        pkt_ts: float = 0.0,
    ) -> None:
        """Migrate direct IP:port route only after AEAD/HMAC identity verification and replay check."""
        now = time.time()
        raw_ts = float(pkt_ts)
        ts_val = raw_ts if math.isfinite(raw_ts) and raw_ts > 0.0 else now
        prev_seen_at: float | None = None
        prev_failures = 0
        with self._lock:
            cur = self._direct_peers.get(sender)
            if cur is None:
                self._direct_peers[sender] = _DirectPeerRoute(
                    node_id=sender,
                    addr=addr,
                    rtt_ms=1.0,
                    last_seen_at=now,
                    consecutive_failures=0,
                    last_auth_ts=ts_val,
                )
            else:
                prev_seen_at = cur.last_seen_at
                prev_failures = cur.consecutive_failures
                if cur.addr != addr:
                    if ts_val <= cur.last_auth_ts:
                        return
                    self._route_migrations += 1
                    cur.addr = addr
                if ts_val > cur.last_auth_ts:
                    cur.last_auth_ts = ts_val
                cur.last_seen_at = now
                cur.consecutive_failures = 0
        self._notify_peer_reachable(
            sender,
            "authenticated_packet",
            prev_seen_at=prev_seen_at,
            prev_failures=prev_failures,
            now_w=now,
        )

    def _raw_send(self, payload: bytes, addr: tuple[str, int]) -> bool:
        with self._lock:
            t = self._addr_transports.get(addr)
            if t is None or t.is_closing():
                t = self._transport6 if _is_ipv6_host(addr[0]) else self._transport4
        if t is None:
            return False
        try:
            t.sendto(payload, addr)
            with self._lock:
                self._pkts_sent += 1
            return True
        except OSError:
            return False

    def _handle_stun_datagram(self, data: bytes) -> None:
        if len(data) < 20:
            return
        tx_id = bytes(data[8:20])
        parsed = parse_stun_binding_response(data, tx_id)
        if parsed is None:
            return
        with self._lock:
            pending = self._stun_pending.pop(tx_id, None)
        if pending is None:
            return
        lp, fut = pending
        if fut.done():
            return
        try:
            cur = asyncio.get_running_loop()
        except RuntimeError:
            cur = None
        if cur is lp:
            fut.set_result(parsed)
        elif lp.is_running():
            lp.call_soon_threadsafe(lambda: fut.set_result(parsed) if not fut.done() else None)

    def _peer_mac_key(self, peer_node_id: str) -> bytes | None:
        crypto = getattr(self.channel, "crypto", None)
        if crypto is None or not hasattr(crypto, "derive_peer_mac_key"):
            return None
        return crypto.derive_peer_mac_key(peer_node_id)

    def _peer_known_crypto(self, peer_node_id: str) -> bool:
        crypto = getattr(self.channel, "crypto", None)
        if crypto is None or not hasattr(crypto, "has_peer"):
            return False
        return bool(crypto.has_peer(peer_node_id))

    def _sign_packet_body(self, peer_node_id: str, pkt_type: int, body: dict[str, Any]) -> dict[str, Any]:
        signed = dict(body)
        signed.setdefault("ts", round(time.time(), 6))
        mac_key = self._peer_mac_key(peer_node_id)
        if mac_key is not None:
            canonical = _canonical_packet_bytes(pkt_type, signed)
            signed["mac"] = hmac.new(mac_key, canonical, hashlib.sha256).hexdigest()[:32]
        return signed

    def _local_key_fields(self) -> dict[str, Any]:
        crypto = self.channel.crypto
        out: dict[str, Any] = {"pubkey_b64": crypto.public_key_b64, "cap_bin": 1}
        if hasattr(crypto, "sign_key_announcement"):
            out["key_epoch"] = getattr(crypto, "key_epoch", 1)
            out["static_pubkey_b64"] = getattr(crypto, "static_public_key_b64", "")
            out["key_announcement"] = crypto.sign_key_announcement()
        return out

    def _note_peer_bin_cap(self, sender: str, body: dict[str, Any]) -> None:
        if body.get("cap_bin") == 1 and sender:
            with self._lock:
                self._peer_bin_capable.add(sender)

    def _try_rotate_from_announcement(self, sender: str, body: dict[str, Any]) -> bool:
        ann = body.get("key_announcement")
        if not isinstance(ann, dict):
            return False
        cur_epoch = self.channel.crypto.get_peer_epoch(sender) if hasattr(self.channel.crypto, "get_peer_epoch") else 0
        raw_epoch = ann.get("key_epoch")
        ann_epoch = raw_epoch if isinstance(raw_epoch, int) and not isinstance(raw_epoch, bool) else 0
        has_key = self._peer_known_crypto(sender)
        if has_key and ann_epoch <= cur_epoch:
            return False
        try:
            pub_val = str(ann.get("pubkey_b64") or body.get("pubkey_b64") or "").strip()
            self.channel.register_peer_key(
                sender,
                pub_val,
                key_announcement=ann,
                allow_rotate=True,
            )
            return True
        except Exception:
            return False

    def _verify_packet_body(
        self,
        sender_node_id: str,
        pkt_type: int,
        body: dict[str, Any],
        *,
        check_ts: bool = False,
    ) -> bool:
        if check_ts:
            raw_ts = body.get("ts")
            if isinstance(raw_ts, bool) or not isinstance(raw_ts, (int, float)):
                return False
            f_ts = float(raw_ts)
            if not math.isfinite(f_ts) or abs(time.time() - f_ts) > _PUNCH_TS_MAX_SKEW_S:
                return False
        mac_key = self._peer_mac_key(sender_node_id)
        if mac_key is not None or self._peer_known_crypto(sender_node_id):
            if mac_key is None:
                return False
            got_mac = str(body.get("mac") or "").strip()
            if not got_mac:
                return False
            expected = hmac.new(mac_key, _canonical_packet_bytes(pkt_type, body), hashlib.sha256).hexdigest()[:32]
            if not hmac.compare_digest(got_mac, expected):
                return False
        return True

    def _on_datagram(
        self,
        data: bytes,
        addr: tuple[str, int],
        *,
        is_ipv6: bool,
        transport: asyncio.DatagramTransport | None = None,
    ) -> None:
        del is_ipv6
        parsed = _decode_packet(data)
        if parsed is None:
            return
        with self._lock:
            self._pkts_received += 1
            loop = self._loop
            if len(self._tasks) >= _MAX_INFLIGHT_TASKS:
                return
        if loop is None or loop.is_closed():
            return
        pkt_type, body = parsed
        task = loop.create_task(self._handle_packet(pkt_type, body, addr, transport=transport))
        with self._lock:
            self._tasks.add(task)
        task.add_done_callback(lambda t: self._tasks.discard(t))

    async def _is_authorized_peer(self, peer_node_id: str) -> bool:
        pid = str(peer_node_id or "").strip()
        if not pid or pid == self.node_id:
            return False
        st = self.channel.store()
        if await asyncio.to_thread(st.is_revoked, pid):
            self.evict_peer(pid)
            return False
        peer = await asyncio.to_thread(st.get_peer, pid)
        if peer is None or peer.status == "revoked":
            return False
        return True

    def _send_keepalive_ping(
        self,
        peer_node_id: str,
        addr: tuple[str, int],
        *,
        event: asyncio.Event | None = None,
        probe: bool = False,
    ) -> str | None:
        """Send an authenticated keepalive ping carrying ``ka_nonce`` for live RTT measurement."""
        ka_nonce = secrets.token_hex(8)
        now_m = time.monotonic()
        with self._lock:
            for stale_k in [
                k for k, rec in self._ka_nonces.items() if (now_m - rec[1]) > 15.0
            ]:
                self._ka_nonces.pop(stale_k, None)
            if len(self._ka_nonces) >= _MAX_KA_NONCES:
                oldest = next(iter(self._ka_nonces))
                self._ka_nonces.pop(oldest, None)
            self._ka_nonces[ka_nonce] = (peer_node_id, now_m, addr, event)
        ka_body: dict[str, Any] = {
            "from_node_id": self.node_id,
            "mesh_id": self.mesh_id,
            "ka_nonce": ka_nonce,
            "cap_bin": 1,
        }
        if probe:
            ka_body["probe"] = True
        pkt = _encode_packet(
            _PKT_KEEPALIVE,
            self._sign_packet_body(peer_node_id, _PKT_KEEPALIVE, ka_body),
        )
        if not self._raw_send(pkt, addr):
            with self._lock:
                self._ka_nonces.pop(ka_nonce, None)
            return None
        return ka_nonce

    async def _handle_packet(
        self,
        pkt_type: int,
        body: dict[str, Any],
        addr: tuple[str, int],
        *,
        transport: asyncio.DatagramTransport | None = None,
    ) -> None:
        if pkt_type == _PKT_KEEPALIVE:
            sender = str(body.get("from_node_id") or "").strip()
            if (
                str(body.get("mesh_id") or "") == self.mesh_id
                and self._peer_known_crypto(sender)
                and self._verify_packet_body(sender, _PKT_KEEPALIVE, body, check_ts=True)
                and await self._is_authorized_peer(sender)
            ):
                self._note_peer_bin_cap(sender, body)
                if not bool(body.get("probe")):
                    self._record_authenticated_peer_addr(sender, addr, pkt_ts=float(body.get("ts") or 0.0))
                ka_nonce = str(body.get("ka_nonce") or "").strip()
                if ka_nonce and len(ka_nonce) <= 64:
                    pong = _encode_packet(
                        _PKT_KEEPALIVE_ACK,
                        self._sign_packet_body(
                            sender,
                            _PKT_KEEPALIVE_ACK,
                            {
                                "from_node_id": self.node_id,
                                "to_node_id": sender,
                                "mesh_id": self.mesh_id,
                                "ka_nonce": ka_nonce,
                                "cap_bin": 1,
                            },
                        ),
                    )
                    self._raw_send(pong, addr)
            return

        if pkt_type == _PKT_KEEPALIVE_ACK:
            sender = str(body.get("from_node_id") or "").strip()
            target = str(body.get("to_node_id") or "").strip()
            mesh_id = str(body.get("mesh_id") or "").strip()
            ka_nonce = str(body.get("ka_nonce") or "").strip()
            if (
                target != self.node_id
                or mesh_id != self.mesh_id
                or not ka_nonce
                or not self._peer_known_crypto(sender)
                or not self._verify_packet_body(sender, _PKT_KEEPALIVE_ACK, body, check_ts=True)
                or not await self._is_authorized_peer(sender)
            ):
                return
            self._note_peer_bin_cap(sender, body)
            with self._lock:
                rec = self._ka_nonces.get(ka_nonce)
                if rec is None or rec[0] != sender:
                    return
                self._ka_nonces.pop(ka_nonce, None)
            sample_ms = max(0.1, round((time.monotonic() - rec[1]) * 1000.0, 2))
            raw_pkt_ts = float(body.get("ts") or 0.0)
            pkt_ts = raw_pkt_ts if math.isfinite(raw_pkt_ts) and raw_pkt_ts > 0.0 else time.time()
            now_w = time.time()
            prev_seen_at: float | None = None
            prev_failures = 0
            updated_route = False
            with self._lock:
                cur = self._direct_peers.get(sender)
                if cur is None:
                    self._direct_peers[sender] = _DirectPeerRoute(
                        node_id=sender,
                        addr=addr,
                        rtt_ms=sample_ms,
                        rttvar_ms=round(max(5.0, sample_ms * 0.5), 2),
                        rtt_samples=1,
                        last_seen_at=now_w,
                        last_auth_ts=pkt_ts,
                    )
                    updated_route = True
                elif cur.addr == addr:
                    prev_seen_at = cur.last_seen_at
                    prev_failures = cur.consecutive_failures
                    cur.update_rtt(sample_ms)
                    cur.last_seen_at = now_w
                    cur.consecutive_failures = 0
                    if pkt_ts > cur.last_auth_ts:
                        cur.last_auth_ts = pkt_ts
                    updated_route = True
                elif (
                    pkt_ts > cur.last_auth_ts
                    and sample_ms < (cur.rtt_ms * _MULTIPATH_IMPROVEMENT_RATIO)
                    and (cur.rtt_ms - sample_ms) >= _MULTIPATH_MIN_GAIN_MS
                ):
                    prev_seen_at = cur.last_seen_at
                    prev_failures = cur.consecutive_failures
                    cur.addr = addr
                    cur.rtt_ms = sample_ms
                    cur.rttvar_ms = round(max(5.0, sample_ms * 0.5), 2)
                    cur.rtt_samples = 1
                    cur.last_seen_at = now_w
                    cur.last_auth_ts = pkt_ts
                    cur.consecutive_failures = 0
                    self._route_migrations += 1
                    self._multipath_upgrades += 1
                    updated_route = True
            if updated_route:
                self._notify_peer_reachable(
                    sender,
                    "keepalive_ack",
                    prev_seen_at=prev_seen_at,
                    prev_failures=prev_failures,
                    now_w=now_w,
                )
            if rec[3] is not None:
                rec[3].set()
            return

        if pkt_type == _PKT_HOP_NACK:
            sender = str(body.get("from_node_id") or "").strip()
            target = str(body.get("to_node_id") or "").strip()
            mesh_id = str(body.get("mesh_id") or "").strip()
            msg_id = str(body.get("msg_id") or "").strip()
            nack_target = str(body.get("target") or "").strip()
            if (
                target != self.node_id
                or mesh_id != self.mesh_id
                or not msg_id
                or not await self._is_authorized_peer(sender)
                or not self._peer_known_crypto(sender)
            ):
                return
            if not self._verify_packet_body(sender, _PKT_HOP_NACK, body, check_ts=True):
                return
            with self._lock:
                rec_nack = self._hop_nack_events.get((sender, msg_id))
            if rec_nack is not None:
                exp_target, nack_ev = rec_nack
                if not exp_target or exp_target == nack_target:
                    nack_ev.set()
            return

        if pkt_type == _PKT_PUNCH:
            sender = str(body.get("from_node_id") or "").strip()
            target = str(body.get("to_node_id") or "").strip()
            mesh_id = str(body.get("mesh_id") or "").strip()
            nonce = str(body.get("nonce") or "").strip()
            pub = str(body.get("pubkey_b64") or "").strip()
            if (
                target != self.node_id
                or mesh_id != self.mesh_id
                or not nonce
                or not await self._is_authorized_peer(sender)
            ):
                return
            has_key = self._peer_known_crypto(sender)
            if has_key:
                if not self._verify_packet_body(sender, _PKT_PUNCH, body, check_ts=True):
                    if not self._try_rotate_from_announcement(sender, body):
                        return
                    if not self._verify_packet_body(sender, _PKT_PUNCH, body, check_ts=True):
                        return
            else:
                # First contact: the sender has no key of ours to MAC with, so the
                # packet is checked (timestamp) before its key is taken, not after.
                if not self._verify_packet_body(sender, _PKT_PUNCH, body, check_ts=True):
                    return
                if isinstance(body.get("key_announcement"), dict):
                    if not self._try_rotate_from_announcement(sender, body):
                        return
                else:
                    if not pub:
                        return
                    with self._lock:
                        if sender in self._direct_peers:
                            return
                    try:
                        self.channel.register_peer_key(sender, pub)
                    except Exception:
                        return
            self._note_peer_bin_cap(sender, body)
            now_m = time.monotonic()
            pkt_ts = float(body.get("ts") or 0.0)
            p_nonce_key = (sender, nonce)
            with self._lock:
                for pnk in [k for k, t_seen in self._seen_punch_nonces.items() if (now_m - t_seen) > (_PUNCH_TS_MAX_SKEW_S * 2)]:
                    self._seen_punch_nonces.pop(pnk, None)
                if p_nonce_key in self._seen_punch_nonces:
                    return
                self._seen_punch_nonces[p_nonce_key] = now_m
                self._seen_punch_nonces.move_to_end(p_nonce_key)
                while len(self._seen_punch_nonces) > 512:
                    self._seen_punch_nonces.popitem(last=False)
                existing = self._direct_peers.get(sender)
            if existing is None or existing.addr == addr or pkt_ts > existing.last_auth_ts:
                self._record_authenticated_peer_addr(sender, addr, pkt_ts=pkt_ts)
            with self._lock:
                if (
                    transport is not None
                    and transport is not self._transport4
                    and transport is not self._transport6
                    and not transport.is_closing()
                ):
                    self._addr_transports[addr] = transport
                punch_evs = list(self._punch_events.get(sender) or ())
            for pev in punch_evs:
                pev.set()
            ack = _encode_packet(
                _PKT_PUNCH_ACK,
                self._sign_packet_body(
                    sender,
                    _PKT_PUNCH_ACK,
                    {
                        "from_node_id": self.node_id,
                        "to_node_id": sender,
                        "mesh_id": self.mesh_id,
                        **self._local_key_fields(),
                        "nonce": nonce,
                    },
                ),
            )
            self._raw_send(ack, addr)
            return

        if pkt_type == _PKT_PUNCH_ACK:
            sender = str(body.get("from_node_id") or "").strip()
            target = str(body.get("to_node_id") or "").strip()
            mesh_id = str(body.get("mesh_id") or "").strip()
            nonce = str(body.get("nonce") or "").strip()
            pub = str(body.get("pubkey_b64") or "").strip()
            if (
                target != self.node_id
                or mesh_id != self.mesh_id
                or not nonce
                or not await self._is_authorized_peer(sender)
            ):
                return
            with self._lock:
                rec_n = self._punch_nonces.get(nonce)
            if rec_n is None or rec_n[0] != sender:
                return
            if not self._peer_known_crypto(sender):
                if isinstance(body.get("key_announcement"), dict):
                    if not self._try_rotate_from_announcement(sender, body):
                        return
                elif pub:
                    try:
                        self.channel.register_peer_key(sender, pub)
                    except Exception:
                        return
            if not self._verify_packet_body(sender, _PKT_PUNCH_ACK, body, check_ts=True):
                if not self._try_rotate_from_announcement(sender, body):
                    return
                if not self._verify_packet_body(sender, _PKT_PUNCH_ACK, body, check_ts=True):
                    return
            self._note_peer_bin_cap(sender, body)
            now_m = time.monotonic()
            now_w = time.time()
            pkt_ts = float(body.get("ts") or 0.0)
            with self._lock:
                existing = self._direct_peers.get(sender)
                prev_seen_at = existing.last_seen_at if existing is not None else None
                prev_failures = existing.consecutive_failures if existing is not None else 0
                rec_popped = self._punch_nonces.pop(nonce, None)
                rtt_ms = (
                    max(0.1, round((now_m - rec_popped[1]) * 1000.0, 2))
                    if rec_popped is not None and rec_popped[0] == sender
                    else 1.0
                )
                self._direct_peers[sender] = _DirectPeerRoute(
                    node_id=sender,
                    addr=addr,
                    rtt_ms=rtt_ms,
                    rttvar_ms=round(max(5.0, rtt_ms * 0.5), 2),
                    rtt_samples=1,
                    last_seen_at=now_w,
                    last_auth_ts=max(existing.last_auth_ts if existing is not None else 0.0, pkt_ts),
                )
                if (
                    transport is not None
                    and transport is not self._transport4
                    and transport is not self._transport6
                    and not transport.is_closing()
                ):
                    self._addr_transports[addr] = transport
                punch_evs = list(self._punch_events.get(sender) or ())
            self._notify_peer_reachable(
                sender,
                "punch_ack",
                prev_seen_at=prev_seen_at,
                prev_failures=prev_failures,
                now_w=now_w,
            )
            for pev in punch_evs:
                pev.set()
            return

        if pkt_type == _PKT_ACK:
            sender = str(body.get("from_node_id") or "").strip()
            mid = str(body.get("msg_id") or "").strip()
            chunk_idx = body.get("chunk_idx")
            if (
                not mid
                or not isinstance(chunk_idx, int)
                or not await self._is_authorized_peer(sender)
                or not self._peer_known_crypto(sender)
                or not self._verify_packet_body(sender, _PKT_ACK, body)
            ):
                return
            raw_rwnd = body.get("rwnd")
            with self._lock:
                if isinstance(raw_rwnd, int) and not isinstance(raw_rwnd, bool) and raw_rwnd > 0:
                    self._peer_rwnd[sender] = max(1, min(_MAX_PENDING_REASSEMBLY, raw_rwnd))
                ev = self._ack_events.get((sender, mid, int(chunk_idx)))
            if ev is not None:
                ev.set()
            return

        if pkt_type == _PKT_DATA:
            await self._handle_data_chunk(body, addr)
            return

        if pkt_type == _PKT_DATA_BIN:
            await self._handle_binary_data_chunk(body, addr)
            return

        if pkt_type == _PKT_STREAM_DATA:
            await self._handle_stream_data_chunk(body, addr)
            return

        if pkt_type == _PKT_STREAM_SACK:
            await self._handle_stream_sack(body, addr)
            return

        if pkt_type == _PKT_PAIR_HELLO:
            await self._handle_pair_hello(body, addr)
            return

        if pkt_type == _PKT_PAIR_WELCOME:
            self._handle_pair_welcome(body, addr)

    async def _handle_pair_hello(self, body: dict[str, Any], addr: tuple[str, int]) -> None:
        from openprogram.operations.mesh.coordinator import MeshCoordinatorError, validate_mesh_route
        from openprogram.state.mesh_state import DEFAULT_PEER_PERMISSIONS, MESH_TOKEN_PREFIX

        sender = str(body.get("from_node_id") or "").strip()
        target = str(body.get("to_node_id") or "").strip()
        mesh_id = str(body.get("mesh_id") or "").strip()
        nonce = str(body.get("nonce") or "").strip()
        pub = str(body.get("pubkey_b64") or "").strip()
        enc = body.get("enc")
        if (
            not sender
            or sender == self.node_id
            or target != self.node_id
            or mesh_id != self.mesh_id
            or not nonce
            or not pub
            or not isinstance(enc, dict)
        ):
            return
        st = self.channel.store()
        if await asyncio.to_thread(st.is_revoked, sender):
            return
        existing = await asyncio.to_thread(st.get_peer, sender)
        if existing is not None and existing.status == "revoked":
            return

        try:
            plaintext = self.channel.crypto.decrypt_pairing_packet(
                sender,
                pub,
                enc,
                expected_kind="pair.hello",
            )
            inner = _json_loads_strict(plaintext)
        except Exception:
            _log.debug("P2P PAIR_HELLO decrypt failed from %s", sender, exc_info=True)
            return
        if not isinstance(inner, dict):
            return
        if str(inner.get("node_id") or "").strip() != sender or str(inner.get("nonce") or "").strip() != nonce:
            return
        raw_ts = inner.get("ts")
        if isinstance(raw_ts, bool) or not isinstance(raw_ts, (int, float)):
            return
        f_ts = float(raw_ts)
        if not math.isfinite(f_ts) or abs(time.time() - f_ts) > _PUNCH_TS_MAX_SKEW_S:
            return
        pairing_token = str(inner.get("pairing_token") or "").strip()
        caller_token = str(inner.get("peer_token") or "").strip()
        if not pairing_token or not caller_token.startswith(MESH_TOKEN_PREFIX):
            return
        raw_routes = inner.get("routes") or []
        if not isinstance(raw_routes, list):
            return
        caller_routes: list[str] = []
        for raw_r in raw_routes[:6]:
            try:
                canon = validate_mesh_route(str(raw_r or ""))
            except MeshCoordinatorError:
                return
            if canon not in caller_routes:
                caller_routes.append(canon)
        caller_name = str(inner.get("display_name") or sender)[:64]
        caller_static_pub = str(inner.get("static_ed25519_pub_b64") or "").strip()
        raw_epoch = inner.get("key_epoch")
        caller_epoch = raw_epoch if isinstance(raw_epoch, int) and not isinstance(raw_epoch, bool) and raw_epoch >= 1 else 1

        grant = await asyncio.to_thread(st.consume_pairing_code, pairing_token)
        if grant is None:
            return

        perms = tuple(grant.get("permissions") or DEFAULT_PEER_PERMISSIONS)
        token_for_caller = f"{MESH_TOKEN_PREFIX}{sender}.{secrets.token_urlsafe(32)}"

        def _persist_paired():
            st.upsert_peer(
                node_id=sender,
                mesh_id=self.mesh_id,
                display_name=caller_name,
                routes=caller_routes,
                active_route=caller_routes[0] if caller_routes else None,
                outbound_token=caller_token,
                inbound_token=token_for_caller,
                permissions=perms,
                status="online",
            )
            with contextlib.suppress(Exception):
                self.channel.register_peer_key(
                    sender,
                    pub,
                    static_pubkey_b64=caller_static_pub or None,
                    key_epoch=caller_epoch,
                    allow_rotate=True,
                    persist=True,
                    allow_unannounced_initial=True,
                )
            return st.get_identity()

        ident = await asyncio.to_thread(_persist_paired)

        now = time.time()
        with self._lock:
            self._direct_peers[sender] = _DirectPeerRoute(
                node_id=sender,
                addr=addr,
                rtt_ms=1.0,
                last_seen_at=now,
            )

        welcome_plain = json.dumps(
            {
                "node_id": self.node_id,
                "mesh_id": self.mesh_id,
                "display_name": str(ident.display_name or self.node_id)[:64],
                "static_ed25519_pub_b64": str(
                    getattr(self.channel.crypto, "static_public_key_b64", "")
                    or getattr(ident, "static_ed25519_pub_b64", "")
                    or ""
                ).strip(),
                "key_epoch": max(
                    1,
                    int(
                        getattr(self.channel.crypto, "key_epoch", 1)
                        or getattr(ident, "key_epoch", 1)
                        or 1
                    ),
                ),
                "peer_token": token_for_caller,
                "permissions": list(perms),
                "nonce": nonce,
                "ts": round(time.time(), 3),
            },
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        try:
            welcome_enc = self.channel.crypto.encrypt_pairing_packet(
                sender,
                pub,
                welcome_plain,
                kind="pair.welcome",
            )
        except Exception:
            return
        pkt = _encode_packet(
            _PKT_PAIR_WELCOME,
            {
                "from_node_id": self.node_id,
                "to_node_id": sender,
                "mesh_id": self.mesh_id,
                "nonce": nonce,
                "enc": welcome_enc,
            },
        )
        self._raw_send(pkt, addr)

    def _handle_pair_welcome(self, body: dict[str, Any], addr: tuple[str, int]) -> None:
        sender = str(body.get("from_node_id") or "").strip()
        target = str(body.get("to_node_id") or "").strip()
        mesh_id = str(body.get("mesh_id") or "").strip()
        nonce = str(body.get("nonce") or "").strip()
        enc = body.get("enc")
        if (
            not sender
            or target != self.node_id
            or mesh_id != self.mesh_id
            or not nonce
            or not isinstance(enc, dict)
        ):
            return
        with self._lock:
            slot = self._pair_pending.get(nonce)
            if slot is None or slot[0] != sender:
                return
            expected_pub = str(slot[1])
            ev: asyncio.Event = slot[2]
        try:
            plaintext = self.channel.crypto.decrypt_pairing_packet(
                sender,
                expected_pub,
                enc,
                expected_kind="pair.welcome",
            )
            inner = _json_loads_strict(plaintext)
        except Exception:
            _log.debug("P2P PAIR_WELCOME decrypt failed from %s", sender, exc_info=True)
            return
        if not isinstance(inner, dict):
            return
        if str(inner.get("node_id") or "").strip() != sender or str(inner.get("nonce") or "").strip() != nonce:
            return
        raw_ts = inner.get("ts")
        if isinstance(raw_ts, bool) or not isinstance(raw_ts, (int, float)):
            return
        f_ts = float(raw_ts)
        if not math.isfinite(f_ts) or abs(time.time() - f_ts) > _PUNCH_TS_MAX_SKEW_S:
            return
        with self._lock:
            slot2 = self._pair_pending.get(nonce)
            if slot2 is None or slot2[0] != sender:
                return
            slot2[3] = {**inner, "addr": addr}
            self._direct_peers[sender] = _DirectPeerRoute(
                node_id=sender,
                addr=addr,
                rtt_ms=1.0,
                last_seen_at=time.time(),
            )
        ev.set()

    async def pair_peer_over_udp(
        self,
        target_node_id: str,
        target_pubkey_b64: str,
        pairing_token: str,
        candidates: list[tuple[str, int]],
        *,
        peer_token_for_target: str,
        display_name: str,
        routes: list[str],
        timeout_s: float = 2.5,
        rounds: int = 3,
    ) -> dict[str, Any] | None:
        """Complete mutually authenticated zero-server pairing over direct UDP AEAD packets."""
        pid = str(target_node_id or "").strip()
        if not pid or pid == self.node_id or not candidates:
            return None
        if self.local_port <= 0:
            await self.start()

        nonce = secrets.token_hex(12)
        ev = asyncio.Event()
        with self._lock:
            while len(self._pair_pending) >= _MAX_PAIR_PENDING:
                oldest = next(iter(self._pair_pending))
                self._pair_pending.pop(oldest, None)
            self._pair_pending[nonce] = [pid, target_pubkey_b64, ev, None]

        try:
            inner_bytes = json.dumps(
                {
                    "pairing_token": str(pairing_token),
                    "node_id": self.node_id,
                    "mesh_id": self.mesh_id,
                    "display_name": str(display_name or self.node_id)[:64],
                    "pubkey_b64": self.channel.crypto.public_key_b64,
                    "static_ed25519_pub_b64": str(
                        getattr(self.channel.crypto, "static_public_key_b64", "") or ""
                    ).strip(),
                    "key_epoch": max(1, int(getattr(self.channel.crypto, "key_epoch", 1) or 1)),
                    "peer_token": str(peer_token_for_target),
                    "routes": [str(r) for r in routes[:6] if isinstance(r, str) and r.strip()],
                    "nonce": nonce,
                    "ts": round(time.time(), 3),
                },
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode("utf-8")
            enc = self.channel.crypto.encrypt_pairing_packet(
                pid,
                target_pubkey_b64,
                inner_bytes,
                kind="pair.hello",
            )
            pkt = _encode_packet(
                _PKT_PAIR_HELLO,
                {
                    "from_node_id": self.node_id,
                    "to_node_id": pid,
                    "mesh_id": self.mesh_id,
                    "pubkey_b64": self.channel.crypto.public_key_b64,
                    "nonce": nonce,
                    "enc": enc,
                },
            )
            deadline = time.monotonic() + max(0.3, float(timeout_s))
            per_round = max(0.08, float(timeout_s) / max(1, int(rounds)))
            for idx in range(max(1, int(rounds))):
                for c_addr in candidates[:_MAX_CANDIDATES_PER_PEER]:
                    self._raw_send(pkt, (str(c_addr[0]), int(c_addr[1])))
                rem = max(0.05, min(per_round, deadline - time.monotonic()))
                try:
                    await asyncio.wait_for(ev.wait(), timeout=rem)
                    break
                except TimeoutError:
                    if time.monotonic() >= deadline or idx == rounds - 1:
                        break
            with self._lock:
                slot = self._pair_pending.get(nonce)
                return dict(slot[3]) if slot is not None and isinstance(slot[3], dict) else None
        except Exception:
            _log.debug("P2P UDP mutual pairing attempt failed for %s", pid, exc_info=True)
            return None
        finally:
            with self._lock:
                self._pair_pending.pop(nonce, None)

    async def _handle_data_chunk(self, body: dict[str, Any], addr: tuple[str, int]) -> None:
        sender = str(body.get("from_node_id") or "").strip()
        target = str(body.get("to_node_id") or "").strip()
        mesh_id = str(body.get("mesh_id") or "").strip()
        mid = str(body.get("msg_id") or "").strip()
        chunk_idx = body.get("chunk_idx")
        total_chunks = body.get("total_chunks")
        chunk_b64 = str(body.get("chunk_b64") or "")
        if (
            target != self.node_id
            or mesh_id != self.mesh_id
            or not mid
            or not isinstance(chunk_idx, int)
            or not isinstance(total_chunks, int)
            or chunk_idx < 0
            or total_chunks <= 0
            or total_chunks > 2048
            or chunk_idx >= total_chunks
        ):
            return
        if not await self._is_authorized_peer(sender):
            return
        if not self._verify_packet_body(sender, _PKT_DATA, body, check_ts=True):
            return
        if self._peer_known_crypto(sender):
            self._record_authenticated_peer_addr(sender, addr, pkt_ts=float(body.get("ts") or 0.0))
        try:
            raw_chunk = base64.b64decode(chunk_b64.encode("ascii"), validate=True)
        except Exception:
            return
        if len(raw_chunk) > MAX_CHUNK_BYTES * 2:
            return
        await self._reassemble_and_dispatch_chunk(
            sender=sender,
            mid=mid,
            chunk_idx=chunk_idx,
            total_chunks=total_chunks,
            raw_chunk=raw_chunk,
            addr=addr,
        )

    async def _verify_binary_packet(
        self,
        *,
        sender: str,
        target: str,
        mesh_id: str,
        body: dict[str, Any],
    ) -> bytes | None:
        raw_ts = body.get("ts")
        mac_tag = body.get("mac_tag")
        signed_bytes = body.get("signed_bytes")
        if (
            not sender
            or sender == self.node_id
            or target != self.node_id
            or mesh_id != self.mesh_id
            or not isinstance(mac_tag, (bytes, bytearray))
            or not isinstance(signed_bytes, (bytes, bytearray))
        ):
            return None
        if isinstance(raw_ts, bool) or not isinstance(raw_ts, (int, float)) or not math.isfinite(float(raw_ts)):
            return None
        if abs(time.time() - float(raw_ts)) > _PUNCH_TS_MAX_SKEW_S:
            return None
        if not await self._is_authorized_peer(sender):
            return None
        crypto = getattr(self.channel, "crypto", None)
        if not self._peer_known_crypto(sender):
            return None
        candidate_keys: tuple[bytes, ...]
        if crypto is not None and hasattr(crypto, "derive_peer_mac_keys"):
            candidate_keys = tuple(crypto.derive_peer_mac_keys(sender))
        else:
            mk = self._peer_mac_key(sender)
            candidate_keys = (mk,) if mk is not None else ()
        matched_key: bytes | None = None
        for mk in candidate_keys:
            expected = hmac.new(mk, bytes(signed_bytes), hashlib.sha256).digest()[:_BIN_MAC_LEN]
            if hmac.compare_digest(bytes(mac_tag), expected):
                matched_key = mk
                break
        if matched_key is None:
            return None
        with self._lock:
            self._peer_bin_capable.add(sender)
        return matched_key

    async def _handle_binary_data_chunk(self, body: dict[str, Any], addr: tuple[str, int]) -> None:
        sender = str(body.get("from_node_id") or "").strip()
        target = str(body.get("to_node_id") or "").strip()
        mesh_id = str(body.get("mesh_id") or "").strip()
        mid = str(body.get("msg_id") or "").strip()
        chunk_idx = body.get("chunk_idx")
        total_chunks = body.get("total_chunks")
        raw_ts = body.get("ts")
        raw_chunk = body.get("chunk_bytes")
        if (
            not mid
            or not isinstance(chunk_idx, int)
            or not isinstance(total_chunks, int)
            or chunk_idx < 0
            or total_chunks <= 0
            or total_chunks > 2048
            or chunk_idx >= total_chunks
            or not isinstance(raw_chunk, (bytes, bytearray))
            or len(raw_chunk) > MAX_CHUNK_BYTES * 2
        ):
            return
        mac_key = await self._verify_binary_packet(sender=sender, target=target, mesh_id=mesh_id, body=body)
        if mac_key is None:
            return
        self._record_authenticated_peer_addr(sender, addr, pkt_ts=float(raw_ts))
        await self._reassemble_and_dispatch_chunk(
            sender=sender,
            mid=mid,
            chunk_idx=chunk_idx,
            total_chunks=total_chunks,
            raw_chunk=bytes(raw_chunk),
            addr=addr,
        )

    def register_stream_handler(self, handler: Callable[[str, str, bytes], Any]) -> None:
        """Register a sync or async callback invoked as ``handler(sender_node_id, stream_id, data)``."""
        with self._lock:
            if handler not in self._stream_handlers:
                self._stream_handlers.append(handler)

    async def _handle_stream_data_chunk(self, body: dict[str, Any], addr: tuple[str, int]) -> None:
        sender = str(body.get("from_node_id") or "").strip()
        target = str(body.get("to_node_id") or "").strip()
        mesh_id = str(body.get("mesh_id") or "").strip()
        stream_id = str(body.get("stream_id") or "").strip()
        offset = body.get("offset")
        total_len = body.get("total_len")
        flags = int(body.get("flags") or 0)
        raw_ts = body.get("ts")
        raw_chunk = body.get("chunk_bytes")
        if (
            not stream_id
            or not isinstance(offset, int)
            or not isinstance(total_len, int)
            or offset < 0
            or total_len < 0
            or total_len > _MAX_STREAM_BYTES
            or not isinstance(raw_chunk, (bytes, bytearray))
        ):
            return
        mac_key = await self._verify_binary_packet(sender=sender, target=target, mesh_id=mesh_id, body=body)
        if mac_key is None:
            return
        self._record_authenticated_peer_addr(sender, addr, pkt_ts=float(raw_ts))

        now_m = time.monotonic()
        key = (sender, stream_id)
        chunk_bytes = bytes(raw_chunk)
        crypto = getattr(self.channel, "crypto", None)
        has_stream_key = bool(
            crypto is not None
            and hasattr(crypto, "derive_peer_stream_key")
            and hasattr(crypto, "decrypt_stream_chunk")
            and crypto.derive_peer_stream_key(sender) is not None
        )
        if has_stream_key and (flags & _STREAM_FLAG_AEAD) == 0:
            _log.debug("dropping unencrypted P2P stream chunk from paired peer %s/%s", sender, stream_id)
            return
        if (flags & _STREAM_FLAG_AEAD) != 0:
            if not has_stream_key:
                return
            try:
                chunk_bytes = crypto.decrypt_stream_chunk(
                    sender,
                    stream_id=stream_id,
                    offset=offset,
                    total_len=total_len,
                    flags=flags,
                    ciphertext=chunk_bytes,
                )
            except (PermissionError, ValueError):
                return

        completed_payload: bytes | None = None
        completed_slot: _StreamRxSlot | None = None
        spill_slot_ref: _StreamRxSlot | None = None
        evicted_spills: list[Path] = []
        rwnd_zero_pkt: bytes | None = None
        sack_ack_offset = 0
        sack_bitmap = 0
        adv_rwnd = _MAX_STREAM_BYTES
        handlers: list[Callable[[str, str, bytes], Any]] = []

        def _retire_rx_slot_locked(evicted: _StreamRxSlot) -> None:
            evicted.evicted = True
            self._stream_rx_total_bytes = max(0, self._stream_rx_total_bytes - evicted.total_buffered)
            self._stream_rx_spilled_bytes = max(0, self._stream_rx_spilled_bytes - evicted.spilled_bytes)
            if evicted.spill_path is not None:
                evicted_spills.append(evicted.spill_path)
                evicted.spill_path = None

        with self._lock:
            for ck in [
                k
                for k, (_tl, _sig, done_at) in self._completed_streams.items()
                if (now_m - done_at) > (_PUNCH_TS_MAX_SKEW_S * 2)
            ]:
                self._completed_streams.pop(ck, None)
            if key in self._completed_streams:
                done_len, done_sig, _done_at = self._completed_streams[key]
                chunk_sig = hashlib.sha256(chunk_bytes).digest()[:8] if (offset == 0 and chunk_bytes) else b""
                if offset == 0 and (total_len != done_len or (chunk_sig and done_sig and chunk_sig != done_sig)):
                    self._completed_streams.pop(key, None)
                else:
                    sack_ack_offset = done_len
                    adv_rwnd = max(0, min(_MAX_STREAM_BYTES, (_MAX_STREAM_BYTES * 2) - self._stream_rx_total_bytes))
            if key not in self._completed_streams:
                for ek in [k for k, v in self._stream_rx.items() if (now_m - v.updated_at) > _STREAM_TTL_S]:
                    _retire_rx_slot_locked(self._stream_rx.pop(ek))
                slot = self._stream_rx.get(key)
                if slot is None:
                    if len(self._stream_rx) >= _MAX_ACTIVE_STREAMS:
                        oldest_k = min(self._stream_rx, key=lambda k: self._stream_rx[k].updated_at)
                        _retire_rx_slot_locked(self._stream_rx.pop(oldest_k))
                    slot = _StreamRxSlot(
                        stream_id=stream_id,
                        sender_node_id=sender,
                        total_len=total_len,
                        spill_lock=asyncio.Lock() if total_len > _STREAM_SPILL_THRESHOLD_BYTES else None,
                    )
                    self._stream_rx[key] = slot
                elif slot.total_len != total_len:
                    _retire_rx_slot_locked(self._stream_rx.pop(key))
                    if evicted_spills:
                        # Cleaned below outside lock
                        pass
                    else:
                        return

                if key in self._stream_rx:
                    slot.updated_at = now_m
                    base_idx = slot.ack_offset // _STREAM_CHUNK_BYTES
                    if total_len == 0:
                        slot.fin_seen = True
                    else:
                        c_idx = offset // _STREAM_CHUNK_BYTES
                        if offset == 0 and chunk_bytes and not slot.first_chunk_sig:
                            slot.first_chunk_sig = hashlib.sha256(chunk_bytes).digest()[:8]
                        if c_idx >= base_idx and c_idx not in slot.ooo:
                            if (
                                self._stream_rx_total_bytes + len(chunk_bytes) > _MAX_STREAM_BYTES * 2
                                or self._stream_rx_spilled_bytes + len(chunk_bytes) > _MAX_STREAM_SPILL_BYTES
                            ):
                                for ooo_idx in slot.ooo:
                                    bit = ooo_idx - (base_idx + 1)
                                    if 0 <= bit < 64:
                                        sack_bitmap |= 1 << bit
                                rwnd_zero_pkt = _encode_stream_sack_packet(
                                    from_node_id=self.node_id,
                                    to_node_id=sender,
                                    mesh_id=self.mesh_id,
                                    stream_id=stream_id,
                                    ack_offset=slot.ack_offset,
                                    sack_bitmap=sack_bitmap,
                                    rwnd_bytes=0,
                                    mac_key=mac_key,
                                )
                            else:
                                slot.ooo[c_idx] = chunk_bytes
                                slot.total_buffered += len(chunk_bytes)
                                self._stream_rx_total_bytes += len(chunk_bytes)
                        if rwnd_zero_pkt is None:
                            while base_idx in slot.ooo:
                                piece = slot.ooo.pop(base_idx)
                                if slot.spill_lock is not None:
                                    slot.pending_spill.append(piece)
                                else:
                                    slot.assembled_chunks.append(piece)
                                slot.ack_offset = min(slot.total_len, slot.ack_offset + len(piece))
                                base_idx += 1
                            if (flags & _STREAM_FLAG_FIN) != 0 or (offset + len(chunk_bytes) == total_len):
                                slot.fin_seen = True
                            for ooo_idx in slot.ooo:
                                bit = ooo_idx - (base_idx + 1)
                                if 0 <= bit < 64:
                                    sack_bitmap |= 1 << bit

                    if rwnd_zero_pkt is None:
                        sack_ack_offset = slot.ack_offset
                        if slot.fin_seen and slot.ack_offset == slot.total_len:
                            completed_slot = self._stream_rx.pop(key)
                            self._stream_rx_total_bytes = max(0, self._stream_rx_total_bytes - completed_slot.total_buffered)
                            self._stream_rx_spilled_bytes = max(0, self._stream_rx_spilled_bytes - completed_slot.spilled_bytes)
                            self._completed_streams[key] = (completed_slot.total_len, completed_slot.first_chunk_sig, now_m)
                            self._completed_streams.move_to_end(key)
                            while len(self._completed_streams) > 512:
                                self._completed_streams.popitem(last=False)
                            handlers = list(self._stream_handlers)
                        elif slot.spill_lock is not None and slot.pending_spill:
                            spill_slot_ref = slot
                        adv_rwnd = max(0, min(_MAX_STREAM_BYTES, (_MAX_STREAM_BYTES * 2) - self._stream_rx_total_bytes))

        if evicted_spills:
            await asyncio.to_thread(_unlink_spill_paths, evicted_spills)
        if rwnd_zero_pkt is not None:
            self._raw_send(rwnd_zero_pkt, addr)
            return
        if key not in self._completed_streams and key not in self._stream_rx and completed_slot is None:
            return

        if spill_slot_ref is not None and spill_slot_ref.spill_lock is not None:
            async with spill_slot_ref.spill_lock:
                with self._lock:
                    batch = list(spill_slot_ref.pending_spill)
                    spill_slot_ref.pending_spill.clear()
                    sp_path = spill_slot_ref.spill_path
                    is_evicted = spill_slot_ref.evicted
                if batch and not is_evicted:
                    created_ref: list[Path] = []
                    committed = False
                    try:
                        new_sp = await asyncio.to_thread(
                            _append_spill_chunks,
                            sp_path,
                            batch,
                            created_ref=created_ref,
                        )
                        batch_bytes = sum(len(piece) for piece in batch)
                        orphan_sp: Path | None = None
                        with self._lock:
                            if spill_slot_ref.evicted:
                                orphan_sp = new_sp
                                spill_slot_ref.spill_path = None
                            else:
                                spill_slot_ref.spill_path = new_sp
                                spill_slot_ref.total_buffered = max(0, spill_slot_ref.total_buffered - batch_bytes)
                                spill_slot_ref.spilled_bytes += batch_bytes
                                self._stream_rx_total_bytes = max(0, self._stream_rx_total_bytes - batch_bytes)
                                self._stream_rx_spilled_bytes += batch_bytes
                                committed = True
                                adv_rwnd = max(
                                    0,
                                    min(_MAX_STREAM_BYTES, (_MAX_STREAM_BYTES * 2) - self._stream_rx_total_bytes),
                                )
                        if orphan_sp is not None:
                            created_ref.clear()
                            await asyncio.to_thread(_unlink_spill_paths, [orphan_sp])
                    finally:
                        if not committed and created_ref:
                            with contextlib.suppress(BaseException):
                                await asyncio.to_thread(_unlink_spill_paths, created_ref)

        if completed_slot is not None:
            if completed_slot.spill_lock is not None:
                async with completed_slot.spill_lock:
                    with self._lock:
                        tail = list(completed_slot.pending_spill)
                        completed_slot.pending_spill.clear()
                        sp_done = completed_slot.spill_path
                        completed_slot.spill_path = None
                    prefix = await asyncio.to_thread(_read_and_cleanup_spill, sp_done) if sp_done is not None else b""
                    completed_payload = prefix + b"".join(tail)
            else:
                completed_payload = b"".join(completed_slot.assembled_chunks)
            with self._lock:
                self._streams_received += 1
                self._stream_bytes_received += len(completed_payload)

        sack_pkt = _encode_stream_sack_packet(
            from_node_id=self.node_id,
            to_node_id=sender,
            mesh_id=self.mesh_id,
            stream_id=stream_id,
            ack_offset=sack_ack_offset,
            sack_bitmap=sack_bitmap,
            rwnd_bytes=adv_rwnd,
            mac_key=mac_key,
        )
        self._raw_send(sack_pkt, addr)

        if completed_payload is not None:
            for handler in handlers:
                try:
                    outcome = handler(sender, stream_id, completed_payload)
                    if asyncio.iscoroutine(outcome) or isinstance(outcome, asyncio.Future):
                        await outcome
                except Exception:
                    _log.debug("P2P stream handler error for %s/%s", sender, stream_id, exc_info=True)

    async def _handle_stream_sack(self, body: dict[str, Any], addr: tuple[str, int]) -> None:
        sender = str(body.get("from_node_id") or "").strip()
        target = str(body.get("to_node_id") or "").strip()
        mesh_id = str(body.get("mesh_id") or "").strip()
        stream_id = str(body.get("stream_id") or "").strip()
        ack_offset = body.get("ack_offset")
        sack_bitmap = body.get("sack_bitmap")
        rwnd_bytes = body.get("rwnd_bytes")
        raw_ts = body.get("ts")
        if (
            not stream_id
            or not isinstance(ack_offset, int)
            or not isinstance(sack_bitmap, int)
            or not isinstance(rwnd_bytes, int)
        ):
            return
        mac_key = await self._verify_binary_packet(sender=sender, target=target, mesh_id=mesh_id, body=body)
        if mac_key is None:
            return
        self._record_authenticated_peer_addr(sender, addr, pkt_ts=float(raw_ts))
        tx_ev: asyncio.Event | None = None
        now_m = time.monotonic()
        with self._lock:
            tx = self._stream_tx.get((sender, stream_id))
            if tx is not None:
                prev_ack = int(tx["ack_offset"])
                if ack_offset > prev_ack:
                    tx["ack_offset"] = ack_offset
                    tx["sack_bitmap"] = sack_bitmap
                    cur_route = self._direct_peers.get(sender)
                    if cur_route is not None:
                        acked_chunks = max(1, (ack_offset - prev_ack + _STREAM_CHUNK_BYTES - 1) // _STREAM_CHUNK_BYTES)
                        if cur_route.cwnd < cur_route.ssthresh:
                            cur_route.cwnd = min(_MAX_CWND, cur_route.cwnd + acked_chunks)
                        else:
                            cur_route.ca_accum += acked_chunks / max(1, cur_route.cwnd)
                            while cur_route.ca_accum >= 1.0:
                                cur_route.ca_accum -= 1.0
                                cur_route.cwnd = min(_MAX_CWND, cur_route.cwnd + 1)
                        sent_first_at = tx.get("sent_first_at")
                        if isinstance(sent_first_at, dict) and ack_offset > 0:
                            last_idx = (ack_offset - 1) // _STREAM_CHUNK_BYTES
                            first_ts = sent_first_at.get(last_idx)
                            if acked_chunks == 1 and first_ts is not None:
                                cur_route.update_rtt((now_m - first_ts) * 1000.0)
                            for done_idx in [idx for idx in sent_first_at if idx <= last_idx]:
                                sent_first_at.pop(done_idx, None)
                elif ack_offset == prev_ack:
                    tx["sack_bitmap"] = int(tx["sack_bitmap"]) | sack_bitmap
                if rwnd_bytes > 0:
                    tx["rwnd_bytes"] = min(_MAX_STREAM_BYTES, rwnd_bytes)
                tx["last_sack_at"] = now_m
                tx["sack_count"] = int(tx.get("sack_count") or 0) + 1
                tx_ev = tx["event"]
        if tx_ev is not None:
            tx_ev.set()

    async def send_stream_bytes(
        self,
        peer_node_id: str,
        stream_id: str,
        data: bytes,
        *,
        timeout_s: float = 30.0,
    ) -> bool:
        """Send an AEAD-encrypted multiplexed binary byte-stream (up to 64 MiB) with 64-bit SACK + AIMD."""
        pid = str(peer_node_id or "").strip()
        sid = str(stream_id or "").strip()
        if not pid or pid == self.node_id:
            raise ValueError("invalid peer_node_id")
        if not sid or len(sid.encode("utf-8")) > 255:
            raise ValueError("stream_id must be 1..255 UTF-8 bytes")
        raw = bytes(data)
        total_len = len(raw)
        if total_len > _MAX_STREAM_BYTES:
            raise ValueError(f"stream payload exceeds max {_MAX_STREAM_BYTES} bytes")
        if not await self._is_authorized_peer(pid):
            return False
        mac_key = self._peer_mac_key(pid)
        if mac_key is None or not self._peer_known_crypto(pid):
            return False
        crypto = getattr(self.channel, "crypto", None)
        use_aead = bool(
            crypto is not None
            and hasattr(crypto, "derive_peer_stream_key")
            and hasattr(crypto, "encrypt_stream_chunk")
            and crypto.derive_peer_stream_key(pid) is not None
        )
        if self.local_port <= 0:
            await self.start()
        with self._lock:
            route = self._direct_peers.get(pid)
        if route is None:
            route = await self.punch_peer(pid, timeout_s=min(2.0, max(0.3, float(timeout_s))))
            if route is None:
                return False

        if total_len == 0:
            slices: list[tuple[int, int, bytes]] = [(0, _STREAM_FLAG_FIN, b"")]
        else:
            slices = []
            off = 0
            while off < total_len:
                end = min(total_len, off + _STREAM_CHUNK_BYTES)
                fl = _STREAM_FLAG_FIN if end == total_len else 0
                slices.append((off, fl, raw[off:end]))
                off = end

        total_chunks = len(slices)
        tx_key = (pid, sid)
        tx_ev = asyncio.Event()
        tx_state: dict[str, Any] = {
            "ack_offset": 0,
            "sack_bitmap": 0,
            "rwnd_bytes": 64 * _STREAM_CHUNK_BYTES,
            "event": tx_ev,
            "last_sack_at": time.monotonic(),
            "sack_count": 0,
            "sent_first_at": {},
        }
        with self._lock:
            if tx_key in self._stream_tx:
                raise ValueError(f"stream_id already active for {pid}: {sid}")
            self._stream_tx[tx_key] = tx_state

        sent_meta: dict[int, tuple[float, int]] = {}
        next_idx = 0
        last_loss_at = 0.0
        deadline = time.monotonic() + max(0.5, float(timeout_s))

        def _build_stream_chunk_packet(off: int, fl: int, plain_chunk: bytes) -> bytes:
            eff_mac_key = mac_key
            if use_aead and crypto is not None:
                eff_stream_key: bytes | None = None
                if hasattr(crypto, "derive_peer_stream_keys"):
                    pair = crypto.derive_peer_stream_keys(pid)
                    if pair is None:
                        raise PermissionError(f"missing E2EE stream key for peer {pid!r}")
                    eff_mac_key, eff_stream_key = pair
                eff_flags = fl | _STREAM_FLAG_AEAD
                wire_chunk = crypto.encrypt_stream_chunk(
                    pid,
                    stream_id=sid,
                    offset=off,
                    total_len=total_len,
                    flags=eff_flags,
                    plaintext=plain_chunk,
                    stream_key=eff_stream_key,
                )
            else:
                eff_flags = fl
                wire_chunk = plain_chunk
            return _encode_stream_data_packet(
                from_node_id=self.node_id,
                to_node_id=pid,
                mesh_id=self.mesh_id,
                stream_id=sid,
                offset=off,
                total_len=total_len,
                flags=eff_flags,
                chunk=wire_chunk,
                mac_key=eff_mac_key,
            )

        def _is_chunk_sacked(c_idx: int, cur_ack: int, cur_bitmap: int, cur_sacks: int) -> bool:
            base_idx = (
                total_chunks
                if ((total_len == 0 and cur_sacks > 0) or (total_len > 0 and cur_ack >= total_len))
                else (cur_ack // _STREAM_CHUNK_BYTES)
            )
            if c_idx < base_idx:
                return True
            bit = c_idx - (base_idx + 1)
            return 0 <= bit < 64 and bool((cur_bitmap >> bit) & 1)

        try:
            repunch_attempted = False
            while time.monotonic() < deadline:
                with self._lock:
                    cur_route = self._direct_peers.get(pid)
                    if cur_route is not None:
                        repunch_attempted = False
                        dest_addr = cur_route.addr
                        cwnd = int(cur_route.cwnd)
                        base_rto = cur_route.compute_rto_s()
                        cur_ack = int(tx_state["ack_offset"])
                        cur_bitmap = int(tx_state["sack_bitmap"])
                        cur_rwnd = int(tx_state["rwnd_bytes"])
                        cur_sacks = int(tx_state["sack_count"])
                if cur_route is None:
                    if repunch_attempted:
                        return False
                    repunch_attempted = True
                    punched = await self.punch_peer(pid, timeout_s=min(1.0, max(0.2, deadline - time.monotonic())))
                    if punched is None:
                        return False
                    continue

                if total_len > 0 and cur_ack >= total_len:
                    with self._lock:
                        self._streams_sent += 1
                        self._stream_bytes_sent += total_len
                    return True
                if total_len == 0 and cur_sacks > 0:
                    with self._lock:
                        self._streams_sent += 1
                    return True

                base_idx = 0 if total_len == 0 else (cur_ack // _STREAM_CHUNK_BYTES)
                for done_i in [i for i in sent_meta if _is_chunk_sacked(i, cur_ack, cur_bitmap, cur_sacks)]:
                    sent_meta.pop(done_i, None)

                if cur_rwnd <= 0:
                    eff_win = 1 if not sent_meta else 0
                else:
                    rwnd_chunks = max(1, cur_rwnd // _STREAM_CHUNK_BYTES)
                    eff_win = max(1, min(cwnd, rwnd_chunks))

                while next_idx < total_chunks and next_idx < base_idx + eff_win and len(sent_meta) < eff_win:
                    if not _is_chunk_sacked(next_idx, cur_ack, cur_bitmap, cur_sacks):
                        off, fl, chunk = slices[next_idx]
                        pkt = _build_stream_chunk_packet(off, fl, chunk)
                        now_send = time.monotonic()
                        sent_meta[next_idx] = (now_send, 1)
                        with self._lock:
                            tx_state["sent_first_at"][next_idx] = now_send
                        self._raw_send(pkt, dest_addr)
                    next_idx += 1

                now_m = time.monotonic()
                expired = [
                    i
                    for i, (s_at, cnt) in list(sent_meta.items())
                    if (now_m - s_at) >= min(_MAX_RTO_S, base_rto * (1.7 ** (cnt - 1)))
                ]
                if expired:
                    actually_retransmitted = 0
                    for i in expired:
                        if _is_chunk_sacked(i, cur_ack, cur_bitmap, cur_sacks):
                            sent_meta.pop(i, None)
                            continue
                        off, fl, chunk = slices[i]
                        _, prev_cnt = sent_meta[i]
                        sent_meta[i] = (now_m, prev_cnt + 1)
                        pkt = _build_stream_chunk_packet(off, fl, chunk)
                        self._raw_send(pkt, dest_addr)
                        actually_retransmitted += 1
                    if actually_retransmitted > 0:
                        with self._lock:
                            self._retransmits += actually_retransmitted
                            for i in expired:
                                tx_state["sent_first_at"].pop(i, None)
                            r_cur = self._direct_peers.get(pid)
                            if r_cur is not None and (now_m - last_loss_at) >= max(0.05, r_cur.srtt_ms / 1000.0):
                                last_loss_at = now_m
                                r_cur.ssthresh = max(_MIN_CWND, r_cur.cwnd // 2)
                                r_cur.cwnd = max(_MIN_CWND, r_cur.cwnd // 2)
                                r_cur.ca_accum = 0.0

                next_wake = deadline
                for s_at, cnt in sent_meta.values():
                    next_wake = min(next_wake, s_at + min(_MAX_RTO_S, base_rto * (1.7 ** (cnt - 1))))
                wait_for_s = max(0.01, min(0.15, next_wake - time.monotonic(), deadline - time.monotonic()))
                tx_ev.clear()
                with self._lock:
                    if (total_len == 0 and int(tx_state["sack_count"]) > 0) or (
                        total_len > 0 and int(tx_state["ack_offset"]) >= total_len
                    ):
                        continue
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(tx_ev.wait(), timeout=wait_for_s)
            return False
        finally:
            with self._lock:
                self._stream_tx.pop(tx_key, None)

    async def _reassemble_and_dispatch_chunk(
        self,
        *,
        sender: str,
        mid: str,
        chunk_idx: int,
        total_chunks: int,
        raw_chunk: bytes,
        addr: tuple[str, int],
    ) -> None:

        now_m = time.monotonic()
        completed_bytes: bytes | None = None
        comp_key = (sender, mid)
        with self._lock:
            stale_comp = [
                ck
                for ck, done_at in self._completed_msg_ids.items()
                if (now_m - done_at) > _PUNCH_TS_MAX_SKEW_S
            ]
            for ck in stale_comp:
                self._completed_msg_ids.pop(ck, None)
            if comp_key in self._completed_msg_ids:
                return
            expired = [k for k, v in self._reassembly.items() if (now_m - v.created_at) > _REASSEMBLY_TTL_S]
            for k in expired:
                self._reassembly.pop(k, None)

            slot = self._reassembly.get(mid)
            if slot is None:
                if len(self._reassembly) >= _MAX_PENDING_REASSEMBLY:
                    oldest_key = min(self._reassembly, key=lambda k: self._reassembly[k].created_at)
                    self._reassembly.pop(oldest_key, None)
                slot = _ReassemblySlot(msg_id=mid, sender_node_id=sender, total_chunks=total_chunks)
                self._reassembly[mid] = slot
            if slot.sender_node_id != sender or slot.total_chunks != total_chunks:
                return
            if chunk_idx not in slot.chunks:
                if slot.total_bytes + len(raw_chunk) > _MAX_MSG_BYTES:
                    self._reassembly.pop(mid, None)
                    return
                slot.chunks[chunk_idx] = raw_chunk
                slot.total_bytes += len(raw_chunk)
            if len(slot.chunks) == slot.total_chunks:
                completed_bytes = b"".join(slot.chunks[i] for i in range(slot.total_chunks))
                self._reassembly.pop(mid, None)
                self._completed_msg_ids[comp_key] = now_m
                self._completed_msg_ids.move_to_end(comp_key)
                while len(self._completed_msg_ids) > 1024:
                    self._completed_msg_ids.popitem(last=False)

        with self._lock:
            adv_rwnd = max(1, _MAX_PENDING_REASSEMBLY - len(self._reassembly))
        ack = _encode_packet(
            _PKT_ACK,
            self._sign_packet_body(
                sender,
                _PKT_ACK,
                {
                    "from_node_id": self.node_id,
                    "msg_id": mid,
                    "chunk_idx": chunk_idx,
                    "rwnd": adv_rwnd,
                },
            ),
        )
        if completed_bytes is None:
            self._raw_send(ack, addr)
            return
        try:
            wrapper = _json_loads_strict(completed_bytes)
        except (UnicodeDecodeError, ValueError, RecursionError):
            self._raw_send(ack, addr)
            return
        if not isinstance(wrapper, dict):
            self._raw_send(ack, addr)
            return
        wkind = str(wrapper.get("kind") or "direct")
        env = wrapper.get("envelope")
        if not isinstance(env, dict):
            self._raw_send(ack, addr)
            return

        if wkind == "direct" and str(env.get("kind") or "") == "gossip.endpoints":
            if str(env.get("from_node_id") or "").strip() == sender:
                await self._handle_gossip_envelope(
                    origin=sender,
                    allow_loopback=_is_loopback_ip(addr[0]),
                    env=env,
                )
            self._raw_send(ack, addr)
            return

        if wkind == "hop":
            await self._relay_peer_hop(sender=sender, wrapper=wrapper, env=env, sender_addr=addr)
            self._raw_send(ack, addr)
            return

        self._raw_send(ack, addr)

        if wkind == "direct_hop":
            if int(wrapper.get("hop", 99)) != 1:
                return
            origin = str(wrapper.get("origin") or "").strip()
            if not origin or origin != str(env.get("from_node_id") or "").strip():
                return
            if not await self._is_authorized_peer(origin):
                return
            env_kind = str(env.get("kind") or "")
            if env_kind in ("dcutr.connect", "dcutr.sync"):
                via = str(wrapper.get("via") or sender).strip()
                await self._handle_dcutr_envelope(origin=origin, via_node_id=via, env=env, kind=env_kind)
                return
            if env_kind == "gossip.endpoints":
                # Relayed 1-hop gossip must never inject loopback targets even if intermediary is loopback.
                await self._handle_gossip_envelope(origin=origin, allow_loopback=False, env=env)
                return
            try:
                await self.channel.handle_incoming_envelope(env)
            except Exception:
                _log.debug("P2P peer-hop inbound envelope rejected on %s", self.node_id, exc_info=True)
            return

        if wkind == "direct":
            if str(env.get("from_node_id") or "").strip() != sender:
                return
            try:
                await self.channel.handle_incoming_envelope(env)
            except Exception:
                _log.debug("P2P direct inbound envelope rejected on %s", self.node_id, exc_info=True)

    async def _relay_peer_hop(
        self,
        *,
        sender: str,
        wrapper: dict[str, Any],
        env: dict[str, Any],
        sender_addr: tuple[str, int] | None = None,
    ) -> None:
        """Zero-knowledge bounded multi-hop E2EE forwarder for Symmetric NAT traversal (never decrypts)."""
        try:
            hop = int(wrapper.get("hop", -1))
            max_hops = min(4, max(1, int(wrapper.get("max_hops", 3))))
        except (TypeError, ValueError):
            return
        if hop < 0 or hop >= max_hops:
            return
        origin = str(wrapper.get("origin") or "").strip()
        target = str(wrapper.get("target") or "").strip()
        hop_msg_id = str(wrapper.get("msg_id") or "").strip()
        raw_visited = wrapper.get("visited") or ()
        visited = [str(v).strip() for v in raw_visited if isinstance(v, str) and str(v).strip()]
        if self.node_id in visited or len(visited) >= (max_hops + 1):
            return
        if (
            not origin
            or not target
            or (hop == 0 and origin != sender)
            or origin != str(env.get("from_node_id") or "").strip()
            or target != str(env.get("to_node_id") or "").strip()
            or target == self.node_id
            or target == origin
        ):
            return
        if hop >= 1 and not await self._is_authorized_peer(sender):
            return
        if not await self._is_authorized_peer(origin) or not await self._is_authorized_peer(target):
            return

        def _send_hop_nack() -> None:
            if sender_addr is not None and hop_msg_id:
                nack = _encode_packet(
                    _PKT_HOP_NACK,
                    self._sign_packet_body(
                        sender,
                        _PKT_HOP_NACK,
                        {
                            "from_node_id": self.node_id,
                            "to_node_id": origin,
                            "mesh_id": self.mesh_id,
                            "target": target,
                            "msg_id": hop_msg_id,
                        },
                    ),
                )
                self._raw_send(nack, sender_addr)

        with self._lock:
            route = self._direct_peers.get(target)
            fallback_hops = [
                (nid, rt)
                for nid, rt in self._direct_peers.items()
                if nid not in visited and nid not in {self.node_id, origin, sender, target}
            ]
        next_visited = [*visited, self.node_id]
        if route is not None:
            forwarded_wrapper = {
                "kind": "direct_hop",
                "hop": hop + 1,
                "origin": origin,
                "via": self.node_id,
                "visited": next_visited,
                "envelope": env,
            }
            ok = await self._send_reliable_wrapper(target, route.addr, forwarded_wrapper, timeout_s=4.0)
            if ok:
                with self._lock:
                    self._peer_hop_forwards += 1
                return
        if (hop + 1) < max_hops:
            for nh_id, nh_route in fallback_hops[:3]:
                if not await self._is_authorized_peer(nh_id):
                    continue
                relay_wrapper = {
                    "kind": "hop",
                    "hop": hop + 1,
                    "max_hops": max_hops,
                    "origin": origin,
                    "target": target,
                    "msg_id": hop_msg_id,
                    "visited": next_visited,
                    "envelope": env,
                }
                if await self._send_reliable_wrapper(nh_id, nh_route.addr, relay_wrapper, timeout_s=3.0):
                    with self._lock:
                        self._peer_hop_forwards += 1
                    return
        _send_hop_nack()

    async def _handle_dcutr_envelope(
        self,
        *,
        origin: str,
        via_node_id: str,
        env: dict[str, Any],
        kind: str,
    ) -> None:
        """Process E2EE DCUtR hole-punch coordination bounced via an opaque 1-hop peer."""
        try:
            plaintext = self.channel.crypto.decrypt_envelope(env)
            payload = _json_loads_strict(plaintext)
        except Exception:
            _log.debug("P2P DCUtR envelope decrypt failed from %s", origin, exc_info=True)
            return
        if not isinstance(payload, dict) or str(payload.get("op") or "") != kind:
            return
        coord_id = str(payload.get("coord_id") or "").strip()
        if not coord_id:
            return
        raw_ts = payload.get("ts")
        if isinstance(raw_ts, bool) or not isinstance(raw_ts, (int, float)):
            return
        f_ts = float(raw_ts)
        if not math.isfinite(f_ts) or abs(time.time() - f_ts) > _PUNCH_TS_MAX_SKEW_S:
            return
        cands = _sanitize_candidates(payload.get("candidates"))
        if not cands:
            return
        if kind == "dcutr.connect":
            cands = cands[:_MAX_DCUTR_CANDIDATES]
            now_m = time.monotonic()
            with self._lock:
                if (now_m - self._dcutr_inbound_last.get(origin, -1e9)) < self._dcutr_cooldown_s:
                    self._dcutr_throttled += 1
                    return
                self._dcutr_inbound_last[origin] = now_m
            self.register_peer_candidates(origin, cands)
            my_cands = self.local_candidates()
            with self._lock:
                via_route = self._direct_peers.get(via_node_id)
            if via_route is not None and my_cands:
                sync_bytes = json.dumps(
                    {
                        "op": "dcutr.sync",
                        "coord_id": coord_id,
                        "ts": round(time.time(), 3),
                        "candidates": [[ip, p] for ip, p in my_cands],
                    },
                    ensure_ascii=False,
                    separators=(",", ":"),
                ).encode("utf-8")
                try:
                    sync_env = self.channel.crypto.encrypt_envelope(origin, sync_bytes, kind="dcutr.sync")
                except Exception:
                    sync_env = None
                if sync_env is not None:
                    await self._send_reliable_wrapper(
                        via_route.node_id,
                        via_route.addr,
                        {
                            "kind": "hop",
                            "hop": 0,
                            "origin": self.node_id,
                            "target": origin,
                            "envelope": sync_env,
                        },
                        timeout_s=2.0,
                    )
            route = await self.punch_peer(origin, cands, timeout_s=2.5, rounds=3)
            if route is not None:
                with self._lock:
                    self._dcutr_upgrades += 1
            return

        if kind == "dcutr.sync":
            self.register_peer_candidates(origin, cands)
            with self._lock:
                slot = self._dcutr_pending.get(coord_id)
                if slot is None or slot[0] != origin:
                    return
                slot[3] = cands
                ev: asyncio.Event = slot[2]
            ev.set()

    async def upgrade_peer_hop_to_direct(
        self,
        target_node_id: str,
        *,
        via_node_id: str | None = None,
        timeout_s: float = 3.0,
        force: bool = False,
    ) -> _DirectPeerRoute | None:
        """Upgrade a 1-hop relayed peer to 0-hop direct P2P UDP via E2EE DCUtR."""
        pid = str(target_node_id or "").strip()
        if not pid or pid == self.node_id:
            return None
        if not await self._is_authorized_peer(pid):
            return None
        if not self._peer_known_crypto(pid):
            return None
        if self.local_port <= 0:
            await self.start()

        my_cands = self.local_candidates()
        if not my_cands:
            return None

        now_m = time.monotonic()
        with self._lock:
            existing = self._direct_peers.get(pid)
            if existing is not None:
                return existing
            if not force and (now_m - self._dcutr_last_attempt.get(pid, -1e9)) < self._dcutr_cooldown_s:
                return None
            if via_node_id:
                cand_via = self._direct_peers.get(str(via_node_id).strip())
            else:
                vias = sorted(
                    (r for nid, r in self._direct_peers.items() if nid != pid),
                    key=lambda r: r.rtt_ms,
                )
                cand_via = vias[0] if vias else None
            if cand_via is None:
                return None
            self._dcutr_last_attempt[pid] = now_m
            self._dcutr_attempts += 1

        coord_id = secrets.token_hex(12)
        ev = asyncio.Event()
        with self._lock:
            stale_cids = [k for k, v in self._dcutr_pending.items() if (now_m - float(v[1])) > _PUNCH_TS_MAX_SKEW_S]
            for k in stale_cids:
                self._dcutr_pending.pop(k, None)
            while len(self._dcutr_pending) >= _MAX_DCUTR_PENDING:
                oldest = next(iter(self._dcutr_pending))
                self._dcutr_pending.pop(oldest, None)
            self._dcutr_pending[coord_id] = [pid, now_m, ev, None]

        deadline = time.monotonic() + max(0.4, float(timeout_s))
        try:
            connect_bytes = json.dumps(
                {
                    "op": "dcutr.connect",
                    "coord_id": coord_id,
                    "ts": round(time.time(), 3),
                    "candidates": [[ip, p] for ip, p in my_cands],
                },
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode("utf-8")
            env = self.channel.crypto.encrypt_envelope(pid, connect_bytes, kind="dcutr.connect")
            sent = await self._send_reliable_wrapper(
                cand_via.node_id,
                cand_via.addr,
                {
                    "kind": "hop",
                    "hop": 0,
                    "origin": self.node_id,
                    "target": pid,
                    "envelope": env,
                },
                timeout_s=min(2.0, max(0.5, deadline - time.monotonic())),
            )
            if not sent:
                return None
            wait_rem = min(1.5, max(0.2, (deadline - time.monotonic()) * 0.5))
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(ev.wait(), timeout=wait_rem)
            with self._lock:
                slot = self._dcutr_pending.get(coord_id)
                peer_cands = list(slot[3]) if slot is not None and slot[3] else []
            if peer_cands:
                route = await self.punch_peer(
                    pid,
                    peer_cands,
                    timeout_s=max(0.4, deadline - time.monotonic()),
                    rounds=4,
                )
                if route is not None:
                    with self._lock:
                        self._dcutr_upgrades += 1
                    return route
            with self._lock:
                direct = self._direct_peers.get(pid)
                if direct is not None:
                    self._dcutr_upgrades += 1
                return direct
        finally:
            with self._lock:
                self._dcutr_pending.pop(coord_id, None)

    def _maybe_schedule_dcutr(self, target_node_id: str, via_node_id: str) -> None:
        if not self._auto_dcutr or not self._peer_known_crypto(target_node_id):
            return
        now_m = time.monotonic()
        with self._lock:
            if self._last_nat_profile is None:
                return
            if target_node_id in self._direct_peers:
                return
            if (now_m - self._dcutr_last_attempt.get(target_node_id, -1e9)) < self._dcutr_cooldown_s:
                return
            loop = self._loop
            if loop is None or loop.is_closed() or len(self._tasks) >= _MAX_INFLIGHT_TASKS:
                return
        task = loop.create_task(self.upgrade_peer_hop_to_direct(target_node_id, via_node_id=via_node_id))
        with self._lock:
            self._tasks.add(task)
        task.add_done_callback(lambda t: self._tasks.discard(t))

    async def punch_peer(
        self,
        peer_node_id: str,
        candidates: list[tuple[str, int]] | None = None,
        *,
        timeout_s: float = 3.0,
        rounds: int = 3,
    ) -> _DirectPeerRoute | None:
        """Actively UDP-hole-punch *peer_node_id* across its known LAN, IPv6 & STUN candidates."""
        pid = str(peer_node_id or "").strip()
        if not pid or pid == self.node_id:
            return None
        if not await self._is_authorized_peer(pid):
            return None
        if self.local_port <= 0:
            await self.start()

        with self._lock:
            eff_cands = list(candidates) if candidates is not None else list(self._candidates.get(pid, []))
            existing_direct = self._direct_peers.get(pid)
        if not eff_cands:
            return existing_direct

        ev = asyncio.Event()
        with self._lock:
            self._punch_events.setdefault(pid, set()).add(ev)
        try:
            deadline = time.monotonic() + max(0.3, float(timeout_s))
            per_round = max(0.08, float(timeout_s) / max(1, int(rounds)))
            for idx in range(max(1, int(rounds))):
                nonce = secrets.token_hex(8)
                now_nonce = time.monotonic()
                with self._lock:
                    stale_nonces = [
                        k for k, v in self._punch_nonces.items() if (now_nonce - v[1]) > _PUNCH_TS_MAX_SKEW_S
                    ]
                    for k in stale_nonces:
                        self._punch_nonces.pop(k, None)
                    while len(self._punch_nonces) >= _MAX_PUNCH_NONCES:
                        oldest_nonce = next(iter(self._punch_nonces))
                        self._punch_nonces.pop(oldest_nonce, None)
                    self._punch_nonces[nonce] = (pid, now_nonce)
                pkt = _encode_packet(
                    _PKT_PUNCH,
                    self._sign_packet_body(
                        pid,
                        _PKT_PUNCH,
                        {
                            "from_node_id": self.node_id,
                            "to_node_id": pid,
                            "mesh_id": self.mesh_id,
                            **self._local_key_fields(),
                            "nonce": nonce,
                        },
                    ),
                )
                for c_addr in eff_cands:
                    self._raw_send(pkt, (str(c_addr[0]), int(c_addr[1])))
                rem = max(0.05, min(per_round, deadline - time.monotonic()))
                try:
                    await asyncio.wait_for(ev.wait(), timeout=rem)
                    break
                except TimeoutError:
                    if time.monotonic() >= deadline or idx == rounds - 1:
                        break
            with self._lock:
                direct = self._direct_peers.get(pid)
            if direct is None and time.monotonic() + 0.25 < deadline:
                v4_cands = [
                    (str(c_ip), int(c_p))
                    for c_ip, c_p in eff_cands
                    if ":" not in str(c_ip) and 1 <= int(c_p) <= 65535
                ]
                with self._lock:
                    my_nat = self._last_nat_profile.nat_type if self._last_nat_profile is not None else ""
                inferred_stride = estimate_port_stride(v4_cands)
                if v4_cands and (my_nat == "symmetric" or inferred_stride is not None):
                    def _is_pub_v4(ip_s: str) -> bool:
                        try:
                            o = ipaddress.ip_address(ip_s)
                            return o.version == 4 and not (o.is_private or o.is_loopback or o.is_link_local or o.is_reserved)
                        except ValueError:
                            return False
                    pub_v4 = [c for c in v4_cands if _is_pub_v4(c[0])]
                    base_ip, base_port = (pub_v4[-1] if pub_v4 else v4_cands[-1])
                    rem_bday = max(0.3, deadline - time.monotonic())
                    direct = await self.birthday_punch_peer(
                        pid,
                        base_ip,
                        base_port,
                        stride=inferred_stride,
                        socket_count=8,
                        target_ports=12,
                        timeout_s=min(1.0, rem_bday),
                    )
            return direct
        finally:
            with self._lock:
                evs = self._punch_events.get(pid)
                if evs is not None:
                    evs.discard(ev)
                    if not evs:
                        self._punch_events.pop(pid, None)

    async def birthday_punch_peer(
        self,
        peer_node_id: str,
        target_ip: str,
        base_port: int,
        *,
        stride: int | None = None,
        socket_count: int = 16,
        target_ports: int = 16,
        timeout_s: float = 2.0,
    ) -> _DirectPeerRoute | None:
        """Bounded coordinated birthday-attack multi-socket UDP hole punching for symmetric NATs."""
        pid = str(peer_node_id or "").strip()
        ip_str = str(target_ip or "").strip()
        if not pid or pid == self.node_id or not ip_str:
            return None
        try:
            ip_obj = ipaddress.ip_address(ip_str)
        except ValueError:
            return None
        if (
            ip_obj.version != 4
            or ip_obj.is_unspecified
            or ip_obj.is_multicast
            or ip_obj.is_link_local
            or str(ip_obj) == "255.255.255.255"
            or any(ip_obj in net for net in _BLOCKED_CANDIDATE_NETS)
        ):
            return None
        bp = int(base_port)
        if not (1 <= bp <= 65535):
            return None
        if not await self._is_authorized_peer(pid):
            return None
        if self.local_port <= 0:
            await self.start()

        now_m = time.monotonic()
        with self._lock:
            existing = self._direct_peers.get(pid)
            if existing is not None:
                return existing
            if (now_m - self._birthday_last_attempt.get(pid, -1e9)) < self._birthday_cooldown_s:
                return None
            self._birthday_last_attempt[pid] = now_m
            self._birthday_punches_attempted += 1
            main_t4 = self._transport4

        n_socks = max(1, min(24, int(socket_count)))
        n_ports = max(1, min(32, int(target_ports)))
        cand_ports: list[int] = [bp]
        if stride is not None and int(stride) != 0 and abs(int(stride)) <= 64:
            st_step = int(stride)
            for idx in range(1, n_ports):
                p = bp + st_step * idx
                if 1 <= p <= 65535 and p not in cand_ports:
                    cand_ports.append(p)
        else:
            for offset in range(1, n_ports):
                for sign in (1, -1):
                    p = bp + offset * sign
                    if 1 <= p <= 65535 and p not in cand_ports:
                        cand_ports.append(p)
                    if len(cand_ports) >= n_ports:
                        break
                if len(cand_ports) >= n_ports:
                    break
        cand_ports = cand_ports[:n_ports]

        loop = asyncio.get_running_loop()
        ephemeral_transports: list[asyncio.DatagramTransport] = []
        ev = asyncio.Event()
        with self._lock:
            self._punch_events.setdefault(pid, set()).add(ev)
        try:
            for _ in range(n_socks):
                try:
                    t, _proto = await loop.create_datagram_endpoint(
                        lambda: _P2PDatagramProtocol(self, is_ipv6=False),
                        local_addr=("0.0.0.0", 0),
                    )
                    ephemeral_transports.append(t)
                except OSError:
                    break
            send_socks = [t for t in (main_t4, *ephemeral_transports) if t is not None]
            if not send_socks:
                return None

            deadline = time.monotonic() + max(0.25, float(timeout_s))
            for r_idx in range(2):
                nonce = secrets.token_hex(8)
                now_n = time.monotonic()
                with self._lock:
                    while len(self._punch_nonces) >= _MAX_PUNCH_NONCES:
                        self._punch_nonces.pop(next(iter(self._punch_nonces)), None)
                    self._punch_nonces[nonce] = (pid, now_n)
                pkt = _encode_packet(
                    _PKT_PUNCH,
                    self._sign_packet_body(
                        pid,
                        _PKT_PUNCH,
                        {
                            "from_node_id": self.node_id,
                            "to_node_id": pid,
                            "mesh_id": self.mesh_id,
                            **self._local_key_fields(),
                            "nonce": nonce,
                        },
                    ),
                )
                for p_idx, tgt_p in enumerate(cand_ports):
                    sock_tx = send_socks[(p_idx + r_idx) % len(send_socks)]
                    try:
                        sock_tx.sendto(pkt, (ip_str, tgt_p))
                        with self._lock:
                            self._pkts_sent += 1
                    except OSError:
                        continue
                rem = max(0.05, (deadline - time.monotonic()) * (0.5 if r_idx == 0 else 1.0))
                try:
                    await asyncio.wait_for(ev.wait(), timeout=rem)
                    break
                except TimeoutError:
                    if time.monotonic() >= deadline:
                        break
            with self._lock:
                route = self._direct_peers.get(pid)
                if route is not None:
                    self._birthday_punches_succeeded += 1
                return route
        finally:
            with self._lock:
                active_eph = set(self._addr_transports.values())
                for t in ephemeral_transports:
                    if t in active_eph:
                        self._ephemeral_transports.add(t)
                evs = self._punch_events.get(pid)
                if evs is not None:
                    evs.discard(ev)
                    if not evs:
                        self._punch_events.pop(pid, None)
            for t in ephemeral_transports:
                if t not in active_eph:
                    with contextlib.suppress(Exception):
                        t.close()

    async def _send_reliable_wrapper(
        self,
        next_hop_node_id: str,
        addr: tuple[str, int],
        wrapper: dict[str, Any],
        *,
        timeout_s: float = 5.0,
        priority: int = PRIORITY_INTERACTIVE,
    ) -> bool:
        raw = json.dumps(wrapper, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(raw) > _MAX_MSG_BYTES:
            return False
        chunks = [raw[i : i + MAX_CHUNK_BYTES] for i in range(0, len(raw), MAX_CHUNK_BYTES)] or [b""]
        msg_id = str(wrapper.get("msg_id") or "") or f"m_{secrets.token_hex(8)}"
        total = len(chunks)
        events: list[asyncio.Event] = []
        nack_ev = asyncio.Event()
        expected_hop_target = str(wrapper.get("target") or "").strip() if wrapper.get("kind") == "hop" else ""
        with self._lock:
            for idx in range(total):
                ev = asyncio.Event()
                self._ack_events[(next_hop_node_id, msg_id, idx)] = ev
                events.append(ev)
            self._hop_nack_events[(next_hop_node_id, msg_id)] = (expected_hop_target, nack_ev)
            route = self._direct_peers.get(next_hop_node_id)
            cwnd = max(_MIN_CWND, min(_MAX_CWND, route.cwnd if route is not None else _INITIAL_CWND))

        with self._lock:
            use_binary = next_hop_node_id in self._peer_bin_capable

        def _send_chunk(idx: int) -> None:
            mac_key = self._peer_mac_key(next_hop_node_id) if use_binary else None
            if use_binary and mac_key is not None and len(msg_id.encode("utf-8")) <= 255:
                pkt = _encode_binary_data_packet(
                    from_node_id=self.node_id,
                    to_node_id=next_hop_node_id,
                    mesh_id=self.mesh_id,
                    msg_id=msg_id,
                    chunk_idx=idx,
                    total_chunks=total,
                    chunk=chunks[idx],
                    mac_key=mac_key,
                )
            else:
                pkt = _encode_packet(
                    _PKT_DATA,
                    self._sign_packet_body(
                        next_hop_node_id,
                        _PKT_DATA,
                        {
                            "from_node_id": self.node_id,
                            "to_node_id": next_hop_node_id,
                            "mesh_id": self.mesh_id,
                            "msg_id": msg_id,
                            "chunk_idx": idx,
                            "total_chunks": total,
                            "chunk_b64": base64.b64encode(chunks[idx]).decode("ascii"),
                        },
                    ),
                )
            self._raw_send(pkt, addr)

        in_flight: dict[int, tuple[float, int]] = {}
        in_flight_tasks: dict[int, asyncio.Task[Any]] = {}
        nack_task: asyncio.Task[Any] | None = None
        next_unsent = 0
        acks_since_growth = 0
        last_loss_epoch = 0.0
        deadline = time.monotonic() + max(0.5, float(timeout_s))

        try:
            nack_task = asyncio.create_task(nack_ev.wait())
            while (next_unsent < total or in_flight) and time.monotonic() < deadline and not nack_ev.is_set():
                now_m = time.monotonic()
                acked_ids = [idx for idx in in_flight if events[idx].is_set()]
                if acked_ids:
                    first_rtts: list[float] = []
                    for idx in acked_ids:
                        sent_at, send_count = in_flight.pop(idx)
                        t = in_flight_tasks.pop(idx, None)
                        if t is not None and not t.done():
                            t.cancel()
                            with contextlib.suppress(asyncio.CancelledError):
                                await t
                        if send_count == 1:
                            first_rtts.append(max(0.1, (now_m - sent_at) * 1000.0))
                        acks_since_growth += 1
                        if acks_since_growth >= cwnd:
                            cwnd = min(_MAX_CWND, cwnd + 1)
                            acks_since_growth = 0
                    if first_rtts:
                        with self._lock:
                            cur = self._direct_peers.get(next_hop_node_id)
                            if cur is not None:
                                for sample in first_rtts:
                                    cur.update_rtt(sample)

                with self._lock:
                    peer_rwnd = int(self._peer_rwnd.get(next_hop_node_id, _MAX_PENDING_REASSEMBLY))
                eff_cwnd = cwnd
                if priority >= PRIORITY_BULK and peer_rwnd < 16:
                    eff_cwnd = min(cwnd, max(2, peer_rwnd // 2))
                elif priority >= PRIORITY_INTERACTIVE and peer_rwnd < 8:
                    eff_cwnd = min(cwnd, max(4, peer_rwnd))

                if (
                    priority >= PRIORITY_BULK
                    and peer_rwnd < 8
                    and len(in_flight) >= eff_cwnd
                    and next_unsent < total
                ):
                    rem_t = max(0.0, deadline - time.monotonic())
                    if rem_t > 0.002:
                        with self._lock:
                            self._backpressure_yields += 1
                        await asyncio.sleep(min(0.015, rem_t))

                while next_unsent < total and len(in_flight) < eff_cwnd:
                    idx = next_unsent
                    next_unsent += 1
                    sent_m = time.monotonic()
                    in_flight[idx] = (sent_m, 1)
                    in_flight_tasks[idx] = asyncio.create_task(events[idx].wait())
                    _send_chunk(idx)

                with self._lock:
                    cur = self._direct_peers.get(next_hop_node_id)
                    base_rto = cur.compute_rto_s() if cur is not None else 0.25

                now_m = time.monotonic()
                expired = [
                    idx
                    for idx, (sent_at, cnt) in in_flight.items()
                    if (now_m - sent_at) >= min(_MAX_RTO_S, base_rto * (1.7 ** (cnt - 1)))
                ]
                if expired:
                    if (now_m - last_loss_epoch) >= base_rto:
                        cwnd = max(_MIN_CWND, cwnd // 2)
                        last_loss_epoch = now_m
                        acks_since_growth = 0
                    for idx in expired:
                        _prev_sent, prev_cnt = in_flight[idx]
                        in_flight[idx] = (now_m, prev_cnt + 1)
                        _send_chunk(idx)
                    with self._lock:
                        self._retransmits += len(expired)

                if not in_flight:
                    break

                next_wakeup = min(
                    sent_at + min(_MAX_RTO_S, base_rto * (1.7 ** (cnt - 1)))
                    for sent_at, cnt in in_flight.values()
                )
                rem_deadline = deadline - time.monotonic()
                if rem_deadline <= 0:
                    break
                wait_s = max(0.01, min(rem_deadline, next_wakeup - time.monotonic()))
                wait_set = list(in_flight_tasks.values())
                if nack_task is not None and not nack_task.done():
                    wait_set.append(nack_task)
                await asyncio.wait(
                    wait_set,
                    timeout=wait_s,
                    return_when=asyncio.FIRST_COMPLETED,
                )

            return (not nack_ev.is_set()) and all(ev.is_set() for ev in events)
        finally:
            pending_tasks = list(in_flight_tasks.values())
            if nack_task is not None:
                pending_tasks.append(nack_task)
            for t in pending_tasks:
                if not t.done():
                    t.cancel()
            if pending_tasks:
                await asyncio.gather(*pending_tasks, return_exceptions=True)
            with self._lock:
                self._hop_nack_events.pop((next_hop_node_id, msg_id), None)
                for idx in range(total):
                    self._ack_events.pop((next_hop_node_id, msg_id, idx), None)
                cur = self._direct_peers.get(next_hop_node_id)
                if cur is not None:
                    cur.cwnd = cwnd

    @staticmethod
    def _infer_envelope_priority(envelope: dict[str, Any], explicit_priority: int | None) -> int:
        if isinstance(explicit_priority, int) and not isinstance(explicit_priority, bool):
            return max(PRIORITY_CONTROL, min(PRIORITY_BULK, explicit_priority))
        raw_p = envelope.get("priority")
        if isinstance(raw_p, int) and not isinstance(raw_p, bool):
            return max(PRIORITY_CONTROL, min(PRIORITY_BULK, raw_p))
        ct_len = len(str(envelope.get("ciphertext") or envelope.get("payload") or ""))
        if ct_len > 16_384:
            return PRIORITY_BULK
        hint = str(envelope.get("path") or envelope.get("kind") or "")
        if "/chunks/" in hint:
            return PRIORITY_BULK
        if "/continuity/" in hint or "/events/" in hint:
            return PRIORITY_CONTROL
        return PRIORITY_INTERACTIVE

    async def send_envelope(
        self,
        envelope: dict[str, Any],
        *,
        timeout_s: float = 5.0,
        priority: int | None = None,
    ) -> bool:
        """Deliver an E2EE envelope via direct punched UDP or 1-hop zero-knowledge Peer-Hop bounce."""
        target = str(envelope.get("to_node_id") or "").strip()
        if not target or target == self.node_id:
            return False
        if not await self._is_authorized_peer(target):
            return False
        eff_prio = self._infer_envelope_priority(envelope, priority)

        with self._lock:
            self._priority_sent[eff_prio] = self._priority_sent.get(eff_prio, 0) + 1
            direct = self._direct_peers.get(target)
            cands = list(self._candidates.get(target, []))
            hop_peers = [r for nid, r in self._direct_peers.items() if nid != target]

        if direct is None and cands:
            direct = await self.punch_peer(target, cands, timeout_s=min(1.5, float(timeout_s) * 0.4), rounds=2)

        if direct is not None:
            ok = await self._send_reliable_wrapper(
                target,
                direct.addr,
                {"kind": "direct", "envelope": envelope},
                timeout_s=timeout_s,
                priority=eff_prio,
            )
            if ok:
                with self._lock:
                    cur = self._direct_peers.get(target)
                    if cur is not None:
                        cur.consecutive_failures = 0
                        cur.last_seen_at = time.time()
                return True
            with self._lock:
                cur = self._direct_peers.get(target)
                if cur is not None:
                    cur.consecutive_failures += 1
                    if (
                        cur.consecutive_failures >= _DIRECT_ROUTE_MAX_FAILURES
                        or (time.time() - cur.last_seen_at) > _DIRECT_ROUTE_STALE_S
                    ):
                        self._direct_peers.pop(target, None)
                        self._stale_routes_evicted += 1

        # Fallback: 1-hop zero-knowledge E2EE bounce scored by neighbor reachability, RTT, jitter & failures
        now_m = time.monotonic()
        with self._lock:
            neighbor_snap = {
                nid: (ts_m, set(nset))
                for nid, (ts_m, nset) in self._peer_neighbors.items()
                if (now_m - ts_m) <= 120.0
            }
        now_w = time.time()

        def _hop_score(route_obj: _DirectPeerRoute) -> tuple[int, float]:
            rec = neighbor_snap.get(route_obj.node_id)
            knows_target = 0 if (rec is not None and target in rec[1]) else 1
            stale_pen = 500.0 if (now_w - route_obj.last_seen_at) > 45.0 else 0.0
            score = route_obj.rtt_ms + (4.0 * route_obj.rttvar_ms) + (200.0 * route_obj.consecutive_failures) + stale_pen
            return (knows_target, score)

        hop_peers.sort(key=_hop_score)
        for intermediary in hop_peers:
            if not await self._is_authorized_peer(intermediary.node_id):
                continue
            hop_mid = f"h_{secrets.token_hex(8)}"
            ok = await self._send_reliable_wrapper(
                intermediary.node_id,
                intermediary.addr,
                {
                    "kind": "hop",
                    "hop": 0,
                    "msg_id": hop_mid,
                    "origin": self.node_id,
                    "target": target,
                    "envelope": envelope,
                },
                timeout_s=timeout_s,
                priority=eff_prio,
            )
            if ok:
                self._maybe_schedule_dcutr(target, intermediary.node_id)
                return True
        return False

    async def _maybe_renew_nat_mapping(self) -> None:
        if os.environ.get("OPENPROGRAM_P2P_DISABLE_UPNP", "").strip().lower() in {"1", "true", "yes", "on"}:
            return
        now_m = time.monotonic()
        with self._lock:
            if (now_m - self._last_nat_renewal_at) < self._nat_renewal_interval_s:
                return
            lp4 = int(self._port4 or 0)
            prev_prof = self._last_nat_profile
            self._last_nat_renewal_at = now_m
        if lp4 <= 0:
            return
        lan_v4 = (
            prev_prof.lan_ipv4
            if prev_prof is not None and prev_prof.lan_ipv4
            else await asyncio.to_thread(_p2p_nat.discover_lan_ipv4)
        )
        if not _p2p_nat.is_rfc1918_ip(lan_v4):
            return
        prev_ext_port = int(prev_prof.upnp_external_port or 0) if prev_prof is not None else 0
        req_ext = prev_ext_port or (int(prev_prof.mapped_port or 0) if prev_prof is not None else 0) or lp4
        with self._lock:
            self._nat_renewals_attempted += 1
        try:
            res = await asyncio.wait_for(
                _p2p_nat.renew_port_mapping_async(
                    lan_v4,
                    lp4,
                    external_port=req_ext,
                    lease_duration_s=3600,
                    timeout_s=1.0,
                ),
                timeout=1.5,
            )
        except Exception:
            return
        if not res.get("ok"):
            return
        new_ext_port = int(res.get("external_port") or 0)
        new_ext_ip = str(res.get("external_ip") or "")
        with self._lock:
            self._nat_renewals_succeeded += 1
            if self._last_nat_profile is not None:
                self._last_nat_profile.upnp_external_port = new_ext_port
                if new_ext_ip:
                    self._last_nat_profile.upnp_external_ip = new_ext_ip
                updated_prof = self._last_nat_profile
            else:
                updated_prof = None
        if updated_prof is not None and new_ext_port > 0 and new_ext_port != prev_ext_port:
            with contextlib.suppress(Exception):
                await self.notify_endpoint_change(updated_prof, include_known_peers=True)

    async def check_network_roam(self) -> bool:
        """Detect local IPv4/IPv6 interface changes and trigger NAT re-probe + peer re-punching."""
        loop = asyncio.get_running_loop()
        async with self._get_roam_lock(loop):
            fp = await asyncio.to_thread(_local_interface_fingerprint)
            now_m = time.monotonic()
            with self._lock:
                if self._last_iface_fingerprint is None:
                    self._last_iface_fingerprint = fp
                    return False
                if fp == self._last_iface_fingerprint:
                    return False
                if (now_m - self._last_roam_monotonic) < _ROAM_DEBOUNCE_S:
                    return False
                self._last_iface_fingerprint = fp
                self._roam_events += 1
                self._last_roam_at = time.time()
                self._last_roam_monotonic = now_m
                direct_ids = list(self._direct_peers.keys())

            prof: NatProfile | None = None
            try:
                prof = await self.probe_nat_on_socket(timeout_s=1.2)
            except Exception:
                _log.debug("network roam NAT probe failed", exc_info=True)
            for start_i in range(0, len(direct_ids), 16):
                await asyncio.gather(
                    *(self.punch_peer(pid, timeout_s=1.2, rounds=2) for pid in direct_ids[start_i : start_i + 16]),
                    return_exceptions=True,
                )
            if prof is not None:
                try:
                    await self.notify_endpoint_change(prof, include_known_peers=True, force=True)
                except Exception:
                    _log.debug("network roam endpoint notification failed", exc_info=True)
            tcp_tr = self.channel.get_p2p_tcp_transport() if hasattr(self.channel, "get_p2p_tcp_transport") else None
            if tcp_tr is not None and hasattr(tcp_tr, "on_network_roam"):
                with contextlib.suppress(Exception):
                    await tcp_tr.on_network_roam()
            return True

    async def _keepalive_loop(self) -> None:
        while True:
            await asyncio.sleep(self._keepalive_interval_s)
            try:
                await self.check_network_roam()
            except Exception:
                _log.debug("keepalive roam check failed", exc_info=True)
            with self._lock:
                peers = list(self._direct_peers.values())
            for route in peers:
                self._send_keepalive_ping(route.node_id, route.addr)
            await self._maybe_renew_nat_mapping()

    async def _handle_gossip_envelope(
        self,
        *,
        origin: str,
        allow_loopback: bool,
        env: dict[str, Any],
    ) -> None:
        """Process E2EE UDP endpoint gossip carrying verified direct/NAT candidates."""
        if not origin or origin == self.node_id or not await self._is_authorized_peer(origin):
            return
        try:
            plaintext = self.channel.crypto.decrypt_envelope(env)
            payload = _json_loads_strict(plaintext)
        except Exception:
            _log.debug("P2P gossip envelope decrypt failed from %s", origin, exc_info=True)
            return
        if not isinstance(payload, dict) or str(payload.get("op") or "") != "gossip.endpoints":
            return
        raw_ts = payload.get("ts")
        if isinstance(raw_ts, bool) or not isinstance(raw_ts, (int, float)):
            return
        f_ts = float(raw_ts)
        if not math.isfinite(f_ts) or abs(time.time() - f_ts) > _PUNCH_TS_MAX_SKEW_S:
            return

        now_m = time.monotonic()
        with self._lock:
            if (now_m - self._gossip_inbound_last.get(origin, -1e9)) < self._gossip_cooldown_s:
                self._gossip_throttled += 1
                return
            self._gossip_inbound_last[origin] = now_m

        eff_allow_lb = bool(allow_loopback)
        merged_count = 0
        own_cands = _filter_gossip_candidates(payload.get("candidates"), allow_loopback=eff_allow_lb)
        if own_cands:
            self.register_peer_candidates(origin, own_cands, merge=True)
            merged_count += len(own_cands)

        raw_peers = payload.get("peers")
        if isinstance(raw_peers, dict):
            for raw_pid, cand_list in list(raw_peers.items())[:_MAX_GOSSIP_PEERS]:
                pid = str(raw_pid or "").strip()
                if not pid or pid == self.node_id or pid == origin:
                    continue
                if not await self._is_authorized_peer(pid):
                    continue
                cands = _filter_gossip_candidates(cand_list, allow_loopback=eff_allow_lb)
                if cands:
                    self.register_peer_candidates(pid, cands, merge=True)
                    merged_count += len(cands)

        with self._lock:
            self._gossip_received += 1
            self._gossip_candidates_merged += merged_count
            raw_neigh = payload.get("direct_neighbors")
            if isinstance(raw_neigh, list):
                neigh_set = {
                    str(x).strip()
                    for x in raw_neigh[:16]
                    if isinstance(x, str) and str(x).strip() and str(x).strip() != origin
                }
                if origin not in self._peer_neighbors and len(self._peer_neighbors) >= _MAX_CANDIDATE_PEERS:
                    oldest_n = next(iter(self._peer_neighbors))
                    self._peer_neighbors.pop(oldest_n, None)
                self._peer_neighbors[origin] = (now_m, neigh_set)

    async def gossip_endpoints_to_peers(
        self,
        *,
        peer_node_ids: list[str] | None = None,
        include_known_peers: bool = True,
        timeout_s: float = 1.5,
    ) -> dict[str, Any]:
        """Broadcast E2EE endpoint candidates over live UDP routes so peers discover routes serverless."""
        my_cands = self.local_candidates()[:_MAX_GOSSIP_CANDS]
        with self._lock:
            direct_items = list(self._direct_peers.items())
            cand_map = {k: list(v) for k, v in self._candidates.items()}
        target_filter = {str(p).strip() for p in peer_node_ids} if peer_node_ids else None
        targets = [
            (pid, route)
            for pid, route in direct_items
            if target_filter is None or pid in target_filter
        ][:16]
        if not targets:
            return {"sent": 0, "targets": []}

        send_coros: list[Any] = []
        send_pids: list[str] = []
        ts_val = round(time.time(), 6)
        eff_timeout = max(0.2, float(timeout_s))
        for recipient_id, route in targets:
            allow_lb = _is_loopback_ip(route.addr[0])
            self_cands_for_peer = _filter_gossip_candidates(my_cands, allow_loopback=allow_lb)
            peers_payload: dict[str, list[list[Any]]] = {}
            if include_known_peers:
                for other_id, other_route in direct_items:
                    if other_id == recipient_id or len(peers_payload) >= _MAX_GOSSIP_PEERS:
                        continue
                    combined = [other_route.addr] + list(cand_map.get(other_id, ()))
                    filtered = _filter_gossip_candidates(combined, allow_loopback=allow_lb)
                    if filtered:
                        peers_payload[other_id] = [[ip, p] for ip, p in filtered]
            if not self_cands_for_peer and not peers_payload:
                continue
            payload_bytes = json.dumps(
                {
                    "op": "gossip.endpoints",
                    "ts": ts_val,
                    "candidates": [[ip, p] for ip, p in self_cands_for_peer],
                    "peers": peers_payload,
                    "direct_neighbors": [
                        other_id for other_id, _other_route in direct_items if other_id != recipient_id
                    ][:16],
                },
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode("utf-8")
            try:
                env = self.channel.crypto.encrypt_envelope(recipient_id, payload_bytes, kind="gossip.endpoints")
            except Exception:
                continue
            send_pids.append(recipient_id)
            send_coros.append(
                self._send_reliable_wrapper(
                    recipient_id,
                    route.addr,
                    {"kind": "direct", "envelope": env},
                    timeout_s=eff_timeout,
                )
            )
        if not send_coros:
            return {"sent": 0, "targets": []}
        results = await asyncio.gather(*send_coros, return_exceptions=True)
        delivered = [pid for pid, ok in zip(send_pids, results) if ok is True]
        if delivered:
            with self._lock:
                self._gossip_sent += len(delivered)
        return {"sent": len(delivered), "targets": delivered}

    async def probe_better_route(
        self,
        peer_node_id: str,
        candidates: list[tuple[str, int]] | None = None,
        *,
        timeout_s: float = 1.0,
    ) -> _DirectPeerRoute | None:
        """Probe alternate candidate paths and auto-promote a substantially faster verified route."""
        pid = str(peer_node_id or "").strip()
        if not pid or not await self._is_authorized_peer(pid):
            return None
        with self._lock:
            cur = self._direct_peers.get(pid)
            cur_addr = cur.addr if cur is not None else None
            merged = list(candidates or []) + list(self._candidates.get(pid, []))
        sanitized = _sanitize_candidates(merged)
        alts = [c for c in sanitized if c != cur_addr][:6]
        if not alts:
            return cur
        wait_events: list[asyncio.Event] = []
        for cand in alts:
            ev = asyncio.Event()
            if self._send_keepalive_ping(pid, cand, event=ev, probe=True) is not None:
                wait_events.append(ev)
        if wait_events:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(
                    asyncio.gather(*(e.wait() for e in wait_events)),
                    timeout=max(0.05, float(timeout_s)),
                )
        with self._lock:
            return self._direct_peers.get(pid)

    async def probe_all_better_routes(
        self,
        *,
        timeout_s: float = 0.8,
        max_peers: int = 16,
        force: bool = False,
    ) -> dict[str, Any]:
        """Concurrently probe alternate candidates for all active peers with unprobed paths."""
        now_m = time.monotonic()
        cap = max(1, min(64, int(max_peers)))
        targets: list[str] = []
        before: dict[str, tuple[tuple[str, int], float]] = {}
        with self._lock:
            for pid, route in self._direct_peers.items():
                if len(targets) >= cap:
                    break
                if not force and (now_m - self._multipath_last_probe.get(pid, -1e9)) < self._multipath_probe_cooldown_s:
                    continue
                sanitized = _sanitize_candidates(self._candidates.get(pid, []))
                if not any(c != route.addr for c in sanitized):
                    continue
                self._multipath_last_probe[pid] = now_m
                targets.append(pid)
                before[pid] = (route.addr, route.rtt_ms)
        if not targets:
            return {"probed": 0, "upgraded": 0, "peers": {}}

        await asyncio.gather(
            *(self.probe_better_route(pid, timeout_s=timeout_s) for pid in targets),
            return_exceptions=True,
        )
        upgraded = 0
        peers_summary: dict[str, dict[str, Any]] = {}
        with self._lock:
            for pid in targets:
                before_addr, before_rtt = before[pid]
                after = self._direct_peers.get(pid)
                changed = after is not None and after.addr != before_addr
                if changed:
                    upgraded += 1
                peers_summary[pid] = {
                    "upgraded": changed,
                    "before_ip": before_addr[0],
                    "before_port": before_addr[1],
                    "before_rtt_ms": before_rtt,
                    "ip": after.addr[0] if after is not None else None,
                    "port": after.addr[1] if after is not None else None,
                    "rtt_ms": after.rtt_ms if after is not None else None,
                }
        return {"probed": len(targets), "upgraded": upgraded, "peers": peers_summary}

    async def probe_nat_on_socket(
        self,
        *,
        stun_servers: tuple[tuple[str, int], ...] | list[tuple[str, int]] | None = None,
        timeout_s: float = 2.0,
    ) -> NatProfile:
        """Probe NAT & mapped external port directly on the bound P2P UDP hole-punch socket."""
        if self.local_port <= 0:
            await self.start()
        loop = asyncio.get_running_loop()
        with self._lock:
            t4 = self._transport4
            lp4 = self._port4
            lp6 = self._port6
            lp = lp4 or lp6
        servers = tuple(_p2p_nat.rank_stun_servers(stun_servers if stun_servers is not None else default_stun_servers()))
        if _p2p_nat._stun_query_once_sync is not _ORIG_STUN_QUERY_FN:
            profile = await _p2p_nat.probe_nat_profile_async(
                local_port=int(lp4),
                stun_servers=servers,
                timeout_s=timeout_s,
            )
            if profile.local_ipv6_port is None:
                profile = replace(profile, local_ipv6_port=int(lp6))
            with self._lock:
                self._last_nat_profile = profile
            return profile

        lan_v4, global_v6 = await asyncio.gather(
            asyncio.to_thread(_p2p_nat.discover_lan_ipv4),
            asyncio.to_thread(_p2p_nat.discover_global_ipv6_addresses),
        )
        results: list[tuple[str, int, float]] = []

        if t4 is not None and servers:
            async def _query_one(host: str, port: int) -> tuple[str, int, tuple[str, int, float] | None]:
                try:
                    infos = await asyncio.wait_for(
                        loop.getaddrinfo(host, int(port), family=socket.AF_INET, type=socket.SOCK_DGRAM),
                        timeout=min(1.0, max(0.2, float(timeout_s))),
                    )
                except (OSError, TimeoutError):
                    return host, int(port), None
                if not infos:
                    return host, int(port), None
                af_ip, af_port = infos[0][4][0], int(infos[0][4][1])
                req, tid = build_stun_binding_request()
                fut: asyncio.Future[tuple[str, int]] = loop.create_future()
                with self._lock:
                    self._stun_pending[tid] = (loop, fut)
                t0 = time.monotonic()
                try:
                    t4.sendto(req, (str(af_ip), af_port))
                    mapped_ip, mapped_port = await asyncio.wait_for(fut, timeout=max(0.2, float(timeout_s)))
                    rtt_ms = round((time.monotonic() - t0) * 1000.0, 2)
                    return host, int(port), (mapped_ip, int(mapped_port), rtt_ms)
                except (OSError, TimeoutError):
                    return host, int(port), None
                finally:
                    with self._lock:
                        self._stun_pending.pop(tid, None)

            pending = {asyncio.create_task(_query_one(h, p)) for h, p in servers}
            quorum_deadline: float | None = None
            try:
                while pending:
                    wait_to = (
                        max(0.02, quorum_deadline - time.monotonic())
                        if quorum_deadline is not None
                        else max(0.3, float(timeout_s) + 0.2)
                    )
                    done, pending = await asyncio.wait(
                        pending,
                        timeout=wait_to,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    if not done:
                        break
                    for task in done:
                        try:
                            s_host, s_port, res = task.result()
                        except Exception:
                            continue
                        if res is not None:
                            results.append(res)
                            _p2p_nat.record_stun_server_outcome(s_host, s_port, rtt_ms=res[2], ok=True)
                            if len(results) >= 2 and quorum_deadline is None:
                                quorum_deadline = time.monotonic() + 0.15
                        else:
                            _p2p_nat.record_stun_server_outcome(s_host, s_port, ok=False)
                    if len(results) >= 3 or (quorum_deadline is not None and time.monotonic() >= quorum_deadline):
                        break
            finally:
                for rem in pending:
                    rem.cancel()
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)

        nat_type = classify_nat_type(
            lan_ipv4=lan_v4,
            local_port=int(lp4),
            stun_results=results,
            global_ipv6=tuple(global_v6),
        )
        best = min(results, key=lambda item: item[2]) if results else None
        obs = tuple((str(r[0]), int(r[1])) for r in results)
        cgnat, double_nat, mapping_behavior = _derive_nat_diagnostics(
            nat_type=nat_type,
            lan_ipv4=lan_v4,
            results=results,
        )
        upnp_ip = ""
        upnp_port = 0
        disable_upnp = os.environ.get("OPENPROGRAM_P2P_DISABLE_UPNP", "").strip().lower() in {"1", "true", "yes", "on"}
        if not disable_upnp and lp4 > 0 and _p2p_nat.is_rfc1918_ip(lan_v4) and nat_type in {"cone", "symmetric"}:
            with contextlib.suppress(Exception):
                mapped = await asyncio.wait_for(
                    _p2p_nat.auto_map_router_port_async(
                        lan_v4,
                        int(lp4),
                        external_port=int(best[1]) if best else int(lp4),
                        timeout_s=0.6,
                    ),
                    timeout=0.8,
                )
                if mapped is not None:
                    upnp_port = int(mapped[1] or 0)
                    upnp_ip = mapped[0] or (best[0] if best else "")
        profile = NatProfile(
            local_port=int(lp4),
            lan_ipv4=lan_v4,
            global_ipv6=tuple(global_v6),
            local_ipv6_port=int(lp6),
            mapped_ip=best[0] if best else "",
            mapped_port=int(best[1]) if best else 0,
            nat_type=nat_type,
            upnp_external_ip=upnp_ip,
            upnp_external_port=upnp_port,
            stun_rtt_ms=best[2] if best else None,
            stun_observations=obs,
            port_stride=estimate_port_stride(obs),
            cgnat_detected=cgnat,
            double_nat=double_nat,
            mapping_behavior=mapping_behavior,
            probed_at=time.time(),
        )
        with self._lock:
            self._last_nat_profile = profile
        return profile

    def publish_local_endpoints_to_crdt(
        self,
        nat_profile: NatProfile,
        *,
        store: MeshStateStore | None = None,
    ) -> dict[str, Any]:
        """Publish this node's P2P endpoints & pubkey into decentralized Mesh CRDT KV."""
        st = store or self.channel.store()
        with self._lock:
            self._last_nat_profile = nat_profile
            self._last_published_nat_sig = _nat_endpoint_signature(nat_profile)
        tcp_tr = self.channel.get_p2p_tcp_transport() if hasattr(self.channel, "get_p2p_tcp_transport") else None
        tcp_cands = nat_profile.tcp_endpoint_candidates()
        if not tcp_cands and tcp_tr is not None and int(getattr(tcp_tr, "local_port", 0) or 0) > 0:
            tcp_cands = NatProfile(
                local_port=nat_profile.local_port,
                lan_ipv4=nat_profile.lan_ipv4,
                global_ipv6=nat_profile.global_ipv6,
                upnp_external_ip=nat_profile.upnp_external_ip,
                tcp_local_port=int(getattr(tcp_tr, "local_ipv4_port", 0) or getattr(tcp_tr, "local_port", 0) or 0),
                tcp_ipv6_port=int(getattr(tcp_tr, "local_ipv6_port", 0) or 0),
                tcp_router_mapped_port=int(getattr(tcp_tr, "_router_mapped_port", 0) or 0),
            ).tcp_endpoint_candidates()
        cert_pin = ""
        if tcp_tr is not None and callable(getattr(tcp_tr, "local_tls_cert_sha256", None)):
            raw_pin = str(tcp_tr.local_tls_cert_sha256() or "").strip().lower()
            if len(raw_pin) == 64:
                cert_pin = raw_pin
        doc = {
            "node_id": self.node_id,
            "mesh_id": self.mesh_id,
            **self._local_key_fields(),
            "nat_type": nat_profile.nat_type,
            "local_port": self.local_ipv4_port,
            "ipv6_port": self.local_ipv6_port,
            "candidates": nat_profile.endpoint_candidates(),
            "tcp_candidates": tcp_cands,
            **({"tls_cert_sha256": cert_pin} if cert_pin else {}),
            "updated_at": time.time(),
        }
        st.put_crdt(_DEFAULT_CRDT_NS, self.node_id, doc)
        return doc

    async def notify_endpoint_change(
        self,
        nat_profile: NatProfile,
        *,
        store: MeshStateStore | None = None,
        force: bool = False,
        include_known_peers: bool = False,
    ) -> dict[str, Any]:
        """Publish updated NAT profile to CRDT and broadcast signed keepalives on IP/port roam."""
        with self._lock:
            prev_sig = self._last_published_nat_sig
        new_sig = _nat_endpoint_signature(nat_profile)
        changed = prev_sig is not None and prev_sig != new_sig
        doc = await asyncio.to_thread(self.publish_local_endpoints_to_crdt, nat_profile, store=store)
        if changed:
            with self._lock:
                self._endpoint_changes += 1
        notified = 0
        gossip_sent = 0
        if changed or force:
            with self._lock:
                peers = list(self._direct_peers.values())
            for route in peers:
                if self._send_keepalive_ping(route.node_id, route.addr) is not None:
                    notified += 1
            if peers:
                gossip_res = await self.gossip_endpoints_to_peers(
                    include_known_peers=bool(include_known_peers),
                    timeout_s=0.6,
                )
                gossip_sent = int(gossip_res.get("sent") or 0)
        return {
            "changed": changed,
            "notified_peers": notified,
            "gossip_sent": gossip_sent,
            "crdt_record": doc,
        }

    def sync_peer_endpoints_from_crdt(self, *, store: MeshStateStore | None = None) -> int:
        """Load paired non-revoked peers' P2P endpoint candidates and X25519 keys from CRDT KV."""
        st = store or self.channel.store()
        entries = st.list_crdt(_DEFAULT_CRDT_NS)
        updated = 0
        for entry in entries:
            if entry.deleted or not isinstance(entry.value, dict):
                continue
            pid = str(entry.value.get("node_id") or entry.key or "").strip()
            if not pid or pid == self.node_id:
                continue
            if st.is_revoked(pid):
                self.evict_peer(pid)
                continue
            peer = st.get_peer(pid)
            if peer is None or peer.status == "revoked":
                continue
            pub = str(entry.value.get("pubkey_b64") or "").strip()
            ann = entry.value.get("key_announcement") if isinstance(entry.value.get("key_announcement"), dict) else None
            cur_epoch = self.channel.crypto.get_peer_epoch(pid) if hasattr(self.channel.crypto, "get_peer_epoch") else 0
            raw_epoch = ann.get("key_epoch") if ann is not None else None
            ann_epoch = raw_epoch if isinstance(raw_epoch, int) and not isinstance(raw_epoch, bool) else 0
            has_peer_crypto = hasattr(self.channel.crypto, "has_peer") and self.channel.crypto.has_peer(pid)
            if ann is not None and (not has_peer_crypto or ann_epoch > cur_epoch):
                with contextlib.suppress(Exception):
                    self.channel.register_peer_key(
                        pid,
                        pub or str(ann.get("pubkey_b64") or ""),
                        key_announcement=ann,
                        allow_rotate=True,
                    )
            elif pub and not has_peer_crypto:
                with contextlib.suppress(Exception):
                    self.channel.register_peer_key(pid, pub)
            raw_cands = entry.value.get("candidates")
            endpoints: list[tuple[str, int]] = []
            if isinstance(raw_cands, list):
                for item in raw_cands:
                    if isinstance(item, dict) and item.get("ip") and item.get("port"):
                        endpoints.append((str(item["ip"]), int(item["port"])))
            if endpoints:
                self.register_peer_candidates(pid, endpoints)
                updated += 1
        return updated

    def stats(self) -> dict[str, Any]:
        with self._lock:
            return {
                "node_id": self.node_id,
                "mesh_id": self.mesh_id,
                "local_port": self._port4 or self._port6,
                "local_ipv6_port": self._port6,
                "direct_peers": {
                    nid: {
                        "ip": r.addr[0],
                        "port": r.addr[1],
                        "rtt_ms": r.rtt_ms,
                        "rttvar_ms": r.rttvar_ms,
                        "cwnd": r.cwnd,
                        "ssthresh": r.ssthresh,
                        "last_seen_at": r.last_seen_at,
                    }
                    for nid, r in self._direct_peers.items()
                },
                "registered_candidates": {nid: len(c) for nid, c in self._candidates.items()},
                "packets_sent": self._pkts_sent,
                "packets_received": self._pkts_received,
                "peer_hop_forwards": self._peer_hop_forwards,
                "dcutr_attempts": self._dcutr_attempts,
                "dcutr_upgrades": self._dcutr_upgrades,
                "dcutr_throttled": self._dcutr_throttled,
                "route_migrations": self._route_migrations,
                "endpoint_changes": self._endpoint_changes,
                "stale_routes_evicted": self._stale_routes_evicted,
                "retransmits": self._retransmits,
                "multipath_upgrades": self._multipath_upgrades,
                "gossip_sent": self._gossip_sent,
                "gossip_received": self._gossip_received,
                "gossip_throttled": self._gossip_throttled,
                "gossip_candidates_merged": self._gossip_candidates_merged,
                "birthday_punches_attempted": self._birthday_punches_attempted,
                "birthday_punches_succeeded": self._birthday_punches_succeeded,
                "qos_stats": {
                    "priority_sent": dict(self._priority_sent),
                    "backpressure_yields": self._backpressure_yields,
                    "peer_rwnd_min": min(self._peer_rwnd.values()) if self._peer_rwnd else _MAX_PENDING_REASSEMBLY,
                },
                "nat_renewals_attempted": self._nat_renewals_attempted,
                "nat_renewals_succeeded": self._nat_renewals_succeeded,
                "roam_events": self._roam_events,
                "last_roam_at": self._last_roam_at,
                "stream_stats": {
                    "streams_sent": self._streams_sent,
                    "streams_received": self._streams_received,
                    "stream_bytes_sent": self._stream_bytes_sent,
                    "stream_bytes_received": self._stream_bytes_received,
                    "active_rx_streams": len(self._stream_rx),
                    "active_tx_streams": len(self._stream_tx),
                    "aead_stream_enabled": hasattr(getattr(self.channel, "crypto", None), "encrypt_stream_chunk"),
                },
                "nat_profile": self._last_nat_profile.to_dict() if self._last_nat_profile is not None else None,
            }


__all__ = [
    "MAX_CHUNK_BYTES",
    "PRIORITY_BULK",
    "PRIORITY_CONTROL",
    "PRIORITY_INTERACTIVE",
    "P2PUDPTransport",
]
