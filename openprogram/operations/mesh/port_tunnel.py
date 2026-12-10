"""Signed Cross-Node Loopback Port Tunneling (127.0.0.1 proxying w/ SHA-256 token & CSP sandbox)."""
from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import hmac
import logging
import os
import secrets
import threading
import time
from typing import Any, Mapping
from urllib.parse import parse_qsl, quote as _quote, urlencode
import uuid

import httpx

from openprogram.operations.mesh.coordinator import MESH_PATH_HEADER, MeshCoordinator
from openprogram.state.mesh_state import get_mesh_state_store

_log = logging.getLogger(__name__)

_MIN_TUNNEL_PORT = 1024
_MAX_TUNNEL_PORT = 65535
_MIN_TTL_S = 60.0
_MAX_TTL_S = 86_400.0
_MAX_PROXY_BODY_BYTES = 2 * 1024 * 1024
_BLOCKED_TUNNEL_PORTS = frozenset({2375, 2376, 5432, 6379, 18100, 18200})
_HOP_BY_HOP_HEADERS = frozenset({
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
    "host",
    "content-length",
    "authorization",
    "cookie",
    "x-tunnel-token",
})
_STRIPPED_RESPONSE_HEADERS = _HOP_BY_HOP_HEADERS | frozenset({
    "set-cookie",
    "content-security-policy",
    "x-content-type-options",
    "x-frame-options",
})


def _is_blocked_port(port: int) -> bool:
    if port in _BLOCKED_TUNNEL_PORTS:
        return True
    env_p = os.environ.get("OPENPROGRAM_PORT", "").strip()
    if env_p.isdigit() and int(env_p) == port:
        return True
    return False


def _strip_tunnel_query_token(query: str) -> str:
    if not query:
        return ""
    pairs = [(k, v) for k, v in parse_qsl(query, keep_blank_values=True) if k.lower() != "token"]
    return urlencode(pairs, doseq=True)


async def _read_capped_response(resp: httpx.Response, limit: int = _MAX_PROXY_BODY_BYTES) -> bytes | None:
    chunks: list[bytes] = []
    total = 0
    async for chunk in resp.aiter_bytes():
        total += len(chunk)
        if total > limit:
            return None
        chunks.append(chunk)
    return b"".join(chunks)


