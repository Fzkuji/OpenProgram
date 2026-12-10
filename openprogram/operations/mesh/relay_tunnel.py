"""Zero-Config E2EE NAT Relay & Blind Frame Broker (X25519 + HKDF-SHA256 + AES-256-GCM)."""
from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass, field
import hashlib
import hmac
import json
import os
import struct
import threading
import time
from typing import Any
import zlib

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import x25519
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

_MAX_FRAME_BYTES = 512 * 1024  # 512 KiB
_COMPRESS_MIN_BYTES = 512
_COMPRESS_LEVEL = 6
_HKDF_INFO = b"openprogram-mesh-e2ee-relay-v1"
_UDP_MAC_HKDF_INFO = b"openprogram-mesh-p2p-udp-mac-v1"
_PAIR_HKDF_INFO = b"openprogram-mesh-p2p-pair-v1"
_MAX_PAIRING_PAYLOAD_BYTES = 16 * 1024


@dataclass
class E2EEPeerKeyState:
    peer_node_id: str
    shared_key: bytes
    send_seq: int = 0
    recv_max_seq: int = 0
    recv_window_seqs: set[int] = field(default_factory=set)
    udp_mac_key: bytes | None = None


_REPLAY_WINDOW_SIZE = 64


class E2EECryptoSession:
    """Per-node X25519 + HKDF + AES-256-GCM session manager with strict monotonic replay protection."""

    def __init__(self, node_id: str, mesh_id: str = "default") -> None:
        self.node_id = str(node_id or "").strip()
        if not self.node_id:
            raise ValueError("node_id is required")
        self.mesh_id = str(mesh_id or "default").strip() or "default"
        self._priv = x25519.X25519PrivateKey.generate()
        pub_raw = self._priv.public_key().public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )
        self.public_key_b64 = base64.b64encode(pub_raw).decode("ascii")
        self._lock = threading.Lock()
        self._peers: dict[str, E2EEPeerKeyState] = {}

    def register_peer_pubkey(self, peer_node_id: str, peer_pubkey_b64: str) -> None:
        pnid = str(peer_node_id or "").strip()
        if not pnid or pnid == self.node_id:
            raise ValueError("valid peer_node_id is required")
        raw_pub = base64.b64decode(peer_pubkey_b64.encode("ascii"), validate=True)
        peer_pub = x25519.X25519PublicKey.from_public_bytes(raw_pub)
        secret = self._priv.exchange(peer_pub)
        # Bind transcript keys symmetrically across both nodes via sorted node_id salt
        pair = "|".join(sorted((self.node_id, pnid)))
        salt = hashlib.sha256(f"{self.mesh_id}:{pair}".encode("utf-8")).digest()
        aes_key = HKDF(
            algorithm=hashes.SHA256(),
            length=32,
            salt=salt,
            info=_HKDF_INFO,
        ).derive(secret)
        with self._lock:
            existing = self._peers.get(pnid)
            if existing is not None and hmac.compare_digest(existing.shared_key, aes_key):
                return
            self._peers[pnid] = E2EEPeerKeyState(peer_node_id=pnid, shared_key=aes_key)

    def remove_peer(self, peer_node_id: str) -> None:
        with self._lock:
            self._peers.pop(str(peer_node_id or "").strip(), None)

    def has_peer(self, peer_node_id: str) -> bool:
        pnid = str(peer_node_id or "").strip()
        with self._lock:
            return bool(pnid) and pnid in self._peers

    def derive_peer_mac_key(self, peer_node_id: str) -> bytes | None:
        """Derive a dedicated 32-byte HKDF-SHA256 MAC key for UDP P2P framing."""
        pnid = str(peer_node_id or "").strip()
        with self._lock:
            state = self._peers.get(pnid)
            if state is None:
                return None
            if state.udp_mac_key is not None:
                return state.udp_mac_key
            shared_key = state.shared_key
        mac_key = HKDF(
            algorithm=hashes.SHA256(),
            length=32,
            salt=None,
            info=_UDP_MAC_HKDF_INFO,
        ).derive(shared_key)
        with self._lock:
            cur = self._peers.get(pnid)
            if cur is not None and hmac.compare_digest(cur.shared_key, shared_key):
                cur.udp_mac_key = mac_key
        return mac_key

    def _derive_pairing_key(self, peer_node_id: str, peer_pubkey_b64: str) -> bytes:
        """Derive a stateless AES-256-GCM key for zero-server UDP pairing without mutating _peers."""
        pnid = str(peer_node_id or "").strip()
        if not pnid or pnid == self.node_id:
            raise ValueError("valid peer_node_id is required")
        raw_pub = base64.b64decode(peer_pubkey_b64.encode("ascii"), validate=True)
        if len(raw_pub) != 32:
            raise ValueError("invalid X25519 peer public key length")
        peer_pub = x25519.X25519PublicKey.from_public_bytes(raw_pub)
        secret = self._priv.exchange(peer_pub)
        pair = "|".join(sorted((self.node_id, pnid)))
        salt = hashlib.sha256(f"{self.mesh_id}:{pair}".encode("utf-8")).digest()
        return HKDF(
            algorithm=hashes.SHA256(),
            length=32,
            salt=salt,
            info=_PAIR_HKDF_INFO,
        ).derive(secret)

    def encrypt_pairing_packet(
        self,
        peer_node_id: str,
        peer_pubkey_b64: str,
        payload_bytes: bytes,
        *,
        kind: str,
    ) -> dict[str, Any]:
        """Encrypt a one-scan UDP pairing payload using stateless X25519 + HKDF-SHA256 AES-GCM."""
        if len(payload_bytes) > _MAX_PAIRING_PAYLOAD_BYTES:
            raise ValueError(f"pairing payload exceeds {_MAX_PAIRING_PAYLOAD_BYTES} bytes")
        target = str(peer_node_id or "").strip()
        key = self._derive_pairing_key(target, peer_pubkey_b64)
        nonce = os.urandom(12)
        aad = f"{self.mesh_id}:{self.node_id}:{target}:{kind}".encode("utf-8")
        ct = AESGCM(key).encrypt(nonce, payload_bytes, aad)
        return {
            "v": 1,
            "mesh_id": self.mesh_id,
            "from_node_id": self.node_id,
            "to_node_id": target,
            "kind": str(kind),
            "nonce_b64": base64.b64encode(nonce).decode("ascii"),
            "ciphertext_b64": base64.b64encode(ct).decode("ascii"),
        }

    def decrypt_pairing_packet(
        self,
        sender_node_id: str,
        sender_pubkey_b64: str,
        packet: dict[str, Any],
        *,
        expected_kind: str,
    ) -> bytes:
        """Decrypt and authenticate an inbound zero-server UDP pairing AEAD packet."""
        sender = str(sender_node_id or "").strip()
        if str(packet.get("to_node_id") or "").strip() != self.node_id:
            raise PermissionError("pairing packet target_node_id mismatch")
        if str(packet.get("from_node_id") or "").strip() != sender:
            raise PermissionError("pairing packet from_node_id mismatch")
        if str(packet.get("mesh_id") or "").strip() != self.mesh_id:
            raise PermissionError("pairing packet mesh_id mismatch")
        if str(packet.get("kind") or "").strip() != expected_kind:
            raise PermissionError("pairing packet kind mismatch")
        nonce = base64.b64decode(str(packet.get("nonce_b64") or "").encode("ascii"), validate=True)
        if len(nonce) != 12:
            raise ValueError("invalid pairing nonce length")
        ct = base64.b64decode(str(packet.get("ciphertext_b64") or "").encode("ascii"), validate=True)
        key = self._derive_pairing_key(sender, sender_pubkey_b64)
        aad = f"{self.mesh_id}:{sender}:{self.node_id}:{expected_kind}".encode("utf-8")
        return AESGCM(key).decrypt(nonce, ct, aad)

    def encrypt_envelope(
        self,
        to_node_id: str,
        payload_bytes: bytes,
        *,
        kind: str = "frame",
        aad_extra: bytes = b"",
        compress: bool = True,
    ) -> dict[str, Any]:
        if len(payload_bytes) > _MAX_FRAME_BYTES:
            raise ValueError(f"payload exceeds max frame size {_MAX_FRAME_BYTES}")
        target = str(to_node_id or "").strip()
        comp = ""
        wire_plain = payload_bytes
        if compress and len(payload_bytes) >= _COMPRESS_MIN_BYTES:
            compressed = zlib.compress(payload_bytes, level=_COMPRESS_LEVEL)
            if len(compressed) < len(payload_bytes):
                wire_plain = compressed
                comp = "zlib"

        with self._lock:
            state = self._peers.get(target)
            if state is None:
                raise KeyError(f"unpaired E2EE peer: {target}")
            state.send_seq += 1
            seq = state.send_seq
            key = state.shared_key

        nonce = os.urandom(12)
        header_aad = f"{self.mesh_id}:{self.node_id}:{target}:{seq}:{kind}:comp={comp or 'none'}".encode("utf-8")
        aad = header_aad + b"\x00" + struct.pack("!I", len(aad_extra)) + aad_extra
        ciphertext = AESGCM(key).encrypt(nonce, wire_plain, aad)
        envelope: dict[str, Any] = {
            "v": 1,
            "mesh_id": self.mesh_id,
            "from_node_id": self.node_id,
            "to_node_id": target,
            "kind": str(kind or "frame"),
            "seq": seq,
            "nonce_b64": base64.b64encode(nonce).decode("ascii"),
            "ciphertext_b64": base64.b64encode(ciphertext).decode("ascii"),
            "aad_extra_b64": base64.b64encode(aad_extra).decode("ascii") if aad_extra else "",
        }
        if comp:
            envelope["comp"] = comp
        return envelope

    def decrypt_envelope(self, envelope: dict[str, Any]) -> bytes:
        sender = str(envelope.get("from_node_id") or "").strip()
        target = str(envelope.get("to_node_id") or "").strip()
        if target != self.node_id:
            raise PermissionError("envelope target_node_id mismatch")
        raw_seq = envelope.get("seq")
        if isinstance(raw_seq, bool) or not isinstance(raw_seq, int) or raw_seq < 1:
            raise ValueError("invalid envelope seq")
        seq = int(raw_seq)
        kind = str(envelope.get("kind") or "frame")
        comp = str(envelope.get("comp") or "").strip().lower()
        if comp not in ("", "zlib"):
            raise ValueError(f"unsupported envelope compression: {comp!r}")
        nonce = base64.b64decode(str(envelope.get("nonce_b64") or "").encode("ascii"), validate=True)
        if len(nonce) != 12:
            raise ValueError("invalid AES-GCM nonce length")
        ciphertext = base64.b64decode(str(envelope.get("ciphertext_b64") or "").encode("ascii"), validate=True)
        aad_extra_b64 = str(envelope.get("aad_extra_b64") or "")
        aad_extra = base64.b64decode(aad_extra_b64.encode("ascii"), validate=True) if aad_extra_b64 else b""

        with self._lock:
            state = self._peers.get(sender)
            if state is None:
                raise PermissionError(f"unknown E2EE sender: {sender}")
            floor_seq = max(0, state.recv_max_seq - _REPLAY_WINDOW_SIZE)
            if seq <= floor_seq or seq in state.recv_window_seqs:
                raise PermissionError(f"replay detected: seq {seq} (max {state.recv_max_seq})")
            key = state.shared_key

        header_aad = f"{self.mesh_id}:{sender}:{target}:{seq}:{kind}:comp={comp or 'none'}".encode("utf-8")
        aad = header_aad + b"\x00" + struct.pack("!I", len(aad_extra)) + aad_extra
        plaintext = AESGCM(key).decrypt(nonce, ciphertext, aad)
        with self._lock:
            cur = self._peers.get(sender)
            if cur is None or not hmac.compare_digest(cur.shared_key, key):
                raise PermissionError(f"peer state changed during decrypt for {sender}")
            floor_seq = max(0, cur.recv_max_seq - _REPLAY_WINDOW_SIZE)
            if seq <= floor_seq or seq in cur.recv_window_seqs:
                raise PermissionError(f"concurrent replay detected: seq {seq} (max {cur.recv_max_seq})")
            if seq > cur.recv_max_seq:
                cur.recv_max_seq = seq
            cur.recv_window_seqs.add(seq)
            cutoff = max(0, cur.recv_max_seq - _REPLAY_WINDOW_SIZE)
            cur.recv_window_seqs = {s for s in cur.recv_window_seqs if s > cutoff}
        if comp == "zlib":
            decomp = zlib.decompressobj()
            chunks: list[bytes] = []
            total = 0
            try:
                mv = memoryview(plaintext)
                for off in range(0, len(mv), 4096):
                    remaining = (_MAX_FRAME_BYTES + 1) - total
                    piece = decomp.decompress(mv[off : off + 4096], remaining)
                    if piece:
                        total += len(piece)
                        if total > _MAX_FRAME_BYTES:
                            raise ValueError(f"decompressed envelope exceeds max frame size {_MAX_FRAME_BYTES}")
                        chunks.append(piece)
                    if decomp.unconsumed_tail:
                        raise ValueError(f"decompressed envelope exceeds max frame size {_MAX_FRAME_BYTES}")
                if not decomp.eof:
                    raise ValueError("corrupt or incomplete compressed envelope payload")
                tail = decomp.flush()
                if tail:
                    total += len(tail)
                    if total > _MAX_FRAME_BYTES:
                        raise ValueError(f"decompressed envelope exceeds max frame size {_MAX_FRAME_BYTES}")
                    chunks.append(tail)
            except zlib.error as exc:
                raise ValueError("corrupt compressed envelope payload") from exc
            plaintext = b"".join(chunks)
        return plaintext


