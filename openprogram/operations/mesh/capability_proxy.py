"""Zero-Secret P2P Capability Credential Proxy & Ephemeral Loopback Egress Broker."""
from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
from dataclasses import dataclass
import hashlib
import hmac
import ipaddress
import json
import logging
import re
import secrets
import threading
import time
from typing import TYPE_CHECKING, Any, Mapping, Sequence
from urllib.parse import urlsplit, urlunsplit
import uuid

import httpcore
import httpx

from openprogram.host.sandbox.credential_proxy import (
    CredentialExfiltrationError,
    CredentialInjectionTable,
)
from openprogram.host.sandbox.network_policy import canonical_host, parse_domains, permits
from openprogram.host.security.url_policy import URLPolicyError, normalize_url, resolve_all

if TYPE_CHECKING:
    from openprogram.operations.mesh.coordinator import MeshCoordinator

_log = logging.getLogger(__name__)

_SAFE_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
_BLOCKED_CALLER_ENV_NAMES = frozenset({
    "PATH",
    "HOME",
    "USER",
    "LOGNAME",
    "SHELL",
    "PYTHONPATH",
    "PYTHONHOME",
    "VIRTUAL_ENV",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "FTP_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "ftp_proxy",
    "no_proxy",
    "OPENPROGRAM_CAPABILITY_PROXY_URL",
    "LD_PRELOAD",
    "LD_LIBRARY_PATH",
    "DYLD_INSERT_LIBRARIES",
    "DYLD_LIBRARY_PATH",
    "NODE_OPTIONS",
    "NODE_EXTRA_CA_CERTS",
    "BASH_ENV",
    "ENV",
    "ZDOTDIR",
    "IFS",
    "PS4",
    "PROMPT_COMMAND",
    "PERL5OPT",
    "PERL5LIB",
    "RUBYOPT",
    "RUBYLIB",
    "JAVA_TOOL_OPTIONS",
    "_JAVA_OPTIONS",
    "GIT_SSH_COMMAND",
    "GIT_EXEC_PATH",
    "GIT_EXTERNAL_DIFF",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "REQUESTS_CA_BUNDLE",
    "CURL_CA_BUNDLE",
})
_HOP_BY_HOP_REQ_HEADERS = frozenset({
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "proxy-connection",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
    "host",
    "content-length",
})
_HOP_BY_HOP_RESP_HEADERS = _HOP_BY_HOP_REQ_HEADERS | frozenset({
    "set-cookie",
    "content-encoding",
})
_MAX_LEASES = 128
_MAX_CREDS_PER_LEASE = 16
_MAX_REQ_BODY_BYTES = 1024 * 1024
_MAX_RESP_BODY_BYTES = 2 * 1024 * 1024
_ALLOWED_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"})
_STATUS_PHRASES = {
    200: "OK",
    201: "Created",
    204: "No Content",
    400: "Bad Request",
    403: "Forbidden",
    404: "Not Found",
    405: "Method Not Allowed",
    413: "Content Too Large",
    501: "Not Implemented",
    502: "Bad Gateway",
}


def _hash_lease_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class _PinnedIPBackend(httpcore.AsyncNetworkBackend):
    """Pins TCP dials for a validated target host to a pre-resolved global IP."""

    def __init__(self, target_host: str, pinned_ip: str) -> None:
        self._inner = httpcore.AnyIOBackend()
        self._target_host = target_host.lower()
        self._pinned_ip = pinned_ip

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Any = None,
    ) -> httpcore.AsyncNetworkStream:
        dial_host = self._pinned_ip if host.lower() == self._target_host else host
        return await self._inner.connect_tcp(
            dial_host,
            port,
            timeout=timeout,
            local_address=local_address,
            socket_options=socket_options,
        )

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


@dataclass
class _CapabilityLease:
    lease_id: str
    peer_node_id: str
    token_hash: str
    table: CredentialInjectionTable
    allowed_hosts: tuple[str, ...]
    expires_at: float
    created_at: float


