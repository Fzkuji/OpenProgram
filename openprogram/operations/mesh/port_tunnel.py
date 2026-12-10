"""Signed Cross-Node Loopback Port Tunneling (127.0.0.1 proxying w/ SHA-256 token & CSP sandbox)."""
from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
from dataclasses import dataclass, field
import hashlib
import hmac
import logging
import os
import secrets
import struct
import threading
import time
from typing import Any, AsyncIterator, Mapping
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
_MAX_STREAM_BODY_BYTES = 32 * 1024 * 1024
_MAX_WS_FRAME_BYTES = 1024 * 1024
_MAX_WS_SESSIONS = 64
_WS_IDLE_TIMEOUT_S = 300.0
_WS_GUID = "258EAFA5-E914-47A9-95CA-C5AB0DC85B11"
_HTTP_STATUS_PHRASES = {
    101: "Switching Protocols",
    200: "OK",
    201: "Created",
    204: "No Content",
    304: "Not Modified",
    400: "Bad Request",
    403: "Forbidden",
    404: "Not Found",
    405: "Method Not Allowed",
    413: "Content Too Large",
    502: "Bad Gateway",
}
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


def _ws_accept_key(sec_key: str) -> str:
    digest = hashlib.sha1(
        (sec_key.strip() + _WS_GUID).encode("ascii"),
        usedforsecurity=False,
    ).digest()
    return base64.b64encode(digest).decode("ascii")


def _ws_encode_frame(opcode: int, payload: bytes, *, mask: bool = False) -> bytes:
    header = bytearray([0x80 | (opcode & 0x0F)])
    n = len(payload)
    mask_bit = 0x80 if mask else 0x00
    if n < 126:
        header.append(mask_bit | n)
    elif n <= 0xFFFF:
        header.append(mask_bit | 126)
        header.extend(struct.pack("!H", n))
    else:
        header.append(mask_bit | 127)
        header.extend(struct.pack("!Q", n))
    if not mask:
        return bytes(header) + payload
    mkey = os.urandom(4)
    masked = bytes(b ^ mkey[i & 3] for i, b in enumerate(payload))
    return bytes(header) + mkey + masked


async def _ws_read_single_frame(
    reader: asyncio.StreamReader,
    *,
    max_bytes: int = _MAX_WS_FRAME_BYTES,
) -> tuple[bool, int, bytes] | None:
    try:
        head = await reader.readexactly(2)
    except asyncio.IncompleteReadError:
        return None
    b0, b1 = head[0], head[1]
    fin = bool(b0 & 0x80)
    opcode = b0 & 0x0F
    masked = bool(b1 & 0x80)
    length = b1 & 0x7F
    try:
        if length == 126:
            length = struct.unpack("!H", await reader.readexactly(2))[0]
        elif length == 127:
            length = struct.unpack("!Q", await reader.readexactly(8))[0]
        if length > max_bytes:
            return (True, 0x8, b"")
        mask_key = await reader.readexactly(4) if masked else b""
        payload = await reader.readexactly(length) if length > 0 else b""
    except asyncio.IncompleteReadError:
        return None
    if masked and payload:
        payload = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))
    return (fin, opcode, payload)


async def _ws_read_frame(
    reader: asyncio.StreamReader,
    *,
    max_bytes: int = _MAX_WS_FRAME_BYTES,
) -> tuple[int, bytes] | None:
    frag_opcode: int | None = None
    frag_chunks: list[bytes] = []
    frag_total = 0
    while True:
        frame = await _ws_read_single_frame(reader, max_bytes=max_bytes)
        if frame is None:
            return None
        fin, opcode, payload = frame
        if opcode >= 0x8:
            return opcode, payload
        if opcode != 0x0:
            if fin:
                return opcode, payload
            frag_opcode = opcode
            frag_chunks = [payload]
            frag_total = len(payload)
            continue
        if frag_opcode is None:
            continue
        frag_total += len(payload)
        if frag_total > max_bytes:
            return 0x8, b""
        frag_chunks.append(payload)
        if fin:
            return frag_opcode, b"".join(frag_chunks)