@dataclass
class RelayRegistration:
    node_id: str
    mesh_id: str
    pubkey_b64: str
    queue: asyncio.Queue[dict[str, Any]]
    loop: asyncio.AbstractEventLoop | None = None
    connected_at: float = field(default_factory=time.time)


def _enqueue_frame_safe(q: asyncio.Queue[dict[str, Any]], item: dict[str, Any]) -> bool:
    try:
        q.put_nowait(item)
        return True
    except asyncio.QueueFull:
        return False


def _deliver_to_registration(reg: RelayRegistration, item: dict[str, Any]) -> bool:
    lp = reg.loop
    if lp is not None and lp.is_running():
        try:
            cur = asyncio.get_running_loop()
        except RuntimeError:
            cur = None
        if cur is not lp:
            try:
                lp.call_soon_threadsafe(_enqueue_frame_safe, reg.queue, item)
                return True
            except RuntimeError:
                return False
    return _enqueue_frame_safe(reg.queue, item)


class MeshRelayBroker:
    """Blind E2EE relay broker forwarding opaque encrypted frames across NAT-isolated nodes."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._nodes: dict[str, RelayRegistration] = {}

    def register_node(
        self,
        node_id: str,
        *,
        mesh_id: str = "default",
        pubkey_b64: str = "",
        loop: asyncio.AbstractEventLoop | None = None,
    ) -> asyncio.Queue[dict[str, Any]]:
        nid = str(node_id or "").strip()
        if not nid:
            raise ValueError("node_id is required")
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=256)
        eff_loop = loop
        if eff_loop is None:
            try:
                eff_loop = asyncio.get_running_loop()
            except RuntimeError:
                eff_loop = None
        reg = RelayRegistration(
            node_id=nid,
            mesh_id=str(mesh_id or "default"),
            pubkey_b64=str(pubkey_b64 or ""),
            queue=q,
            loop=eff_loop,
        )
        with self._lock:
            self._nodes[nid] = reg
        return q

    def disconnect_node(self, node_id: str, *, queue: asyncio.Queue[dict[str, Any]] | None = None) -> None:
        nid = str(node_id or "").strip()
        with self._lock:
            existing = self._nodes.get(nid)
            if existing is None:
                return
            if queue is not None and existing.queue is not queue:
                return
            reg = self._nodes.pop(nid, None)
        if reg is not None:
            _deliver_to_registration(reg, {"type": "relay.disconnected", "node_id": nid})

    def list_connected(self, *, mesh_id: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            regs = list(self._nodes.values())
        out: list[dict[str, Any]] = []
        for r in regs:
            if mesh_id and r.mesh_id != mesh_id:
                continue
            out.append({
                "node_id": r.node_id,
                "mesh_id": r.mesh_id,
                "pubkey_b64": r.pubkey_b64,
                "connected_at": r.connected_at,
            })
        return out

    def list_mesh_peers(self, mesh_id: str) -> list[dict[str, str]]:
        """Return compact ``node_id`` + ``pubkey_b64`` directory for connected peers in *mesh_id*."""
        return [
            {"node_id": row["node_id"], "pubkey_b64": row["pubkey_b64"]}
            for row in self.list_connected(mesh_id=mesh_id)
        ]

    def forward_frame(self, sender_node_id: str, envelope: dict[str, Any]) -> bool:
        """Forward an opaque E2EE envelope without inspecting or decrypting its payload."""
        raw_json = json.dumps(envelope, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        if len(raw_json) > _MAX_FRAME_BYTES + 16_384:
            raise ValueError("relay envelope exceeds frame size cap")
        to_nid = str(envelope.get("to_node_id") or "").strip()
        from_nid = str(envelope.get("from_node_id") or "").strip()
        if not to_nid or from_nid != sender_node_id:
            raise PermissionError("envelope sender mismatch")
        with self._lock:
            src_reg = self._nodes.get(sender_node_id)
            dst_reg = self._nodes.get(to_nid)
        if src_reg is None or dst_reg is None:
            return False
        if src_reg.mesh_id != dst_reg.mesh_id:
            raise PermissionError("cross-mesh relay forwarding is forbidden")
        return _deliver_to_registration(dst_reg, {"type": "relay.frame", "envelope": envelope})


_BROKER_LOCK = threading.Lock()
_DEFAULT_BROKER: MeshRelayBroker | None = None


def get_mesh_relay_broker() -> MeshRelayBroker:
    global _DEFAULT_BROKER
    with _BROKER_LOCK:
        if _DEFAULT_BROKER is None:
            _DEFAULT_BROKER = MeshRelayBroker()
        return _DEFAULT_BROKER


def reset_mesh_relay_broker() -> None:
    global _DEFAULT_BROKER
    with _BROKER_LOCK:
        _DEFAULT_BROKER = None


__all__ = [
    "E2EECryptoSession",
    "MeshRelayBroker",
    "get_mesh_relay_broker",
    "reset_mesh_relay_broker",
]
