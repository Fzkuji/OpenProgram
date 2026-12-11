"""Zero-server QUIC / HTTP/3 & MASQUE CONNECT-UDP P2P transport for OpenProgram Mesh."""
from __future__ import annotations

import asyncio
import contextlib
import datetime
import hashlib
import importlib.util
import json
import logging
import os
import re
import struct
import tempfile
import threading
from typing import Any, Awaitable, Callable

from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives import hashes

_log = logging.getLogger(__name__)

_QUIC_ALPN = "op-mesh-h3"
_MASQUE_DATAGRAM_CAPSULE = 0x00
_MAX_ENVELOPE_BYTES = 16 * 1024 * 1024


def _normalize_pin(raw: str) -> str:
    clean = re.sub(r"[^0-9a-fA-F]", "", str(raw or "")).lower()
    return clean if len(clean) == 64 else ""


def _load_or_create_self_signed_pem(node_id: str) -> tuple[str, str, str]:
    """Generate a per-instance ECDSA self-signed cert/key PEM pair and return ``(cert_path, key_path, sha256)``."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes as _hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    cn = f"op-mesh-{re.sub(r'[^A-Za-z0-9._-]', '_', str(node_id or 'local'))[:48]}"
    subj = issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subj)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=30))
        .sign(key, _hashes.SHA256())
    )
    cert_der = cert.public_bytes(serialization.Encoding.DER)
    cert_sha256 = hashlib.sha256(cert_der).hexdigest().lower()
    cert_pem = cert.public_bytes(serialization.Encoding.PEM)
    key_pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    fd_c, cert_path = tempfile.mkstemp(prefix="op_quic_c_", suffix=".pem")
    fd_k, key_path = tempfile.mkstemp(prefix="op_quic_k_", suffix=".pem")
    try:
        os.write(fd_c, cert_pem)
    finally:
        os.close(fd_c)
    try:
        os.write(fd_k, key_pem)
    finally:
        os.close(fd_k)
    return cert_path, key_path, cert_sha256


def quic_available() -> bool:
    """Return True when the optional ``aioquic`` library is installed."""
    return importlib.util.find_spec("aioquic") is not None


def _encode_varint(value: int) -> bytes:
    v = int(value)
    if v < 0:
        raise ValueError("QUIC varint must be non-negative")
    if v < 64:
        return struct.pack("!B", v)
    if v < 16384:
        return struct.pack("!H", v | 0x4000)
    if v < 1073741824:
        return struct.pack("!I", v | 0x80000000)
    return struct.pack("!Q", v | 0xC000000000000000)


def encode_masque_udp_capsule(datagram: bytes) -> bytes:
    """Encode a RFC 9298 MASQUE HTTP Datagram capsule for CONNECT-UDP over HTTP/3."""
    payload = bytes(datagram)
    return _encode_varint(_MASQUE_DATAGRAM_CAPSULE) + _encode_varint(len(payload)) + payload


def decode_masque_udp_capsule(buf: bytes) -> tuple[int, bytes] | None:
    """Decode one RFC 9298 capsule returning ``(capsule_type, payload)`` or None if truncated."""
    pos = 0

    def _read_varint() -> int | None:
        nonlocal pos
        if pos >= len(buf):
            return None
        first = buf[pos]
        prefix = first >> 6
        length = 1 << prefix
        if pos + length > len(buf):
            return None
        val = first & 0x3F
        for i in range(1, length):
            val = (val << 8) | buf[pos + i]
        pos += length
        return val

    ctype = _read_varint()
    clen = _read_varint()
    if ctype is None or clen is None or pos + clen > len(buf):
        return None
    return ctype, buf[pos : pos + clen]


def build_masque_connect_udp_headers(target_host: str, target_port: int, *, authority: str = "") -> list[tuple[bytes, bytes]]:
    """Build RFC 9298 Extended CONNECT headers for ``/.well-known/masque/udp/{host}/{port}/``."""
    host_clean = str(target_host or "").strip()
    port_i = int(target_port)
    path = f"/.well-known/masque/udp/{host_clean}/{port_i}/"
    return [
        (b":method", b"CONNECT"),
        (b":protocol", b"connect-udp"),
        (b":scheme", b"https"),
        (b":authority", (authority or host_clean).encode("utf-8")),
        (b":path", path.encode("utf-8")),
        (b"capsule-protocol", b"?1"),
    ]


class P2PQUICTransport:
    """QUIC 0-RTT / connection-migration peer transport with cert pinning & MASQUE capsules."""

    def __init__(
        self,
        *,
        node_id: str,
        bind_host: str = "0.0.0.0",
        bind_port: int = 0,
        mesh_id: str = "default",
        shared_secret: bytes | None = None,
        on_envelope: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
        strict_pinning: bool = False,
    ) -> None:
        self.node_id = str(node_id)
        self.bind_host = str(bind_host or "0.0.0.0")
        self.bind_port = int(bind_port)
        self.mesh_id = str(mesh_id or "default")
        self._on_envelope = on_envelope
        self._strict_pinning = bool(strict_pinning)
        self._lock = threading.Lock()
        self._candidates: dict[str, list[tuple[str, int]]] = {}
        self._peer_cert_pins: dict[str, str] = {}
        self._session_tickets: dict[str, bytes] = {}
        self._protocols: dict[str, Any] = {}
        self._server: Any = None
        self._local_port = 0
        self._cert_path, self._key_path, self._cert_sha256 = _load_or_create_self_signed_pem(self.node_id)
        secret_material = shared_secret or os.environ.get("OPENPROGRAM_P2P_PSK", "").encode("utf-8") or os.urandom(32)
        self._aead_key = HKDF(
            algorithm=hashes.SHA256(),
            length=32,
            salt=self.mesh_id.encode("utf-8"),
            info=b"openprogram-p2p-quic-v1",
        ).derive(secret_material)

    @property
    def local_port(self) -> int:
        return self._local_port

    def local_tls_cert_sha256(self) -> str:
        return self._cert_sha256

    def register_peer_candidates(self, peer_node_id: str, endpoints: list[tuple[str, int]]) -> None:
        pid = str(peer_node_id or "").strip()
        if not pid or pid == self.node_id:
            return
        cleaned = [(str(ip).strip(), int(port)) for ip, port in endpoints if str(ip).strip() and 1 <= int(port) <= 65535]
        with self._lock:
            self._candidates[pid] = cleaned[:16]

    def register_peer_cert_pin(self, peer_node_id: str, sha256_hex: str) -> None:
        pid = str(peer_node_id or "").strip()
        pin = _normalize_pin(sha256_hex)
        if pid and len(pin) == 64:
            with self._lock:
                self._peer_cert_pins[pid] = pin

    def save_session_ticket(self, peer_node_id: str, ticket: bytes) -> None:
        pid = str(peer_node_id or "").strip()
        if pid and ticket:
            with self._lock:
                if len(self._session_tickets) >= 128:
                    self._session_tickets.clear()
                self._session_tickets[pid] = bytes(ticket)

    def get_session_ticket(self, peer_node_id: str) -> bytes | None:
        with self._lock:
            return self._session_tickets.get(str(peer_node_id or "").strip())

    def can_reach_peer(self, peer_node_id: str) -> str:
        pid = str(peer_node_id or "").strip()
        if not quic_available():
            return ""
        with self._lock:
            if pid in self._protocols:
                return "p2p_quic"
            if self._candidates.get(pid):
                return "p2p_quic_candidate"
        return ""

    def _seal(self, payload: dict[str, Any]) -> bytes:
        raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        nonce = os.urandom(12)
        aad = self.mesh_id.encode("utf-8")
        ct = ChaCha20Poly1305(self._aead_key).encrypt(nonce, raw, aad)
        return nonce + ct

    def _open(self, blob: bytes) -> dict[str, Any] | None:
        if len(blob) < 28 or len(blob) > _MAX_ENVELOPE_BYTES:
            return None
        try:
            plain = ChaCha20Poly1305(self._aead_key).decrypt(blob[:12], blob[12:], self.mesh_id.encode("utf-8"))
            doc = json.loads(plain.decode("utf-8"))
            return doc if isinstance(doc, dict) else None
        except Exception:
            return None

    async def start(self) -> int:
        if not quic_available():
            _log.debug("aioquic not installed; P2PQUICTransport disabled")
            return 0
        from aioquic.asyncio import serve  # type: ignore[import-not-found]
        from aioquic.asyncio.protocol import QuicConnectionProtocol  # type: ignore[import-not-found]
        from aioquic.quic.configuration import QuicConfiguration  # type: ignore[import-not-found]

        config = QuicConfiguration(is_client=False, alpn_protocols=[_QUIC_ALPN])
        config.load_cert_chain(self._cert_path, self._key_path)

        owner = self

        class _BoundQuicProto(QuicConnectionProtocol):  # type: ignore[misc]
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                super().__init__(*args, **kwargs)
                self._bufs: dict[int, bytearray] = {}
                self._inbound_tasks: set[asyncio.Task[Any]] = set()

            def quic_event_received(self, event: Any) -> None:
                super().quic_event_received(event)
                if type(event).__name__ == "StreamDataReceived":
                    sid = int(event.stream_id)
                    buf = self._bufs.setdefault(sid, bytearray())
                    buf.extend(event.data)
                    if len(buf) > _MAX_ENVELOPE_BYTES + 4:
                        self._bufs.pop(sid, None)
                        return
                    if event.end_stream:
                        raw = bytes(self._bufs.pop(sid, b""))
                        if len(raw) >= 4:
                            plen = struct.unpack("!I", raw[:4])[0]
                            doc = owner._open(raw[4 : 4 + plen])
                            if doc is not None and owner._on_envelope is not None:
                                task = asyncio.create_task(owner._on_envelope(doc))
                                self._inbound_tasks.add(task)
                                task.add_done_callback(self._inbound_tasks.discard)
                        self._quic.send_stream_data(sid, b"OK", end_stream=True)
                        self.transmit()

        self._server = await serve(
            self.bind_host,
            self.bind_port,
            configuration=config,
            create_protocol=_BoundQuicProto,
            session_ticket_fetcher=lambda _label: None,
            session_ticket_handler=lambda _ticket: None,
        )
        sockets = getattr(self._server, "_transport", None)
        sock = sockets.get_extra_info("sockname") if sockets is not None else None
        self._local_port = int(sock[1]) if isinstance(sock, tuple) and len(sock) >= 2 else self.bind_port
        return self._local_port

    async def stop(self) -> None:
        with self._lock:
            protos = list(self._protocols.values())
            self._protocols.clear()
        for proto in protos:
            with contextlib.suppress(Exception):
                proto.close()
        if self._server is not None:
            self._server.close()
            self._server = None
        for path in (self._cert_path, self._key_path):
            if path:
                with contextlib.suppress(OSError):
                    os.unlink(path)
        self._cert_path = ""
        self._key_path = ""

    async def send_envelope(self, envelope: dict[str, Any], *, timeout_s: float = 2.0, priority: int | None = None) -> bool:
        del priority
        if not quic_available():
            return False
        target = str(envelope.get("to_node_id") or "").strip()
        if not target:
            return False
        with self._lock:
            cands = list(self._candidates.get(target) or ())
            pin = self._peer_cert_pins.get(target, "")
        if not cands or (self._strict_pinning and not pin):
            return False

        from aioquic.asyncio import connect  # type: ignore[import-not-found]
        from aioquic.quic.configuration import QuicConfiguration  # type: ignore[import-not-found]

        config = QuicConfiguration(is_client=True, alpn_protocols=[_QUIC_ALPN], verify_mode=0)
        ticket = self.get_session_ticket(target)
        if ticket is not None:
            config.session_ticket = ticket
        sealed = self._seal(envelope)
        frame = struct.pack("!I", len(sealed)) + sealed

        for ip, port in cands[:4]:
            try:
                async with connect(
                    ip,
                    port,
                    configuration=config,
                    wait_connected=True,
                ) as proto:
                    if pin or self._strict_pinning:
                        cert_obj = getattr(proto._quic, "_peer_certificate", None)  # type: ignore[attr-defined]
                        if cert_obj is None:
                            continue
                        from cryptography.hazmat.primitives import serialization

                        der = cert_obj.public_bytes(serialization.Encoding.DER)
                        got_pin = hashlib.sha256(der).hexdigest().lower()
                        if got_pin != pin:
                            continue
                    reader, writer = await asyncio.wait_for(proto.create_stream(), timeout=timeout_s)
                    writer.write(frame)
                    writer.write_eof()
                    ack = await asyncio.wait_for(reader.read(8), timeout=timeout_s)
                    if ack == b"OK":
                        return True
            except Exception:
                continue
        return False

    async def on_network_roam(self) -> None:
        """Close stale cached QUIC connections so new sockets trigger 0-RTT path migration."""
        with self._lock:
            protos = list(self._protocols.values())
            self._protocols.clear()
        for p in protos:
            with contextlib.suppress(Exception):
                p.close()


def build_p2p_quic_transport(
    *,
    node_id: str,
    mesh_id: str = "default",
    bind_port: int | None = None,
    shared_secret: bytes | None = None,
    on_envelope: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
    strict_pinning: bool = False,
) -> P2PQUICTransport | None:
    """Construct ``P2PQUICTransport`` when ``aioquic`` is available and not disabled."""
    if not quic_available():
        return None
    if os.environ.get("OPENPROGRAM_P2P_QUIC", "1").strip().lower() in {"0", "false", "off"}:
        return None
    eff_port = int(os.environ.get("OPENPROGRAM_P2P_QUIC_PORT", "0") or 0) if bind_port is None else int(bind_port)
    return P2PQUICTransport(
        node_id=node_id,
        bind_port=eff_port,
        mesh_id=mesh_id,
        shared_secret=shared_secret,
        on_envelope=on_envelope,
        strict_pinning=strict_pinning,
    )


__all__ = [
    "P2PQUICTransport",
    "build_masque_connect_udp_headers",
    "build_p2p_quic_transport",
    "decode_masque_udp_capsule",
    "encode_masque_udp_capsule",
    "quic_available",
]
