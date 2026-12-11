"""Serverless P2P E2EE direct TCP/TLS-grade transport with simultaneous-open and UPnP mapping."""
from __future__ import annotations

import asyncio
import base64
import contextlib
import datetime
import hashlib
import inspect
import ipaddress
import json
import logging
import math
import os
import secrets
import socket
import ssl
import struct
import tempfile
import threading
import time
from typing import TYPE_CHECKING, Any, Callable

from openprogram.operations.mesh.p2p_nat import (
    NatProfile,
    auto_map_router_tcp_port_async,
    discover_global_ipv6_addresses,
    discover_lan_ipv4,
    probe_tcp_stun_mapped_addr_async,
)

if TYPE_CHECKING:
    from openprogram.operations.mesh.relay_rpc import MeshRelayRpcChannel
    from openprogram.state.mesh_state import MeshStateStore

_log = logging.getLogger(__name__)

_DEFAULT_CRDT_NS = "p2p_endpoints"
_HDR_STRUCT = struct.Struct("!I")
_MAX_FRAME_BYTES = 2 * 1024 * 1024
_MAX_CONNS = 64
_MAX_UNAUTH_CONNS = 16
_HANDSHAKE_TIMEOUT_S = 5.0
_MAX_INFLIGHT_TASKS = 128
_MAX_CANDIDATES_PER_PEER = 16
_MAX_PAIR_PENDING = 64
_READ_IDLE_TIMEOUT_S = 120.0
_PUNCH_TS_MAX_SKEW_S = 120.0
_TCP_STREAM_SLICE_BYTES = 192 * 1024
_MAX_TCP_STREAM_BYTES = 64 * 1024 * 1024
_MAX_RX_STREAMS = 32
_RX_STREAM_TTL_S = 60.0
_SPILL_MEM_THRESHOLD_BYTES = 1024 * 1024
_WS_MAGIC_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def _json_loads_strict(raw: str | bytes) -> Any:
    if isinstance(raw, (bytes, bytearray)):
        text = bytes(raw).decode("utf-8")
    else:
        text = str(raw)
    return json.loads(text)


def _is_valid_tcp_candidate(ip_raw: str, port_val: int) -> tuple[str, int] | None:
    clean = str(ip_raw or "").strip().split("%", 1)[0]
    try:
        ip_obj = ipaddress.ip_address(clean)
        port = int(port_val)
    except (TypeError, ValueError):
        return None
    if not (1 <= port <= 65535):
        return None
    if ip_obj.is_multicast or ip_obj.is_unspecified or ip_obj.is_link_local or ip_obj.is_reserved:
        return None
    if ip_obj.is_loopback and os.environ.get("OPENPROGRAM_P2P_ALLOW_LOOPBACK") != "1":
        return None
    return str(ip_obj), port


def _make_reusable_bind_sock(family: int, bind_host: str, bind_port: int) -> socket.socket | None:
    sock = socket.socket(family, socket.SOCK_STREAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if hasattr(socket, "SO_REUSEPORT"):
            with contextlib.suppress(OSError):
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        sock.bind((bind_host, int(bind_port)))
        sock.setblocking(False)
        return sock
    except OSError:
        with contextlib.suppress(OSError):
            sock.close()
        return None


def _encode_ws_binary_frame(raw: bytes, *, masked: bool = True, opcode: int = 0x82) -> bytes:
    """Wrap *raw* in a standard RFC 6455 WebSocket frame (0x82 binary / 0x8A pong)."""
    n = len(raw)
    mask_bit = 0x80 if masked else 0x00
    op_byte = int(opcode) & 0xFF
    if n < 126:
        hdr = bytes((op_byte, mask_bit | n))
    elif n <= 0xFFFF:
        hdr = struct.pack("!BBH", op_byte, mask_bit | 126, n)
    else:
        hdr = struct.pack("!BBQ", op_byte, mask_bit | 127, n)
    if not masked:
        return hdr + raw
    mkey = os.urandom(4)
    masked_bytes = bytes(b ^ mkey[i & 3] for i, b in enumerate(raw))
    return hdr + mkey + masked_bytes


def _build_tls_contexts_sync() -> tuple[ssl.SSLContext, ssl.SSLContext, str] | None:
    """Build ephemeral TLS 1.3 + ALPN (h2/http/1.1) server & client contexts cleanly."""
    try:
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.x509.oid import NameOID
    except ImportError:
        return None
    key = ec.generate_private_key(ec.SECP256R1())
    subj = issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "cdn-edge.internal")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subj)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=30))
        .sign(key, hashes.SHA256())
    )
    cert_der = cert.public_bytes(serialization.Encoding.DER)
    cert_sha256 = hashlib.sha256(cert_der).hexdigest()
    cert_pem = cert.public_bytes(serialization.Encoding.PEM)
    key_pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    fd_c, cert_path = tempfile.mkstemp(prefix="op_p2p_c_", suffix=".pem")
    fd_k, key_path = tempfile.mkstemp(prefix="op_p2p_k_", suffix=".pem")
    try:
        os.write(fd_c, cert_pem)
        os.close(fd_c)
        os.write(fd_k, key_pem)
        os.close(fd_k)
        srv_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        srv_ctx.minimum_version = ssl.TLSVersion.TLSv1_3
        srv_ctx.load_cert_chain(certfile=cert_path, keyfile=key_path)
        with contextlib.suppress(Exception):
            srv_ctx.set_alpn_protocols(["h2", "http/1.1"])
        cli_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        cli_ctx.minimum_version = ssl.TLSVersion.TLSv1_3
        cli_ctx.check_hostname = False
        cli_ctx.verify_mode = ssl.CERT_NONE
        with contextlib.suppress(Exception):
            cli_ctx.set_alpn_protocols(["h2", "http/1.1"])
        return srv_ctx, cli_ctx, cert_sha256
    finally:
        with contextlib.suppress(OSError):
            os.unlink(cert_path)
        with contextlib.suppress(OSError):
            os.unlink(key_path)


def _validate_front_header_or_sni(value: str | None, *, allow_port: bool = False, field: str = "front_sni") -> str:
    clean = str(value or "").strip()
    if not clean:
        return "cdn-edge.internal"
    if "\r" in clean or "\n" in clean or "\x00" in clean or any(
        ord(c) < 0x20 or ord(c) == 0x7F or c in " \t/@" for c in clean
    ):
        raise ValueError(f"invalid {field}: control/whitespace/path characters forbidden")
    host_part = clean
    if allow_port and ":" in clean and not clean.startswith("["):
        host_part, _, port_s = clean.rpartition(":")
        if not port_s.isdigit() or not (1 <= int(port_s) <= 65535):
            raise ValueError(f"invalid {field} port: {port_s!r}")
    if not host_part or len(host_part) > 253:
        raise ValueError(f"invalid {field} host length")
    return clean


