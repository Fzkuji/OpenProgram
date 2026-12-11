"""Zero-Config E2EE NAT Relay & Blind Frame Broker (X25519 + HKDF-SHA256 + AES-256-GCM)."""
from __future__ import annotations

import asyncio
import base64
from collections import OrderedDict
from dataclasses import dataclass, field
import hashlib
import hmac
import json
import os
import struct
import threading
import time
from typing import Any
import uuid
import zlib

from cryptography.exceptions import InvalidSignature, InvalidTag
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ed25519, x25519
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

_MAX_FRAME_BYTES = 512 * 1024  # 512 KiB
_MAX_FEDERATION_HOPS = 2
_MAX_FED_SEEN = 4096
_COMPRESS_MIN_BYTES = 512
_COMPRESS_LEVEL = 6
_HKDF_INFO = b"openprogram-mesh-e2ee-relay-v1"
_UDP_MAC_HKDF_INFO = b"openprogram-mesh-p2p-udp-mac-v1"
_STREAM_AEAD_HKDF_INFO = b"openprogram-mesh-p2p-stream-aead-v1"
_PAIR_HKDF_INFO = b"openprogram-mesh-p2p-pair-v1"
_MAX_PAIRING_PAYLOAD_BYTES = 16 * 1024
STREAM_AEAD_OVERHEAD_BYTES = 28


@dataclass
class E2EEPeerKeyState:
    peer_node_id: str
    shared_key: bytes
    send_seq: int = 0
    recv_max_seq: int = 0
    recv_window_seqs: set[int] = field(default_factory=set)
    udp_mac_key: bytes | None = None
    stream_aead_key: bytes | None = None
    previous_shared_key: bytes | None = None
    previous_udp_mac_key: bytes | None = None
    previous_stream_aead_key: bytes | None = None
    key_epoch: int = 0
    pubkey_b64: str = ""
    static_pubkey_b64: str = ""


_REPLAY_WINDOW_SIZE = 64