@dataclass
class _LocalWsSession:
    ws_session_id: str
    tunnel_id: str
    owner_node_id: str
    target_node_id: str
    reader: asyncio.StreamReader | None = None
    writer: asyncio.StreamWriter | None = None
    pump_task: asyncio.Task[None] | None = None
    inbox: asyncio.Queue[tuple[int, bytes]] = field(default_factory=lambda: asyncio.Queue(maxsize=256))
    remote_peer_id: str = ""
    tunnel_token: str = ""
    closed: bool = False
    last_activity: float = field(default_factory=time.monotonic)


class MeshPortTunnelManager:
    """Manages signed loopback HTTP/SSE/WS tunnels locally or forwarded via MeshCoordinator."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._local_handlers: dict[int, httpx.AsyncBaseTransport] = {}
        self._local_servers: dict[str, tuple[asyncio.AbstractServer, int]] = {}
        self._ws_sessions: dict[str, _LocalWsSession] = {}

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

    def _close_ws_session_sync(self, sess: _LocalWsSession) -> None:
        sess.closed = True
        if sess.pump_task is not None and not sess.pump_task.done():
            sess.pump_task.cancel()
        if sess.writer is not None:
            with contextlib.suppress(Exception):
                sess.writer.close()

    def _drop_tunnel_runtime_sync(self, tunnel_id: str) -> None:
        with self._lock:
            srv_entry = self._local_servers.pop(tunnel_id, None)
            matching_ws = [
                self._ws_sessions.pop(sid)
                for sid, s in list(self._ws_sessions.items())
                if s.tunnel_id == tunnel_id
            ]
        if srv_entry is not None:
            with contextlib.suppress(Exception):
                srv_entry[0].close()
        for sess in matching_ws:
            self._close_ws_session_sync(sess)

    def close_tunnel(self, coord: MeshCoordinator, tunnel_id: str) -> dict[str, Any] | None:
        self._drop_tunnel_runtime_sync(tunnel_id)
        return coord.store().close_port_tunnel(tunnel_id, status="closed")

    def revoke_peer(self, node_id: str, *, store: Any = None) -> int:
        st = store or get_mesh_state_store()
        with self._lock:
            tids = [s.tunnel_id for s in self._ws_sessions.values() if node_id in {s.owner_node_id, s.remote_peer_id}]
            matching_ws = [
                self._ws_sessions.pop(sid)
                for sid, s in list(self._ws_sessions.items())
                if node_id in {s.owner_node_id, s.remote_peer_id}
            ]
        for tid in tids:
            with self._lock:
                srv_entry = self._local_servers.pop(tid, None)
            if srv_entry is not None:
                with contextlib.suppress(Exception):
                    srv_entry[0].close()
        for sess in matching_ws:
            self._close_ws_session_sync(sess)
        res = st.revoke_node_live_resources(node_id)
        return int(res.get("tunnels_revoked", 0))

    async def _validate_active_tunnel(
        self,
        coord: MeshCoordinator,
        *,
        tunnel_id: str,
        token: str,
    ) -> tuple[dict[str, Any] | None, tuple[int, dict[str, str], bytes] | None]:
        st = coord.store()
        rec = await asyncio.to_thread(st.get_port_tunnel, tunnel_id)
        if rec is None:
            return None, (404, {"content-type": "application/json"}, b'{"error":"tunnel_not_found"}')
        if str(rec.get("status")) != "active":
            return None, (403, {"content-type": "application/json"}, b'{"error":"tunnel_inactive"}')
        if time.time() > float(rec.get("expires_at") or 0.0):
            await asyncio.to_thread(st.close_port_tunnel, tunnel_id, status="expired")
            return None, (403, {"content-type": "application/json"}, b'{"error":"tunnel_expired"}')
        expected_hash = str(rec.get("signed_token_hash") or "")
        given_hash = _hash_tunnel_token(str(token or ""))
        if not expected_hash or not hmac.compare_digest(given_hash, expected_hash):
            return None, (403, {"content-type": "application/json"}, b'{"error":"invalid_tunnel_token"}')
        return rec, None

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

    async def proxy_http_stream(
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
        local_sandbox: bool = False,
    ) -> AsyncIterator[tuple[Any, ...]]:
        """Stream HTTP/SSE responses chunk-by-chunk across loopback or peer routes."""
        if len(body) > _MAX_PROXY_BODY_BYTES:
            yield ("head", 413, {"content-type": "application/json"})
            yield ("chunk", b'{"error":"request_body_too_large"}')
            return
        rec, err_resp = await self._validate_active_tunnel(coord, tunnel_id=tunnel_id, token=token)
        if err_resp is not None or rec is None:
            st_c, eh, eb = err_resp or (403, {"content-type": "application/json"}, b'{"error":"tunnel_inactive"}')
            yield ("head", st_c, eh)
            yield ("chunk", eb)
            return

        st = coord.store()
        ident = await asyncio.to_thread(st.get_identity)
        tnid = str(rec.get("target_node_id") or "")
        clean_query = _strip_tunnel_query_token(query)
        fwd_hdrs = {
            k: v
            for k, v in (headers or {}).items()
            if k.lower() not in _HOP_BY_HOP_HEADERS
        }

        if tnid != ident.node_id:
            if await asyncio.to_thread(st.is_revoked, tnid):
                await asyncio.to_thread(st.close_port_tunnel, tunnel_id, status="revoked")
                yield ("head", 403, {"content-type": "application/json"})
                yield ("chunk", b'{"error":"target_peer_revoked"}')
                return
            if ident.node_id in visited_path or len(visited_path) >= 3:
                yield ("head", 400, {"content-type": "application/json"})
                yield ("chunk", b'{"error":"forwarding_loop_detected"}')
                return
            peer = await asyncio.to_thread(st.get_peer, tnid)
            if peer is None:
                yield ("head", 502, {"content-type": "application/json"})
                yield ("chunk", b'{"error":"peer_unreachable"}')
                return
            route = peer.active_route or (peer.routes[0] if peer.routes else None)
            clean_rest = str(rest_path or "").lstrip("/")
            if route and peer.outbound_token:
                fwd_path = f"/api/mesh/tunnels/{_quote(tunnel_id, safe='')}/proxy/{clean_rest}"
                if clean_query:
                    fwd_path += f"?{clean_query}"
                http_hdrs = {**fwd_hdrs, "X-Tunnel-Token": str(token or "")}
                http_hdrs[MESH_PATH_HEADER] = ",".join((*visited_path, ident.node_id))
                try:
                    async with coord._make_client(route, token=peer.outbound_token, timeout_s=30.0) as client:
                        async with client.stream(method.upper(), fwd_path, headers=http_hdrs, content=body) as resp:
                            out_hdrs = {
                                k: v
                                for k, v in resp.headers.items()
                                if k.lower() not in _STRIPPED_RESPONSE_HEADERS
                            }
                            out_hdrs["X-Content-Type-Options"] = "nosniff"
                            out_hdrs["X-Frame-Options"] = "SAMEORIGIN" if local_sandbox else "DENY"
                            if not local_sandbox:
                                out_hdrs["Content-Security-Policy"] = "sandbox"
                            yield ("head", resp.status_code, out_hdrs)
                            sent_bytes = 0
                            async for chunk in resp.aiter_bytes():
                                sent_bytes += len(chunk)
                                if sent_bytes > _MAX_STREAM_BODY_BYTES:
                                    break
                                if chunk:
                                    yield ("chunk", chunk)
                            return
                except Exception:
                    _log.debug("direct HTTP stream fallback to P2P RPC for %s", tunnel_id, exc_info=True)
            st_c, out_hdrs, raw_resp = await self.proxy_http(
                coord,
                tunnel_id=tunnel_id,
                token=token,
                method=method,
                rest_path=rest_path,
                query=query,
                headers=headers,
                body=body,
                visited_path=visited_path,
            )
            if local_sandbox:
                out_hdrs = {k: v for k, v in out_hdrs.items() if k.lower() != "content-security-policy"}
                out_hdrs["X-Frame-Options"] = "SAMEORIGIN"
            yield ("head", st_c, out_hdrs)
            if raw_resp:
                yield ("chunk", raw_resp)
            return

        port_i = int(rec["target_port"])
        if _is_blocked_port(port_i):
            yield ("head", 403, {"content-type": "application/json"})
            yield ("chunk", b'{"error":"target_port_blocked"}')
            return
        clean_rest = "/" + str(rest_path or "").lstrip("/")
        target_url = f"http://127.0.0.1:{port_i}{clean_rest}"
        if clean_query:
            target_url += f"?{clean_query}"
        with self._lock:
            test_transport = self._local_handlers.get(port_i)
        cli_kwargs: dict[str, Any] = {"timeout": 30.0}
        if test_transport is not None:
            cli_kwargs["transport"] = test_transport
            cli_kwargs["base_url"] = f"http://127.0.0.1:{port_i}"
        try:
            async with httpx.AsyncClient(**cli_kwargs) as cli:
                async with cli.stream(method.upper(), target_url, headers=fwd_hdrs, content=body) as resp:
                    out_hdrs = {
                        k: v
                        for k, v in resp.headers.items()
                        if k.lower() not in _STRIPPED_RESPONSE_HEADERS
                    }
                    out_hdrs["X-Content-Type-Options"] = "nosniff"
                    out_hdrs["X-Frame-Options"] = "SAMEORIGIN" if local_sandbox else "DENY"
                    if not local_sandbox:
                        out_hdrs["Content-Security-Policy"] = "sandbox"
                    yield ("head", resp.status_code, out_hdrs)
                    sent_bytes = 0
                    async for chunk in resp.aiter_bytes():
                        sent_bytes += len(chunk)
                        if sent_bytes > _MAX_STREAM_BODY_BYTES:
                            break
                        if chunk:
                            yield ("chunk", chunk)
        except Exception:
            _log.debug("loopback tunnel stream connection failed on 127.0.0.1:%s", port_i, exc_info=True)
            yield ("head", 502, {"content-type": "application/json"})
            yield ("chunk", b'{"error":"local_target_unreachable"}')

    async def open_ws_session(
        self,
        coord: MeshCoordinator,
        *,
        tunnel_id: str,
        token: str,
        rest_path: str = "",
        query: str = "",
        headers: Mapping[str, str] | None = None,
    ) -> str:
        rec, err_resp = await self._validate_active_tunnel(coord, tunnel_id=tunnel_id, token=token)
        if err_resp is not None or rec is None:
            raise PermissionError("tunnel unavailable or unauthorized")
        st = coord.store()
        ident = await asyncio.to_thread(st.get_identity)
        tnid = str(rec.get("target_node_id") or "")
        clean_rest = "/" + str(rest_path or "").lstrip("/")
        clean_query = _strip_tunnel_query_token(query)

        if tnid != ident.node_id:
            if await asyncio.to_thread(st.is_revoked, tnid):
                await asyncio.to_thread(st.close_port_tunnel, tunnel_id, status="revoked")
                raise PermissionError("target_peer_revoked")
            relay_rpc = coord.get_relay_rpc() if hasattr(coord, "get_relay_rpc") else None
            if relay_rpc is None:
                raise RuntimeError("peer relay RPC unavailable for WebSocket tunnel")
            status, payload = await relay_rpc.call_peer(
                tnid,
                "POST",
                f"/api/mesh/tunnels/{_quote(tunnel_id, safe='')}/ws/open",
                {
                    "token": str(token or ""),
                    "rest_path": clean_rest.lstrip("/"),
                    "query": clean_query,
                    "headers": {
                        k: v for k, v in (headers or {}).items()
                        if k.lower() not in _HOP_BY_HOP_HEADERS and "\r" not in str(v) and "\n" not in str(v)
                    },
                },
                timeout_s=10.0,
            )
            if status >= 400 or not payload.get("ws_session_id"):
                raise RuntimeError(str(payload.get("error") or f"remote WS open failed ({status})"))
            ws_id = str(payload["ws_session_id"])
            with self._lock:
                self._ws_sessions[ws_id] = _LocalWsSession(
                    ws_session_id=ws_id,
                    tunnel_id=tunnel_id,
                    owner_node_id=str(rec.get("owner_node_id") or ident.node_id),
                    target_node_id=tnid,
                    remote_peer_id=tnid,
                    tunnel_token=str(token or ""),
                )
            return ws_id

        port_i = int(rec["target_port"])
        if _is_blocked_port(port_i):
            raise PermissionError("target_port_blocked")
        with self._lock:
            if len(self._ws_sessions) >= _MAX_WS_SESSIONS:
                raise RuntimeError("too many active tunnel WebSocket sessions")
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection("127.0.0.1", port_i),
            timeout=5.0,
        )
        ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
        target = clean_rest + (f"?{clean_query}" if clean_query else "")
        req_lines = [
            f"GET {target} HTTP/1.1",
            f"Host: 127.0.0.1:{port_i}",
            "Upgrade: websocket",
            "Connection: Upgrade",
            f"Sec-WebSocket-Key: {ws_key}",
            "Sec-WebSocket-Version: 13",
        ]
        for hk, hv in (headers or {}).items():
            kl = hk.lower()
            if kl in _HOP_BY_HOP_HEADERS or kl.startswith("sec-websocket-"):
                continue
            if "\r" in hk or "\n" in hk or "\r" in hv or "\n" in hv:
                continue
            req_lines.append(f"{hk}: {hv}")
        req_lines.extend(["", ""])
        writer.write("\r\n".join(req_lines).encode("latin-1"))
        await writer.drain()
        raw_head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=5.0)
        status_line = raw_head.split(b"\r\n", 1)[0].decode("latin-1", errors="replace")
        if " 101 " not in status_line:
            writer.close()
            raise RuntimeError(f"upstream rejected websocket upgrade: {status_line}")

        ws_id = f"ws_{uuid.uuid4().hex[:14]}"
        sess = _LocalWsSession(
            ws_session_id=ws_id,
            tunnel_id=tunnel_id,
            owner_node_id=str(rec.get("owner_node_id") or ident.node_id),
            target_node_id=tnid,
            reader=reader,
            writer=writer,
        )

        async def _pump_upstream() -> None:
            try:
                while not sess.closed:
                    frame = await asyncio.wait_for(
                        _ws_read_frame(reader, max_bytes=_MAX_WS_FRAME_BYTES),
                        timeout=_WS_IDLE_TIMEOUT_S,
                    )
                    if frame is None:
                        break
                    sess.last_activity = time.monotonic()
                    opcode, payload = frame
                    if opcode == 0x9:
                        writer.write(_ws_encode_frame(0xA, payload, mask=True))
                        await writer.drain()
                        continue
                    if opcode == 0x8:
                        with contextlib.suppress(queue_full := asyncio.QueueFull):
                            sess.inbox.put_nowait((0x8, payload))
                        _ = queue_full
                        break
                    await sess.inbox.put((opcode, payload))
            except Exception:
                _log.debug("tunnel WS upstream pump ended for %s", ws_id, exc_info=True)
            finally:
                sess.closed = True
                with contextlib.suppress(asyncio.QueueFull):
                    sess.inbox.put_nowait((0x8, b""))
                with contextlib.suppress(Exception):
                    writer.close()

        sess.pump_task = asyncio.create_task(_pump_upstream(), name=f"mesh_tun_ws:{ws_id}")
        with self._lock:
            self._ws_sessions[ws_id] = sess
        return ws_id

    async def send_ws_frame(
        self,
        coord: MeshCoordinator,
        *,
        tunnel_id: str,
        ws_session_id: str,
        opcode: int,
        data: bytes,
    ) -> None:
        with self._lock:
            sess = self._ws_sessions.get(ws_session_id)
        if sess is None or sess.tunnel_id != tunnel_id or sess.closed:
            raise RuntimeError("ws_session_closed")
        if len(data) > _MAX_WS_FRAME_BYTES:
            raise ValueError("ws frame exceeds max size")
        if sess.remote_peer_id:
            relay_rpc = coord.get_relay_rpc() if hasattr(coord, "get_relay_rpc") else None
            if relay_rpc is None:
                raise RuntimeError("peer relay RPC unavailable")
            status, payload = await relay_rpc.call_peer(
                sess.remote_peer_id,
                "POST",
                f"/api/mesh/tunnels/{_quote(tunnel_id, safe='')}/ws/send",
                {
                    "token": sess.tunnel_token,
                    "ws_session_id": ws_session_id,
                    "opcode": int(opcode),
                    "data_b64": base64.b64encode(data).decode("ascii") if data else "",
                },
                timeout_s=8.0,
            )
            if status >= 400:
                raise RuntimeError(str(payload.get("error") or "ws send failed"))
            return
        if sess.writer is None or sess.writer.is_closing():
            raise RuntimeError("ws_session_closed")
        sess.last_activity = time.monotonic()
        sess.writer.write(_ws_encode_frame(int(opcode), data, mask=True))
        await sess.writer.drain()

    async def poll_ws_frames(
        self,
        coord: MeshCoordinator,
        *,
        tunnel_id: str,
        ws_session_id: str,
        timeout_s: float = 0.5,
    ) -> tuple[list[dict[str, Any]], bool]:
        with self._lock:
            sess = self._ws_sessions.get(ws_session_id)
        if sess is None or sess.tunnel_id != tunnel_id:
            return [], True
        if sess.remote_peer_id:
            if sess.closed:
                return [], True
            relay_rpc = coord.get_relay_rpc() if hasattr(coord, "get_relay_rpc") else None
            if relay_rpc is None:
                return [], True
            status, payload = await relay_rpc.call_peer(
                sess.remote_peer_id,
                "POST",
                f"/api/mesh/tunnels/{_quote(tunnel_id, safe='')}/ws/poll",
                {
                    "token": sess.tunnel_token,
                    "ws_session_id": ws_session_id,
                    "timeout_s": max(0.05, min(5.0, float(timeout_s))),
                },
                timeout_s=8.0,
            )
            if status >= 400:
                return [], True
            frames = payload.get("frames") if isinstance(payload.get("frames"), list) else []
            closed = bool(payload.get("closed"))
            if closed:
                sess.closed = True
            return frames, closed

        frames_out: list[dict[str, Any]] = []
        closed = False
        wait_t = max(0.01, min(5.0, float(timeout_s)))
        try:
            first = await asyncio.wait_for(sess.inbox.get(), timeout=wait_t)
            op, payload_b = first
            if op == 0x8:
                closed = True
            else:
                frames_out.append({"opcode": op, "data_b64": base64.b64encode(payload_b).decode("ascii")})
            while len(frames_out) < 32:
                try:
                    op, payload_b = sess.inbox.get_nowait()
                except asyncio.QueueEmpty:
                    break
                if op == 0x8:
                    closed = True
                    break
                frames_out.append({"opcode": op, "data_b64": base64.b64encode(payload_b).decode("ascii")})
        except asyncio.TimeoutError:
            closed = sess.closed
        return frames_out, closed

    async def close_ws_session(
        self,
        coord: MeshCoordinator,
        *,
        tunnel_id: str,
        ws_session_id: str,
    ) -> None:
        with self._lock:
            sess = self._ws_sessions.pop(ws_session_id, None)
        if sess is None:
            return
        remote_peer_id = sess.remote_peer_id
        tok = sess.tunnel_token
        self._close_ws_session_sync(sess)
        if remote_peer_id:
            relay_rpc = coord.get_relay_rpc() if hasattr(coord, "get_relay_rpc") else None
            if relay_rpc is not None:
                with contextlib.suppress(Exception):
                    await relay_rpc.call_peer(
                        remote_peer_id,
                        "POST",
                        f"/api/mesh/tunnels/{_quote(tunnel_id, safe='')}/ws/close",
                        {"token": tok, "ws_session_id": ws_session_id},
                        timeout_s=4.0,
                    )

    async def start_local_listener(
        self,
        coord: MeshCoordinator,
        *,
        tunnel_id: str,
        token: str,
        bind_port: int = 0,
    ) -> int:
        if isinstance(bind_port, bool):
            raise ValueError("local_bind_port cannot be boolean")
        eff_port = int(bind_port)
        if eff_port != 0:
            if eff_port < _MIN_TUNNEL_PORT or eff_port > _MAX_TUNNEL_PORT:
                raise ValueError(f"local_bind_port must be 0 or in [{_MIN_TUNNEL_PORT}, {_MAX_TUNNEL_PORT}]")
            if _is_blocked_port(eff_port):
                raise ValueError(f"local_bind_port {eff_port} is blocked")
        rec, err_resp = await self._validate_active_tunnel(coord, tunnel_id=tunnel_id, token=token)
        if err_resp is not None or rec is None:
            raise PermissionError("tunnel is not active or token rejected")
        await self.stop_local_listener(tunnel_id)
        conn_sem = asyncio.Semaphore(32)

        async def _handle_conn(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            async with conn_sem:
                try:
                    raw_head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=10.0)
                except Exception:
                    with contextlib.suppress(Exception):
                        writer.close()
                    return
                if len(raw_head) > 65_536:
                    writer.write(b"HTTP/1.1 400 Bad Request\r\nConnection: close\r\nContent-Length: 0\r\n\r\n")
                    writer.close()
                    return
                head_text = raw_head[:-4].decode("latin-1", errors="replace")
                lines = head_text.split("\r\n")
                req_parts = lines[0].split(" ", 2)
                if len(req_parts) < 2:
                    writer.write(b"HTTP/1.1 400 Bad Request\r\nConnection: close\r\nContent-Length: 0\r\n\r\n")
                    writer.close()
                    return
                method = req_parts[0].strip().upper()
                raw_target = req_parts[1].strip()
                hdrs: dict[str, str] = {}
                for hline in lines[1:]:
                    if ":" not in hline:
                        continue
                    hk, hv = hline.split(":", 1)
                    hdrs[hk.strip()] = hv.strip()
                path_part, _, query_part = raw_target.partition("?")
                rest_path = path_part.lstrip("/")

                upgrade_hdr = next((v for k, v in hdrs.items() if k.lower() == "upgrade"), "").lower()
                sec_ws_key = next((v for k, v in hdrs.items() if k.lower() == "sec-websocket-key"), "")
                if upgrade_hdr == "websocket":
                    if not sec_ws_key:
                        writer.write(b"HTTP/1.1 400 Bad Request\r\nConnection: close\r\nContent-Length: 0\r\n\r\n")
                        writer.close()
                        return
                    ws_id: str | None = None
                    try:
                        ws_id = await self.open_ws_session(
                            coord,
                            tunnel_id=tunnel_id,
                            token=token,
                            rest_path=rest_path,
                            query=query_part,
                            headers=hdrs,
                        )
                        handshake = (
                            "HTTP/1.1 101 Switching Protocols\r\n"
                            "Upgrade: websocket\r\n"
                            "Connection: Upgrade\r\n"
                            f"Sec-WebSocket-Accept: {_ws_accept_key(sec_ws_key)}\r\n\r\n"
                        ).encode("ascii")
                        writer.write(handshake)
                        await writer.drain()

                        async def _c2s() -> None:
                            while True:
                                frame = await _ws_read_frame(reader, max_bytes=_MAX_WS_FRAME_BYTES)
                                if frame is None:
                                    break
                                op, pl = frame
                                if op == 0x8:
                                    break
                                if op == 0x9:
                                    writer.write(_ws_encode_frame(0xA, pl, mask=False))
                                    await writer.drain()
                                    continue
                                await self.send_ws_frame(
                                    coord,
                                    tunnel_id=tunnel_id,
                                    ws_session_id=ws_id,
                                    opcode=op,
                                    data=pl,
                                )

                        async def _s2c() -> None:
                            while True:
                                frames, closed = await self.poll_ws_frames(
                                    coord,
                                    tunnel_id=tunnel_id,
                                    ws_session_id=ws_id,
                                    timeout_s=0.4,
                                )
                                for fr in frames:
                                    op = int(fr.get("opcode") or 1)
                                    raw_pl = base64.b64decode(str(fr.get("data_b64") or "").encode("ascii")) if fr.get("data_b64") else b""
                                    writer.write(_ws_encode_frame(op, raw_pl, mask=False))
                                if frames:
                                    await writer.drain()
                                if closed:
                                    break

                        t1 = asyncio.create_task(_c2s())
                        t2 = asyncio.create_task(_s2c())
                        _done, pending = await asyncio.wait({t1, t2}, return_when=asyncio.FIRST_COMPLETED)
                        for p in pending:
                            p.cancel()
                        if pending:
                            await asyncio.gather(*pending, return_exceptions=True)
                    except Exception:
                        _log.debug("local loopback WS bridge error on %s", tunnel_id, exc_info=True)
                    finally:
                        if ws_id is not None:
                            await self.close_ws_session(coord, tunnel_id=tunnel_id, ws_session_id=ws_id)
                        with contextlib.suppress(Exception):
                            writer.close()
                    return

                content_len_raw = next((v for k, v in hdrs.items() if k.lower() == "content-length"), "")
                body = b""
                if content_len_raw:
                    try:
                        clen = int(content_len_raw)
                    except ValueError:
                        writer.write(b"HTTP/1.1 400 Bad Request\r\nConnection: close\r\nContent-Length: 0\r\n\r\n")
                        writer.close()
                        return
                    if clen < 0 or clen > _MAX_PROXY_BODY_BYTES:
                        writer.write(b"HTTP/1.1 413 Content Too Large\r\nConnection: close\r\nContent-Length: 0\r\n\r\n")
                        writer.close()
                        return
                    if clen > 0:
                        body = await asyncio.wait_for(reader.readexactly(clen), timeout=15.0)

                wrote_head = False
                chunked_mode = False
                try:
                    async for item in self.proxy_http_stream(
                        coord,
                        tunnel_id=tunnel_id,
                        token=token,
                        method=method,
                        rest_path=rest_path,
                        query=query_part,
                        headers=hdrs,
                        body=body,
                        local_sandbox=True,
                    ):
                        if item[0] == "head":
                            _, status_code, out_hdrs = item
                            phrase = _HTTP_STATUS_PHRASES.get(int(status_code), "OK")
                            head_lines = [f"HTTP/1.1 {int(status_code)} {phrase}"]
                            for hk, hv in dict(out_hdrs).items():
                                if hk.lower() in {"content-length", "transfer-encoding", "connection"}:
                                    continue
                                if "\r" in hk or "\n" in hk or "\r" in str(hv) or "\n" in str(hv):
                                    continue
                                head_lines.append(f"{hk}: {hv}")
                            has_body = method != "HEAD" and int(status_code) not in {204, 304}
                            chunked_mode = has_body
                            if chunked_mode:
                                head_lines.append("Transfer-Encoding: chunked")
                            else:
                                head_lines.append("Content-Length: 0")
                            head_lines.append("Connection: close")
                            head_lines.extend(["", ""])
                            writer.write("\r\n".join(head_lines).encode("latin-1"))
                            await writer.drain()
                            wrote_head = True
                        elif item[0] == "chunk" and chunked_mode:
                            chunk_b: bytes = item[1]
                            if chunk_b:
                                writer.write(f"{len(chunk_b):x}\r\n".encode("ascii") + chunk_b + b"\r\n")
                                await writer.drain()
                    if wrote_head and chunked_mode:
                        writer.write(b"0\r\n\r\n")
                        await writer.drain()
                except Exception:
                    _log.debug("local loopback HTTP bridge error on %s", tunnel_id, exc_info=True)
                finally:
                    with contextlib.suppress(Exception):
                        writer.close()

        server = await asyncio.start_server(_handle_conn, "127.0.0.1", eff_port)
        socks = server.sockets or ()
        bound_port = int(socks[0].getsockname()[1]) if socks else eff_port
        with self._lock:
            self._local_servers[tunnel_id] = (server, bound_port)
        return bound_port

    async def stop_local_listener(self, tunnel_id: str) -> bool:
        with self._lock:
            entry = self._local_servers.pop(tunnel_id, None)
        if entry is None:
            return False
        srv = entry[0]
        srv.close()
        with contextlib.suppress(Exception):
            await srv.wait_closed()
        return True

    def local_listener_port(self, tunnel_id: str) -> int | None:
        with self._lock:
            entry = self._local_servers.get(tunnel_id)
            return entry[1] if entry is not None else None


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
