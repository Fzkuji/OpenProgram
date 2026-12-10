"""Zero-server serverless ``op2p://v1/`` peer pairing bootstrap using X25519 + NAT endpoint bundles."""
from __future__ import annotations

import asyncio
import base64
import binascii
import ipaddress
import json
import math
import re
import secrets
import time
from typing import TYPE_CHECKING, Any

from cryptography.hazmat.primitives.asymmetric import x25519

from openprogram.operations.mesh.coordinator import MeshCoordinatorError, validate_mesh_route
from openprogram.operations.mesh.p2p_nat import (
    NatProfile,
    discover_global_ipv6_addresses,
    discover_lan_ipv4,
)
from openprogram.state.mesh_state import (
    ALL_PEER_PERMISSIONS,
    DEFAULT_PEER_PERMISSIONS,
    MESH_TOKEN_PREFIX,
)

if TYPE_CHECKING:
    from openprogram.operations.mesh.coordinator import MeshCoordinator
    from openprogram.operations.mesh.p2p_udp import P2PUDPTransport

INVITE_PREFIX = "op2p://v1/"
_MAX_INVITE_URI_CHARS = 8192
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")


def _valid_id(raw: Any) -> str:
    s = str(raw or "").strip()
    if not s or ".." in s or _SAFE_ID_RE.fullmatch(s) is None:
        raise ValueError(f"invalid node/mesh identifier: {raw!r}")
    return s