def _hash_tunnel_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class MeshPortTunnelManager:
    """Manages signed loopback HTTP tunnels locally or forwarded via MeshCoordinator."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._local_handlers: dict[int, httpx.AsyncBaseTransport] = {}

    def register_test_transport(self, port: int, transport: httpx.AsyncBaseTransport | None) -> None:
        """Register or clear an optional ASGI transport for deterministic testing of loopback ports."""
        with self._lock:
            if transport is None:
                self._local_handlers.pop(int(port), None)
            else:
                self._local_handlers[int(port)] = transport

    def open_tunnel(
        self,
        coord: MeshCoordinator,
        *,
        target_node_id: str | None = None,
        target_port: int,
        ttl_s: float = 3600.0,
        protocol: str = "http",
        local_bind_port: int | None = None,
        tunnel_id: str | None = None,
        signed_token_hash: str | None = None,
        owner_node_id: str | None = None,
    ) -> dict[str, Any]:
        if isinstance(target_port, bool):
            raise ValueError("target_port cannot be boolean")
        port_i = int(target_port)
        if port_i < _MIN_TUNNEL_PORT or port_i > _MAX_TUNNEL_PORT:
            raise ValueError(f"target_port must be in [{_MIN_TUNNEL_PORT}, {_MAX_TUNNEL_PORT}]")
        if _is_blocked_port(port_i):
            raise ValueError(f"target_port {port_i} is blocked for security reasons")
        if isinstance(ttl_s, bool):
            raise ValueError("ttl_s cannot be boolean")
        ttl_f = max(_MIN_TTL_S, min(float(ttl_s), _MAX_TTL_S))
        proto = str(protocol or "http").strip().lower()
        if proto not in {"http", "ws"}:
            raise ValueError(f"unsupported tunnel protocol: {protocol!r}")

        st = coord.store()
        ident = st.get_identity()
        tnid = str(target_node_id or ident.node_id).strip() or ident.node_id
        onid = str(owner_node_id or ident.node_id).strip() or ident.node_id
        if tnid != ident.node_id:
            if st.is_revoked(tnid):
                raise PermissionError(f"target node {tnid!r} is revoked")
            peer = st.get_peer(tnid)
            if peer is None:
                raise KeyError(f"unknown peer node: {tnid}")
            if "port_tunnel" not in peer.permissions:
                raise PermissionError(f"peer {tnid!r} lacks port_tunnel permission")

        eff_tid = str(tunnel_id or f"tun_{uuid.uuid4().hex[:14]}").strip()
        if signed_token_hash:
            plaintext_token = ""
            tok_hash = str(signed_token_hash).strip()
        else:
            plaintext_token = f"optun_{secrets.token_urlsafe(32)}"
            tok_hash = _hash_tunnel_token(plaintext_token)
        rec = st.create_port_tunnel(
            eff_tid,
            owner_node_id=onid,
            target_node_id=tnid,
            target_port=port_i,
            local_bind_port=int(local_bind_port) if local_bind_port is not None else None,
            protocol=proto,
            signed_token_hash=tok_hash,
            expires_at=time.time() + ttl_f,
        )
        out: dict[str, Any] = {
            **rec,
            "proxy_path": f"/api/mesh/tunnels/{eff_tid}/proxy/",
        }
        if plaintext_token:
            out["token"] = plaintext_token
        return out

    def close_tunnel(self, coord: MeshCoordinator, tunnel_id: str) -> dict[str, Any] | None:
        return coord.store().close_port_tunnel(tunnel_id, status="closed")

    def revoke_peer(self, node_id: str, *, store: Any = None) -> int:
        st = store or get_mesh_state_store()
        res = st.revoke_node_live_resources(node_id)
        return int(res.get("tunnels_revoked", 0))

    async def proxy_http(
        self,
        coord: MeshCoordinator,
        *,
        tunnel_id: str,
        token: str,
        method: str,
        rest_path: str = "",
        query: str = "",
        headers: Mapping[str, str] | None = None,
        body: bytes = b"",
        visited_path: tuple[str, ...] = (),
    ) -> tuple[int, dict[str, str], bytes]:
        if len(body) > _MAX_PROXY_BODY_BYTES:
            return 413, {"content-type": "application/json"}, b'{"error":"request_body_too_large"}'
        st = coord.store()
        rec = await asyncio.to_thread(st.get_port_tunnel, tunnel_id)
        if rec is None:
            return 404, {"content-type": "application/json"}, b'{"error":"tunnel_not_found"}'
        if str(rec.get("status")) != "active":
            return 403, {"content-type": "application/json"}, b'{"error":"tunnel_inactive"}'
        if time.time() > float(rec.get("expires_at") or 0.0):
            await asyncio.to_thread(st.close_port_tunnel, tunnel_id, status="expired")
            return 403, {"content-type": "application/json"}, b'{"error":"tunnel_expired"}'
        expected_hash = str(rec.get("signed_token_hash") or "")
        given_hash = _hash_tunnel_token(str(token or ""))
        if not expected_hash or not hmac.compare_digest(given_hash, expected_hash):
            return 403, {"content-type": "application/json"}, b'{"error":"invalid_tunnel_token"}'

        ident = await asyncio.to_thread(st.get_identity)
        tnid = str(rec.get("target_node_id") or "")
        if tnid != ident.node_id:
            if await asyncio.to_thread(st.is_revoked, tnid):
                await asyncio.to_thread(st.close_port_tunnel, tunnel_id, status="revoked")
                return 403, {"content-type": "application/json"}, b'{"error":"target_peer_revoked"}'
            if ident.node_id in visited_path or len(visited_path) >= 3:
                return 400, {"content-type": "application/json"}, b'{"error":"forwarding_loop_detected"}'
            peer = await asyncio.to_thread(st.get_peer, tnid)
            relay_rpc = coord.get_relay_rpc() if hasattr(coord, "get_relay_rpc") else None
            if peer is None:
                return 502, {"content-type": "application/json"}, b'{"error":"peer_unreachable"}'
            route = peer.active_route or (peer.routes[0] if peer.routes else None)
            clean_rest = str(rest_path or "").lstrip("/")
            clean_query = _strip_tunnel_query_token(query)
            fwd_hdrs = {
                k: v
                for k, v in (headers or {}).items()
                if k.lower() not in _HOP_BY_HOP_HEADERS
            }
            if route and peer.outbound_token:
                fwd_path = f"/api/mesh/tunnels/{_quote(tunnel_id, safe='')}/proxy/{clean_rest}"
                if clean_query:
                    fwd_path += f"?{clean_query}"
                http_hdrs = {**fwd_hdrs}
                http_hdrs["X-Tunnel-Token"] = str(token or "")
                http_hdrs[MESH_PATH_HEADER] = ",".join((*visited_path, ident.node_id))
                try:
                    async with coord._make_client(route, token=peer.outbound_token, timeout_s=10.0) as client:
                        async with client.stream(method.upper(), fwd_path, headers=http_hdrs, content=body) as resp:
                            raw_resp = await _read_capped_response(resp)
                            if raw_resp is None:
                                return 502, {"content-type": "application/json"}, b'{"error":"tunnel_response_too_large"}'
                            out_hdrs = {
                                k: v
                                for k, v in resp.headers.items()
                                if k.lower() not in _STRIPPED_RESPONSE_HEADERS
                            }
                            out_hdrs["X-Content-Type-Options"] = "nosniff"
                            out_hdrs["X-Frame-Options"] = "DENY"
                            out_hdrs["Content-Security-Policy"] = "sandbox"
                            return resp.status_code, out_hdrs, raw_resp
                except Exception:
                    if relay_rpc is None:
                        return 502, {"content-type": "application/json"}, b'{"error":"peer_unreachable"}'
            if relay_rpc is not None:
                try:
                    rpc_status, rpc_data = await relay_rpc.call_peer(
                        tnid,
                        "POST",
                        f"/api/mesh/tunnels/{_quote(tunnel_id, safe='')}/rpc-proxy",
                        {
                            "token": str(token or ""),
                            "method": str(method or "GET").upper(),
                            "rest_path": clean_rest,
                            "query": clean_query,
                            "headers": fwd_hdrs,
                            "body_b64": base64.b64encode(body).decode("ascii") if body else "",
                            "visited_path": [*visited_path, ident.node_id],
                        },
                        timeout_s=12.0,
                    )
                except Exception:
                    _log.debug("P2P tunnel RPC proxy failed for %s", tnid, exc_info=True)
                    return 502, {"content-type": "application/json"}, b'{"error":"peer_unreachable"}'
                if rpc_status >= 400 and "status_code" not in rpc_data:
                    return 502, {"content-type": "application/json"}, b'{"error":"peer_unreachable"}'
                raw_b64 = str(rpc_data.get("body_b64") or "")
                try:
                    raw_resp = base64.b64decode(raw_b64.encode("ascii"), validate=True) if raw_b64 else b""
                except (binascii.Error, UnicodeEncodeError, ValueError):
                    return 502, {"content-type": "application/json"}, b'{"error":"invalid_tunnel_rpc_response"}'
                if len(raw_resp) > _MAX_PROXY_BODY_BYTES:
                    return 502, {"content-type": "application/json"}, b'{"error":"tunnel_response_too_large"}'
                raw_out_hdrs = rpc_data.get("headers") if isinstance(rpc_data.get("headers"), dict) else {}
                out_hdrs = {
                    str(k): str(v)
                    for k, v in raw_out_hdrs.items()
                    if (
                        isinstance(k, str)
                        and "\r" not in k
                        and "\n" not in k
                        and "\x00" not in k
                        and "\r" not in str(v)
                        and "\n" not in str(v)
                        and "\x00" not in str(v)
                        and k.lower() not in _STRIPPED_RESPONSE_HEADERS
                    )
                }
                rpc_code = int(rpc_data.get("status_code") or rpc_status or 200)
                if rpc_code < 100 or rpc_code > 599:
                    return 502, {"content-type": "application/json"}, b'{"error":"invalid_tunnel_rpc_status"}'
                out_hdrs["X-Content-Type-Options"] = "nosniff"
                out_hdrs["X-Frame-Options"] = "DENY"
                out_hdrs["Content-Security-Policy"] = "sandbox"
                return rpc_code, out_hdrs, raw_resp
            return 502, {"content-type": "application/json"}, b'{"error":"peer_unreachable"}'

        port_i = int(rec["target_port"])
        if _is_blocked_port(port_i):
            return 403, {"content-type": "application/json"}, b'{"error":"target_port_blocked"}'
        clean_rest = "/" + str(rest_path or "").lstrip("/")
        target_url = f"http://127.0.0.1:{port_i}{clean_rest}"
        clean_query = _strip_tunnel_query_token(query)
        if clean_query:
            target_url += f"?{clean_query}"
        fwd_hdrs = {
            k: v
            for k, v in (headers or {}).items()
            if k.lower() not in _HOP_BY_HOP_HEADERS
        }
        with self._lock:
            test_transport = self._local_handlers.get(port_i)
        try:
            if test_transport is not None:
                async with httpx.AsyncClient(transport=test_transport, base_url=f"http://127.0.0.1:{port_i}", timeout=10.0) as cli:
                    async with cli.stream(method.upper(), target_url, headers=fwd_hdrs, content=body) as resp:
                        raw_resp = await _read_capped_response(resp)
                        if raw_resp is None:
                            return 502, {"content-type": "application/json"}, b'{"error":"tunnel_response_too_large"}'
            else:
                async with httpx.AsyncClient(timeout=10.0) as cli:
                    async with cli.stream(method.upper(), target_url, headers=fwd_hdrs, content=body) as resp:
                        raw_resp = await _read_capped_response(resp)
                        if raw_resp is None:
                            return 502, {"content-type": "application/json"}, b'{"error":"tunnel_response_too_large"}'
        except Exception:
            _log.debug("loopback tunnel proxy connection failed on 127.0.0.1:%s", port_i, exc_info=True)
            return 502, {"content-type": "application/json"}, b'{"error":"local_target_unreachable"}'

        out_hdrs = {
            k: v
            for k, v in resp.headers.items()
            if k.lower() not in _STRIPPED_RESPONSE_HEADERS
        }
        out_hdrs["X-Content-Type-Options"] = "nosniff"
        out_hdrs["X-Frame-Options"] = "DENY"
        out_hdrs["Content-Security-Policy"] = "sandbox"
        return resp.status_code, out_hdrs, raw_resp


_TUN_LOCK = threading.Lock()
_DEFAULT_TUN_MGR: MeshPortTunnelManager | None = None


def get_mesh_port_tunnel_manager() -> MeshPortTunnelManager:
    global _DEFAULT_TUN_MGR
    with _TUN_LOCK:
        if _DEFAULT_TUN_MGR is None:
            _DEFAULT_TUN_MGR = MeshPortTunnelManager()
        return _DEFAULT_TUN_MGR


def reset_mesh_port_tunnel_manager() -> None:
    global _DEFAULT_TUN_MGR
    with _TUN_LOCK:
        _DEFAULT_TUN_MGR = None


__all__ = [
    "MeshPortTunnelManager",
    "get_mesh_port_tunnel_manager",
    "reset_mesh_port_tunnel_manager",
]
