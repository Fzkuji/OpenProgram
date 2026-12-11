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

from cryptography.hazmat.primitives.asymmetric import ed25519, x25519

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


class P2PPairingError(ValueError):
    """Raised when serverless ``op2p://`` P2P invite parsing or pairing fails."""


def _valid_id(raw: Any) -> str:
    s = str(raw or "").strip()
    if not s or ".." in s or _SAFE_ID_RE.fullmatch(s) is None:
        raise ValueError(f"invalid node/mesh identifier: {raw!r}")
    return s


def create_serverless_p2p_invite(
    coord: MeshCoordinator,
    p2p: P2PUDPTransport,
    *,
    p2p_tcp: Any | None = None,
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
    eff_tcp = p2p_tcp
    if eff_tcp is None and hasattr(p2p, "channel") and hasattr(p2p.channel, "get_p2p_tcp_transport"):
        eff_tcp = p2p.channel.get_p2p_tcp_transport()
    if eff_nat is None:
        eff_nat = NatProfile(
            local_port=p2p.local_ipv4_port,
            lan_ipv4=discover_lan_ipv4(),
            global_ipv6=tuple(discover_global_ipv6_addresses()),
            local_ipv6_port=p2p.local_ipv6_port,
            tcp_local_port=int(getattr(eff_tcp, "local_ipv4_port", 0) or 0) if eff_tcp is not None else 0,
            tcp_ipv6_port=int(getattr(eff_tcp, "local_ipv6_port", 0) or 0) if eff_tcp is not None else 0,
            tcp_router_mapped_port=int(getattr(eff_tcp, "_router_mapped_port", 0) or 0) if eff_tcp is not None else 0,
        )
    candidates = eff_nat.endpoint_candidates()[:16]
    tcp_candidates = eff_nat.tcp_endpoint_candidates()[:8]
    if not tcp_candidates and eff_tcp is not None and int(getattr(eff_tcp, "local_port", 0) or 0) > 0:
        tcp_prof = NatProfile(
            local_port=eff_nat.local_port,
            lan_ipv4=eff_nat.lan_ipv4,
            global_ipv6=eff_nat.global_ipv6,
            upnp_external_ip=eff_nat.upnp_external_ip,
            tcp_local_port=int(getattr(eff_tcp, "local_ipv4_port", 0) or getattr(eff_tcp, "local_port", 0) or 0),
            tcp_ipv6_port=int(getattr(eff_tcp, "local_ipv6_port", 0) or 0),
            tcp_router_mapped_port=int(getattr(eff_tcp, "_router_mapped_port", 0) or 0),
        )
        tcp_candidates = tcp_prof.tcp_endpoint_candidates()[:8]
    routes = [r for r in coord.local_routes() if isinstance(r, str) and r.strip()][:6]
    pubkey_b64 = p2p.channel.crypto.public_key_b64
    static_ed_pub = str(
        getattr(p2p.channel.crypto, "static_public_key_b64", "")
        or getattr(ident, "static_ed25519_pub_b64", "")
        or ""
    ).strip()
    key_epoch = max(
        1,
        int(getattr(p2p.channel.crypto, "key_epoch", 1) or getattr(ident, "key_epoch", 1) or 1),
    )
    doc = {
        "v": 1,
        "node_id": ident.node_id,
        "mesh_id": ident.mesh_id,
        "display_name": str(ident.display_name or ident.node_id)[:64],
        "pubkey_b64": pubkey_b64,
        "static_ed25519_pub_b64": static_ed_pub,
        "key_epoch": key_epoch,
        "pairing_token": code,
        "routes": routes,
        "candidates": candidates,
        "tcp_candidates": tcp_candidates,
        "expires_at": float(expires_at),
    }
    raw = json.dumps(doc, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    token = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    invite_uri = f"{INVITE_PREFIX}{token}"
    if len(invite_uri) > _MAX_INVITE_URI_CHARS:
        doc["candidates"] = candidates[:6]
        doc["tcp_candidates"] = tcp_candidates[:4]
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
        "tcp_candidates": doc["tcp_candidates"],
        "routes": doc["routes"],
        "pubkey_b64": pubkey_b64,
        "static_ed25519_pub_b64": static_ed_pub,
        "key_epoch": key_epoch,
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

    static_ed_pub = str(doc.get("static_ed25519_pub_b64") or "").strip()
    if static_ed_pub:
        try:
            ed_raw = base64.b64decode(static_ed_pub.encode("ascii"), validate=True)
            if len(ed_raw) != 32:
                raise ValueError("invalid Ed25519 key length")
            ed25519.Ed25519PublicKey.from_public_bytes(ed_raw)
        except Exception as exc:
            raise ValueError("invalid Ed25519 static_ed25519_pub_b64 in invite") from exc

    raw_epoch = doc.get("key_epoch")
    key_epoch = (
        raw_epoch
        if isinstance(raw_epoch, int) and not isinstance(raw_epoch, bool) and raw_epoch >= 1
        else 1
    )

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

    def _validate_cand_list(items: list[Any], *, limit: int) -> list[dict[str, Any]]:
        cleaned: list[dict[str, Any]] = []
        seen_ep: set[tuple[str, int]] = set()
        for item in items[:limit]:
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
            cand_doc: dict[str, Any] = {
                "ip": ep[0],
                "port": ep[1],
                "kind": str(item.get("kind") or "p2p")[:32],
            }
            if isinstance(item.get("proto"), str) and item["proto"] in {"udp", "tcp"}:
                cand_doc["proto"] = item["proto"]
            cleaned.append(cand_doc)
        return cleaned

    clean_cands = _validate_cand_list(raw_cands, limit=16)
    raw_tcp_cands = doc.get("tcp_candidates") or []
    if not isinstance(raw_tcp_cands, list):
        raise ValueError("tcp_candidates must be a list")
    clean_tcp_cands = _validate_cand_list(raw_tcp_cands, limit=8)

    return {
        "v": 1,
        "node_id": node_id,
        "mesh_id": mesh_id,
        "display_name": str(doc.get("display_name") or node_id)[:64],
        "pubkey_b64": pub_b64,
        "static_ed25519_pub_b64": static_ed_pub,
        "key_epoch": key_epoch,
        "pairing_token": pairing_token,
        "routes": clean_routes,
        "candidates": clean_cands,
        "tcp_candidates": clean_tcp_cands,
        "expires_at": float(exp),
    }


async def accept_serverless_p2p_invite(
    coord: MeshCoordinator,
    p2p: P2PUDPTransport,
    invite_uri: str,
    *,
    p2p_tcp: Any | None = None,
    punch_timeout_s: float = 2.5,
    permissions: tuple[str, ...] | list[str] | None = None,
) -> dict[str, Any]:
    """Accept an ``op2p://v1/...`` invite, bind X25519 + candidates, and UDP-hole-punch / TCP-pair immediately."""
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

    eff_tcp = p2p_tcp
    if eff_tcp is None and hasattr(p2p, "channel") and hasattr(p2p.channel, "get_p2p_tcp_transport"):
        eff_tcp = p2p.channel.get_p2p_tcp_transport()

    perms = [p for p in (permissions or DEFAULT_PEER_PERMISSIONS) if p in ALL_PEER_PERMISSIONS] or list(
        DEFAULT_PEER_PERMISSIONS
    )
    endpoints = [(c["ip"], int(c["port"])) for c in parsed["candidates"]]
    tcp_endpoints = [(c["ip"], int(c["port"])) for c in parsed.get("tcp_candidates") or ()]
    token_for_inviter = f"{MESH_TOKEN_PREFIX}{inv_nid}.{secrets.token_urlsafe(32)}"

    welcome = None
    paired_via_tcp = False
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
    ephemeral_tcp = None
    if welcome is None and tcp_endpoints:
        if eff_tcp is None:
            from openprogram.operations.mesh.p2p_tcp import P2PTCPTransport

            ephemeral_tcp = P2PTCPTransport(p2p.channel)
            await ephemeral_tcp.start()
            eff_tcp = ephemeral_tcp
        if hasattr(eff_tcp, "pair_peer_over_tcp"):
            welcome = await eff_tcp.pair_peer_over_tcp(
                inv_nid,
                parsed["pubkey_b64"],
                parsed["pairing_token"],
                tcp_endpoints,
                peer_token_for_target=token_for_inviter,
                display_name=ident.display_name,
                routes=coord.local_routes(),
                timeout_s=max(0.5, float(punch_timeout_s)),
            )
            paired_via_tcp = welcome is not None

    try:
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

        welcome_static = (
            str(welcome.get("static_ed25519_pub_b64") or "").strip()
            if mutually_paired and isinstance(welcome, dict)
            else ""
        )
        eff_static = str(parsed.get("static_ed25519_pub_b64") or welcome_static or "").strip()
        raw_welcome_epoch = (
            welcome.get("key_epoch") if mutually_paired and isinstance(welcome, dict) else None
        )
        eff_epoch = (
            int(raw_welcome_epoch)
            if isinstance(raw_welcome_epoch, int)
            and not isinstance(raw_welcome_epoch, bool)
            and raw_welcome_epoch >= 1
            else int(parsed.get("key_epoch") or 1)
        )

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
            p2p.channel.register_peer_key(
                inv_nid,
                parsed["pubkey_b64"],
                static_pubkey_b64=eff_static or None,
                key_epoch=eff_epoch,
                allow_rotate=True,
                persist=True,
                allow_unannounced_initial=True,
            )
            eff_nat = p2p._last_nat_profile or NatProfile(
                local_port=p2p.local_ipv4_port,
                lan_ipv4=discover_lan_ipv4(),
                global_ipv6=tuple(discover_global_ipv6_addresses()),
                local_ipv6_port=p2p.local_ipv6_port,
                tcp_local_port=int(getattr(eff_tcp, "local_ipv4_port", 0) or 0) if eff_tcp is not None else 0,
                tcp_ipv6_port=int(getattr(eff_tcp, "local_ipv6_port", 0) or 0) if eff_tcp is not None else 0,
                tcp_router_mapped_port=int(getattr(eff_tcp, "_router_mapped_port", 0) or 0) if eff_tcp is not None else 0,
            )
            p2p.publish_local_endpoints_to_crdt(eff_nat, store=st)

        await asyncio.to_thread(_persist_peer)

        if endpoints:
            p2p.register_peer_candidates(inv_nid, endpoints)
        if tcp_endpoints and eff_tcp is not None and ephemeral_tcp is None and hasattr(eff_tcp, "register_peer_candidates"):
            eff_tcp.register_peer_candidates(inv_nid, tcp_endpoints)

        if mutually_paired:
            with p2p._lock:
                route = p2p._direct_peers.get(inv_nid)
            if route is None and not paired_via_tcp:
                route = await p2p.punch_peer(inv_nid, candidates=endpoints or None, timeout_s=max(0.4, float(punch_timeout_s)))
        else:
            route = await p2p.punch_peer(inv_nid, candidates=endpoints or None, timeout_s=max(0.4, float(punch_timeout_s)))

        mode = p2p.can_reach_peer(inv_nid)
        if mode is None and paired_via_tcp:
            mode = "p2p_tcp"
        return {
            "ok": True,
            "mutually_paired": bool(mutually_paired),
            "node_id": inv_nid,
            "mesh_id": parsed["mesh_id"],
            "display_name": parsed["display_name"],
            "punched": route is not None or paired_via_tcp,
            "mode": mode or ("direct" if parsed["routes"] else "offline"),
            "direct_addr": (
                {"ip": route.addr[0], "port": route.addr[1], "rtt_ms": route.rtt_ms}
                if route is not None
                else None
            ),
        }
    finally:
        if ephemeral_tcp is not None:
            existing_tcp = p2p.channel.get_p2p_tcp_transport() if hasattr(p2p.channel, "get_p2p_tcp_transport") else None
            if existing_tcp is None and paired_via_tcp and hasattr(p2p.channel, "attach_p2p_tcp_transport"):
                p2p.channel.attach_p2p_tcp_transport(ephemeral_tcp)
            elif existing_tcp is not ephemeral_tcp:
                await ephemeral_tcp.stop()


__all__ = [
    "INVITE_PREFIX",
    "P2PPairingError",
    "accept_serverless_p2p_invite",
    "create_serverless_p2p_invite",
    "parse_serverless_p2p_invite",
]