class MeshCapabilityBroker:
    """Owner-side lease registry executing authorized HTTP egress without sending secrets to peers."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._leases: dict[str, _CapabilityLease] = {}

    def _sweep_expired_locked(self, now: float | None = None) -> None:
        ts = time.time() if now is None else now
        expired = [lid for lid, lease in self._leases.items() if lease.expires_at <= ts]
        for lid in expired:
            self._leases.pop(lid, None)

    def issue_lease(
        self,
        peer_node_id: str,
        credentials: Sequence[Mapping[str, Any]],
        *,
        ttl_s: float = 300.0,
    ) -> dict[str, Any]:
        pnid = str(peer_node_id or "").strip()
        if not pnid:
            raise ValueError("peer_node_id is required for capability lease")
        cred_list = list(credentials or ())
        if not cred_list or len(cred_list) > _MAX_CREDS_PER_LEASE:
            raise ValueError(f"credentials must contain 1..{_MAX_CREDS_PER_LEASE} entries")
        if isinstance(ttl_s, bool):
            raise ValueError("ttl_s cannot be boolean")
        eff_ttl = max(10.0, min(3600.0, float(ttl_s)))

        table = CredentialInjectionTable()
        hosts_accum: list[str] = []
        for item in cred_list:
            if not isinstance(item, Mapping):
                raise ValueError("each credential item must be a mapping")
            env_name = str(item.get("name") or "").strip()
            if not _SAFE_ENV_NAME_RE.match(env_name) or env_name in _BLOCKED_CALLER_ENV_NAMES:
                raise ValueError(f"unsafe or reserved credential env name: {env_name!r}")
            secret_val = str(item.get("secret_value") or "")
            raw_hosts = item.get("allowed_hosts") or ()
            if not isinstance(raw_hosts, Sequence) or isinstance(raw_hosts, (str, bytes)):
                raise ValueError(f"allowed_hosts for {env_name!r} must be a list of hostnames")
            allowed_hosts = [str(h).strip() for h in raw_hosts if str(h).strip()]
            raw_hdrs = item.get("allowed_headers") or ()
            allowed_headers = (
                [str(h).strip() for h in raw_hdrs if str(h).strip()]
                if isinstance(raw_hdrs, Sequence) and not isinstance(raw_hdrs, (str, bytes))
                else []
            )
            upgrade_https = bool(item.get("upgrade_https", False))
            table.register(
                env_name,
                secret_val,
                allowed_hosts=allowed_hosts,
                allowed_headers=allowed_headers,
                upgrade_https=upgrade_https,
            )
            hosts_accum.extend(allowed_hosts)

        now = time.time()
        expires_at = now + eff_ttl
        lease_id = f"cap_{uuid.uuid4().hex[:14]}"
        lease_token = f"opcap_{secrets.token_urlsafe(32)}"
        sorted_hosts = tuple(sorted(set(hosts_accum)))
        lease = _CapabilityLease(
            lease_id=lease_id,
            peer_node_id=pnid,
            token_hash=_hash_lease_token(lease_token),
            table=table,
            allowed_hosts=sorted_hosts,
            expires_at=expires_at,
            created_at=now,
        )
        with self._lock:
            self._sweep_expired_locked(now)
            while len(self._leases) >= _MAX_LEASES:
                oldest = min(self._leases, key=lambda lid: self._leases[lid].created_at)
                self._leases.pop(oldest, None)
            self._leases[lease_id] = lease
        return {
            "lease_id": lease_id,
            "lease_token": lease_token,
            "placeholder_env": table.placeholder_env(),
            "allowed_hosts": list(sorted_hosts),
            "expires_at": expires_at,
        }

    def revoke_lease(self, lease_id: str) -> bool:
        with self._lock:
            return self._leases.pop(str(lease_id or "").strip(), None) is not None

    def revoke_peer(self, peer_node_id: str) -> int:
        pnid = str(peer_node_id or "").strip()
        if not pnid:
            return 0
        with self._lock:
            gone = [lid for lid, lease in self._leases.items() if lease.peer_node_id == pnid]
            for lid in gone:
                self._leases.pop(lid, None)
            return len(gone)

    async def execute_egress(
        self,
        *,
        peer_node_id: str,
        lease_id: str,
        lease_token: str,
        method: str,
        url: str,
        headers: Mapping[str, str] | None = None,
        body: bytes = b"",
    ) -> tuple[int, dict[str, str], bytes]:
        lid = str(lease_id or "").strip()
        with self._lock:
            self._sweep_expired_locked()
            lease = self._leases.get(lid)
        if lease is None:
            return 403, {"content-type": "application/json"}, b'{"error":"capability_lease_invalid_or_expired"}'
        if str(peer_node_id or "").strip() != lease.peer_node_id:
            return 403, {"content-type": "application/json"}, b'{"error":"capability_lease_peer_mismatch"}'
        if not hmac.compare_digest(_hash_lease_token(str(lease_token or "")), lease.token_hash):
            return 403, {"content-type": "application/json"}, b'{"error":"capability_lease_token_invalid"}'
        method_up = str(method or "GET").strip().upper()
        if method_up not in _ALLOWED_METHODS:
            return 405, {"content-type": "application/json"}, b'{"error":"method_not_allowed"}'
        if len(body) > _MAX_REQ_BODY_BYTES:
            return 413, {"content-type": "application/json"}, b'{"error":"request_body_too_large"}'

        try:
            norm = normalize_url(url)
        except URLPolicyError as exc:
            return 403, {"content-type": "application/json"}, json.dumps({"error": str(exc)}).encode("utf-8")

        parts = urlsplit(norm.normalized_url)
        host = (parts.hostname or "").strip()
        port = parts.port or (443 if parts.scheme == "https" else 80)
        if not host:
            return 400, {"content-type": "application/json"}, b'{"error":"missing_target_host"}'
        try:
            norm_host = canonical_host(host)
        except ValueError:
            return 400, {"content-type": "application/json"}, b'{"error":"invalid_target_host"}'
        domains = parse_domains({h: "allow" for h in lease.allowed_hosts}) or ()
        if not domains or not permits(domains, norm_host):
            return 403, {"content-type": "application/json"}, b'{"error":"target_host_not_in_lease_allowed_hosts"}'
        try:
            resolved_ips = await asyncio.to_thread(resolve_all, host, port)
            if not resolved_ips or any(not ipaddress.ip_address(ip).is_global for ip in resolved_ips):
                return 403, {"content-type": "application/json"}, b'{"error":"ssrf_non_global_target_blocked"}'
        except (URLPolicyError, ValueError):
            return 403, {"content-type": "application/json"}, b'{"error":"ssrf_dns_blocked"}'

        req_path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
        clean_hdrs = {
            str(k): str(v)
            for k, v in (headers or {}).items()
            if (
                isinstance(k, str)
                and "\r" not in k
                and "\n" not in k
                and "\x00" not in k
                and "\r" not in str(v)
                and "\n" not in str(v)
                and "\x00" not in str(v)
                and k.lower() not in _HOP_BY_HOP_REQ_HEADERS
            )
        }
        try:
            inj_path, inj_hdrs, inj_body, _injected = lease.table.inject_http_request(
                host,
                path=req_path,
                headers=clean_hdrs,
                body=body,
            )
        except CredentialExfiltrationError as exc:
            _log.warning("capability proxy blocked exfiltration by peer %s: %s", peer_node_id, exc)
            return 403, {"content-type": "application/json"}, b'{"error":"credential_exfiltration_blocked"}'

        scheme = parts.scheme
        netloc = parts.netloc
        if scheme == "http" and lease.table.should_upgrade_https(host):
            scheme = "https"
            if parts.port == 80:
                netloc = f"[{host}]" if ":" in host else host
        path_only, _, query_only = inj_path.partition("?")
        target_url = urlunsplit((scheme, netloc, path_only or "/", query_only, ""))

        pinned_transport = httpx.AsyncHTTPTransport(trust_env=False)
        pinned_transport._pool._network_backend = _PinnedIPBackend(host, resolved_ips[0])
        try:
            async with httpx.AsyncClient(
                transport=pinned_transport,
                follow_redirects=False,
                timeout=15.0,
            ) as client:
                async with client.stream(method_up, target_url, headers=inj_hdrs, content=inj_body) as resp:
                    scrubbed_chunks: list[bytes] = []
                    carry = b""
                    total_bytes = 0
                    async for chunk in resp.aiter_bytes():
                        total_bytes += len(chunk)
                        if total_bytes > _MAX_RESP_BODY_BYTES:
                            return 502, {"content-type": "application/json"}, b'{"error":"upstream_response_too_large"}'
                        out_chunk, carry = lease.table.scrub_response_chunk(chunk, carry=carry, final=False)
                        if out_chunk:
                            scrubbed_chunks.append(out_chunk)
                    tail_chunk, _ = lease.table.scrub_response_chunk(b"", carry=carry, final=True)
                    if tail_chunk:
                        scrubbed_chunks.append(tail_chunk)
                    out_hdrs: dict[str, str] = {}
                    for hk, hv in resp.headers.items():
                        if hk.lower() in _HOP_BY_HOP_RESP_HEADERS:
                            continue
                        scrubbed_v, _ = lease.table.scrub_response_chunk(str(hv).encode("utf-8"), final=True)
                        out_hdrs[hk] = scrubbed_v.decode("utf-8", errors="replace")
                    return resp.status_code, out_hdrs, b"".join(scrubbed_chunks)
        except Exception:
            _log.debug("capability proxy outbound HTTP failed for %s", host, exc_info=True)
            return 502, {"content-type": "application/json"}, b'{"error":"upstream_request_failed"}'


class RemoteCapabilityLoopbackProxy:
    """Ephemeral executor-side 127.0.0.1 HTTP proxy forwarding lease egress over P2P RPC."""

    def __init__(
        self,
        coord: MeshCoordinator,
        *,
        origin_node_id: str,
        lease: Mapping[str, Any],
    ) -> None:
        self._coord = coord
        self._origin_node_id = str(origin_node_id or "").strip()
        self._lease_id = str(lease.get("lease_id") or "").strip()
        self._lease_token = str(lease.get("lease_token") or "").strip()
        raw_ph = lease.get("placeholder_env")
        self.placeholder_env: dict[str, str] = {
            str(k): str(v)
            for k, v in (raw_ph.items() if isinstance(raw_ph, Mapping) else ())
            if (
                _SAFE_ENV_NAME_RE.match(str(k))
                and str(k) not in _BLOCKED_CALLER_ENV_NAMES
                and isinstance(v, str)
                and v.startswith("op_cred_")
                and not any(ord(c) < 32 or ord(c) == 127 for c in v)
            )
        }
        self._server: asyncio.AbstractServer | None = None
        self.port: int = 0

    @property
    def proxy_url(self) -> str:
        return f"http://127.0.0.1:{self.port}" if self.port > 0 else ""

    async def __aenter__(self) -> RemoteCapabilityLoopbackProxy:
        await self.start()
        return self

    async def __aexit__(self, *_exc: Any) -> None:
        await self.close()

    async def _forward_egress(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        body: bytes,
    ) -> tuple[int, dict[str, str], bytes]:
        payload = {
            "lease_id": self._lease_id,
            "lease_token": self._lease_token,
            "method": method,
            "url": url,
            "headers": headers,
            "body_b64": base64.b64encode(body).decode("ascii") if body else "",
        }
        st = self._coord.store()
        peer = await asyncio.to_thread(st.get_peer, self._origin_node_id)
        if peer is None:
            return 502, {"content-type": "application/json"}, b'{"error":"origin_peer_unknown"}'
        res = await self._coord._post_to_peer_or_relay(
            peer,
            "/api/mesh/capabilities/egress",
            payload,
            visited=(),
        )
        if not isinstance(res, dict) or "status_code" not in res:
            return 502, {"content-type": "application/json"}, b'{"error":"origin_capability_proxy_unreachable"}'
        try:
            raw_resp = base64.b64decode(str(res.get("body_b64") or "").encode("ascii"), validate=True) if res.get("body_b64") else b""
        except (binascii.Error, UnicodeEncodeError, ValueError):
            return 502, {"content-type": "application/json"}, b'{"error":"invalid_capability_proxy_response"}'
        out_hdrs = res.get("headers") if isinstance(res.get("headers"), dict) else {}
        return int(res.get("status_code") or 200), {str(k): str(v) for k, v in out_hdrs.items()}, raw_resp

    async def start(self) -> int:
        if not self._lease_id or not self._lease_token or not self._origin_node_id:
            raise ValueError("capability lease requires lease_id, lease_token, and origin_node_id")
        conn_sem = asyncio.Semaphore(16)

        async def _handle_conn(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            async with conn_sem:
                try:
                    raw_head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=10.0)
                    if len(raw_head) > 65_536:
                        writer.write(b"HTTP/1.1 400 Bad Request\r\nConnection: close\r\nContent-Length: 0\r\n\r\n")
                        return
                    lines = raw_head[:-4].decode("latin-1", errors="replace").split("\r\n")
                    req_parts = lines[0].split(" ", 2)
                    if len(req_parts) < 2:
                        writer.write(b"HTTP/1.1 400 Bad Request\r\nConnection: close\r\nContent-Length: 0\r\n\r\n")
                        return
                    method = req_parts[0].strip().upper()
                    raw_target = req_parts[1].strip()
                    if method == "CONNECT":
                        writer.write(
                            b"HTTP/1.1 501 Not Implemented\r\nConnection: close\r\nContent-Type: application/json\r\n"
                            b"Content-Length: 42\r\n\r\n"
                            b'{"error":"connect_tunnel_unsupported_here"}'
                        )
                        await writer.drain()
                        return
                    hdrs: dict[str, str] = {}
                    clen_vals: list[str] = []
                    has_te = False
                    for hline in lines[1:]:
                        if ":" not in hline:
                            continue
                        hk, hv = hline.split(":", 1)
                        kl = hk.strip().lower()
                        val = hv.strip()
                        if kl == "content-length":
                            clen_vals.append(val)
                        elif kl == "transfer-encoding":
                            has_te = True
                        hdrs[kl] = val
                    if has_te or len(set(clen_vals)) > 1:
                        writer.write(b"HTTP/1.1 400 Bad Request\r\nConnection: close\r\nContent-Length: 0\r\n\r\n")
                        await writer.drain()
                        return
                    if raw_target.startswith(("http://", "https://")):
                        target_url = raw_target
                    else:
                        host_hdr = hdrs.get("host", "").strip()
                        if not host_hdr or any(c.isspace() or c in "@/\\" for c in host_hdr):
                            writer.write(b"HTTP/1.1 400 Bad Request\r\nConnection: close\r\nContent-Length: 0\r\n\r\n")
                            await writer.drain()
                            return
                        rel_t = raw_target if raw_target.startswith("/") else f"/{raw_target}"
                        target_url = f"http://{host_hdr}{rel_t}"
                    body = b""
                    if clen_vals:
                        try:
                            clen = int(clen_vals[0])
                        except ValueError:
                            writer.write(b"HTTP/1.1 400 Bad Request\r\nConnection: close\r\nContent-Length: 0\r\n\r\n")
                            await writer.drain()
                            return
                        if clen < 0 or clen > _MAX_REQ_BODY_BYTES:
                            writer.write(b"HTTP/1.1 413 Content Too Large\r\nConnection: close\r\nContent-Length: 0\r\n\r\n")
                            await writer.drain()
                            return
                        if clen > 0:
                            body = await asyncio.wait_for(reader.readexactly(clen), timeout=15.0)
                    st_code, resp_hdrs, resp_body = await self._forward_egress(method, target_url, hdrs, body)
                    phrase = _STATUS_PHRASES.get(st_code, "OK")
                    out_lines = [f"HTTP/1.1 {st_code} {phrase}"]
                    for hk, hv in resp_hdrs.items():
                        if hk.lower() in {"content-length", "transfer-encoding", "connection"}:
                            continue
                        if "\r" in hk or "\n" in hk or "\r" in hv or "\n" in hv:
                            continue
                        out_lines.append(f"{hk}: {hv}")
                    out_lines.append(f"Content-Length: {len(resp_body)}")
                    out_lines.append("Connection: close")
                    out_lines.extend(["", ""])
                    writer.write("\r\n".join(out_lines).encode("latin-1"))
                    if method != "HEAD" and st_code not in {204, 304} and resp_body:
                        writer.write(resp_body)
                    await writer.drain()
                except Exception:
                    _log.debug("executor capability loopback proxy error", exc_info=True)
                finally:
                    with contextlib.suppress(Exception):
                        writer.close()

        self._server = await asyncio.start_server(_handle_conn, "127.0.0.1", 0)
        socks = self._server.sockets or ()
        self.port = int(socks[0].getsockname()[1]) if socks else 0
        return self.port

    async def close(self) -> None:
        srv = self._server
        self._server = None
        self.port = 0
        if srv is not None:
            srv.close()
            with contextlib.suppress(Exception):
                await srv.wait_closed()


_BROKER_LOCK = threading.Lock()
_DEFAULT_CAP_BROKER: MeshCapabilityBroker | None = None
_MCP_CAP_CRDT_NS = "mesh_capabilities"
_MCP_LOCAL_EXECUTOR_LOCK = threading.Lock()
_MCP_LOCAL_EXECUTOR: Any = None


def register_local_mcp_tool_executor(fn: Any | None) -> None:
    """Register the runtime handler executing local MCP tool calls requested by paired peers."""
    global _MCP_LOCAL_EXECUTOR
    with _MCP_LOCAL_EXECUTOR_LOCK:
        _MCP_LOCAL_EXECUTOR = fn


def get_local_mcp_tool_executor() -> Any | None:
    with _MCP_LOCAL_EXECUTOR_LOCK:
        return _MCP_LOCAL_EXECUTOR


def _sanitize_mcp_tool_descriptor(raw: Mapping[str, Any]) -> dict[str, Any] | None:
    name = str(raw.get("name") or "").strip()[:120]
    if not name:
        return None
    schema = raw.get("inputSchema") if isinstance(raw.get("inputSchema"), dict) else {}
    return {
        "name": name,
        "description": str(raw.get("description") or "")[:512],
        "inputSchema": json.loads(json.dumps(schema, ensure_ascii=False, default=str)),
    }


def advertise_local_mcp_capabilities(
    store: Any,
    descriptors: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Publish credential-free MCP server/tool descriptors into ``mesh_capabilities`` CRDT."""
    ident = store.get_identity()
    servers: list[dict[str, Any]] = []
    for srv in list(descriptors or ())[:64]:
        if not isinstance(srv, Mapping):
            continue
        sid = str(srv.get("server_id") or srv.get("name") or "").strip()[:120]
        if not sid:
            continue
        tools_clean: list[dict[str, Any]] = []
        for t in list(srv.get("tools") or ())[:128]:
            if isinstance(t, Mapping):
                st = _sanitize_mcp_tool_descriptor(t)
                if st is not None:
                    tools_clean.append(st)
        servers.append({
            "server_id": sid,
            "transport": str(srv.get("type") or srv.get("transport") or "mcp")[:32],
            "tools": tools_clean,
        })
    doc = {
        "node_id": ident.node_id,
        "servers": servers,
        "updated_at": time.time(),
    }
    store.put_crdt(_MCP_CAP_CRDT_NS, f"node:{ident.node_id}", doc)
    return doc


