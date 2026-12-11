"""RFC 5766 / 8656 async TURN/TURNS relay client for symmetric NAT traversal."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import ipaddress
import logging
import os
import secrets
import socket
import ssl
import struct
import time
from typing import Any
from urllib.parse import parse_qs, urlsplit

from openprogram.operations.mesh.p2p_nat import configured_turn_ice_server

_log = logging.getLogger(__name__)

_STUN_MAGIC_COOKIE = 0x2112A442
_ALLOCATE_REQUEST = 0x0003
_REFRESH_REQUEST = 0x0004
_SEND_INDICATION = 0x0016
_DATA_INDICATION = 0x0017
_CREATE_PERMISSION_REQUEST = 0x0008
_CHANNEL_BIND_REQUEST = 0x0009

_ATTR_USERNAME = 0x0006
_ATTR_MESSAGE_INTEGRITY = 0x0008
_ATTR_ERROR_CODE = 0x0009
_ATTR_CHANNEL_NUMBER = 0x000C
_ATTR_LIFETIME = 0x000D
_ATTR_XOR_PEER_ADDRESS = 0x0012
_ATTR_DATA = 0x0013
_ATTR_REALM = 0x0014
_ATTR_NONCE = 0x0015
_ATTR_XOR_RELAYED_ADDRESS = 0x0016
_ATTR_REQUESTED_TRANSPORT = 0x0019

_SUCCESS_RESP_BIT = 0x0100
_ERROR_RESP_BIT = 0x0110


def parse_turn_uri(
    url: str,
    *,
    username: str = "",
    credential: str = "",
) -> dict[str, Any]:
    """Parse ``turn:``, ``turns:``, or ``turns+wss:`` URI into host/port/transport/auth dict."""
    raw = str(url or "").strip()
    if not raw:
        raise ValueError("TURN URI must not be empty")
    parsed = urlsplit(raw)
    scheme = parsed.scheme.lower()
    if scheme not in {"turn", "turns", "turns+wss"}:
        raise ValueError(f"unsupported TURN scheme: {scheme!r}")
    body = parsed.path or parsed.netloc
    if "@" in body:
        u_part, body = body.rsplit("@", 1)
        if not username and u_part:
            username = u_part
    if body.startswith("[") and "]" in body:
        end_idx = body.index("]")
        host = body[1:end_idx]
        rest = body[end_idx + 1 :]
        port_s = rest[1:] if rest.startswith(":") else ""
    elif ":" in body:
        host, port_s = body.rsplit(":", 1)
    else:
        host, port_s = body, ""
    host = host.strip()
    if not host:
        raise ValueError(f"missing TURN host in URI: {url!r}")
    default_port = 5349 if scheme.startswith("turns") else 3478
    port = int(port_s) if port_s.isdigit() else default_port
    q = parse_qs(parsed.query)
    transport = (q.get("transport") or ["tls" if scheme.startswith("turns") else "udp"])[0].lower()
    return {
        "scheme": scheme,
        "host": host,
        "port": port,
        "transport": transport,
        "username": str(username or ""),
        "credential": str(credential or ""),
    }


def _pad4(raw: bytes) -> bytes:
    rem = len(raw) % 4
    return raw if rem == 0 else raw + (b"\x00" * (4 - rem))


def _encode_attr(attr_type: int, value: bytes) -> bytes:
    return struct.pack("!HH", attr_type, len(value)) + _pad4(value)


def _encode_xor_addr(attr_type: int, ip_str: str, port: int, tx_id: bytes) -> bytes:
    ip = ipaddress.ip_address(ip_str)
    xport = int(port) ^ (_STUN_MAGIC_COOKIE >> 16)
    if ip.version == 4:
        xaddr = int.from_bytes(ip.packed, "big") ^ _STUN_MAGIC_COOKIE
        return _encode_attr(attr_type, struct.pack("!BBHI", 0, 1, xport, xaddr))
    mask = _STUN_MAGIC_COOKIE.to_bytes(4, "big") + tx_id
    packed = bytes(a ^ b for a, b in zip(ip.packed, mask))
    return _encode_attr(attr_type, struct.pack("!BBH", 0, 2, xport) + packed)


def _decode_xor_addr(value: bytes, tx_id: bytes) -> tuple[str, int]:
    if len(value) < 8:
        raise ValueError("XOR address attribute too short")
    _res, family, xport = struct.unpack("!BBH", value[:4])
    port = xport ^ (_STUN_MAGIC_COOKIE >> 16)
    if family == 1:
        raw_ip = (int.from_bytes(value[4:8], "big") ^ _STUN_MAGIC_COOKIE).to_bytes(4, "big")
        return str(ipaddress.IPv4Address(raw_ip)), port
    if family == 2 and len(value) >= 20:
        mask = _STUN_MAGIC_COOKIE.to_bytes(4, "big") + tx_id
        raw_ip = bytes(a ^ b for a, b in zip(value[4:20], mask))
        return str(ipaddress.IPv6Address(raw_ip)), port
    raise ValueError(f"unsupported XOR address family: {family}")


def _long_term_key(username: str, realm: str, password: str) -> bytes:
    return hashlib.md5(f"{username}:{realm}:{password}".encode("utf-8"), usedforsecurity=False).digest()


def _build_stun_message(
    msg_type: int,
    attrs: list[tuple[int, bytes]],
    *,
    tx_id: bytes | None = None,
    integrity_key: bytes | None = None,
) -> tuple[bytes, bytes]:
    tid = tx_id or secrets.token_bytes(12)
    body = b"".join(_encode_attr(t, v) for t, v in attrs)
    if integrity_key:
        total_with_mi = len(body) + 24
        hdr_mi = struct.pack("!HHI12s", msg_type, total_with_mi, _STUN_MAGIC_COOKIE, tid)
        mac = hmac.new(integrity_key, hdr_mi + body, hashlib.sha1).digest()
        body += _encode_attr(_ATTR_MESSAGE_INTEGRITY, mac)
    hdr = struct.pack("!HHI12s", msg_type, len(body), _STUN_MAGIC_COOKIE, tid)
    return hdr + body, tid


def _parse_stun_message(packet: bytes) -> tuple[int, bytes, dict[int, bytes]] | None:
    if len(packet) < 20:
        return None
    msg_type, length, cookie, tx_id = struct.unpack("!HHI12s", packet[:20])
    if cookie != _STUN_MAGIC_COOKIE or len(packet) < 20 + length:
        return None
    attrs: dict[int, bytes] = {}
    pos = 20
    end = 20 + length
    while pos + 4 <= end:
        atype, alen = struct.unpack("!HH", packet[pos : pos + 4])
        pos += 4
        if pos + alen > end:
            break
        attrs[atype] = packet[pos : pos + alen]
        pos += alen + ((4 - (alen % 4)) % 4)
    return msg_type, tx_id, attrs


class _TurnUdpProtocol(asyncio.DatagramProtocol):
    def __init__(self, on_packet: Any) -> None:
        self._on_packet = on_packet
        self.transport: asyncio.DatagramTransport | None = None

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        if isinstance(transport, asyncio.DatagramTransport):
            self.transport = transport

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        del addr
        self._on_packet(data)


class TurnAllocationClient:
    """Async RFC 5766/8656 TURN client managing one UDP relay allocation."""

    def __init__(
        self,
        *,
        host: str,
        port: int = 3478,
        username: str = "",
        credential: str = "",
        use_tls: bool = False,
        on_data: Any = None,
    ) -> None:
        self.host = host
        self.port = int(port)
        self.username = username
        self.credential = credential
        self.use_tls = use_tls
        self.on_data = on_data
        self.realm = ""
        self.nonce = ""
        self.relayed_addr: tuple[str, int] | None = None
        self._pending: dict[bytes, asyncio.Future[tuple[int, bytes, dict[int, bytes]]]] = {}
        self._channels: dict[tuple[str, int], int] = {}
        self._rev_channels: dict[int, tuple[str, int]] = {}
        self._next_channel = 0x4000
        self._udp_transport: asyncio.DatagramTransport | None = None
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._read_task: asyncio.Task[None] | None = None
        self._rx_buf = bytearray()

    @classmethod
    def from_env(cls, *, on_data: Any = None) -> "TurnAllocationClient | None":
        cfg = configured_turn_ice_server()
        if cfg is None:
            return None
        info = parse_turn_uri(
            cfg["url"],
            username=cfg.get("username", ""),
            credential=cfg.get("credential", ""),
        )
        return cls(
            host=info["host"],
            port=int(info["port"]),
            username=str(info["username"]),
            credential=str(info["credential"]),
            use_tls=(info["scheme"] == "turns" or info["transport"] == "tls"),
            on_data=on_data,
        )

    def _integrity_key(self) -> bytes | None:
        if self.username and self.realm and self.credential:
            return _long_term_key(self.username, self.realm, self.credential)
        return None

    async def _ensure_connected(self) -> None:
        if self.use_tls:
            if self._writer is not None and not self._writer.is_closing():
                return
            ctx = ssl.create_default_context()
            self._reader, self._writer = await asyncio.open_connection(self.host, self.port, ssl=ctx)
            self._read_task = asyncio.create_task(self._pump_stream())
            return
        if self._udp_transport is not None and not self._udp_transport.is_closing():
            return
        loop = asyncio.get_running_loop()
        resolved = await asyncio.to_thread(
            socket.getaddrinfo, self.host, self.port, type=socket.SOCK_DGRAM
        )
        if not resolved:
            raise OSError(f"cannot resolve TURN server {self.host}:{self.port}")
        fam, _st, _pr, _cn, sa = resolved[0]
        transport, _proto = await loop.create_datagram_endpoint(
            lambda: _TurnUdpProtocol(self._handle_packet),
            remote_addr=(sa[0], sa[1]),
            family=fam,
        )
        self._udp_transport = transport

    async def _pump_stream(self) -> None:
        if self._reader is None:
            return
        try:
            while True:
                chunk = await self._reader.read(8192)
                if not chunk:
                    break
                self._rx_buf.extend(chunk)
                while len(self._rx_buf) >= 4:
                    first2 = struct.unpack("!H", self._rx_buf[:2])[0]
                    if 0x4000 <= first2 <= 0x7FFF:
                        clen = struct.unpack("!H", self._rx_buf[2:4])[0]
                        padded = 4 + clen + ((4 - (clen % 4)) % 4)
                        if len(self._rx_buf) < padded:
                            break
                        pkt = bytes(self._rx_buf[: 4 + clen])
                        del self._rx_buf[:padded]
                        self._handle_packet(pkt)
                    else:
                        if len(self._rx_buf) < 20:
                            break
                        mlen = struct.unpack("!H", self._rx_buf[2:4])[0]
                        if len(self._rx_buf) < 20 + mlen:
                            break
                        pkt = bytes(self._rx_buf[: 20 + mlen])
                        del self._rx_buf[: 20 + mlen]
                        self._handle_packet(pkt)
        except asyncio.CancelledError:
            return
        except Exception:
            _log.debug("TURN stream pump ended", exc_info=True)

    def _handle_packet(self, data: bytes) -> None:
        if len(data) >= 4:
            hdr0 = struct.unpack("!H", data[:2])[0]
            if 0x4000 <= hdr0 <= 0x7FFF:
                clen = struct.unpack("!H", data[2:4])[0]
                peer = self._rev_channels.get(hdr0)
                payload = data[4 : 4 + clen]
                if peer is not None and callable(self.on_data):
                    self.on_data(peer[0], peer[1], payload)
                return
        parsed = _parse_stun_message(data)
        if parsed is None:
            return
        msg_type, tx_id, attrs = parsed
        if msg_type == _DATA_INDICATION:
            raw_peer = attrs.get(_ATTR_XOR_PEER_ADDRESS)
            raw_data = attrs.get(_ATTR_DATA)
            if raw_peer and raw_data is not None and callable(self.on_data):
                try:
                    ip_s, port_i = _decode_xor_addr(raw_peer, tx_id)
                except ValueError:
                    return
                self.on_data(ip_s, port_i, raw_data)
            return
        fut = self._pending.pop(tx_id, None)
        if fut is not None and not fut.done():
            fut.set_result((msg_type, tx_id, attrs))

    def _send_raw(self, raw: bytes) -> None:
        if self.use_tls:
            if self._writer is None or self._writer.is_closing():
                raise ConnectionError("TURN TLS connection is closed")
            self._writer.write(raw)
        else:
            if self._udp_transport is None or self._udp_transport.is_closing():
                raise ConnectionError("TURN UDP transport is closed")
            self._udp_transport.sendto(raw)

    async def _rpc(
        self,
        method: int,
        attrs: list[tuple[int, bytes]],
        *,
        tx_id: bytes | None = None,
        timeout_s: float = 3.0,
    ) -> tuple[int, bytes, dict[int, bytes]]:
        await self._ensure_connected()
        for attempt in range(2):
            tx_attrs = list(attrs)
            ikey = self._integrity_key()
            if ikey and self.nonce:
                tx_attrs.extend([
                    (_ATTR_USERNAME, self.username.encode("utf-8")),
                    (_ATTR_REALM, self.realm.encode("utf-8")),
                    (_ATTR_NONCE, self.nonce.encode("utf-8")),
                ])
            wire, tid = _build_stun_message(method, tx_attrs, tx_id=tx_id, integrity_key=ikey)
            fut: asyncio.Future[tuple[int, bytes, dict[int, bytes]]] = (
                asyncio.get_running_loop().create_future()
            )
            self._pending[tid] = fut
            try:
                self._send_raw(wire)
                if self.use_tls and self._writer is not None:
                    await self._writer.drain()
                resp_type, resp_tid, resp_attrs = await asyncio.wait_for(fut, timeout=timeout_s)
            except Exception:
                self._pending.pop(tid, None)
                raise
            if (resp_type & 0x0110) == _ERROR_RESP_BIT and attempt == 0:
                err_raw = resp_attrs.get(_ATTR_ERROR_CODE, b"")
                code = ((err_raw[2] & 0x07) * 100 + err_raw[3]) if len(err_raw) >= 4 else 0
                if code in (401, 438) and _ATTR_REALM in resp_attrs and _ATTR_NONCE in resp_attrs:
                    self.realm = resp_attrs[_ATTR_REALM].decode("utf-8", errors="ignore")
                    self.nonce = resp_attrs[_ATTR_NONCE].decode("utf-8", errors="ignore")
                    continue
            return resp_type, resp_tid, resp_attrs
        raise RuntimeError("TURN authentication retry exhausted")

    async def allocate(self, *, lifetime_s: int = 600, timeout_s: float = 4.0) -> tuple[str, int]:
        """Allocate a TURN relay socket address and return ``(relayed_ip, relayed_port)``."""
        attrs = [
            (_ATTR_REQUESTED_TRANSPORT, struct.pack("!BBBB", 17, 0, 0, 0)),
            (_ATTR_LIFETIME, struct.pack("!I", max(60, min(3600, int(lifetime_s))))),
        ]
        resp_type, resp_tid, resp_attrs = await self._rpc(_ALLOCATE_REQUEST, attrs, timeout_s=timeout_s)
        if (resp_type & 0x0110) != _SUCCESS_RESP_BIT:
            raise RuntimeError("TURN Allocate rejected by server")
        raw_rel = resp_attrs.get(_ATTR_XOR_RELAYED_ADDRESS)
        if not raw_rel:
            raise RuntimeError("TURN Allocate missing XOR-RELAYED-ADDRESS")
        self.relayed_addr = _decode_xor_addr(raw_rel, resp_tid)
        return self.relayed_addr

    async def refresh(self, *, lifetime_s: int = 600, timeout_s: float = 3.0) -> bool:
        resp_type, _tid, _attrs = await self._rpc(
            _REFRESH_REQUEST,
            [(_ATTR_LIFETIME, struct.pack("!I", max(0, int(lifetime_s))))],
            timeout_s=timeout_s,
        )
        return (resp_type & 0x0110) == _SUCCESS_RESP_BIT

    async def create_permission(self, peer_ip: str, *, timeout_s: float = 3.0) -> bool:
        tid = secrets.token_bytes(12)
        resp_type, _rtid, _attrs = await self._rpc(
            _CREATE_PERMISSION_REQUEST,
            [(_ATTR_XOR_PEER_ADDRESS, _encode_xor_addr(_ATTR_XOR_PEER_ADDRESS, peer_ip, 0, tid)[4:])],
            tx_id=tid,
            timeout_s=timeout_s,
        )
        return (resp_type & 0x0110) == _SUCCESS_RESP_BIT

    async def channel_bind(
        self,
        peer_ip: str,
        peer_port: int,
        *,
        timeout_s: float = 3.0,
    ) -> int:
        key = (str(peer_ip), int(peer_port))
        if key in self._channels:
            return self._channels[key]
        chan = self._next_channel
        self._next_channel = 0x4000 if chan >= 0x7FFE else chan + 1
        tid = secrets.token_bytes(12)
        xor_peer = _encode_xor_addr(_ATTR_XOR_PEER_ADDRESS, peer_ip, peer_port, tid)
        plen = struct.unpack("!H", xor_peer[2:4])[0]
        attrs = [
            (_ATTR_CHANNEL_NUMBER, struct.pack("!HH", chan, 0)),
            (_ATTR_XOR_PEER_ADDRESS, xor_peer[4 : 4 + plen]),
        ]
        resp_type, _rtid, _attrs = await self._rpc(
            _CHANNEL_BIND_REQUEST,
            attrs,
            tx_id=tid,
            timeout_s=timeout_s,
        )
        if (resp_type & 0x0110) != _SUCCESS_RESP_BIT:
            raise RuntimeError("TURN ChannelBind rejected")
        self._channels[key] = chan
        self._rev_channels[chan] = key
        return chan

    async def send_to_peer(self, peer_ip: str, peer_port: int, payload: bytes) -> None:
        chan = self._channels.get((str(peer_ip), int(peer_port)))
        if chan is not None:
            raw = struct.pack("!HH", chan, len(payload)) + _pad4(payload) if self.use_tls else (
                struct.pack("!HH", chan, len(payload)) + payload
            )
            self._send_raw(raw)
        else:
            tid = secrets.token_bytes(12)
            xor_peer = _encode_xor_addr(_ATTR_XOR_PEER_ADDRESS, peer_ip, peer_port, tid)
            plen = struct.unpack("!H", xor_peer[2:4])[0]
            wire, _ = _build_stun_message(
                _SEND_INDICATION,
                [
                    (_ATTR_XOR_PEER_ADDRESS, xor_peer[4 : 4 + plen]),
                    (_ATTR_DATA, payload),
                ],
                tx_id=tid,
            )
            self._send_raw(wire)
        if self.use_tls and self._writer is not None:
            await self._writer.drain()

    async def close(self) -> None:
        if self.relayed_addr is not None:
            try:
                await asyncio.wait_for(self.refresh(lifetime_s=0, timeout_s=1.0), timeout=1.2)
            except Exception:
                _log.debug("TURN zero-lifetime refresh skipped", exc_info=True)
            self.relayed_addr = None
        if self._read_task is not None and not self._read_task.done():
            self._read_task.cancel()
        if self._writer is not None and not self._writer.is_closing():
            self._writer.close()
        if self._udp_transport is not None and not self._udp_transport.is_closing():
            self._udp_transport.close()


__all__ = ["TurnAllocationClient", "parse_turn_uri"]
