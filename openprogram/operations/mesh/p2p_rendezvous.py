"""Zero-server encrypted blind-mailbox P2P rendezvous & BYO TURN discovery."""
from __future__ import annotations

import base64
import contextlib
import hashlib
import hmac
import json
import logging
import os
import secrets
import time
from typing import Any

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import x25519
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
import httpx

from openprogram.host.security.url_policy import (
    OwnerURLException,
    URLTrustClass,
    evaluate_url,
    normalize_origin,
)

_log = logging.getLogger(__name__)
_RENDEZVOUS_INFO = b"openprogram-p2p-rendezvous-v1"
_MAX_ENVELOPE_BYTES = 32_768


def parse_rendezvous_urls(raw: str | None = None) -> list[str]:
    """Parse configured blind dead-drop / mailbox URLs from ``OPENPROGRAM_P2P_RENDEZVOUS_URLS``."""
    val = os.environ.get("OPENPROGRAM_P2P_RENDEZVOUS_URLS", "") if raw is None else str(raw or "")
    out: list[str] = []
    seen: set[str] = set()
    for part in val.split(","):
        clean = part.strip().rstrip("/")
        if clean and clean not in seen:
            seen.add(clean)
            out.append(clean)
        if len(out) >= 8:
            break
    return out


def _rendezvous_trust_options() -> tuple[URLTrustClass, frozenset[str]]:
    allow_priv = os.environ.get("OPENPROGRAM_ALLOW_PRIVATE_RELAYS", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
    if allow_priv:
        return URLTrustClass.CONFIGURED_SERVICE, frozenset({"http", "https"})
    return URLTrustClass.UNTRUSTED_PUBLIC, frozenset({"https"})


def _derive_slot_and_key(
    local_priv_x25519_b64: str,
    peer_pub_x25519_b64: str,
    mesh_id: str,
    sender_id: str,
    recipient_id: str,
) -> tuple[str, bytes]:
    priv = x25519.X25519PrivateKey.from_private_bytes(base64.b64decode(local_priv_x25519_b64))
    pub = x25519.X25519PublicKey.from_public_bytes(base64.b64decode(peer_pub_x25519_b64))
    shared = priv.exchange(pub)
    key = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=mesh_id.encode("utf-8"),
        info=_RENDEZVOUS_INFO,
    ).derive(shared)
    slot = hmac.new(
        key,
        f"{mesh_id}:{sender_id}->{recipient_id}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()[:40]
    return slot, key


def seal_nat_mailbox_envelope(
    *,
    local_priv_x25519_b64: str,
    peer_pub_x25519_b64: str,
    mesh_id: str,
    sender_id: str,
    recipient_id: str,
    payload: dict[str, Any],
) -> tuple[str, dict[str, Any]]:
    """Seal ``payload`` for ``recipient_id`` under a blind HMAC mailbox slot."""
    slot, key = _derive_slot_and_key(
        local_priv_x25519_b64,
        peer_pub_x25519_b64,
        mesh_id,
        sender_id,
        recipient_id,
    )
    body = json.dumps(
        {**payload, "sender_id": sender_id, "mesh_id": mesh_id, "ts": time.time()},
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    nonce = secrets.token_bytes(12)
    aad = f"{mesh_id}:{sender_id}:{recipient_id}".encode("utf-8")
    ct = ChaCha20Poly1305(key).encrypt(nonce, body, aad)
    return slot, {
        "slot": slot,
        "nonce": base64.b64encode(nonce).decode("ascii"),
        "ciphertext": base64.b64encode(ct).decode("ascii"),
        "ttl_s": 300,
    }


def open_nat_mailbox_envelope(
    *,
    local_priv_x25519_b64: str,
    peer_pub_x25519_b64: str,
    mesh_id: str,
    sender_id: str,
    recipient_id: str,
    envelope: dict[str, Any],
) -> dict[str, Any] | None:
    """Verify and decrypt a sealed mailbox NAT envelope from ``sender_id``."""
    try:
        _, key = _derive_slot_and_key(
            local_priv_x25519_b64,
            peer_pub_x25519_b64,
            mesh_id,
            sender_id,
            recipient_id,
        )
        nonce = base64.b64decode(str(envelope.get("nonce") or ""))
        ct = base64.b64decode(str(envelope.get("ciphertext") or ""))
        if len(nonce) != 12 or not ct or len(ct) > _MAX_ENVELOPE_BYTES:
            return None
        aad = f"{mesh_id}:{sender_id}:{recipient_id}".encode("utf-8")
        raw = ChaCha20Poly1305(key).decrypt(nonce, ct, aad)
        doc = json.loads(raw.decode("utf-8"))
    except Exception:
        return None
    if not isinstance(doc, dict) or doc.get("sender_id") != sender_id or doc.get("mesh_id") != mesh_id:
        return None
    ts = doc.get("ts")
    if isinstance(ts, (int, float)) and abs(time.time() - float(ts)) > 600.0:
        return None
    return doc


def _evaluate_rendezvous_url(base_url: str, method: str) -> None:
    trust, schemes = _rendezvous_trust_options()
    if trust == URLTrustClass.CONFIGURED_SERVICE:
        orig = normalize_origin(base_url)
        evaluate_url(
            "mesh.p2p_rendezvous",
            method,
            base_url,
            trust_class=trust,
            configured_origin=orig,
            allowed_schemes=schemes,
            allowed_ports=None,
            allowed_methods=frozenset({"GET", "PUT"}),
            exceptions=(OwnerURLException(consumer="mesh.p2p_rendezvous", origin=orig),),
        )
        return
    evaluate_url(
        "mesh.p2p_rendezvous",
        method,
        base_url,
        trust_class=trust,
        allowed_schemes=schemes,
        allowed_methods=frozenset({"GET", "PUT"}),
    )


class BlindMailboxRendezvous:
    """E2EE zero-knowledge P2P candidate mailbox exchanger over pluggable HTTP endpoints."""

    def __init__(self, urls: list[str] | tuple[str, ...] | None = None, *, timeout_s: float = 3.0) -> None:
        self._urls = list(urls) if urls is not None else parse_rendezvous_urls()
        self._timeout_s = max(0.5, float(timeout_s))

    @property
    def enabled(self) -> bool:
        return bool(self._urls)

    async def publish_profile(
        self,
        *,
        local_priv_x25519_b64: str,
        mesh_id: str,
        local_node_id: str,
        peer_keys: dict[str, str],
        profile_payload: dict[str, Any],
    ) -> int:
        if not self._urls or not peer_keys:
            return 0
        import asyncio

        published = 0
        async with httpx.AsyncClient(timeout=self._timeout_s, follow_redirects=False) as client:
            for base_url in self._urls:
                try:
                    await asyncio.to_thread(_evaluate_rendezvous_url, base_url, "PUT")
                except Exception:
                    continue
                for peer_id, pub_b64 in peer_keys.items():
                    if not peer_id or peer_id == local_node_id or not pub_b64:
                        continue
                    try:
                        slot, env = seal_nat_mailbox_envelope(
                            local_priv_x25519_b64=local_priv_x25519_b64,
                            peer_pub_x25519_b64=pub_b64,
                            mesh_id=mesh_id,
                            sender_id=local_node_id,
                            recipient_id=peer_id,
                            payload=profile_payload,
                        )
                        resp = await client.put(f"{base_url}/slot/{slot}", json=env)
                        if 200 <= resp.status_code < 300:
                            published += 1
                    except Exception:
                        _log.debug("rendezvous publish skipped for peer %s", peer_id, exc_info=True)
        return published

    async def poll_peer_profiles(
        self,
        *,
        local_priv_x25519_b64: str,
        mesh_id: str,
        local_node_id: str,
        peer_keys: dict[str, str],
    ) -> dict[str, dict[str, Any]]:
        if not self._urls or not peer_keys:
            return {}
        import asyncio

        found: dict[str, dict[str, Any]] = {}
        async with httpx.AsyncClient(timeout=self._timeout_s, follow_redirects=False) as client:
            for base_url in self._urls:
                try:
                    await asyncio.to_thread(_evaluate_rendezvous_url, base_url, "GET")
                except Exception:
                    continue
                for peer_id, pub_b64 in peer_keys.items():
                    if not peer_id or peer_id == local_node_id or not pub_b64:
                        continue
                    try:
                        slot, _ = _derive_slot_and_key(
                            local_priv_x25519_b64, pub_b64, mesh_id, peer_id, local_node_id
                        )
                        resp = await client.get(f"{base_url}/slot/{slot}")
                        if resp.status_code != 200 or len(resp.content) > _MAX_ENVELOPE_BYTES:
                            continue
                        env = resp.json()
                    except Exception:
                        continue
                    if not isinstance(env, dict):
                        continue
                    opened = open_nat_mailbox_envelope(
                        local_priv_x25519_b64=local_priv_x25519_b64,
                        peer_pub_x25519_b64=pub_b64,
                        mesh_id=mesh_id,
                        sender_id=peer_id,
                        recipient_id=local_node_id,
                        envelope=env,
                    )
                    if opened is not None:
                        found[peer_id] = opened
        return found


__all__ = [
    "BlindMailboxRendezvous",
    "open_nat_mailbox_envelope",
    "parse_rendezvous_urls",
    "seal_nat_mailbox_envelope",
]