def create_serverless_p2p_invite(
    coord: MeshCoordinator,
    p2p: P2PUDPTransport,
    *,
    nat_profile: NatProfile | None = None,
    ttl_s: float = 600.0,
    permissions: tuple[str, ...] | list[str] | None = None,
) -> dict[str, Any]:
    """Mint a signed-key, offline-shareable ``op2p://v1/...`` URI (QR/clipboard) requiring zero server."""
    st = coord.store()
    ident = st.get_identity()
    code, expires_at = st.create_pairing_code(
        label="op2p",
        permissions=permissions,
        ttl_s=ttl_s,
    )
    eff_nat = nat_profile or p2p._last_nat_profile
    if eff_nat is None:
        eff_nat = NatProfile(
            local_port=p2p.local_ipv4_port,
            lan_ipv4=discover_lan_ipv4(),
            global_ipv6=tuple(discover_global_ipv6_addresses()),
            local_ipv6_port=p2p.local_ipv6_port,
        )
    candidates = eff_nat.endpoint_candidates()[:16]
    routes = [r for r in coord.local_routes() if isinstance(r, str) and r.strip()][:6]
    pubkey_b64 = p2p.channel.crypto.public_key_b64
    doc = {
        "v": 1,
        "node_id": ident.node_id,
        "mesh_id": ident.mesh_id,
        "display_name": str(ident.display_name or ident.node_id)[:64],
        "pubkey_b64": pubkey_b64,
        "pairing_token": code,
        "routes": routes,
        "candidates": candidates,
        "expires_at": float(expires_at),
    }
    raw = json.dumps(doc, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    token = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    invite_uri = f"{INVITE_PREFIX}{token}"
    if len(invite_uri) > _MAX_INVITE_URI_CHARS:
        doc["candidates"] = candidates[:6]
        doc["routes"] = routes[:2]
        raw = json.dumps(doc, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        token = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
        invite_uri = f"{INVITE_PREFIX}{token}"
    if len(invite_uri) > _MAX_INVITE_URI_CHARS:
        raise ValueError("serverless P2P invite URI exceeds maximum size")
    return {
        "invite_uri": invite_uri,
        "node_id": ident.node_id,
        "mesh_id": ident.mesh_id,
        "expires_at": float(expires_at),
        "candidates": doc["candidates"],
        "routes": doc["routes"],
        "pubkey_b64": pubkey_b64,
    }


def parse_serverless_p2p_invite(invite_uri: str, *, now: float | None = None) -> dict[str, Any]:
    """Decode and strictly validate an ``op2p://v1/...`` invite URI."""
    raw = str(invite_uri or "").strip()
    if not raw.startswith(INVITE_PREFIX):
        raise ValueError("invite_uri must start with 'op2p://v1/'")
    if len(raw) > _MAX_INVITE_URI_CHARS:
        raise ValueError("invite_uri exceeds 8192 character limit")
    b64_part = raw[len(INVITE_PREFIX) :]
    if not b64_part:
        raise ValueError("empty op2p invite payload")
    padded = b64_part + ("=" * (-len(b64_part) % 4))
    try:
        decoded = base64.urlsafe_b64decode(padded.encode("ascii"))
        doc = json.loads(decoded.decode("utf-8"))
    except (binascii.Error, UnicodeDecodeError, ValueError) as exc:
        raise ValueError("malformed op2p invite encoding") from exc
    if not isinstance(doc, dict) or doc.get("v") != 1:
        raise ValueError("unsupported op2p invite version")

    node_id = _valid_id(doc.get("node_id"))
    mesh_id = _valid_id(doc.get("mesh_id"))

    exp = doc.get("expires_at")
    if isinstance(exp, bool) or not isinstance(exp, (int, float)) or not math.isfinite(float(exp)):
        raise ValueError("invalid invite expires_at")
    cur_now = float(now if now is not None else time.time())
    if float(exp) <= cur_now:
        raise ValueError("op2p invite has expired")

    pub_b64 = str(doc.get("pubkey_b64") or "").strip()
    try:
        pub_raw = base64.b64decode(pub_b64.encode("ascii"), validate=True)
        if len(pub_raw) != 32:
            raise ValueError("invalid X25519 key length")
        x25519.X25519PublicKey.from_public_bytes(pub_raw)
    except Exception as exc:
        raise ValueError("invalid X25519 pubkey_b64 in invite") from exc

    pairing_token = str(doc.get("pairing_token") or "").strip()
    if not pairing_token or len(pairing_token) > 256:
        raise ValueError("invalid pairing_token in invite")

    raw_routes = doc.get("routes") or []
    if not isinstance(raw_routes, list):
        raise ValueError("routes must be a list")
    clean_routes: list[str] = []
    for raw_r in raw_routes[:6]:
        try:
            canon = validate_mesh_route(str(raw_r or ""))
        except MeshCoordinatorError as exc:
            raise ValueError(f"invalid invite route: {exc}") from exc
        if canon not in clean_routes:
            clean_routes.append(canon)

    raw_cands = doc.get("candidates") or []
    if not isinstance(raw_cands, list):
        raise ValueError("candidates must be a list")
    clean_cands: list[dict[str, Any]] = []
    seen_ep: set[tuple[str, int]] = set()
    for item in raw_cands[:16]:
        if not isinstance(item, dict):
            continue
        raw_ip = str(item.get("ip") or "").strip().split("%", 1)[0]
        try:
            ip_obj = ipaddress.ip_address(raw_ip)
            raw_port = item.get("port")
            if isinstance(raw_port, bool):
                continue
            port_val = int(raw_port or 0)
        except (ValueError, TypeError):
            continue
        if (
            ip_obj.is_multicast
            or ip_obj.is_unspecified
            or ip_obj.is_link_local
            or ip_obj.is_reserved
            or not (1 <= port_val <= 65535)
        ):
            raise ValueError(f"unsafe P2P candidate address rejected: {raw_ip!r}:{port_val}")
        ep = (str(ip_obj), port_val)
        if ep in seen_ep:
            continue
        seen_ep.add(ep)
        clean_cands.append({"ip": ep[0], "port": ep[1], "kind": str(item.get("kind") or "p2p")[:32]})

    return {
        "v": 1,
        "node_id": node_id,
        "mesh_id": mesh_id,
        "display_name": str(doc.get("display_name") or node_id)[:64],
        "pubkey_b64": pub_b64,
        "pairing_token": pairing_token,
        "routes": clean_routes,
        "candidates": clean_cands,
        "expires_at": float(exp),
    }


async def accept_serverless_p2p_invite(
    coord: MeshCoordinator,
    p2p: P2PUDPTransport,
    invite_uri: str,
    *,
    punch_timeout_s: float = 2.5,
    permissions: tuple[str, ...] | list[str] | None = None,
) -> dict[str, Any]:
    """Accept an ``op2p://v1/...`` invite, bind X25519 + candidates, and UDP-hole-punch immediately."""
    parsed = parse_serverless_p2p_invite(invite_uri)
    st = coord.store()
    ident = await asyncio.to_thread(st.get_identity)
    inv_nid = parsed["node_id"]
    if inv_nid == ident.node_id:
        raise ValueError("cannot pair node with itself")
    if await asyncio.to_thread(st.is_revoked, inv_nid):
        raise PermissionError(f"peer {inv_nid!r} is revoked")
    existing = await asyncio.to_thread(st.get_peer, inv_nid)
    if existing is not None and existing.status == "revoked":
        raise PermissionError(f"peer {inv_nid!r} is revoked")

    if p2p.local_port <= 0:
        await p2p.start()

    perms = [p for p in (permissions or DEFAULT_PEER_PERMISSIONS) if p in ALL_PEER_PERMISSIONS] or list(
        DEFAULT_PEER_PERMISSIONS
    )
    endpoints = [(c["ip"], int(c["port"])) for c in parsed["candidates"]]
    token_for_inviter = f"{MESH_TOKEN_PREFIX}{inv_nid}.{secrets.token_urlsafe(32)}"

    welcome = None
    if endpoints and hasattr(p2p, "pair_peer_over_udp"):
        welcome = await p2p.pair_peer_over_udp(
            inv_nid,
            parsed["pubkey_b64"],
            parsed["pairing_token"],
            endpoints,
            peer_token_for_target=token_for_inviter,
            display_name=ident.display_name,
            routes=coord.local_routes(),
            timeout_s=max(0.4, float(punch_timeout_s)),
        )

    p2p.channel.register_peer_key(inv_nid, parsed["pubkey_b64"])
    mutually_paired = welcome is not None and isinstance(welcome.get("peer_token"), str)
    allowed_perms = set(perms)
    eff_perms = (
        [
            p
            for p in (welcome.get("permissions") or perms)
            if isinstance(p, str) and p in allowed_perms and p in ALL_PEER_PERMISSIONS
        ]
        if mutually_paired and isinstance(welcome, dict)
        else perms
    ) or perms

    def _persist_peer() -> None:
        disp = str((welcome.get("display_name") if mutually_paired and isinstance(welcome, dict) else None) or parsed["display_name"])
        st.upsert_peer(
            node_id=inv_nid,
            mesh_id=parsed["mesh_id"],
            display_name=disp,
            routes=parsed["routes"],
            active_route=parsed["routes"][0] if parsed["routes"] else None,
            outbound_token=str(welcome["peer_token"]) if mutually_paired and isinstance(welcome, dict) else None,
            inbound_token=token_for_inviter if mutually_paired else None,
            permissions=eff_perms,
            status="online",
        )
        eff_nat = p2p._last_nat_profile or NatProfile(
            local_port=p2p.local_ipv4_port,
            lan_ipv4=discover_lan_ipv4(),
            global_ipv6=tuple(discover_global_ipv6_addresses()),
            local_ipv6_port=p2p.local_ipv6_port,
        )
        p2p.publish_local_endpoints_to_crdt(eff_nat, store=st)

    await asyncio.to_thread(_persist_peer)

    if endpoints:
        p2p.register_peer_candidates(inv_nid, endpoints)

    if mutually_paired:
        with p2p._lock:
            route = p2p._direct_peers.get(inv_nid)
        if route is None:
            route = await p2p.punch_peer(inv_nid, candidates=endpoints or None, timeout_s=max(0.4, float(punch_timeout_s)))
    else:
        route = await p2p.punch_peer(inv_nid, candidates=endpoints or None, timeout_s=max(0.4, float(punch_timeout_s)))

    return {
        "ok": True,
        "mutually_paired": bool(mutually_paired),
        "node_id": inv_nid,
        "mesh_id": parsed["mesh_id"],
        "display_name": parsed["display_name"],
        "punched": route is not None,
        "mode": p2p.can_reach_peer(inv_nid) or ("direct" if parsed["routes"] else "offline"),
        "direct_addr": (
            {"ip": route.addr[0], "port": route.addr[1], "rtt_ms": route.rtt_ms}
            if route is not None
            else None
        ),
    }


__all__ = [
    "INVITE_PREFIX",
    "accept_serverless_p2p_invite",
    "create_serverless_p2p_invite",
    "parse_serverless_p2p_invite",
]