class P2PTCPTransport:
    """Zero-server E2EE direct TCP/TLS-WSS transport with DCUtR punching & CAS streams."""

    def __init__(
        self,
        channel: MeshRelayRpcChannel,
        *,
        use_tls: bool | None = None,
        framing_mode: str | None = None,
        front_sni: str | None = None,
        front_host: str | None = None,
        ws_path: str | None = None,
        strict_pin: bool | None = None,
    ) -> None:
        self.channel = channel
        self.node_id = channel.node_id
        self.mesh_id = channel.mesh_id
        if use_tls is None:
            use_tls = os.environ.get("OPENPROGRAM_P2P_TCP_TLS", "").strip().lower() in {"1", "true", "yes", "on"}
        self._use_tls = bool(use_tls)
        self._strict_pin_override = strict_pin
        raw_mode = (
            framing_mode
            if framing_mode is not None
            else os.environ.get("OPENPROGRAM_P2P_TCP_FRAMING", "plain")
        )
        self._framing_mode = "wss" if str(raw_mode or "").strip().lower() == "wss" else "plain"
        sni_val = (front_sni if front_sni is not None else os.environ.get("OPENPROGRAM_P2P_TCP_FRONT_SNI", "")).strip()
        host_val = (front_host if front_host is not None else os.environ.get("OPENPROGRAM_P2P_TCP_FRONT_HOST", "")).strip()
        path_val = (ws_path if ws_path is not None else os.environ.get("OPENPROGRAM_P2P_TCP_WS_PATH", "")).strip() or "/ws"
        if not path_val.startswith("/") or any(c in path_val for c in "\r\n \t"):
            path_val = "/ws"
        self._front_sni = _validate_front_header_or_sni(sni_val, allow_port=False, field="front_sni")
        self._front_host = _validate_front_header_or_sni(host_val, allow_port=True, field="front_host")
        self._ws_path = path_val
        self._server_ssl: ssl.SSLContext | None = None
        self._client_ssl: ssl.SSLContext | None = None
        self._local_tls_cert_sha256: str = ""
        self._peer_cert_pins: dict[str, str] = {}
        self._ws_upgraded_writers: set[int] = set()
        self._ws_client_writers: set[int] = set()
        self._rx_streams: dict[tuple[str, str], dict[str, Any]] = {}
        self._lock = threading.Lock()
        self._server4: asyncio.AbstractServer | None = None
        self._server6: asyncio.AbstractServer | None = None
        self._port4: int = 0
        self._port6: int = 0
        self._router_mapped_port: int = 0
        self._last_nat_profile: NatProfile | None = None
        self._conns: dict[str, tuple[asyncio.StreamReader, asyncio.StreamWriter, tuple[str, int]]] = {}
        self._serving_writers: set[int] = set()
        self._unauth_writers: set[int] = set()
        self._write_locks: dict[asyncio.StreamWriter, asyncio.Lock] = {}
        self._conn_tasks: set[asyncio.Task[None]] = set()
        self._inflight_tasks: set[asyncio.Task[None]] = set()
        self._stream_handlers: list[Callable[[str, str, bytes], Any]] = []
        self._keepalive_task: asyncio.Task[None] | None = None
        self._dispatch_sem: asyncio.Semaphore | None = None
        self._conn_sem: asyncio.Semaphore | None = None
        self._candidates: dict[str, list[tuple[str, int]]] = {}
        self._pair_pending: dict[str, list[Any]] = {}
        self._stopping = False

    @property
    def local_port(self) -> int:
        return self._port4 or self._port6

    @property
    def local_ipv4_port(self) -> int:
        return self._port4

    @property
    def local_ipv6_port(self) -> int:
        return self._port6

    def local_tls_cert_sha256(self) -> str:
        return self._local_tls_cert_sha256

    def register_peer_cert_pin(self, peer_node_id: str, sha256_hex: str) -> None:
        pid = str(peer_node_id or "").strip()
        pin = str(sha256_hex or "").strip().lower()
        if pid and len(pin) == 64:
            with self._lock:
                self._peer_cert_pins[pid] = pin

    def _track_task(self, bucket: set[asyncio.Task[Any]], task: asyncio.Task[Any]) -> None:
        bucket.add(task)
        task.add_done_callback(bucket.discard)

    def _get_write_lock(self, writer: asyncio.StreamWriter) -> asyncio.Lock:
        with self._lock:
            lk = self._write_locks.get(writer)
            if lk is None:
                lk = asyncio.Lock()
                self._write_locks[writer] = lk
            return lk

    def _drop_writer(self, writer: asyncio.StreamWriter, *, peer_hint: str = "") -> None:
        with self._lock:
            self._write_locks.pop(writer, None)
            self._ws_upgraded_writers.discard(id(writer))
            self._ws_client_writers.discard(id(writer))
            if peer_hint:
                cur = self._conns.get(peer_hint)
                if cur is not None and cur[1] is writer:
                    self._conns.pop(peer_hint, None)
            else:
                for nid, entry in list(self._conns.items()):
                    if entry[1] is writer:
                        self._conns.pop(nid, None)
        if not writer.is_closing():
            writer.close()

    def evict_peer(self, peer_node_id: str) -> None:
        pid = str(peer_node_id or "").strip()
        if not pid:
            return
        with self._lock:
            self._candidates.pop(pid, None)
            entry = self._conns.pop(pid, None)
            if entry is not None:
                self._write_locks.pop(entry[1], None)
        if entry is not None and not entry[1].is_closing():
            entry[1].close()

    def register_peer_candidates(self, peer_node_id: str, candidates: list[tuple[str, int]]) -> None:
        pid = str(peer_node_id or "").strip()
        if not pid or pid == self.node_id:
            return
        clean: list[tuple[str, int]] = []
        seen: set[tuple[str, int]] = set()
        for ip_raw, port_raw in candidates:
            valid = _is_valid_tcp_candidate(str(ip_raw or ""), int(port_raw or 0))
            if valid is None or valid in seen:
                continue
            seen.add(valid)
            clean.append(valid)
            if len(clean) >= _MAX_CANDIDATES_PER_PEER:
                break
        with self._lock:
            self._candidates[pid] = clean

    def can_reach_peer(self, peer_node_id: str) -> str | None:
        pid = str(peer_node_id or "").strip()
        if not pid:
            return None
        with self._lock:
            entry = self._conns.get(pid)
            if entry is not None and not entry[1].is_closing():
                return "p2p_tcp"
            if self._candidates.get(pid):
                return "p2p_tcp_candidate"
        return None

    async def start(self, *, host: str = "0.0.0.0", port: int = 0) -> int:
        if self._server4 is not None:
            return self.local_port
        self._stopping = False
        self._dispatch_sem = asyncio.Semaphore(32)
        self._conn_sem = asyncio.Semaphore(_MAX_CONNS)
        if self._use_tls and self._server_ssl is None:
            ctxs = await asyncio.to_thread(_build_tls_contexts_sync)
            if ctxs is not None:
                self._server_ssl, self._client_ssl, self._local_tls_cert_sha256 = ctxs
            else:
                self._use_tls = False
        server4 = await asyncio.start_server(
            self._on_client_connected,
            host=host,
            port=int(port),
            reuse_address=True,
            backlog=64,
            ssl=self._server_ssl,
        )
        self._server4 = server4
        socks4 = server4.sockets or ()
        if socks4:
            self._port4 = int(socks4[0].getsockname()[1])

        if socket.has_ipv6 and os.environ.get("OPENPROGRAM_DISABLE_P2P_IPV6") != "1":
            with contextlib.suppress(OSError):
                server6 = await asyncio.start_server(
                    self._on_client_connected,
                    host="::",
                    port=self._port4 if self._port4 > 0 else int(port),
                    reuse_address=True,
                    backlog=64,
                    ssl=self._server_ssl,
                )
                self._server6 = server6
                socks6 = server6.sockets or ()
                if socks6:
                    self._port6 = int(socks6[0].getsockname()[1])

        if self._port4 > 0 and os.environ.get("OPENPROGRAM_DISABLE_P2P_UPNP") != "1":
            lan_ip = await asyncio.to_thread(discover_lan_ipv4)
            if lan_ip:
                with contextlib.suppress(Exception):
                    mapped = await auto_map_router_tcp_port_async(lan_ip, self._port4, timeout_s=0.6)
                    if mapped is not None and int(mapped[1] or 0) > 0:
                        self._router_mapped_port = int(mapped[1])

        if self._keepalive_task is None or self._keepalive_task.done():
            self._keepalive_task = asyncio.create_task(self._keepalive_loop(), name="op-p2p-tcp-keepalive")
        return self.local_port

    async def stop(self) -> None:
        self._stopping = True
        ka = self._keepalive_task
        self._keepalive_task = None
        if ka is not None and not ka.done():
            ka.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await asyncio.wait_for(ka, timeout=0.3)
        srv4, srv6 = self._server4, self._server6
        self._server4 = None
        self._server6 = None
        self._port4 = 0
        self._port6 = 0
        for srv in (srv4, srv6):
            if srv is not None:
                srv.close()
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(srv.wait_closed(), timeout=0.5)
        with self._lock:
            writers = [entry[1] for entry in self._conns.values()] + list(self._write_locks.keys())
            self._conns.clear()
            self._write_locks.clear()
            self._ws_upgraded_writers.clear()
            self._ws_client_writers.clear()
            rx_entries = list(self._rx_streams.values())
            self._rx_streams.clear()
            tasks = list(self._conn_tasks) + list(self._inflight_tasks)
        for rx in rx_entries:
            tmpf = rx.get("tmp")
            if tmpf is not None:
                with contextlib.suppress(Exception):
                    tmpf.close()
        for t in tasks:
            if not t.done():
                t.cancel()
        for t in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await asyncio.wait_for(t, timeout=0.3)
        for w in writers:
            if not w.is_closing():
                w.close()
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(w.wait_closed(), timeout=0.2)

    async def _send_frame(self, writer: asyncio.StreamWriter, frame: dict[str, Any]) -> None:
        raw = json.dumps(frame, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(raw) > _MAX_FRAME_BYTES:
            raise ValueError("P2P TCP frame exceeds _MAX_FRAME_BYTES")
        with self._lock:
            wid = id(writer)
            use_ws = self._framing_mode == "wss" or wid in self._ws_upgraded_writers
            is_client = wid in self._ws_client_writers
        wire = _encode_ws_binary_frame(raw, masked=is_client) if use_ws else (_HDR_STRUCT.pack(len(raw)) + raw)
        lk = self._get_write_lock(writer)
        async with lk:
            if writer.is_closing():
                raise ConnectionResetError("TCP writer closed")
            writer.write(wire)
            await writer.drain()

    async def _read_frame(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter | None = None,
        *,
        idle_timeout_s: float = _READ_IDLE_TIMEOUT_S,
    ) -> dict[str, Any] | None:
        body = b""
        while True:
            try:
                b2 = await asyncio.wait_for(reader.readexactly(2), timeout=max(0.5, float(idle_timeout_s)))
            except (asyncio.IncompleteReadError, TimeoutError, asyncio.TimeoutError, ConnectionError, OSError):
                return None
            if b2 in (b"GE", b"ge"):
                # RFC 6455 HTTP/1.1 Upgrade: websocket handshake
                try:
                    rest = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=3.0)
                except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, TimeoutError, asyncio.TimeoutError, ConnectionError, OSError):
                    return None
                if len(rest) > 4096 or writer is None:
                    return None
                raw_hdrs = (b2 + rest).decode("latin-1", errors="replace")
                sec_key = ""
                for line in raw_hdrs.split("\r\n")[1:]:
                    if line.lower().startswith("sec-websocket-key:"):
                        sec_key = line.split(":", 1)[1].strip()
                        break
                if not sec_key:
                    return None
                accept_val = base64.b64encode(
                    hashlib.sha1(f"{sec_key}{_WS_MAGIC_GUID}".encode("ascii"), usedforsecurity=False).digest()
                ).decode("ascii")
                resp = (
                    "HTTP/1.1 101 Switching Protocols\r\n"
                    "Upgrade: websocket\r\n"
                    "Connection: Upgrade\r\n"
                    f"Sec-WebSocket-Accept: {accept_val}\r\n\r\n"
                ).encode("ascii")
                lk = self._get_write_lock(writer)
                async with lk:
                    if writer.is_closing():
                        return None
                    writer.write(resp)
                    await writer.drain()
                with self._lock:
                    self._ws_upgraded_writers.add(id(writer))
                continue
            with self._lock:
                ws_active = (self._framing_mode == "wss") or (writer is not None and id(writer) in self._ws_upgraded_writers)
            first_byte = b2[0]
            if first_byte in (0x82, 0x88, 0x89, 0x8A) or ws_active:
                is_ctrl = first_byte in (0x88, 0x89, 0x8A)
                masked = bool(b2[1] & 0x80)
                plen = b2[1] & 0x7F
                try:
                    if plen == 126:
                        (length,) = struct.unpack("!H", await asyncio.wait_for(reader.readexactly(2), timeout=5.0))
                    elif plen == 127:
                        (length,) = struct.unpack("!Q", await asyncio.wait_for(reader.readexactly(8), timeout=5.0))
                    else:
                        length = plen
                    if length < 0 or length > _MAX_FRAME_BYTES or (not is_ctrl and length == 0):
                        return None
                    mkey = await asyncio.wait_for(reader.readexactly(4), timeout=5.0) if masked else b""
                    body = await asyncio.wait_for(reader.readexactly(length), timeout=15.0) if length > 0 else b""
                except (asyncio.IncompleteReadError, TimeoutError, asyncio.TimeoutError, ConnectionError, OSError):
                    return None
                if masked and body:
                    body = bytes(b ^ mkey[i & 3] for i, b in enumerate(body))
                if first_byte == 0x88:
                    return None
                if first_byte == 0x89:
                    if writer is not None and not writer.is_closing():
                        with self._lock:
                            is_cli = id(writer) in self._ws_client_writers
                        pong = _encode_ws_binary_frame(body[:125], masked=is_cli, opcode=0x8A)
                        lk = self._get_write_lock(writer)
                        with contextlib.suppress(Exception):
                            async with lk:
                                if not writer.is_closing():
                                    writer.write(pong)
                                    await writer.drain()
                    continue
                if first_byte == 0x8A:
                    continue
                if first_byte != 0x82:
                    return None
                break
            try:
                b_rest = await asyncio.wait_for(reader.readexactly(2), timeout=5.0)
            except (asyncio.IncompleteReadError, TimeoutError, asyncio.TimeoutError, ConnectionError, OSError):
                return None
            (length,) = _HDR_STRUCT.unpack(b2 + b_rest)
            if length <= 0 or length > _MAX_FRAME_BYTES:
                return None
            try:
                body = await asyncio.wait_for(reader.readexactly(length), timeout=15.0)
            except (asyncio.IncompleteReadError, TimeoutError, asyncio.TimeoutError, ConnectionError, OSError):
                return None
            break
        try:
            obj = _json_loads_strict(body)
        except (ValueError, UnicodeDecodeError):
            return None
        if not isinstance(obj, dict):
            return None
        return obj

    def _on_client_connected(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if self._stopping:
            writer.close()
            return
        wid = id(writer)
        with self._lock:
            if len(self._conn_tasks) >= _MAX_CONNS or len(self._unauth_writers) >= _MAX_UNAUTH_CONNS:
                writer.close()
                return
            self._unauth_writers.add(wid)
        peername = writer.get_extra_info("peername")
        addr = (str(peername[0]), int(peername[1])) if isinstance(peername, tuple) and len(peername) >= 2 else ("0.0.0.0", 0)
        task = asyncio.create_task(self._serve_connection(reader, writer, addr), name="op-p2p-tcp-conn")
        self._track_task(self._conn_tasks, task)

    async def _serve_connection(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        addr: tuple[str, int],
        *,
        initial_peer: str = "",
    ) -> None:
        bound_peer = initial_peer
        wid = id(writer)
        with self._lock:
            if wid in self._serving_writers:
                return
            self._serving_writers.add(wid)
        sem = self._conn_sem or asyncio.Semaphore(_MAX_CONNS)
        async with sem:
            try:
                while not self._stopping:
                    timeout_s = _READ_IDLE_TIMEOUT_S if bound_peer else _HANDSHAKE_TIMEOUT_S
                    frame = await self._read_frame(reader, writer, idle_timeout_s=timeout_s)
                    if frame is None:
                        break
                    kind = str(frame.get("kind") or "").strip()
                    if kind == "tcp.pair_hello":
                        paired_peer = await self._handle_pair_hello(frame, addr, writer)
                        if not paired_peer:
                            break
                        bound_peer = paired_peer
                        with self._lock:
                            self._unauth_writers.discard(wid)
                        self._register_peer_conn(paired_peer, reader, writer, addr)
                    elif kind == "tcp.pair_welcome":
                        self._handle_pair_welcome(frame, addr, reader, writer)
                    elif kind == "tcp.ping":
                        with contextlib.suppress(Exception):
                            await self._send_frame(writer, {"kind": "tcp.pong", "ts": time.time()})
                    elif kind == "tcp.pong":
                        continue
                    elif kind == "tcp.stream":
                        env = frame.get("envelope")
                        if not isinstance(env, dict):
                            break
                        sender = str(env.get("from_node_id") or "").strip()
                        if sender and bound_peer and sender != bound_peer:
                            break
                        if not await self._dispatch_stream_envelope(env):
                            break
                        if sender:
                            bound_peer = sender
                            with self._lock:
                                self._unauth_writers.discard(wid)
                            self._register_peer_conn(sender, reader, writer, addr)
                    elif kind == "tcp.stream_chunk":
                        env = frame.get("envelope")
                        if not isinstance(env, dict):
                            break
                        sender = str(env.get("from_node_id") or "").strip()
                        if sender and bound_peer and sender != bound_peer:
                            break
                        if not await self._dispatch_stream_chunk_envelope(env):
                            break
                        if sender:
                            bound_peer = sender
                            with self._lock:
                                self._unauth_writers.discard(wid)
                            self._register_peer_conn(sender, reader, writer, addr)
                    elif kind == "tcp.env":
                        env = frame.get("envelope")
                        if not isinstance(env, dict):
                            break
                        sender = str(env.get("from_node_id") or "").strip()
                        if sender and bound_peer and sender != bound_peer:
                            break
                        if not await self._dispatch_envelope(env):
                            break
                        if sender:
                            bound_peer = sender
                            with self._lock:
                                self._unauth_writers.discard(wid)
                            self._register_peer_conn(sender, reader, writer, addr)
                    else:
                        break
            except asyncio.CancelledError:
                raise
            except Exception:
                _log.debug("P2P TCP connection error from %s", addr, exc_info=True)
            finally:
                with self._lock:
                    self._unauth_writers.discard(wid)
                    self._serving_writers.discard(wid)
                self._drop_writer(writer, peer_hint=bound_peer)

    def _register_peer_conn(
        self,
        peer_node_id: str,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        addr: tuple[str, int],
    ) -> None:
        if not peer_node_id or writer.is_closing():
            return
        old_writer: asyncio.StreamWriter | None = None
        with self._lock:
            existing = self._conns.get(peer_node_id)
            if existing is not None and existing[1] is not writer:
                old_writer = existing[1]
                self._write_locks.pop(old_writer, None)
            self._conns[peer_node_id] = (reader, writer, addr)
        if old_writer is not None and not old_writer.is_closing():
            old_writer.close()

    async def _dispatch_envelope(self, envelope: dict[str, Any]) -> bool:
        sender = str(envelope.get("from_node_id") or "").strip()
        if not sender or sender == self.node_id:
            return False
        st = self.channel.store()
        if await asyncio.to_thread(st.is_revoked, sender):
            return False
        peer = await asyncio.to_thread(st.get_peer, sender)
        if peer is None or peer.status == "revoked":
            return False
        with self._lock:
            if len(self._inflight_tasks) >= _MAX_INFLIGHT_TASKS:
                return False

        async def _run() -> bool:
            sem = self._dispatch_sem or asyncio.Semaphore(32)
            async with sem:
                try:
                    await self.channel.handle_incoming_envelope(envelope)
                    return True
                except Exception:
                    _log.debug("P2P TCP inbound envelope rejected from %s", sender, exc_info=True)
                    return False

        # Always verify AES-GCM envelope decryption/authentication before registering conn.
        return await _run()

    async def _perform_ws_client_handshake(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        *,
        timeout_s: float = 3.0,
    ) -> bool:
        sec_key = base64.b64encode(os.urandom(16)).decode("ascii")
        expected_accept = base64.b64encode(
            hashlib.sha1(f"{sec_key}{_WS_MAGIC_GUID}".encode("ascii"), usedforsecurity=False).digest()
        ).decode("ascii")
        req = (
            f"GET {self._ws_path} HTTP/1.1\r\n"
            f"Host: {self._front_host}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {sec_key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        ).encode("ascii")
        try:
            writer.write(req)
            await asyncio.wait_for(writer.drain(), timeout=timeout_s)
            hdr_bytes = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=timeout_s)
        except Exception:
            return False
        if len(hdr_bytes) > 4096:
            return False
        lines = hdr_bytes.decode("latin-1", errors="replace").split("\r\n")
        if not lines or " 101 " not in lines[0]:
            return False
        for line in lines[1:]:
            if line.lower().startswith("sec-websocket-accept:"):
                got = line.split(":", 1)[1].strip()
                if got == expected_accept:
                    with self._lock:
                        self._ws_upgraded_writers.add(id(writer))
                        self._ws_client_writers.add(id(writer))
                    return True
        return False

    def _verify_peer_tls_pin(self, writer: asyncio.StreamWriter, peer_node_id: str | None) -> bool:
        if not self._use_tls or not peer_node_id:
            return True
        ssl_obj = writer.get_extra_info("ssl_object")
        if ssl_obj is None:
            return False
        try:
            cert_der = ssl_obj.getpeercert(binary_form=True)
        except Exception:
            return False
        if not cert_der:
            return False
        actual = hashlib.sha256(cert_der).hexdigest().lower()
        raw_strict_env = os.environ.get("OPENPROGRAM_P2P_TLS_STRICT_PIN")
        with self._lock:
            expected_pin = self._peer_cert_pins.get(peer_node_id, "")
            has_any_pins = bool(self._peer_cert_pins)
            if raw_strict_env is not None and raw_strict_env.strip():
                strict_pin = raw_strict_env.strip().lower() in {"1", "true", "yes", "on"}
            elif self._strict_pin_override is not None:
                strict_pin = bool(self._strict_pin_override)
            else:
                # Default fail-closed once peer SPKI pins exist in CRDT/store.
                strict_pin = has_any_pins
            if not expected_pin:
                if strict_pin:
                    return False
                # TOFU pin on first verified TLS contact so subsequent cert swaps fail closed.
                self._peer_cert_pins[peer_node_id] = actual
                return True
        return actual == expected_pin

    async def _connect_candidate(
        self,
        ip: str,
        port: int,
        *,
        timeout_s: float = 2.5,
        peer_node_id: str | None = None,
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter] | None:
        valid = _is_valid_tcp_candidate(ip, port)
        if valid is None:
            return None
        v_ip, v_port = valid
        family = socket.AF_INET6 if ":" in v_ip else socket.AF_INET
        eff_timeout = max(0.3, float(timeout_s))

        async def _finalize_conn(
            reader: asyncio.StreamReader,
            writer: asyncio.StreamWriter,
        ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter] | None:
            if not self._verify_peer_tls_pin(writer, peer_node_id):
                writer.close()
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(writer.wait_closed(), timeout=0.2)
                return None
            if self._framing_mode == "wss":
                ok_ws = await self._perform_ws_client_handshake(reader, writer, timeout_s=min(3.0, eff_timeout))
                if not ok_ws:
                    writer.close()
                    with contextlib.suppress(Exception):
                        await asyncio.wait_for(writer.wait_closed(), timeout=0.2)
                    return None
            return reader, writer

        # Attempt RFC 5382 simultaneous TCP open bound to local listening port first when possible.
        ssl_ctx = self._client_ssl if self._use_tls else None
        open_kw: dict[str, Any] = {"ssl": ssl_ctx, "server_hostname": self._front_sni} if ssl_ctx else {}
        if family == socket.AF_INET and self._port4 > 0:
            sock = _make_reusable_bind_sock(family, "0.0.0.0", self._port4)
            if sock is not None:
                try:
                    await asyncio.wait_for(
                        asyncio.get_running_loop().sock_connect(sock, (v_ip, v_port)),
                        timeout=eff_timeout,
                    )
                    reader, writer = await asyncio.wait_for(
                        asyncio.open_connection(sock=sock, **open_kw),
                        timeout=eff_timeout,
                    )
                    done_conn = await _finalize_conn(reader, writer)
                    if done_conn is not None:
                        return done_conn
                except (OSError, asyncio.TimeoutError, TimeoutError):
                    with contextlib.suppress(OSError):
                        sock.close()
                except BaseException:
                    with contextlib.suppress(OSError):
                        sock.close()
                    raise

        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(v_ip, v_port, family=family, **open_kw),
                timeout=eff_timeout,
            )
            return await _finalize_conn(reader, writer)
        except (OSError, asyncio.TimeoutError, TimeoutError):
            return None

    async def dial_peer(
        self,
        peer_node_id: str,
        endpoints: list[tuple[str, int]] | None = None,
        *,
        timeout_s: float = 3.0,
        force_redial: bool = False,
    ) -> asyncio.StreamWriter | None:
        pid = str(peer_node_id or "").strip()
        if not pid or pid == self.node_id:
            return None
        with self._lock:
            existing = self._conns.get(pid)
            if not force_redial and existing is not None and not existing[1].is_closing():
                return existing[1]
            has_pin = pid in self._peer_cert_pins
            cands = list(endpoints) if endpoints is not None else list(self._candidates.get(pid) or ())
        if not cands or (self._use_tls and not has_pin):
            await asyncio.to_thread(self.sync_peer_endpoints_from_crdt)
            with self._lock:
                if not cands:
                    cands = list(self._candidates.get(pid) or ())
        if not cands:
            return None

        tasks = [
            asyncio.create_task(self._connect_candidate(ip, port, timeout_s=timeout_s, peer_node_id=pid))
            for ip, port in cands[:_MAX_CANDIDATES_PER_PEER]
        ]
        if not tasks:
            return None
        chosen: tuple[asyncio.StreamReader, asyncio.StreamWriter, tuple[str, int]] | None = None
        try:
            pending = set(tasks)
            while pending:
                done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                for fut in done:
                    res = fut.result() if not fut.cancelled() and fut.exception() is None else None
                    if res is not None and chosen is None:
                        reader, writer = res
                        pn = writer.get_extra_info("peername")
                        addr = (str(pn[0]), int(pn[1])) if isinstance(pn, tuple) and len(pn) >= 2 else ("0.0.0.0", 0)
                        chosen = (reader, writer, addr)
                    elif res is not None:
                        _, extra_w = res
                        extra_w.close()
                if chosen is not None:
                    break
        finally:
            for rem in tasks:
                if not rem.done():
                    rem.cancel()
        if chosen is None:
            return None
        reader, writer, addr = chosen
        self._register_peer_conn(pid, reader, writer, addr)
        srv_task = asyncio.create_task(
            self._serve_connection(reader, writer, addr, initial_peer=pid),
            name=f"op-p2p-tcp-peer:{pid[:12]}",
        )
        self._track_task(self._conn_tasks, srv_task)
        return writer

    async def send_envelope(
        self,
        envelope: dict[str, Any],
        *,
        timeout_s: float = 3.0,
        priority: int | None = None,
    ) -> bool:
        _ = priority
        target = str(envelope.get("to_node_id") or "").strip()
        if not target or target == self.node_id:
            return False
        st = self.channel.store()
        if await asyncio.to_thread(st.is_revoked, target):
            self.evict_peer(target)
            return False
        if self.local_port <= 0 and not self._stopping:
            with contextlib.suppress(Exception):
                await self.start()
        writer = await self.dial_peer(target, timeout_s=timeout_s)
        if writer is None:
            return False
        try:
            await asyncio.wait_for(
                self._send_frame(writer, {"kind": "tcp.env", "envelope": envelope}),
                timeout=max(0.5, float(timeout_s)),
            )
            return True
        except Exception:
            self._drop_writer(writer, peer_hint=target)
            return False

    def register_stream_handler(self, handler: Callable[[str, str, bytes], Any]) -> None:
        if callable(handler):
            with self._lock:
                if handler not in self._stream_handlers:
                    self._stream_handlers.append(handler)

    async def _dispatch_stream_envelope(self, envelope: dict[str, Any]) -> bool:
        sender = str(envelope.get("from_node_id") or "").strip()
        if not sender or sender == self.node_id:
            return False
        st = self.channel.store()
        if await asyncio.to_thread(st.is_revoked, sender):
            return False
        peer = await asyncio.to_thread(st.get_peer, sender)
        if peer is None or peer.status == "revoked":
            return False
        try:
            raw_plain = self.channel.crypto.decrypt_envelope(envelope)
            obj = json.loads(raw_plain.decode("utf-8"))
            sid = str(obj["sid"])
            payload = base64.b64decode(obj["b64"])
        except Exception:
            _log.debug("P2P TCP stream envelope decrypt failed from %s", sender, exc_info=True)
            return False
        with self._lock:
            handlers = list(self._stream_handlers)
        for fn in handlers:
            try:
                res = fn(sender, sid, payload)
                if inspect.isawaitable(res):
                    await res
            except Exception:
                _log.debug("P2P TCP stream handler failed for %s", sid, exc_info=True)
        return True

    async def _dispatch_stream_chunk_envelope(self, envelope: dict[str, Any]) -> bool:
        sender = str(envelope.get("from_node_id") or "").strip()
        if not sender or sender == self.node_id:
            return False
        st = self.channel.store()
        if await asyncio.to_thread(st.is_revoked, sender):
            return False
        peer = await asyncio.to_thread(st.get_peer, sender)
        if peer is None or peer.status == "revoked":
            return False
        try:
            raw_plain = self.channel.crypto.decrypt_envelope(envelope)
            obj = json.loads(raw_plain.decode("utf-8"))
            sid = str(obj["sid"])
            seq = int(obj["seq"])
            total = int(obj["total"])
            total_bytes = int(obj.get("total_bytes") or 0)
            chunk = base64.b64decode(obj["b64"])
        except Exception:
            _log.debug("P2P TCP stream chunk decrypt failed from %s", sender, exc_info=True)
            return False
        if total <= 0 or total > 1024 or seq < 0 or seq >= total or total_bytes > _MAX_TCP_STREAM_BYTES:
            return False

        key = (sender, sid)
        now = time.monotonic()
        completed_payload: bytes | None = None
        expired_tmps: list[Any] = []
        tmp_to_cleanup: Any | None = None
        reject_early = False
        with self._lock:
            for k in list(self._rx_streams.keys()):
                if (now - float(self._rx_streams[k].get("updated_at", now))) > _RX_STREAM_TTL_S:
                    dropped = self._rx_streams.pop(k, None)
                    if dropped and dropped.get("tmp") is not None:
                        expired_tmps.append(dropped["tmp"])
            state = self._rx_streams.get(key)
            if state is None:
                if len(self._rx_streams) >= _MAX_RX_STREAMS:
                    reject_early = True
                else:
                    state = {
                        "total": total,
                        "chunks": {},
                        "offsets": {},
                        "tmp": None,
                        "bytes": 0,
                        "updated_at": now,
                        "io_lock": asyncio.Lock(),
                    }
                    self._rx_streams[key] = state
            elif int(state["total"]) != total:
                reject_early = True
            io_lock = state["io_lock"] if (not reject_early and state is not None) else None
        if expired_tmps:
            def _close_expired() -> None:
                for f in expired_tmps:
                    with contextlib.suppress(Exception):
                        f.close()

            await asyncio.to_thread(_close_expired)
        if reject_early or io_lock is None:
            return False

        async with io_lock:
            done_state: dict[str, Any] | None = None
            flush_items: list[tuple[int, bytes]] | None = None
            cur_tmp: Any | None = None
            need_write = False
            with self._lock:
                cur_state = self._rx_streams.get(key)
                if cur_state is not state:
                    return False
                if seq not in state["chunks"] and seq not in state["offsets"]:
                    new_total = int(state["bytes"]) + len(chunk)
                    if new_total > _MAX_TCP_STREAM_BYTES:
                        dropped = self._rx_streams.pop(key, None)
                        tmp_to_cleanup = dropped.get("tmp") if dropped else None
                        reject_early = True
                    else:
                        state["bytes"] = new_total
                        state["updated_at"] = time.monotonic()
                        need_spill = state["tmp"] is None and new_total > _SPILL_MEM_THRESHOLD_BYTES
                        if need_spill or state["tmp"] is not None:
                            need_write = True
                            cur_tmp = state["tmp"]
                            if need_spill:
                                flush_items = sorted(state["chunks"].items())
                        else:
                            state["chunks"][seq] = chunk
            if tmp_to_cleanup is not None:
                await asyncio.to_thread(tmp_to_cleanup.close)
            if reject_early:
                return False

            if need_write:
                def _write_disk_chunks() -> tuple[Any, list[tuple[int, int, int]]]:
                    tmpf = cur_tmp
                    if tmpf is None:
                        tmpf = tempfile.TemporaryFile(prefix="op_tcp_rx_")
                    written: list[tuple[int, int, int]] = []
                    if flush_items:
                        for old_seq, old_data in flush_items:
                            off = tmpf.tell()
                            tmpf.write(old_data)
                            written.append((old_seq, off, len(old_data)))
                    tmpf.seek(0, os.SEEK_END)
                    off = tmpf.tell()
                    tmpf.write(chunk)
                    written.append((seq, off, len(chunk)))
                    return tmpf, written

                new_tmp, written_offsets = await asyncio.to_thread(_write_disk_chunks)
                with self._lock:
                    state["tmp"] = new_tmp
                    if flush_items:
                        state["chunks"].clear()
                    for w_seq, w_off, w_len in written_offsets:
                        state["offsets"][w_seq] = (w_off, w_len)

            with self._lock:
                done_cnt = len(state["chunks"]) + len(state["offsets"])
                if done_cnt == total:
                    done_state = self._rx_streams.pop(key, None)

        if done_state is None:
            return True

        def _assemble_payload() -> bytes:
            tmpf = done_state.get("tmp")
            try:
                if tmpf is None:
                    return b"".join(done_state["chunks"][i] for i in range(total))
                parts: list[bytes] = []
                for i in range(total):
                    off, length = done_state["offsets"][i]
                    tmpf.seek(off)
                    parts.append(tmpf.read(length))
                return b"".join(parts)
            finally:
                if tmpf is not None:
                    with contextlib.suppress(Exception):
                        tmpf.close()

        completed_payload = await asyncio.to_thread(_assemble_payload)
        with self._lock:
            handlers = list(self._stream_handlers)
        for fn in handlers:
            try:
                res = fn(sender, sid, completed_payload)
                if inspect.isawaitable(res):
                    await res
            except Exception:
                _log.debug("P2P TCP chunked stream handler failed for %s", sid, exc_info=True)
        return True

    async def send_stream_bytes(
        self,
        peer_node_id: str,
        stream_id: str,
        payload: bytes,
        *,
        timeout_s: float = 15.0,
    ) -> bool:
        target = str(peer_node_id or "").strip()
        sid = str(stream_id or "").strip()
        raw_bytes = bytes(payload)
        if not target or not sid or target == self.node_id or len(raw_bytes) > _MAX_TCP_STREAM_BYTES:
            return False
        st = self.channel.store()
        if await asyncio.to_thread(st.is_revoked, target):
            self.evict_peer(target)
            return False
        if self.local_port <= 0 and not self._stopping:
            with contextlib.suppress(Exception):
                await self.start()
        writer = await self.dial_peer(target, timeout_s=min(4.0, timeout_s))
        if writer is None:
            return False
        deadline = time.monotonic() + max(1.0, float(timeout_s))
        try:
            if len(raw_bytes) <= _TCP_STREAM_SLICE_BYTES:
                packed = json.dumps(
                    {"sid": sid, "b64": base64.b64encode(raw_bytes).decode("ascii")},
                    separators=(",", ":"),
                ).encode("utf-8")
                env = self.channel.crypto.encrypt_envelope(
                    target,
                    packed,
                    kind="p2p.tcp_stream",
                    compress=True,
                )
                await asyncio.wait_for(
                    self._send_frame(writer, {"kind": "tcp.stream", "envelope": env}),
                    timeout=max(0.5, deadline - time.monotonic()),
                )
                return True

            slices = [
                raw_bytes[i : i + _TCP_STREAM_SLICE_BYTES]
                for i in range(0, len(raw_bytes), _TCP_STREAM_SLICE_BYTES)
            ]
            total = len(slices)
            for seq, chunk in enumerate(slices):
                rem = deadline - time.monotonic()
                if rem <= 0:
                    raise TimeoutError("chunked TCP stream timed out")
                packed = json.dumps(
                    {
                        "sid": sid,
                        "seq": seq,
                        "total": total,
                        "total_bytes": len(raw_bytes),
                        "b64": base64.b64encode(chunk).decode("ascii"),
                    },
                    separators=(",", ":"),
                ).encode("utf-8")
                env = self.channel.crypto.encrypt_envelope(
                    target,
                    packed,
                    kind="p2p.tcp_stream_chunk",
                    compress=True,
                )
                await asyncio.wait_for(
                    self._send_frame(writer, {"kind": "tcp.stream_chunk", "envelope": env}),
                    timeout=rem,
                )
            return True
        except Exception:
            self._drop_writer(writer, peer_hint=target)
            return False

    async def _keepalive_loop(self) -> None:
        while not self._stopping:
            await asyncio.sleep(30.0)
            if self._stopping:
                break
            with self._lock:
                conns = list(self._conns.items())
            for pid, (_r, writer, _addr) in conns:
                if writer.is_closing():
                    self._drop_writer(writer, peer_hint=pid)
                    continue
                try:
                    await asyncio.wait_for(
                        self._send_frame(writer, {"kind": "tcp.ping", "ts": time.time()}),
                        timeout=3.0,
                    )
                except Exception:
                    self._drop_writer(writer, peer_hint=pid)

    async def send_tcp_punch_sync(self, peer_node_id: str, *, lead_ms: int = 250) -> bool:
        """Coordinate a DCUtR-style simultaneous TCP open with *peer_node_id*."""
        target = str(peer_node_id or "").strip()
        if not target or target == self.node_id:
            return False
        dial_at = time.time() + max(0.05, float(lead_ms) / 1000.0)
        prof = self._last_nat_profile or await self.probe_nat_on_socket(timeout_s=1.0)
        cands = prof.tcp_endpoint_candidates()
        if not cands:
            return False
        sync_msg = {
            "kind": "tcp.punch_sync",
            "from_node_id": self.node_id,
            "candidates": [{"ip": ip, "port": p} for ip, p in cands],
            "dial_at": dial_at,
        }
        sent = False
        with contextlib.suppress(Exception):
            status, _ = await self.channel.call_peer(
                target,
                "POST",
                "/api/mesh/p2p/tcp-punch-sync",
                sync_msg,
                timeout_s=1.5,
            )
            sent = 200 <= status < 300
        if not sent:
            # Out-of-band UDP gossip / punch fallback when no relay tunnel is active.
            udp = self.channel.get_p2p_transport() if hasattr(self.channel, "get_p2p_transport") else None
            if udp is not None:
                with contextlib.suppress(Exception):
                    if hasattr(udp, "gossip_endpoints_to_peers"):
                        gres = await udp.gossip_endpoints_to_peers(timeout_s=0.8)
                        sent = int((gres or {}).get("sent") or 0) > 0
                    if hasattr(udp, "punch_peer"):
                        await udp.punch_peer(target, timeout_s=0.8)
            if not sent:
                with contextlib.suppress(Exception):
                    from openprogram.operations.mesh.p2p_rendezvous import BlindMailboxRendezvous

                    rb = BlindMailboxRendezvous()
                    if rb.enabled:
                        await asyncio.to_thread(self.sync_peer_endpoints_from_crdt)
        delay = max(0.0, dial_at - time.time())
        if delay > 0:
            await asyncio.sleep(delay)
        return (await self.dial_peer(target, timeout_s=2.5)) is not None or sent

    async def handle_tcp_punch_sync(self, body: dict[str, Any]) -> bool:
        sender = str(body.get("from_node_id") or "").strip()
        if not sender or sender == self.node_id:
            return False
        raw_cands = body.get("candidates")
        if isinstance(raw_cands, list):
            cands = [
                (str(item["ip"]), int(item["port"]))
                for item in raw_cands
                if isinstance(item, dict) and item.get("ip") and item.get("port")
            ]
            if cands:
                self.register_peer_candidates(sender, cands)
        dial_at = float(body.get("dial_at") or 0.0)
        delay = max(0.0, min(2.0, dial_at - time.time()))
        if delay > 0:
            await asyncio.sleep(delay)
        return (await self.dial_peer(sender, timeout_s=2.5)) is not None

    async def on_network_roam(self) -> None:
        """Make-before-break IP roam recovery: probe new NAT/CRDT routes before dropping dead writers."""
        with contextlib.suppress(Exception):
            await self.probe_nat_on_socket(timeout_s=1.0)
        await asyncio.to_thread(self.sync_peer_endpoints_from_crdt)
        with self._lock:
            peers = list(self._conns.items())
        for pid, (_r, writer, _addr) in peers[:8]:
            healthy = not writer.is_closing()
            if healthy:
                try:
                    await asyncio.wait_for(
                        self._send_frame(writer, {"kind": "tcp.ping", "ts": time.time()}),
                        timeout=1.5,
                    )
                    continue
                except Exception:
                    healthy = False
            if not healthy:
                self._drop_writer(writer, peer_hint=pid)
                with contextlib.suppress(Exception):
                    await self.dial_peer(pid, timeout_s=2.0, force_redial=True)

    async def _handle_pair_hello(
        self,
        body: dict[str, Any],
        addr: tuple[str, int],
        writer: asyncio.StreamWriter,
    ) -> str | None:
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
            return None
        st = self.channel.store()
        if await asyncio.to_thread(st.is_revoked, sender):
            return None
        existing = await asyncio.to_thread(st.get_peer, sender)
        if existing is not None and existing.status == "revoked":
            return None
        try:
            plaintext = self.channel.crypto.decrypt_pairing_packet(
                sender,
                pub,
                enc,
                expected_kind="pair.hello",
            )
            inner = _json_loads_strict(plaintext)
        except Exception:
            _log.debug("P2P TCP PAIR_HELLO decrypt failed from %s", sender, exc_info=True)
            return None
        if not isinstance(inner, dict):
            return None
        if str(inner.get("node_id") or "").strip() != sender or str(inner.get("nonce") or "").strip() != nonce:
            return None
        raw_ts = inner.get("ts")
        if isinstance(raw_ts, bool) or not isinstance(raw_ts, (int, float)):
            return None
        f_ts = float(raw_ts)
        if not math.isfinite(f_ts) or abs(time.time() - f_ts) > _PUNCH_TS_MAX_SKEW_S:
            return None
        pairing_token = str(inner.get("pairing_token") or "").strip()
        caller_token = str(inner.get("peer_token") or "").strip()
        if not pairing_token or not caller_token.startswith(MESH_TOKEN_PREFIX):
            return None
        raw_routes = inner.get("routes") or []
        if not isinstance(raw_routes, list):
            return None
        caller_routes: list[str] = []
        for raw_r in raw_routes[:6]:
            try:
                canon = validate_mesh_route(str(raw_r or ""))
            except MeshCoordinatorError:
                return None
            if canon not in caller_routes:
                caller_routes.append(canon)
        caller_name = str(inner.get("display_name") or sender)[:64]
        caller_static_pub = str(inner.get("static_ed25519_pub_b64") or "").strip()
        raw_epoch = inner.get("key_epoch")
        caller_epoch = raw_epoch if isinstance(raw_epoch, int) and not isinstance(raw_epoch, bool) and raw_epoch >= 1 else 1

        grant = await asyncio.to_thread(st.consume_pairing_code, pairing_token)
        if grant is None:
            return None
        perms = tuple(grant.get("permissions") or DEFAULT_PEER_PERMISSIONS)
        token_for_caller = f"{MESH_TOKEN_PREFIX}{sender}.{secrets.token_urlsafe(32)}"

        def _persist_paired() -> Any:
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
            return None
        with contextlib.suppress(Exception):
            await self._send_frame(
                writer,
                {
                    "kind": "tcp.pair_welcome",
                    "from_node_id": self.node_id,
                    "to_node_id": sender,
                    "mesh_id": self.mesh_id,
                    "nonce": nonce,
                    "enc": welcome_enc,
                },
            )
        if addr[1] > 0:
            self.register_peer_candidates(sender, [addr])
        return sender

    def _handle_pair_welcome(
        self,
        body: dict[str, Any],
        addr: tuple[str, int],
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        sender = str(body.get("from_node_id") or "").strip()
        target = str(body.get("to_node_id") or "").strip()
        mesh_id = str(body.get("mesh_id") or "").strip()
        nonce = str(body.get("nonce") or "").strip()
        enc = body.get("enc")
        if not sender or target != self.node_id or mesh_id != self.mesh_id or not nonce or not isinstance(enc, dict):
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
            _log.debug("P2P TCP PAIR_WELCOME decrypt failed from %s", sender, exc_info=True)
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
            slot2[3] = {**inner, "addr": addr, "reader": reader, "writer": writer}
        ev.set()

    async def pair_peer_over_tcp(
        self,
        target_node_id: str,
        target_pubkey_b64: str,
        pairing_token: str,
        candidates: list[tuple[str, int]],
        *,
        peer_token_for_target: str,
        display_name: str,
        routes: list[str],
        timeout_s: float = 3.0,
    ) -> dict[str, Any] | None:
        """Complete mutually authenticated zero-server pairing over direct E2EE TCP."""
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

        writers_to_cleanup: list[asyncio.StreamWriter] = []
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
            hello_frame = {
                "kind": "tcp.pair_hello",
                "from_node_id": self.node_id,
                "to_node_id": pid,
                "mesh_id": self.mesh_id,
                "pubkey_b64": self.channel.crypto.public_key_b64,
                "nonce": nonce,
                "enc": enc,
            }
            eff_timeout = max(0.5, float(timeout_s))

            async def _attempt_one(c_ip: str, c_port: int) -> None:
                res = await self._connect_candidate(c_ip, c_port, timeout_s=eff_timeout)
                if res is None:
                    return
                reader, writer = res
                writers_to_cleanup.append(writer)
                await self._send_frame(writer, hello_frame)
                pn = writer.get_extra_info("peername")
                c_addr = (str(pn[0]), int(pn[1])) if isinstance(pn, tuple) and len(pn) >= 2 else (c_ip, int(c_port))
                frame = await self._read_frame(reader)
                if isinstance(frame, dict) and frame.get("kind") == "tcp.pair_welcome":
                    self._handle_pair_welcome(frame, c_addr, reader, writer)

            tasks = [
                asyncio.create_task(_attempt_one(str(ip), int(port)))
                for ip, port in candidates[:_MAX_CANDIDATES_PER_PEER]
            ]
            try:
                await asyncio.wait_for(ev.wait(), timeout=eff_timeout)
            except TimeoutError:
                pass
            for t in tasks:
                if not t.done():
                    t.cancel()
            with self._lock:
                slot = self._pair_pending.get(nonce)
                res_doc = dict(slot[3]) if slot is not None and isinstance(slot[3], dict) else None
            if res_doc is not None:
                w = res_doc.pop("writer", None)
                r = res_doc.pop("reader", None)
                c_addr = res_doc.get("addr")
                if w is not None and r is not None and not w.is_closing() and isinstance(c_addr, tuple):
                    self._register_peer_conn(pid, r, w, c_addr)
                    with self._lock:
                        already_serving = id(w) in self._serving_writers
                    if not already_serving:
                        srv_task = asyncio.create_task(
                            self._serve_connection(r, w, c_addr, initial_peer=pid),
                            name=f"op-p2p-tcp-peer:{pid[:12]}",
                        )
                        self._track_task(self._conn_tasks, srv_task)
                    if w in writers_to_cleanup:
                        writers_to_cleanup.remove(w)
                self.register_peer_candidates(pid, candidates)
            return res_doc
        except Exception:
            _log.debug("P2P TCP mutual pairing attempt failed for %s", pid, exc_info=True)
            return None
        finally:
            for w in writers_to_cleanup:
                if not w.is_closing():
                    w.close()
            with self._lock:
                self._pair_pending.pop(nonce, None)

    async def probe_nat_on_socket(self, *, timeout_s: float = 1.2) -> NatProfile:
        if self.local_port <= 0:
            await self.start()
        lan_ip = await asyncio.to_thread(discover_lan_ipv4)
        global_v6 = tuple(await asyncio.to_thread(discover_global_ipv6_addresses))
        stun_mapped = await probe_tcp_stun_mapped_addr_async(self._port4, timeout_s=timeout_s)
        prof = NatProfile(
            local_port=self._port4,
            lan_ipv4=lan_ip,
            global_ipv6=global_v6,
            local_ipv6_port=self._port6 or None,
            tcp_local_port=self._port4,
            tcp_mapped_ip=stun_mapped[0] if stun_mapped else "",
            tcp_mapped_port=stun_mapped[1] if stun_mapped else 0,
            tcp_router_mapped_port=self._router_mapped_port,
            tcp_ipv6_port=self._port6,
        )
        self._last_nat_profile = prof
        return prof

    def sync_peer_endpoints_from_crdt(self, *, store: MeshStateStore | None = None) -> int:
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
            raw_tcp_cands = entry.value.get("tcp_candidates")
            endpoints: list[tuple[str, int]] = []
            if isinstance(raw_tcp_cands, list):
                for item in raw_tcp_cands:
                    if isinstance(item, dict) and item.get("ip") and item.get("port"):
                        valid = _is_valid_tcp_candidate(str(item["ip"]), int(item["port"]))
                        if valid is not None:
                            endpoints.append(valid)
            if endpoints:
                self.register_peer_candidates(pid, endpoints)
                updated += 1
            pin = str(entry.value.get("tls_cert_sha256") or "").strip().lower()
            if len(pin) == 64:
                self.register_peer_cert_pin(pid, pin)
        return updated

    def stats(self) -> dict[str, Any]:
        with self._lock:
            return {
                "node_id": self.node_id,
                "mesh_id": self.mesh_id,
                "local_port": self._port4 or self._port6,
                "local_ipv6_port": self._port6,
                "router_mapped_port": self._router_mapped_port,
                "active_peers": sorted(self._conns.keys()),
                "registered_candidates": {nid: len(c) for nid, c in self._candidates.items()},
            }


def build_p2p_tcp_transport(
    channel: MeshRelayRpcChannel,
    *,
    use_tls: bool | None = None,
    framing_mode: str | None = None,
    front_sni: str | None = None,
    front_host: str | None = None,
    ws_path: str | None = None,
    strict_pin: bool | None = None,
) -> P2PTCPTransport:
    """Construct ``P2PTCPTransport`` with unified server/daemon TLS+WSS censorship-evasion defaults."""
    if use_tls is None:
        raw_tls = os.environ.get("OPENPROGRAM_P2P_TCP_TLS", "").strip().lower()
        use_tls = raw_tls not in {"0", "false", "off", "no"}
    if framing_mode is None:
        raw_frm = os.environ.get("OPENPROGRAM_P2P_TCP_FRAMING", "").strip().lower()
        framing_mode = "plain" if raw_frm == "plain" else "wss"
    return P2PTCPTransport(
        channel,
        use_tls=bool(use_tls),
        framing_mode=framing_mode,
        front_sni=front_sni,
        front_host=front_host,
        ws_path=ws_path,
        strict_pin=strict_pin,
    )


__all__ = ["P2PTCPTransport", "build_p2p_tcp_transport"]