def discover_remote_mcp_capabilities(
    store: Any,
    *,
    peer_node_id: str | None = None,
) -> list[dict[str, Any]]:
    """Return advertised zero-secret MCP server descriptors from active non-revoked mesh peers."""
    ident = store.get_identity()
    revoked = set()
    for p in store.list_peers():
        if p.status == "revoked":
            revoked.add(p.node_id)
    out: list[dict[str, Any]] = []
    for row in store.list_crdt(_MCP_CAP_CRDT_NS):
        if row.get("deleted"):
            continue
        val = row.get("value")
        if not isinstance(val, dict):
            continue
        nid = str(val.get("node_id") or "").strip()
        if not nid or nid == ident.node_id or nid in revoked or store.is_revoked(nid):
            continue
        if peer_node_id is not None and nid != str(peer_node_id).strip():
            continue
        out.append(dict(val))
    return out


async def invoke_remote_mcp_tool(
    coord: MeshCoordinator,
    *,
    peer_node_id: str,
    server_id: str,
    tool_name: str,
    arguments: Mapping[str, Any] | None = None,
    timeout_s: float = 20.0,
) -> dict[str, Any]:
    """Invoke an MCP tool hosted on ``peer_node_id`` without copying secrets off the owning host."""
    pid = str(peer_node_id or "").strip()
    sid = str(server_id or "").strip()
    tname = str(tool_name or "").strip()
    if not pid or not sid or not tname:
        raise ValueError("peer_node_id, server_id, and tool_name are required")
    st = coord.store()
    if await asyncio.to_thread(st.is_revoked, pid):
        raise PermissionError(f"peer {pid!r} is revoked")
    peer = await asyncio.to_thread(st.get_peer, pid)
    if peer is None or peer.status == "revoked":
        raise PermissionError(f"unknown or revoked peer {pid!r}")
    payload = {
        "server_id": sid,
        "tool_name": tname,
        "arguments": dict(arguments or {}),
    }
    relay_rpc = coord.get_relay_rpc()
    if relay_rpc is not None:
        status, data = await relay_rpc.call_peer(
            pid, "POST", "/api/mesh/mcp/tools/call", payload, timeout_s=timeout_s
        )
        if status >= 400:
            raise RuntimeError(str((data or {}).get("error") or f"remote MCP call failed ({status})"))
        return dict(data or {})
    res = await coord._post_to_peer_or_relay(peer, "/api/mesh/mcp/tools/call", payload, visited=())
    if not isinstance(res, dict):
        raise ConnectionError(f"peer {pid!r} unreachable for MCP tool invocation")
    return res


def get_mesh_capability_broker() -> MeshCapabilityBroker:
    global _DEFAULT_CAP_BROKER
    with _BROKER_LOCK:
        if _DEFAULT_CAP_BROKER is None:
            _DEFAULT_CAP_BROKER = MeshCapabilityBroker()
        return _DEFAULT_CAP_BROKER


def reset_mesh_capability_broker() -> None:
    global _DEFAULT_CAP_BROKER
    with _BROKER_LOCK:
        _DEFAULT_CAP_BROKER = None


__all__ = [
    "MeshCapabilityBroker",
    "RemoteCapabilityLoopbackProxy",
    "advertise_local_mcp_capabilities",
    "discover_remote_mcp_capabilities",
    "get_local_mcp_tool_executor",
    "get_mesh_capability_broker",
    "invoke_remote_mcp_tool",
    "register_local_mcp_tool_executor",
    "reset_mesh_capability_broker",
]