class E2EECryptoSession:
    """Per-node Ed25519-authenticated X25519 + HKDF + AES-256-GCM session manager."""

    def __init__(
        self,
        node_id: str,
        mesh_id: str = "default",
        *,
        static_ed25519_priv_bytes: bytes | None = None,
        key_epoch: int = 1,
    ) -> None:
        self.node_id = str(node_id or "").strip()
        if not self.node_id:
            raise ValueError("node_id is required")
        self.mesh_id = str(mesh_id or "default").strip() or "default"
        if static_ed25519_priv_bytes is not None:
            self._ed_priv = ed25519.Ed25519PrivateKey.from_private_bytes(static_ed25519_priv_bytes)
        else:
            self._ed_priv = ed25519.Ed25519PrivateKey.generate()
        ed_pub_raw = self._ed_priv.public_key().public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )
        self.static_public_key_b64 = base64.b64encode(ed_pub_raw).decode("ascii")
        self.key_epoch = max(1, int(key_epoch))
        self._priv = x25519.X25519PrivateKey.generate()
        pub_raw = self._priv.public_key().public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )
        self.public_key_b64 = base64.b64encode(pub_raw).decode("ascii")
        self._lock = threading.Lock()
        self._peers: dict[str, E2EEPeerKeyState] = {}

    def get_peer_pubkey(self, peer_node_id: str) -> str | None:
        pnid = str(peer_node_id or "").strip()
        with self._lock:
            st = self._peers.get(pnid)
            return st.pubkey_b64 if st is not None and st.pubkey_b64 else None

    @property
    def private_key_b64(self) -> str:
        """Base64-encoded raw X25519 private key for E2EE rendezvous mailbox derivation."""
        raw = self._priv.private_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PrivateFormat.Raw,
            encryption_algorithm=serialization.NoEncryption(),
        )
        return base64.b64encode(raw).decode("ascii")

    def get_peer_epoch(self, peer_node_id: str) -> int:
        pnid = str(peer_node_id or "").strip()
        with self._lock:
            st = self._peers.get(pnid)
            return st.key_epoch if st is not None else 0

    def get_peer_static_pubkey(self, peer_node_id: str) -> str | None:
        pnid = str(peer_node_id or "").strip()
        with self._lock:
            st = self._peers.get(pnid)
            return st.static_pubkey_b64 if st is not None and st.static_pubkey_b64 else None

    def sign_key_announcement(self, *, ts: float | None = None) -> dict[str, Any]:
        """Sign an ephemeral X25519 key + epoch with this node's persistent Ed25519 identity."""
        payload = {
            "v": 1,
            "mesh_id": self.mesh_id,
            "node_id": self.node_id,
            "key_epoch": self.key_epoch,
            "pubkey_b64": self.public_key_b64,
            "static_pubkey_b64": self.static_public_key_b64,
            "ts": round(float(time.time() if ts is None else ts), 3),
        }
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        sig = self._ed_priv.sign(canonical)
        return {**payload, "sig_b64": base64.b64encode(sig).decode("ascii")}

    @staticmethod
    def verify_key_announcement(
        announcement: Any,
        *,
        expected_node_id: str | None = None,
        expected_mesh_id: str | None = None,
        expected_static_pubkey_b64: str | None = None,
        max_skew_s: float = 3600.0,
    ) -> bool:
        if not isinstance(announcement, dict) or int(announcement.get("v") or 0) != 1:
            return False
        nid = str(announcement.get("node_id") or "").strip()
        mid = str(announcement.get("mesh_id") or "").strip()
        pub_b64 = str(announcement.get("pubkey_b64") or "").strip()
        ed_pub_b64 = str(announcement.get("static_pubkey_b64") or "").strip()
        sig_b64 = str(announcement.get("sig_b64") or "").strip()
        if not nid or not mid or not pub_b64 or not ed_pub_b64 or not sig_b64:
            return False
        if expected_node_id and nid != str(expected_node_id).strip():
            return False
        if expected_mesh_id and mid != str(expected_mesh_id).strip():
            return False
        if expected_static_pubkey_b64 and not hmac.compare_digest(
            ed_pub_b64,
            str(expected_static_pubkey_b64).strip(),
        ):
            return False
        raw_epoch = announcement.get("key_epoch")
        if isinstance(raw_epoch, bool) or not isinstance(raw_epoch, int) or raw_epoch < 1:
            return False
        raw_ts = announcement.get("ts")
        if isinstance(raw_ts, bool) or not isinstance(raw_ts, (int, float)):
            return False
        f_ts = float(raw_ts)
        if f_ts != f_ts or abs(time.time() - f_ts) > max(1.0, float(max_skew_s)):
            return False
        try:
            raw_x = base64.b64decode(pub_b64.encode("ascii"), validate=True)
            raw_ed = base64.b64decode(ed_pub_b64.encode("ascii"), validate=True)
            raw_sig = base64.b64decode(sig_b64.encode("ascii"), validate=True)
            if len(raw_x) != 32 or len(raw_ed) != 32 or len(raw_sig) != 64:
                return False
            ed_pub = ed25519.Ed25519PublicKey.from_public_bytes(raw_ed)
            body = {k: v for k, v in announcement.items() if k != "sig_b64"}
            canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
            ed_pub.verify(raw_sig, canonical)
            return True
        except (InvalidSignature, ValueError, TypeError):
            return False

    def register_peer_pubkey(
        self,
        peer_node_id: str,
        peer_pubkey_b64: str,
        *,
        key_epoch: int | None = None,
        static_pubkey_b64: str | None = None,
        allow_rotate: bool = False,
    ) -> bool:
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
        eff_epoch = max(0, int(key_epoch)) if key_epoch is not None else 0
        clean_static = str(static_pubkey_b64 or "").strip()
        with self._lock:
            existing = self._peers.get(pnid)
            if existing is not None:
                if (
                    existing.static_pubkey_b64
                    and clean_static
                    and not hmac.compare_digest(existing.static_pubkey_b64, clean_static)
                ):
                    raise ValueError(f"peer {pnid!r} static Ed25519 public key mismatch")
                if hmac.compare_digest(existing.shared_key, aes_key):
                    if clean_static and not existing.static_pubkey_b64:
                        existing.static_pubkey_b64 = clean_static
                    if eff_epoch > existing.key_epoch:
                        existing.key_epoch = eff_epoch
                    return False
                if not allow_rotate or eff_epoch <= existing.key_epoch:
                    return False
            pinned_static = existing.static_pubkey_b64 if (existing is not None and existing.static_pubkey_b64) else clean_static
            prev_shared = existing.shared_key if existing is not None else None
            prev_mac = existing.udp_mac_key if existing is not None else None
            prev_stream = existing.stream_aead_key if existing is not None else None
            self._peers[pnid] = E2EEPeerKeyState(
                peer_node_id=pnid,
                shared_key=aes_key,
                previous_shared_key=prev_shared,
                previous_udp_mac_key=prev_mac,
                previous_stream_aead_key=prev_stream,
                key_epoch=eff_epoch,
                pubkey_b64=peer_pubkey_b64,
                static_pubkey_b64=pinned_static,
            )
            return True

    def remove_peer(self, peer_node_id: str) -> None:
        with self._lock:
            self._peers.pop(str(peer_node_id or "").strip(), None)

    def has_peer(self, peer_node_id: str) -> bool:
        pnid = str(peer_node_id or "").strip()
        with self._lock:
            return bool(pnid) and pnid in self._peers

    @staticmethod
    def _hkdf_derive_32(shared_key: bytes, info: bytes) -> bytes:
        return HKDF(
            algorithm=hashes.SHA256(),
            length=32,
            salt=None,
            info=info,
        ).derive(shared_key)

    def _stream_aead_aad(
        self,
        sender: str,
        target: str,
        stream_id: str,
        offset: int,
        total_len: int,
        flags: int,
    ) -> bytes:
        return json.dumps(
            [self.mesh_id, sender, target, stream_id, int(offset), int(total_len), int(flags)],
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")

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
        mac_key = self._hkdf_derive_32(shared_key, _UDP_MAC_HKDF_INFO)
        with self._lock:
            cur = self._peers.get(pnid)
            if cur is not None and hmac.compare_digest(cur.shared_key, shared_key):
                cur.udp_mac_key = mac_key
        return mac_key

    def derive_peer_mac_keys(self, peer_node_id: str) -> tuple[bytes, ...]:
        """Return active and grace previous-epoch UDP MAC keys for a peer."""
        pnid = str(peer_node_id or "").strip()
        with self._lock:
            state = self._peers.get(pnid)
            if state is None:
                return ()
            cur_shared = state.shared_key
            cur_mac = state.udp_mac_key
            prev_shared = state.previous_shared_key
            prev_mac = state.previous_udp_mac_key
        if cur_mac is None:
            cur_mac = self._hkdf_derive_32(cur_shared, _UDP_MAC_HKDF_INFO)
        if prev_mac is None and prev_shared is not None:
            prev_mac = self._hkdf_derive_32(prev_shared, _UDP_MAC_HKDF_INFO)
        with self._lock:
            cur = self._peers.get(pnid)
            if cur is not None and hmac.compare_digest(cur.shared_key, cur_shared):
                cur.udp_mac_key = cur_mac
                if prev_mac is not None and cur.previous_shared_key is not None and hmac.compare_digest(cur.previous_shared_key, prev_shared or b""):
                    cur.previous_udp_mac_key = prev_mac
        return (cur_mac, prev_mac) if prev_mac is not None else (cur_mac,)

    def derive_peer_stream_key(self, peer_node_id: str) -> bytes | None:
        """Derive a dedicated 32-byte HKDF-SHA256 AES-GCM key for UDP SACK binary streams."""
        pnid = str(peer_node_id or "").strip()
        with self._lock:
            state = self._peers.get(pnid)
            if state is None:
                return None
            if state.stream_aead_key is not None:
                return state.stream_aead_key
            shared_key = state.shared_key
        stream_key = self._hkdf_derive_32(shared_key, _STREAM_AEAD_HKDF_INFO)
        with self._lock:
            cur = self._peers.get(pnid)
            if cur is not None and hmac.compare_digest(cur.shared_key, shared_key):
                cur.stream_aead_key = stream_key
        return stream_key

    def derive_peer_stream_keys(self, peer_node_id: str) -> tuple[bytes, bytes] | None:
        """Atomically return same-epoch ``(udp_mac_key, stream_aead_key)`` for a peer."""
        pnid = str(peer_node_id or "").strip()
        with self._lock:
            state = self._peers.get(pnid)
            if state is None:
                return None
            shared_key = state.shared_key
            mac_key = state.udp_mac_key
            stream_key = state.stream_aead_key
        if mac_key is None:
            mac_key = self._hkdf_derive_32(shared_key, _UDP_MAC_HKDF_INFO)
        if stream_key is None:
            stream_key = self._hkdf_derive_32(shared_key, _STREAM_AEAD_HKDF_INFO)
        with self._lock:
            cur = self._peers.get(pnid)
            if cur is not None and hmac.compare_digest(cur.shared_key, shared_key):
                cur.udp_mac_key = mac_key
                cur.stream_aead_key = stream_key
        return mac_key, stream_key

    def encrypt_stream_chunk(
        self,
        peer_node_id: str,
        *,
        stream_id: str,
        offset: int,
        total_len: int,
        flags: int,
        plaintext: bytes,
        stream_key: bytes | None = None,
    ) -> bytes:
        """Encrypt a UDP binary stream chunk with per-packet random nonce + canonical JSON AAD."""
        target = str(peer_node_id or "").strip()
        key = stream_key if stream_key is not None else self.derive_peer_stream_key(target)
        if key is None:
            raise PermissionError(f"missing E2EE stream key for peer {target!r}")
        nonce = os.urandom(12)
        aad = self._stream_aead_aad(self.node_id, target, stream_id, offset, total_len, flags)
        return nonce + AESGCM(key).encrypt(nonce, bytes(plaintext), aad)

    def decrypt_stream_chunk(
        self,
        sender_node_id: str,
        *,
        stream_id: str,
        offset: int,
        total_len: int,
        flags: int,
        ciphertext: bytes,
    ) -> bytes:
        """Decrypt and authenticate an inbound UDP binary stream chunk (including epoch grace)."""
        sender = str(sender_node_id or "").strip()
        raw = bytes(ciphertext)
        if len(raw) < STREAM_AEAD_OVERHEAD_BYTES:
            raise ValueError("truncated AEAD stream chunk")
        with self._lock:
            state = self._peers.get(sender)
            if state is None:
                raise PermissionError(f"missing E2EE stream key for peer {sender!r}")
            cur_shared = state.shared_key
            cur_key = state.stream_aead_key
            prev_shared = state.previous_shared_key
            prev_key = state.previous_stream_aead_key
        if cur_key is None:
            cur_key = self._hkdf_derive_32(cur_shared, _STREAM_AEAD_HKDF_INFO)
        if prev_key is None and prev_shared is not None:
            prev_key = self._hkdf_derive_32(prev_shared, _STREAM_AEAD_HKDF_INFO)
        nonce, ct = raw[:12], raw[12:]
        aad = self._stream_aead_aad(sender, self.node_id, stream_id, offset, total_len, flags)
        try:
            return AESGCM(cur_key).decrypt(nonce, ct, aad)
        except InvalidTag:
            if prev_key is not None:
                try:
                    return AESGCM(prev_key).decrypt(nonce, ct, aad)
                except InvalidTag:
                    pass
            raise PermissionError("stream chunk AEAD authentication failed") from None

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
    key_announcement: dict[str, Any] | None = None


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
    """Blind E2EE relay broker forwarding opaque encrypted frames across NAT-isolated nodes and federated relays."""

    def __init__(self, *, relay_id: str | None = None) -> None:
        self.relay_id: str = str(relay_id or f"rly_{uuid.uuid4().hex[:12]}").strip()
        self._lock = threading.Lock()
        self._nodes: dict[str, RelayRegistration] = {}
        self._fed_relays: dict[str, tuple[asyncio.AbstractEventLoop | None, asyncio.Queue[dict[str, Any]]]] = {}
        self._fed_seen: OrderedDict[str, float] = OrderedDict()

    def register_node(
        self,
        node_id: str,
        *,
        mesh_id: str = "default",
        pubkey_b64: str = "",
        key_announcement: dict[str, Any] | None = None,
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
            key_announcement=dict(key_announcement) if isinstance(key_announcement, dict) else None,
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
            item: dict[str, Any] = {
                "node_id": r.node_id,
                "mesh_id": r.mesh_id,
                "pubkey_b64": r.pubkey_b64,
                "connected_at": r.connected_at,
            }
            if r.key_announcement is not None:
                item["key_announcement"] = dict(r.key_announcement)
            out.append(item)
        return out

    def update_key_announcement(
        self,
        node_id: str,
        key_announcement: dict[str, Any],
    ) -> bool:
        """Update the signed key announcement cached for an already registered node monotonically."""
        nid = str(node_id or "").strip()
        if not nid or not isinstance(key_announcement, dict):
            return False
        raw_epoch = key_announcement.get("key_epoch")
        ann_epoch = raw_epoch if isinstance(raw_epoch, int) and not isinstance(raw_epoch, bool) else 0
        pub = str(key_announcement.get("pubkey_b64") or "").strip()
        with self._lock:
            reg = self._nodes.get(nid)
            if reg is None:
                return False
            if isinstance(reg.key_announcement, dict):
                cur_raw = reg.key_announcement.get("key_epoch")
                cur_epoch = cur_raw if isinstance(cur_raw, int) and not isinstance(cur_raw, bool) else 0
                if ann_epoch < cur_epoch:
                    return False
                if ann_epoch == cur_epoch and pub and reg.pubkey_b64 and pub != reg.pubkey_b64:
                    return False
            if pub:
                reg.pubkey_b64 = pub
            reg.key_announcement = dict(key_announcement)
        return True

    def broadcast_peer_online(self, node_id: str) -> int:
        """Broadcast a connected node's current key & signed announcement to same-mesh peers."""
        nid = str(node_id or "").strip()
        if not nid:
            return 0
        with self._lock:
            src = self._nodes.get(nid)
            if src is None:
                return 0
            targets = [
                reg
                for pid, reg in self._nodes.items()
                if pid != nid and reg.mesh_id == src.mesh_id
            ]
            event: dict[str, Any] = {
                "type": "relay.peer_online",
                "node_id": src.node_id,
                "pubkey_b64": src.pubkey_b64,
            }
            if src.key_announcement is not None:
                event["key_announcement"] = dict(src.key_announcement)
        delivered = 0
        for reg in targets:
            if _deliver_to_registration(reg, dict(event)):
                delivered += 1
        return delivered

    def list_mesh_peers(self, mesh_id: str) -> list[dict[str, Any]]:
        """Return compact ``node_id`` + ``pubkey_b64`` + optional ``key_announcement`` directory."""
        out: list[dict[str, Any]] = []
        for row in self.list_connected(mesh_id=mesh_id):
            item: dict[str, Any] = {
                "node_id": row["node_id"],
                "pubkey_b64": row["pubkey_b64"],
            }
            if isinstance(row.get("key_announcement"), dict):
                item["key_announcement"] = dict(row["key_announcement"])
            out.append(item)
        return out

    def register_federated_relay(
        self,
        peer_relay_id: str,
        *,
        loop: asyncio.AbstractEventLoop | None = None,
        replace: bool = False,
    ) -> asyncio.Queue[dict[str, Any]]:
        """Register an outbound/inbound peer relay bridge for blind multi-hop forwarding."""
        rid = str(peer_relay_id or "").strip()
        if not rid or rid == self.relay_id:
            raise ValueError("invalid peer_relay_id")
        eff_loop = loop
        if eff_loop is None:
            try:
                eff_loop = asyncio.get_running_loop()
            except RuntimeError:
                eff_loop = None
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=256)
        with self._lock:
            if rid in self._fed_relays and not replace:
                raise ValueError(f"federated relay {rid!r} already registered")
            self._fed_relays[rid] = (eff_loop, q)
        return q

    def unregister_federated_relay(
        self,
        peer_relay_id: str,
        *,
        queue: asyncio.Queue[dict[str, Any]] | None = None,
    ) -> None:
        rid = str(peer_relay_id or "").strip()
        with self._lock:
            existing = self._fed_relays.get(rid)
            if existing is None:
                return
            if queue is not None and existing[1] is not queue:
                return
            self._fed_relays.pop(rid, None)

    def list_federated_relays(self) -> list[str]:
        with self._lock:
            return list(self._fed_relays.keys())

    @staticmethod
    def _fed_dedup_key(envelope: dict[str, Any], mesh_id: str) -> str:
        from_nid = str(envelope.get("from_node_id") or "")
        to_nid = str(envelope.get("to_node_id") or "")
        pkt_id = str(envelope.get("frame_id") or envelope.get("nonce_b64") or envelope.get("seq") or "")
        if not pkt_id:
            ct = str(envelope.get("ciphertext_b64") or "")[:32]
            pkt_id = hashlib.sha256(ct.encode("ascii", errors="ignore")).hexdigest()[:16]
        return f"{mesh_id}:{from_nid}->{to_nid}:{pkt_id}"

    def _mark_fed_seen(self, dedup_key: str) -> bool:
        """Return True if *dedup_key* is fresh; False if already forwarded."""
        now = time.monotonic()
        with self._lock:
            if dedup_key in self._fed_seen:
                self._fed_seen.move_to_end(dedup_key)
                return False
            self._fed_seen[dedup_key] = now
            while len(self._fed_seen) > _MAX_FED_SEEN:
                self._fed_seen.popitem(last=False)
            return True

    def _enqueue_federated(
        self,
        packet: dict[str, Any],
        *,
        exclude_relays: set[str],
    ) -> int:
        with self._lock:
            targets = [
                (rid, lp, q)
                for rid, (lp, q) in self._fed_relays.items()
                if rid not in exclude_relays
            ]
        sent = 0
        for _rid, lp, q in targets:
            try:
                running = asyncio.get_running_loop()
            except RuntimeError:
                running = None
            if lp is not None and not lp.is_closed() and lp is not running:
                try:
                    if q.full():
                        continue
                    lp.call_soon_threadsafe(lambda qq=q, pp=packet: qq.put_nowait(pp) if not qq.full() else None)
                    sent += 1
                except RuntimeError:
                    pass
            else:
                try:
                    q.put_nowait(packet)
                    sent += 1
                except asyncio.QueueFull:
                    pass
        return sent

    def forward_federated_frame(
        self,
        source_relay_id: str,
        packet: dict[str, Any],
        *,
        expected_mesh_id: str | None = None,
    ) -> bool:
        """Accept a blind federated frame from a peer relay and deliver locally or forward within hop budget."""
        if not isinstance(packet, dict):
            raise ValueError("federated packet must be a dict")
        raw_json = json.dumps(packet, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        if len(raw_json) > _MAX_FRAME_BYTES + 24_576:
            raise ValueError("federated relay packet exceeds frame size cap")
        envelope = packet.get("envelope")
        if not isinstance(envelope, dict):
            raise ValueError("federated packet missing envelope")
        mesh_id = str(packet.get("mesh_id") or "").strip()
        if expected_mesh_id is not None and mesh_id != str(expected_mesh_id).strip():
            raise PermissionError("federated packet mesh_id mismatch")
        to_nid = str(envelope.get("to_node_id") or "").strip()
        from_nid = str(envelope.get("from_node_id") or "").strip()
        if not mesh_id or not to_nid or not from_nid:
            raise ValueError("federated packet missing mesh_id/from_node_id/to_node_id")
        raw_hops = packet.get("hop_count", 1)
        if not isinstance(raw_hops, int) or isinstance(raw_hops, bool) or raw_hops < 1 or raw_hops > _MAX_FEDERATION_HOPS:
            return False
        raw_trace = packet.get("relay_trace") or []
        if not isinstance(raw_trace, list) or not all(isinstance(x, str) and x.strip() for x in raw_trace):
            return False
        trace = [x.strip() for x in raw_trace]
        if len(trace) != raw_hops or len(set(trace)) != len(trace):
            return False
        if self.relay_id in trace:
            return False

        dedup_key = self._fed_dedup_key(envelope, mesh_id)
        with self._lock:
            dst_reg = self._nodes.get(to_nid)
        if dst_reg is not None:
            if dst_reg.mesh_id != mesh_id:
                raise PermissionError("cross-mesh federated relay forwarding is forbidden")
            if not self._mark_fed_seen(dedup_key):
                return False
            return _deliver_to_registration(dst_reg, {"type": "relay.frame", "envelope": envelope})

        if raw_hops >= _MAX_FEDERATION_HOPS:
            return False
        if not self._mark_fed_seen(dedup_key):
            return False
        next_pkt = {
            "type": "relay.federated",
            "mesh_id": mesh_id,
            "hop_count": raw_hops + 1,
            "relay_trace": [*trace, self.relay_id],
            "envelope": envelope,
        }
        return self._enqueue_federated(
            next_pkt,
            exclude_relays={source_relay_id, self.relay_id, *trace},
        ) > 0

    def forward_frame(self, sender_node_id: str, envelope: dict[str, Any]) -> bool:
        """Forward an opaque E2EE envelope locally or across federated peer relays without inspecting plaintext."""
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
            has_fed = bool(self._fed_relays)
        if src_reg is None:
            return False
        if dst_reg is not None:
            if src_reg.mesh_id != dst_reg.mesh_id:
                raise PermissionError("cross-mesh relay forwarding is forbidden")
            return _deliver_to_registration(dst_reg, {"type": "relay.frame", "envelope": envelope})
        if not has_fed:
            return False
        dedup_key = self._fed_dedup_key(envelope, src_reg.mesh_id)
        if not self._mark_fed_seen(dedup_key):
            return False
        fed_pkt = {
            "type": "relay.federated",
            "mesh_id": src_reg.mesh_id,
            "hop_count": 1,
            "relay_trace": [self.relay_id],
            "envelope": envelope,
        }
        return self._enqueue_federated(fed_pkt, exclude_relays={self.relay_id}) > 0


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
