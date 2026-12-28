"""Symmetric N-computer mesh coordinator: mutual pairing, transitive auto-mesh, any-node routing & CRDT sync."""
from __future__ import annotations

import asyncio
import contextlib
import inspect
import ipaddress
import json
import logging
import os
import secrets
import threading
import time
from typing import Any, Awaitable, Callable
from urllib.parse import parse_qs, quote, urlsplit

from openprogram.host.security.url_policy import URLPolicyError, normalize_url, resolve_all
from openprogram.state.mesh_state import (
    DEFAULT_DELTA_PAGE_MAX_BYTES,
    DEFAULT_PEER_PERMISSIONS,
    MESH_TOKEN_PREFIX,
    MeshPeer,
    MeshStateStore,
    get_mesh_state_store,
)
from openprogram.host._platform.lean_imports import on_use

# Imported where first used: binding the Worker's port does not load an HTTP client.
httpx = on_use("httpx")

_log = logging.getLogger(__name__)

MESH_PATH_HEADER = "X-OpenProgram-Mesh-Path"
_MAX_HOPS = 3
_MAX_SUBSCRIBERS = 128
_MESH_BLOCKED_HOSTS = frozenset({
    "metadata",
    "metadata.google.internal",
    "metadata.azure.internal",
    "instance-data",
    "instance-data.ec2.internal",
    "metadata.goog",
})
_MESH_BLOCKED_IPS = frozenset({
    ipaddress.ip_address("100.100.100.200"),
    ipaddress.ip_address("169.254.169.254"),
    ipaddress.ip_address("169.254.170.2"),
    ipaddress.ip_address("fd00:ec2::254"),
})

LocalMessageHandler = Callable[[str, str, str | None], Awaitable[str] | str]
TransportResolver = Callable[[str], "httpx.AsyncBaseTransport | None"]
_MESH_REVOKE_LOCK = threading.Lock()
_MESH_REVOKE_HOOKS: dict[str, Callable[[str], Any]] = {}


def register_mesh_revoke_hook(name: str, hook: Callable[[str], Any] | None) -> None:
    """Register a cleanup callback invoked whenever ``MeshCoordinator.revoke_node`` runs."""
    key = str(name or "").strip()
    if not key:
        return
    with _MESH_REVOKE_LOCK:
        if hook is None:
            _MESH_REVOKE_HOOKS.pop(key, None)
        else:
            _MESH_REVOKE_HOOKS[key] = hook


class MeshCoordinatorError(RuntimeError):
    """Raised when a mesh pairing, routing, or synchronization operation fails."""


def _default_local_handler(session_id: str, content: str, project_id: str | None) -> str:
    del project_id
    return f"[{session_id}] {content}"


def _check_mesh_ip(addr: ipaddress.IPv4Address | ipaddress.IPv6Address, raw: str) -> None:
    canon = addr.ipv4_mapped if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None else addr
    if canon in _MESH_BLOCKED_IPS or canon.is_link_local or canon.is_multicast or canon.is_unspecified:
        raise MeshCoordinatorError(f"forbidden mesh route IP address: {raw}")


def validate_mesh_route(route: str) -> str:
    """Validate and canonicalize a mesh node origin URL (blocks SSRF/metadata/userinfo/paths)."""
    raw = str(route or "").strip()
    if not raw:
        raise MeshCoordinatorError("empty mesh route")
    try:
        parsed_raw = urlsplit(raw)
    except ValueError as exc:
        raise MeshCoordinatorError(f"invalid mesh route: {raw}") from exc
    if parsed_raw.query or parsed_raw.fragment or parsed_raw.path not in ("", "/"):
        raise MeshCoordinatorError(f"mesh route must be an origin without path, query, or fragment: {raw}")
    try:
        norm = normalize_url(raw)
    except URLPolicyError as exc:
        raise MeshCoordinatorError(f"invalid or forbidden mesh route ({exc.reason}): {raw}") from exc
    if norm.hostname in _MESH_BLOCKED_HOSTS or norm.hostname.startswith("metadata."):
        raise MeshCoordinatorError(f"forbidden metadata host in mesh route: {norm.hostname}")
    try:
        ip_literal = ipaddress.ip_address(norm.hostname)
    except ValueError:
        ip_literal = None
    if ip_literal is not None:
        _check_mesh_ip(ip_literal, norm.origin)
    return norm.origin


def _assert_safe_mesh_route_dns(origin: str) -> None:
    parsed = urlsplit(origin)
    host = parsed.hostname or ""
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        ipaddress.ip_address(host)
        return
    except ValueError:
        pass
    try:
        resolved = resolve_all(host, port)
    except OSError:
        return
    for item in resolved:
        try:
            _check_mesh_ip(ipaddress.ip_address(item.split("%", 1)[0]), origin)
        except ValueError:
            continue


def _clean_routes(routes: list[str] | tuple[str, ...]) -> list[str]:
    seen: list[str] = []
    for r in routes:
        try:
            origin = validate_mesh_route(str(r or ""))
        except MeshCoordinatorError:
            continue
        if origin not in seen:
            seen.append(origin)
    return seen


def parse_mesh_pairing_input(remote_url_or_link: str, code: str | None = None) -> tuple[list[str], str]:
    """Parse either ``(url, code)`` or ``http://host:port/#mesh-pair=<code>&via=...``."""
    raw = str(remote_url_or_link or "").strip()
    parts = urlsplit(raw)
    routes: list[str] = []
    if parts.scheme in ("http", "https") and parts.netloc:
        origin_candidate = f"{parts.scheme.lower()}://{parts.netloc}"
        routes.append(validate_mesh_route(origin_candidate))
    parsed_code = str(code or "").strip()
    if parts.fragment:
        frag = parse_qs(parts.fragment, keep_blank_values=False)
        if not parsed_code:
            parsed_code = (frag.get("mesh-pair") or frag.get("pair") or [""])[0].strip()
        for extra in frag.get("via") or ():
            ep = urlsplit(extra)
            if ep.scheme in ("http", "https") and ep.netloc:
                origin = validate_mesh_route(f"{ep.scheme.lower()}://{ep.netloc}")
                if origin not in routes:
                    routes.append(origin)
    if not routes or not parsed_code:
        raise MeshCoordinatorError("valid remote URL/link and pairing code are required")
    return routes, parsed_code


def build_mesh_pairing_link(routes: list[str], code: str) -> str:
    clean = _clean_routes(routes)
    if not clean:
        return f"#mesh-pair={code}"
    first, *rest = clean
    return f"{first}/#mesh-pair={code}" + "".join(f"&via={quote(r, safe='')}" for r in rest)


class MeshCoordinator:
    """Coordinates multi-computer discovery, bidirectional sync, outbox & live event fanout."""

    def __init__(
        self,
        *,
        store: MeshStateStore | None = None,
        transport_resolver: TransportResolver | None = None,
        local_routes_provider: Callable[[], list[str]] | None = None,
    ) -> None:
        self._store = store
        self._transport_resolver = transport_resolver
        self._local_routes_provider = local_routes_provider
        self._relay_rpc: Any = None
        self._session_store: Any = None
        self._lock = threading.Lock()
        self._local_handler: LocalMessageHandler | None = None
        self._local_stream_handler: Any | None = None
        self._local_asgi_app: Any | None = None
        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()
        self._recent_events: list[dict[str, Any]] = []
        self._outbox_flush_locks: dict[int, asyncio.Lock] = {}
        self._main_loop: asyncio.AbstractEventLoop | None = None
        self._export_debounce_handles: dict[str, asyncio.TimerHandle] = {}
        self._export_tasks: set[asyncio.Task[Any]] = set()
        self._export_in_flight: set[str] = set()

    def _get_outbox_flush_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        lid = id(loop)
        with self._lock:
            lock = self._outbox_flush_locks.get(lid)
            if lock is None:
                if len(self._outbox_flush_locks) > 16:
                    self._outbox_flush_locks.clear()
                lock = asyncio.Lock()
                self._outbox_flush_locks[lid] = lock
            return lock

    def set_local_asgi_app(self, app: Any | None) -> None:
        with self._lock:
            self._local_asgi_app = app

    def get_local_asgi_app(self) -> Any | None:
        with self._lock:
            return self._local_asgi_app

    def store(self) -> MeshStateStore:
        return self._store if self._store is not None else get_mesh_state_store()

    async def handle_forwarded_http(
        self,
        peer: MeshPeer,
        payload: dict[str, Any],
        *,
        app: Any | None = None,
    ) -> dict[str, Any]:
        """Safely dispatch a mesh-authenticated single-OS HTTP proxy request to the local app."""
        import base64 as _base64
        from urllib.parse import urlencode as _urlencode

        target_app = app or self.get_local_asgi_app()
        if target_app is None:
            raise RuntimeError("local ASGI app is not mounted for mesh HTTP forwarding")

        st = self.store()
        if peer.status == "revoked" or await asyncio.to_thread(st.is_revoked, peer.node_id):
            raise PermissionError(f"revoked peer {peer.node_id!r} cannot forward HTTP")

        method = str(payload.get("method") or "GET").strip().upper()
        if method not in {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"}:
            raise PermissionError(f"unsupported HTTP method {method!r}")
        raw_path = str(payload.get("path") or "").split("?", 1)[0].split("#", 1)[0]
        if (
            not raw_path.startswith("/")
            or "%" in raw_path
            or "\\" in raw_path
            or "\x00" in raw_path
            or "//" in raw_path
            or any(seg in {".", ".."} for seg in raw_path.split("/"))
        ):
            raise PermissionError("invalid forwarded HTTP path")

        _EXACT_OR_SUBPATH = ("/api/projects", "/api/sessions", "/files/raw")
        _TRAILING_PREFIXES = (
            "/api/projects/",
            "/api/sessions/",
            "/api/session/",
            "/api/chat/",
            "/api/execution/",
            "/api/documents/",
        )
        _BLOCKED_PREFIXES = (
            "/api/auth",
            "/api/secrets",
            "/api/identity",
            "/api/system",
            "/api/settings",
            "/api/oauth",
            "/api/api-keys",
            "/api/remote-access",
            "/api/mesh",
            "/api/execution/wait",
            "/api/approvals",
            "/api/policies",
            "/api/quotas",
            "/api/sandboxes",
            "/api/forge",
            "/api/visual-sessions",
        )
        _BLOCKED_SEGMENTS = frozenset({"collaborators", "invites", "steering", "quorum", "vote", "takeover"})
        if any(raw_path == p or raw_path.startswith(p + "/") for p in _BLOCKED_PREFIXES):
            raise PermissionError(f"forbidden forwarded path {raw_path!r}")
        if any(seg in _BLOCKED_SEGMENTS for seg in raw_path.split("/") if seg):
            raise PermissionError(f"forbidden forwarded collab/approval subpath {raw_path!r}")
        is_file_dash = raw_path.startswith("/api/file-") and "/" not in raw_path[len("/api/file-") :]
        if not (
            is_file_dash
            or any(raw_path == p or raw_path.startswith(p + "/") for p in _EXACT_OR_SUBPATH)
            or any(raw_path.startswith(p) for p in _TRAILING_PREFIXES)
        ):
            raise PermissionError(f"path {raw_path!r} not in mesh forward allowlist")

        query_raw = payload.get("query") or ()
        if raw_path == "/files/raw" or raw_path.startswith("/api/file-"):
            if method in {"GET", "HEAD"}:
                if "read_files" not in peer.permissions:
                    raise PermissionError("peer lacks read_files permission for forwarded file read")
            elif "write_files" not in peer.permissions:
                raise PermissionError("peer lacks write_files permission for forwarded file write")
            q_map = {k: v for k, v in query_raw if isinstance(k, str)} if isinstance(query_raw, list) else {}
            req_fp = str(q_map.get("path") or q_map.get("file_path") or "").strip()
            if not req_fp:
                raise PermissionError("forwarded file access requires explicit path parameter")

            def _check_forwarded_file_allowed() -> None:
                from openprogram.host.sandbox import validate_read_path

                fp_real = os.path.realpath(req_fp)
                if validate_read_path(fp_real):
                    raise PermissionError("forwarded file path denied by read policy")
                workdirs = [
                    os.path.realpath(str(p.get("workdir")))
                    for p in st.list_unified_projects(include_offline=True)
                    if p.get("local") and p.get("workdir")
                ]
                for wd in workdirs:
                    try:
                        if os.path.commonpath([wd, fp_real]) == wd:
                            return
                    except ValueError:
                        continue
                raise PermissionError("forwarded file path outside local mesh project workdirs")

            await asyncio.to_thread(_check_forwarded_file_allowed)
        elif method in {"GET", "HEAD"} or raw_path in ("/api/documents/office-preview", "/api/documents/office-place"):
            # The preview's POST carries the bytes of an earlier version, the other one what is selected; both change nothing.
            if "read_projects" not in peer.permissions and "read_files" not in peer.permissions:
                raise PermissionError("peer lacks read permission for forwarded GET")
        elif raw_path.startswith("/api/documents/"):
            # Publishing or restoring a document changes a file in a project, and
            # send_messages, which every paired node holds by default, does not grant that.
            if "write_files" not in peer.permissions:
                raise PermissionError("peer lacks write_files permission for forwarded document write")
        elif raw_path.startswith("/api/projects"):
            if "write_files" not in peer.permissions and "send_messages" not in peer.permissions:
                raise PermissionError("peer lacks write permission for forwarded write")
        else:
            if "send_messages" not in peer.permissions:
                raise PermissionError("peer lacks send_messages permission for forwarded action")

        query_pairs: list[tuple[str, str]] = []
        if isinstance(query_raw, list):
            for item in query_raw:
                if isinstance(item, (list, tuple)) and len(item) == 2:
                    query_pairs.append((str(item[0]), str(item[1])))
        qs_bytes = _urlencode(query_pairs, doseq=True).encode("latin-1")

        in_hdrs = payload.get("headers") if isinstance(payload.get("headers"), dict) else {}
        _strip_fwd = {
            "host",
            "authorization",
            "cookie",
            "origin",
            "content-length",
            "x-api-key",
            "x-openprogram-api-key",
            "x-openprogram-session-id",
            "x-openprogram-takeover-token",
            "x-openprogram-mesh-path",
            "x-forwarded-for",
            "x-forwarded-host",
            "x-forwarded-proto",
            "x-real-ip",
        }
        asgi_headers: list[tuple[bytes, bytes]] = []
        for hk, hv in in_hdrs.items():
            sk = str(hk)
            sv = str(hv)
            if any(c in sk or c in sv for c in ("\r", "\n", "\x00")):
                raise PermissionError("invalid forwarded header characters")
            lk = sk.lower()
            if lk in _strip_fwd:
                continue
            asgi_headers.append((lk.encode("latin-1"), sv.encode("latin-1")))
        asgi_headers.append((b"x-openprogram-remote-hop", b"1"))

        body_b64 = str(payload.get("body_b64") or "")
        if len(body_b64) > 8_388_608:
            raise ValueError("forwarded request body exceeds 6 MiB base64 cap")
        try:
            body_bytes = _base64.b64decode(body_b64.encode("ascii"), validate=True) if body_b64 else b""
        except (ValueError, UnicodeEncodeError) as exc:
            raise ValueError("invalid forwarded body_b64 encoding") from exc
        if len(body_bytes) > 6 * 1024 * 1024:
            raise ValueError("forwarded request body exceeds 6 MiB limit")

        from openprogram.state.mesh_state import OWNER_AUTHORITY_PERMISSION

        if method not in {"GET", "HEAD"}:
            # A forwarded rewind that restores project files requires write_files,
            # matching the WS rewind gate; conversation-only rewind keeps send_messages.
            if raw_path == "/api/chat/rewind":
                rewind_mode = "code_and_conversation"
                if body_bytes:
                    try:
                        parsed_body = json.loads(body_bytes.decode("utf-8"))
                        if isinstance(parsed_body, dict) and parsed_body.get("mode"):
                            rewind_mode = str(parsed_body["mode"]).strip()
                    except (ValueError, UnicodeDecodeError):
                        pass
                if rewind_mode != "conversation" and "write_files" not in peer.permissions:
                    raise PermissionError("peer lacks write_files permission for forwarded rewind")
            # Mutating execution controls, goal runs, or always-on wakes acts with
            # the owner's authority on this machine and requires remote_exec.
            elif (
                raw_path.startswith("/api/execution/")
                or (
                    raw_path.startswith("/api/sessions/")
                    and (
                        raw_path.endswith("/goal")
                        or "/always-on/" in raw_path
                    )
                )
            ):
                if OWNER_AUTHORITY_PERMISSION not in peer.permissions:
                    raise PermissionError(
                        f"peer lacks {OWNER_AUTHORITY_PERMISSION} permission for forwarded owner action"
                    )

        peer_scopes: list[str] = []
        if "read_projects" in peer.permissions:
            peer_scopes.extend(["projects:read", "sessions:read"])
        if "read_files" in peer.permissions:
            peer_scopes.append("files:read")
        if "write_files" in peer.permissions:
            peer_scopes.append("files:write")
        if "send_messages" in peer.permissions:
            peer_scopes.append("chat:write")
        authority = {
            "kind": "paired",
            "speaker_kind": "mesh_peer",
            "authority_tier": "paired",
            "principal_id": f"mesh-peer/{peer.node_id}",
            "peer_node_id": peer.node_id,
            "scopes": list(dict.fromkeys(peer_scopes)),
            "workspace_id": "default",
            "mesh_forwarded_by": peer.node_id,
        }
        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": method,
            "scheme": "http",
            "path": raw_path,
            "raw_path": raw_path.encode("latin-1"),
            "query_string": qs_bytes,
            "root_path": "",
            "headers": asgi_headers,
            "client": ("127.0.0.1", 0),
            "server": ("127.0.0.1", 18100),
            "state": {"authority": authority},
        }
        sent_req = False

        async def _receive() -> dict[str, Any]:
            nonlocal sent_req
            if not sent_req:
                sent_req = True
                return {"type": "http.request", "body": body_bytes, "more_body": False}
            return {"type": "http.disconnect"}

        resp_status = 500
        resp_hdrs: dict[str, str] = {}
        resp_chunks: list[bytes] = []
        resp_bytes_total = 0
        _max_resp_bytes = 8 * 1024 * 1024

        async def _send(msg: dict[str, Any]) -> None:
            nonlocal resp_status, resp_hdrs, resp_bytes_total
            mtype = msg.get("type")
            if mtype == "http.response.start":
                resp_status = int(msg.get("status") or 200)
                resp_hdrs = {
                    bytes(k).decode("latin-1"): bytes(v).decode("latin-1")
                    for k, v in (msg.get("headers") or ())
                }
            elif mtype == "http.response.body":
                chunk = msg.get("body") or b""
                if chunk:
                    resp_bytes_total += len(chunk)
                    if resp_bytes_total > _max_resp_bytes:
                        raise ValueError("forwarded HTTP response exceeds 8 MiB limit")
                    resp_chunks.append(bytes(chunk))

        from openprogram.runtime.permissions.authority import release_mesh_peer, serve_mesh_peer

        serving = serve_mesh_peer(
            peer.node_id,
            peer.display_name,
            as_owner=OWNER_AUTHORITY_PERMISSION in peer.permissions,
        )
        try:
            async with contextlib.AsyncExitStack() as astack:
                scope["fastapi_middleware_astack"] = astack
                target_asgi = getattr(target_app, "router", None) or target_app
                await target_asgi(scope, _receive, _send)
        finally:
            release_mesh_peer(serving)
        raw_resp = b"".join(resp_chunks)
        return {
            "status": resp_status,
            "headers": resp_hdrs,
            "body_b64": _base64.b64encode(raw_resp).decode("ascii"),
        }

    def set_local_handler(self, handler: LocalMessageHandler | None) -> None:
        with self._lock:
            self._local_handler = handler

    def _get_local_handler(self) -> LocalMessageHandler:
        with self._lock:
            return self._local_handler or _default_local_handler

    def set_local_stream_handler(self, handler: Any | None) -> None:
        with self._lock:
            self._local_stream_handler = handler

    def get_local_stream_handler(self) -> Any | None:
        with self._lock:
            return self._local_stream_handler

    def set_transport_resolver(self, resolver: TransportResolver | None) -> None:
        with self._lock:
            self._transport_resolver = resolver

    def set_local_routes_provider(self, provider: Callable[[], list[str]] | None) -> None:
        with self._lock:
            self._local_routes_provider = provider

    def set_relay_rpc(self, channel: Any | None) -> None:
        """Attach (or detach) an E2EE NAT relay RPC channel for NAT-isolated peer calls."""
        with self._lock:
            self._relay_rpc = channel

    def get_relay_rpc(self) -> Any | None:
        with self._lock:
            return self._relay_rpc

    def set_session_store(self, session_store: Any | None) -> None:
        """Attach local ``SessionStore`` for bidirectional transcript/DAG replication."""
        with self._lock:
            self._session_store = session_store

    def get_session_store(self) -> Any | None:
        with self._lock:
            return self._session_store

    def local_routes(self) -> list[str]:
        with self._lock:
            prov = self._local_routes_provider
        if prov is not None:
            return _clean_routes(prov())
        return []

    def _make_client(self, base_url: str, *, token: str | None = None, timeout_s: float = 6.0) -> httpx.AsyncClient:
        with self._lock:
            resolver = self._transport_resolver
        transport = resolver(base_url.rstrip("/")) if resolver is not None else None
        headers: dict[str, str] = {}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return httpx.AsyncClient(
            transport=transport,
            base_url=base_url.rstrip("/"),
            timeout=timeout_s,
            follow_redirects=False,
            headers=headers,
        )

    @staticmethod
    def _new_peer_token(node_id: str) -> str:
        return f"{MESH_TOKEN_PREFIX}{node_id}.{secrets.token_urlsafe(32)}"

    # ── Live Multiplexed Events ───────────────────────────────────────────

    def subscribe_events(self) -> asyncio.Queue[dict[str, Any]]:
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=256)
        with self._lock:
            if len(self._subscribers) >= _MAX_SUBSCRIBERS:
                oldest = next(iter(self._subscribers))
                self._subscribers.discard(oldest)
            self._subscribers.add(q)
        return q

    def unsubscribe_events(self, q: asyncio.Queue[dict[str, Any]]) -> None:
        with self._lock:
            self._subscribers.discard(q)

    def recent_events(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._recent_events[-max(1, int(limit)):])

    def publish_local_event(self, event: dict[str, Any]) -> None:
        ev = {**event, "ts": event.get("ts") or time.time()}
        with self._lock:
            self._recent_events.append(ev)
            if len(self._recent_events) > 200:
                del self._recent_events[: len(self._recent_events) - 200]
            subs = list(self._subscribers)
        for q in subs:
            try:
                q.put_nowait(ev)
            except asyncio.QueueFull:
                _log.debug("mesh event subscriber queue full")

    def transport_mode(self, peer_node_id: str) -> str:
        """Report current transport tier: ``'direct'``, ``'p2p_udp'``, ``'peer_hop'``, ``'relay'``, or ``'offline'``."""
        st = self.store()
        if st.is_revoked(peer_node_id):
            return "offline"
        peer = st.get_peer(peer_node_id)
        if peer is None or peer.status == "revoked":
            return "offline"
        has_route = bool(peer.active_route or peer.routes)
        if peer.status == "online" and has_route:
            return "direct"
        rpc = self.get_relay_rpc()
        if rpc is not None:
            p2p = rpc.get_p2p_transport() if hasattr(rpc, "get_p2p_transport") else None
            if p2p is not None and hasattr(p2p, "can_reach_peer"):
                p2p_mode = p2p.can_reach_peer(peer_node_id)
                if p2p_mode:
                    return str(p2p_mode)
            p2p_tcp = rpc.get_p2p_tcp_transport() if hasattr(rpc, "get_p2p_tcp_transport") else None
            if p2p_tcp is not None and hasattr(p2p_tcp, "can_reach_peer"):
                tcp_mode = p2p_tcp.can_reach_peer(peer_node_id)
                if tcp_mode:
                    return str(tcp_mode)
            broker = getattr(rpc, "broker", None)
            if broker is not None and any(r.get("node_id") == peer_node_id for r in broker.list_connected()):
                return "relay"
            out_rel = rpc.get_outbound_relay() if hasattr(rpc, "get_outbound_relay") else None
            if out_rel is not None and out_rel.connected and (not has_route or out_rel.peer_is_online(peer_node_id)):
                return "relay"
        return "offline"

    async def broadcast_event_to_peers(
        self,
        event: dict[str, Any],
        *,
        exclude_node_ids: set[str] | None = None,
        required_permission: str | None = None,
    ) -> None:
        st = self.store()
        ident = await asyncio.to_thread(st.get_identity)
        ev = {**event, "source_node_id": ident.node_id, "ts": event.get("ts") or time.time()}
        self.publish_local_event(ev)
        excluded = exclude_node_ids or set()
        peers = await asyncio.to_thread(st.list_peers)
        relay_rpc = self.get_relay_rpc()
        for peer in peers:
            if peer.node_id in excluded or peer.status == "revoked" or await asyncio.to_thread(st.is_revoked, peer.node_id):
                continue
            if required_permission and required_permission not in peer.permissions:
                continue
            delivered_direct = False
            route = peer.active_route or (peer.routes[0] if peer.routes else None)
            if route and peer.outbound_token and peer.status == "online":
                safe = True
                if self._transport_resolver is None:
                    try:
                        await asyncio.to_thread(_assert_safe_mesh_route_dns, route)
                    except MeshCoordinatorError:
                        safe = False
                if safe:
                    try:
                        async with self._make_client(route, token=peer.outbound_token, timeout_s=3.0) as client:
                            resp = await client.post("/api/mesh/events/ingest", json=ev)
                            delivered_direct = resp.status_code == 200
                    except Exception:
                        _log.debug("direct event ingest push failed for %s", peer.node_id, exc_info=True)
            if not delivered_direct and relay_rpc is not None:
                try:
                    status, _ = await relay_rpc.call_peer(
                        peer.node_id,
                        "POST",
                        "/api/mesh/events/ingest",
                        ev,
                        timeout_s=5.0,
                    )
                    if status == 200:
                        continue
                except Exception:
                    _log.debug("E2EE relay event ingest push failed for %s", peer.node_id, exc_info=True)

    # ── Symmetric Mutual Pairing + Transitive N-Node Auto-Mesh ────────────

    def accept_mutual_pairing(self, payload: dict[str, Any]) -> tuple[dict[str, Any] | None, int, str | None]:
        """Server-side handler for ``POST /api/mesh/pair/mutual``."""
        st = self.store()
        code = str(payload.get("code") or "").strip()
        caller_nid = str(payload.get("node_id") or "").strip()
        caller_token = str(payload.get("peer_token") or "").strip()
        raw_routes = payload.get("routes") or []
        if not isinstance(raw_routes, list):
            return None, 400, "routes must be a list"
        caller_routes: list[str] = []
        for raw_r in raw_routes:
            try:
                canon = validate_mesh_route(str(raw_r or ""))
            except MeshCoordinatorError as exc:
                return None, 400, f"invalid peer route: {exc}"
            if canon not in caller_routes:
                caller_routes.append(canon)
        caller_name = str(payload.get("display_name") or caller_nid)[:96]
        caller_caps = [str(c) for c in (payload.get("capabilities") or []) if isinstance(c, str)]

        if not code or not caller_nid or not caller_token.startswith(MESH_TOKEN_PREFIX):
            return None, 400, "code, node_id, and peer_token are required"
        ident = st.get_identity()
        if caller_nid == ident.node_id:
            return None, 400, "cannot pair node with itself"
        if st.is_revoked(caller_nid):
            return None, 403, "node is revoked"

        grant = st.consume_pairing_code(code)
        if grant is None:
            return None, 401, "invalid or expired pairing code"

        perms = tuple(grant.get("permissions") or DEFAULT_PEER_PERMISSIONS)
        token_for_caller = self._new_peer_token(caller_nid)
        st.upsert_peer(
            node_id=caller_nid,
            mesh_id=ident.mesh_id,
            display_name=caller_name,
            routes=caller_routes,
            active_route=caller_routes[0] if caller_routes else None,
            outbound_token=caller_token,
            inbound_token=token_for_caller,
            capabilities=caller_caps,
            permissions=perms,
            status="online",
        )
        known = [
            {
                "node_id": p.node_id,
                "display_name": p.display_name,
                "routes": list(p.routes),
                "capabilities": list(p.capabilities),
            }
            for p in st.list_peers()
            if p.node_id != caller_nid and p.status == "online" and p.routes
        ]
        self.publish_local_event({
            "type": "mesh.peer_joined",
            "node_id": caller_nid,
            "display_name": caller_name,
        })
        return {
            "node_id": ident.node_id,
            "mesh_id": ident.mesh_id,
            "display_name": ident.display_name,
            "routes": self.local_routes(),
            "capabilities": list(ident.capabilities),
            "peer_token": token_for_caller,
            "permissions": list(perms),
            "auto_mesh": bool(grant.get("auto_mesh", True)),
            "known_peers": known,
            "snapshot": st.export_delta_snapshot(),
        }, 200, None

    async def join_remote(
        self,
        remote_url_or_link: str,
        code: str | None = None,
        *,
        local_routes: list[str] | None = None,
        expected_node_id: str | None = None,
        expected_mesh_id: str | None = None,
        allow_mesh_adoption: bool = True,
    ) -> dict[str, Any]:
        """Symmetrically join another OpenProgram node (and transitively its N-node mesh)."""
        st = self.store()
        ident = await asyncio.to_thread(st.get_identity)
        target_routes, parsed_code = parse_mesh_pairing_input(remote_url_or_link, code)
        eff_local_routes = _clean_routes(local_routes or self.local_routes())
        if not eff_local_routes:
            eff_local_routes = ["http://127.0.0.1:18100"]

        token_for_remote = self._new_peer_token(ident.node_id)
        last_err = ""
        resp_doc: dict[str, Any] | None = None
        chosen_route = target_routes[0]

        for route in target_routes:
            if self._transport_resolver is None:
                await asyncio.to_thread(_assert_safe_mesh_route_dns, route)
            try:
                async with self._make_client(route, timeout_s=6.0) as client:
                    resp = await client.post(
                        "/api/mesh/pair/mutual",
                        json={
                            "code": parsed_code,
                            "node_id": ident.node_id,
                            "mesh_id": ident.mesh_id,
                            "display_name": ident.display_name,
                            "routes": eff_local_routes,
                            "capabilities": list(ident.capabilities),
                            "peer_token": token_for_remote,
                        },
                    )
            except httpx.HTTPError as exc:
                last_err = f"{route}: {exc.__class__.__name__}"
                continue
            parsed_resp: dict[str, Any] | None = None
            try:
                candidate = resp.json()
                if isinstance(candidate, dict):
                    parsed_resp = candidate
            except ValueError:
                parsed_resp = None
            if resp.status_code == 200 and parsed_resp is not None:
                resp_doc = parsed_resp
                chosen_route = route
                break
            last_err = f"{route}: HTTP {resp.status_code}"
            if resp.status_code in (400, 401, 403):
                err_detail = parsed_resp.get("error", last_err) if isinstance(parsed_resp, dict) else last_err
                raise MeshCoordinatorError(str(err_detail))

        if resp_doc is None:
            raise MeshCoordinatorError(f"unable to pair with remote computer: {last_err}")

        remote_nid = str(resp_doc.get("node_id") or "").strip()
        if not remote_nid or remote_nid == ident.node_id:
            raise MeshCoordinatorError("invalid remote node_id")
        if expected_node_id and remote_nid != expected_node_id:
            raise MeshCoordinatorError(f"remote node_id mismatch: expected {expected_node_id}, got {remote_nid}")
        remote_mesh = str(resp_doc.get("mesh_id") or ident.mesh_id).strip()
        if not allow_mesh_adoption:
            req_mesh = expected_mesh_id or ident.mesh_id
            if remote_mesh != req_mesh:
                raise MeshCoordinatorError("remote node belongs to a different mesh")
        else:
            await asyncio.to_thread(st.update_identity, mesh_id=remote_mesh)

        remote_routes = _clean_routes([chosen_route, *(resp_doc.get("routes") or [])]) or [chosen_route]
        allowed_perms = set(DEFAULT_PEER_PERMISSIONS)
        remote_perms = [
            p for p in (resp_doc.get("permissions") or DEFAULT_PEER_PERMISSIONS) if isinstance(p, str) and p in allowed_perms
        ] or list(DEFAULT_PEER_PERMISSIONS)
        await asyncio.to_thread(
            st.upsert_peer,
            node_id=remote_nid,
            mesh_id=remote_mesh,
            display_name=str(resp_doc.get("display_name") or remote_nid),
            routes=remote_routes,
            active_route=chosen_route,
            outbound_token=str(resp_doc["peer_token"]),
            inbound_token=token_for_remote,
            capabilities=resp_doc.get("capabilities") or [],
            permissions=remote_perms,
            status="online",
        )
        if isinstance(resp_doc.get("snapshot"), dict):
            await asyncio.to_thread(
                st.apply_delta_snapshot,
                remote_nid,
                resp_doc["snapshot"],
                source_peer_node_id=remote_nid,
            )

        # Push our initial delta snapshot back to the newly paired peer
        await self.sync_with_peer(remote_nid)

        # Transitive N-node auto-mesh: ask newly paired remote to introduce us to its known peers
        introduced_peers: list[str] = []
        if resp_doc.get("auto_mesh", True):
            for kp in list(resp_doc.get("known_peers") or ())[:32]:
                if not isinstance(kp, dict):
                    continue
                target_nid = str(kp.get("node_id") or "").strip()
                if not target_nid or target_nid in {ident.node_id, remote_nid}:
                    continue
                if await asyncio.to_thread(st.is_revoked, target_nid):
                    continue
                if await asyncio.to_thread(st.get_peer, target_nid) is not None:
                    continue
                intro_code, _ = await asyncio.to_thread(
                    st.create_pairing_code,
                    label=f"auto-mesh:{target_nid}",
                    permissions=DEFAULT_PEER_PERMISSIONS,
                    auto_mesh=False,
                )
                intro_payload = {
                    "target_node_id": target_nid,
                    "new_node_id": ident.node_id,
                    "new_display_name": ident.display_name,
                    "new_routes": eff_local_routes,
                    "new_code": intro_code,
                }
                introduced_via_http = False
                try:
                    async with self._make_client(chosen_route, token=str(resp_doc["peer_token"]), timeout_s=6.0) as client:
                        ir = await client.post("/api/mesh/peers/introduce", json=intro_payload)
                        if ir.status_code == 200 and ir.json().get("introduced"):
                            introduced_peers.append(target_nid)
                            introduced_via_http = True
                except Exception:
                    _log.debug("transitive HTTP introduction to %s failed", target_nid, exc_info=True)
                if not introduced_via_http:
                    relay_rpc = self.get_relay_rpc()
                    if relay_rpc is not None:
                        try:
                            ir_status, ir_doc = await relay_rpc.call_peer(
                                remote_nid,
                                "POST",
                                "/api/mesh/peers/introduce",
                                intro_payload,
                                timeout_s=6.0,
                            )
                            if ir_status == 200 and isinstance(ir_doc, dict) and ir_doc.get("introduced"):
                                introduced_peers.append(target_nid)
                        except Exception:
                            _log.debug("transitive P2P introduction to %s failed", target_nid, exc_info=True)

        peer_rec = await asyncio.to_thread(st.get_peer, remote_nid)
        return {
            "paired_node_id": remote_nid,
            "mesh_id": remote_mesh,
            "introduced_peers": introduced_peers,
            "peer": peer_rec.to_public_dict() if peer_rec else None,
        }

    async def handle_peer_introduction(
        self,
        *,
        introducer_peer: MeshPeer,
        payload: dict[str, Any],
    ) -> tuple[dict[str, Any] | None, int, str | None]:
        """Relay or fulfill a transitive peer introduction across the mesh."""
        if "transitive_introduce" not in introducer_peer.permissions:
            return None, 403, "peer lacks transitive_introduce permission"
        st = self.store()
        ident = await asyncio.to_thread(st.get_identity)
        target_nid = str(payload.get("target_node_id") or "").strip()
        new_nid = str(payload.get("new_node_id") or "").strip()
        raw_routes = payload.get("new_routes") or []
        if not isinstance(raw_routes, list):
            return None, 400, "new_routes must be a list"
        new_routes: list[str] = []
        for raw_r in raw_routes:
            try:
                canon = validate_mesh_route(str(raw_r or ""))
            except MeshCoordinatorError as exc:
                return None, 400, f"invalid new_routes entry: {exc}"
            if canon not in new_routes:
                new_routes.append(canon)
        new_code = str(payload.get("new_code") or "").strip()
        op2p_invite = str(payload.get("op2p_invite") or "").strip()

        if target_nid == ident.node_id:
            if new_nid == ident.node_id:
                return None, 400, "cannot introduce node to itself"
            if new_nid and await asyncio.to_thread(st.is_revoked, new_nid):
                return None, 403, "new node is revoked"
            if new_nid and await asyncio.to_thread(st.get_peer, new_nid) is not None:
                return {"introduced": True, "already_paired": True}, 200, None
            if op2p_invite.startswith("op2p://"):
                from openprogram.operations.mesh.p2p_pairing import (
                    accept_serverless_p2p_invite,
                    parse_serverless_p2p_invite,
                )

                try:
                    parsed = parse_serverless_p2p_invite(op2p_invite)
                except ValueError as exc:
                    return None, 400, str(exc)
                inv_nid = parsed["node_id"]
                if new_nid and inv_nid != new_nid:
                    return None, 400, f"op2p_invite node_id mismatch: expected {new_nid}, got {inv_nid}"
                if inv_nid == ident.node_id:
                    return None, 400, "cannot introduce node to itself"
                if await asyncio.to_thread(st.is_revoked, inv_nid):
                    return None, 403, "new node is revoked"
                if parsed["mesh_id"] != ident.mesh_id:
                    return None, 403, "op2p_invite belongs to a different mesh"
                if await asyncio.to_thread(st.get_peer, inv_nid) is not None:
                    return {"introduced": True, "already_paired": True}, 200, None
                relay_rpc = self.get_relay_rpc()
                if relay_rpc is None:
                    from openprogram.operations.mesh.relay_rpc import bootstrap_mesh_relay_rpc

                    relay_rpc = bootstrap_mesh_relay_rpc(
                        self,
                        loop=asyncio.get_running_loop(),
                        register_global_hook=False,
                    )
                p2p = relay_rpc.get_p2p_transport() if hasattr(relay_rpc, "get_p2p_transport") else None
                if p2p is None:
                    from openprogram.operations.mesh.p2p_udp import P2PUDPTransport

                    p2p = P2PUDPTransport(relay_rpc)
                    relay_rpc.attach_p2p_transport(p2p)
                    await p2p.start()
                try:
                    p2p_res = await accept_serverless_p2p_invite(self, p2p, op2p_invite)
                except (PermissionError, ValueError, RuntimeError) as exc:
                    return None, 400, str(exc)
                peer_rec = await asyncio.to_thread(st.get_peer, inv_nid)
                return {
                    "introduced": True,
                    "transport": "op2p",
                    "peer": peer_rec.to_public_dict() if peer_rec else None,
                    "p2p": p2p_res,
                }, 200, None

            if not new_nid or not new_routes or not new_code:
                return None, 400, "new_node_id, new_routes, and new_code are required"
            try:
                res = await self.join_remote(
                    new_routes[0],
                    new_code,
                    local_routes=self.local_routes(),
                    expected_node_id=new_nid,
                    expected_mesh_id=ident.mesh_id,
                    allow_mesh_adoption=False,
                )
            except MeshCoordinatorError as exc:
                return None, 400, str(exc)
            return {"introduced": True, "peer": res.get("peer")}, 200, None

        # Relay forward once to target_nid (HTTP route first, then E2EE P2P/relay fallback)
        raw_hops = payload.get("_hops", 0)
        if isinstance(raw_hops, bool) or not isinstance(raw_hops, int) or raw_hops < 0:
            return None, 400, "invalid introduction hop counter"
        if raw_hops >= 1:
            return None, 400, "introduction relay hop limit exceeded"
        if target_nid == introducer_peer.node_id:
            return None, 400, "cannot relay introduction back to introducer"
        if await asyncio.to_thread(st.is_revoked, target_nid):
            return None, 403, f"target peer {target_nid!r} is revoked"
        target_peer = await asyncio.to_thread(st.get_peer, target_nid)
        if target_peer is None or target_peer.status == "revoked":
            return None, 404, f"unknown target peer {target_nid!r}"
        relay_rpc = self.get_relay_rpc()
        if not target_peer.outbound_token and relay_rpc is None:
            return None, 404, f"unknown target peer {target_nid!r}"
        fwd_payload = {**payload, "_hops": raw_hops + 1}
        route = target_peer.active_route or (target_peer.routes[0] if target_peer.routes else None)
        if route and target_peer.outbound_token:
            safe_for_http = True
            if self._transport_resolver is None:
                try:
                    await asyncio.to_thread(_assert_safe_mesh_route_dns, route)
                except MeshCoordinatorError as exc:
                    if relay_rpc is None:
                        return None, 403, str(exc)
                    safe_for_http = False
            if safe_for_http:
                try:
                    async with self._make_client(route, token=target_peer.outbound_token, timeout_s=6.0) as client:
                        r = await client.post("/api/mesh/peers/introduce", json=fwd_payload)
                        if r.status_code == 200:
                            return r.json(), 200, None
                        return None, r.status_code, r.text
                except httpx.HTTPError as exc:
                    if relay_rpc is None:
                        return None, 502, str(exc)
        if relay_rpc is not None:
            try:
                status, resp_body = await relay_rpc.call_peer(
                    target_nid,
                    "POST",
                    "/api/mesh/peers/introduce",
                    fwd_payload,
                    timeout_s=6.0,
                )
                if status == 200:
                    return resp_body, 200, None
                err_txt = str(resp_body.get("error") or status) if isinstance(resp_body, dict) else str(status)
                return None, status, err_txt
            except Exception as exc:
                return None, 502, str(exc)
        return None, 502, "target peer has no reachable route"

    # ── Sync, Revocation, Search & Any-Node Messaging ─────────────────────

    async def sync_with_peer(self, node_id: str) -> dict[str, Any]:
        from openprogram.operations.mesh.continuity import get_mesh_continuity_hub
        from openprogram.operations.mesh.session_sync import (
            export_local_sessions_to_mesh,
            hydrate_mesh_sessions_into_store,
        )

        st = self.store()
        peer = await asyncio.to_thread(st.get_peer, node_id)
        if peer is None:
            raise MeshCoordinatorError(f"unknown peer: {node_id!r}")
        if not peer.outbound_token and self.get_relay_rpc() is None:
            raise MeshCoordinatorError(f"peer {node_id!r} has no outbound credential")
        routes = [r for r in [peer.active_route, *peer.routes] if r]
        allow_crdt = "sync_memory" in peer.permissions
        allow_msgs = "send_messages" in peer.permissions
        allow_projs = "read_projects" in peer.permissions
        allow_revs = "revoke_peers" in peer.permissions
        ss = self.get_session_store()
        if ss is not None and allow_msgs:
            await asyncio.to_thread(
                export_local_sessions_to_mesh,
                mesh_store=st,
                session_store=ss,
            )

        last_err = ""
        total_applied: dict[str, int] = {"projects": 0, "sessions": 0, "messages": 0, "crdt": 0, "revocations": 0}

        peer_vec = await asyncio.to_thread(st.get_peer_version_vector, peer.node_id)
        local_vec = await asyncio.to_thread(st.local_version_vector)

        async def _build_delta(
            *,
            out_done: bool,
            out_since: int,
            out_cursor: Any,
            out_vec: dict[str, int],
            in_done: bool,
            in_since: int,
            in_cursor: Any,
            req_vec: dict[str, int] | None = None,
        ) -> tuple[dict[str, Any], bool, Any]:
            eff_req_vec = dict(req_vec) if req_vec is not None else dict(peer_vec)
            extra_meta: dict[str, Any] = {
                "peer_version_vector": eff_req_vec,
                "peer_known_clock": in_since,
            }
            if not in_done and in_cursor is not None:
                extra_meta["delta_cursor"] = in_cursor
            if in_done:
                extra_meta["skip_snapshot"] = True

            if not out_done:
                extra_bytes = len(json.dumps(extra_meta, ensure_ascii=False).encode("utf-8"))
                page_budget = max(4_096, DEFAULT_DELTA_PAGE_MAX_BYTES - extra_bytes)
                base = await asyncio.to_thread(
                    st.export_delta_snapshot,
                    since_lamport=out_since,
                    since_vector=out_vec if out_vec else None,
                    delta_cursor=out_cursor,
                    include_projects=allow_projs,
                    include_crdt=allow_crdt,
                    include_messages=allow_msgs,
                    max_bytes=page_budget,
                )
                local_has_more = bool(base.get("has_more"))
                local_next_cursor = base.get("next_cursor")
                out_progressed = local_next_cursor is not None and local_next_cursor != out_cursor
                next_out_done = not (local_has_more and out_progressed)
                next_out_cursor = local_next_cursor if not next_out_done else None
                base["version_vector"] = dict(local_vec)
                base.update(extra_meta)
                return base, next_out_done, next_out_cursor

            ident_now = await asyncio.to_thread(st.get_identity)
            out: dict[str, Any] = {
                "source_node_id": ident_now.node_id,
                "lamport_clock": ident_now.lamport_clock,
                "version_vector": dict(local_vec),
                "projects": [],
                "sessions": [],
                "messages": [],
                "crdt": [],
                "revocations": [],
                **extra_meta,
            }
            return out, True, None

        async def _apply_delta_payload(
            remote_snap: dict[str, Any],
            *,
            merge_remote_vector: bool = False,
        ) -> None:
            applied = await asyncio.to_thread(
                st.apply_delta_snapshot,
                peer.node_id,
                remote_snap,
                source_peer_node_id=peer.node_id,
                allow_crdt=allow_crdt,
                allow_messages=allow_msgs,
                allow_revocations=allow_revs,
            )
            for k, v in applied.items():
                if isinstance(v, int) and not isinstance(v, bool):
                    total_applied[k] = total_applied.get(k, 0) + v
            if ss is not None and (
                int(applied.get("messages") or 0) > 0 or int(applied.get("sessions") or 0) > 0
            ):
                await asyncio.to_thread(hydrate_mesh_sessions_into_store, mesh_store=st, session_store=ss)
            if int(applied.get("crdt") or 0) > 0:
                from openprogram.operations.mesh.continuity import get_mesh_continuity_hub
                from openprogram.operations.mesh.telemetry import sync_telemetry_from_crdt

                await asyncio.to_thread(sync_telemetry_from_crdt, st)
                await asyncio.to_thread(get_mesh_continuity_hub().sync_from_crdt, st)
            for rev_nid in applied.get("revoked_node_ids") or ():
                await self.apply_local_peer_teardown(str(rev_nid))
            vec_updates: dict[str, int] = dict(applied.get("applied_vector") or {})
            if merge_remote_vector and isinstance(remote_snap.get("version_vector"), dict):
                for ok, ov in remote_snap["version_vector"].items():
                    if isinstance(ov, int) and not isinstance(ov, bool) and ov >= 0:
                        vec_updates[str(ok)] = max(vec_updates.get(str(ok), 0), int(ov))
            if vec_updates:
                for ok, ov in vec_updates.items():
                    if ov > peer_vec.get(ok, -1):
                        peer_vec[ok] = ov
                await asyncio.to_thread(st.update_peer_version_vector, peer.node_id, vec_updates)

        def _extract_clean_vector(raw: Any) -> dict[str, int]:
            if not isinstance(raw, dict):
                return {}
            return {
                str(ok): int(ov)
                for ok, ov in raw.items()
                if str(ok or "").strip() and isinstance(ov, int) and not isinstance(ov, bool) and ov >= 0
            }

        def _record_pushed_applied(body: Any, pushed_vec: dict[str, int]) -> None:
            if not isinstance(body, dict):
                return
            applied_doc = body.get("applied")
            if not isinstance(applied_doc, dict):
                return
            for ok, ov in _extract_clean_vector(applied_doc.get("applied_vector")).items():
                if ov > pushed_vec.get(ok, -1):
                    pushed_vec[ok] = ov

        async def _apply_page_body(
            body: dict[str, Any],
            since: int,
            cur_cursor: Any,
            *,
            active_route: str | None,
            allow_merge_remote_vector: bool = True,
        ) -> tuple[bool, int, Any, str, dict[str, int]]:
            remote_snap = (
                body.get("snapshot")
                if isinstance(body, dict) and isinstance(body.get("snapshot"), dict)
                else {}
            )
            has_more = bool(remote_snap.get("has_more"))
            await _apply_delta_payload(
                remote_snap,
                merge_remote_vector=(not has_more and allow_merge_remote_vector),
            )
            raw_next = remote_snap.get("next_clock", remote_snap.get("lamport_clock"))
            new_clk = int(raw_next) if isinstance(raw_next, int) and not isinstance(raw_next, bool) else since
            await asyncio.to_thread(
                st.set_peer_status,
                peer.node_id,
                "online",
                active_route=active_route,
                sync_clock=new_clk,
            )
            next_cursor = remote_snap.get("next_cursor")
            progressed = (next_cursor is not None and next_cursor != cur_cursor) or (new_clk > since)
            ae_root = str(remote_snap.get("anti_entropy_root") or "")
            deferred_vec = (
                _extract_clean_vector(remote_snap.get("version_vector"))
                if (not has_more and not allow_merge_remote_vector)
                else {}
            )
            return (has_more and progressed), new_clk, next_cursor, ae_root, deferred_vec

        async def _reconcile_anti_entropy_http(client: Any, remote_ae_root: str) -> None:
            if not remote_ae_root or not (allow_crdt or allow_msgs):
                return
            local_ae = await asyncio.to_thread(
                st.compute_anti_entropy_buckets,
                num_buckets=32,
                include_crdt=allow_crdt,
                include_messages=allow_msgs,
            )
            if local_ae["root_hash"] == remote_ae_root:
                return
            with contextlib.suppress(httpx.HTTPError, ValueError):
                ae_resp = await client.post(
                    "/api/mesh/sync/anti-entropy",
                    json={"num_buckets": local_ae["num_buckets"], "buckets": local_ae["buckets"], "limit": 500},
                )
                if ae_resp.status_code == 200:
                    ae_data = ae_resp.json()
                    if isinstance(ae_data, dict):
                        truncated = bool(ae_data.get("truncated"))
                        await _apply_delta_payload(ae_data, merge_remote_vector=not truncated)
                        if truncated:
                            mismatched = [
                                int(b)
                                for b in (ae_data.get("mismatched_buckets") or ())
                                if isinstance(b, int) and not isinstance(b, bool)
                            ]
                            if not mismatched and isinstance(ae_data.get("buckets"), list):
                                rem_b = ae_data["buckets"]
                                mismatched = [
                                    idx
                                    for idx, lh in enumerate(local_ae["buckets"])
                                    if (str(rem_b[idx]) if idx < len(rem_b) else "") != lh
                                ]
                            if len(mismatched) > 1:
                                for b_id in mismatched[:8]:
                                    sub_resp = await client.post(
                                        "/api/mesh/sync/anti-entropy",
                                        json={"num_buckets": local_ae["num_buckets"], "bucket_ids": [b_id], "limit": 500},
                                    )
                                    if sub_resp.status_code == 200:
                                        sub_data = sub_resp.json()
                                        if isinstance(sub_data, dict):
                                            await _apply_delta_payload(sub_data, merge_remote_vector=False)

        async def _reconcile_anti_entropy_relay(relay_rpc_obj: Any, remote_ae_root: str) -> None:
            if not remote_ae_root or not (allow_crdt or allow_msgs):
                return
            local_ae = await asyncio.to_thread(
                st.compute_anti_entropy_buckets,
                num_buckets=32,
                include_crdt=allow_crdt,
                include_messages=allow_msgs,
            )
            if local_ae["root_hash"] == remote_ae_root:
                return
            with contextlib.suppress(Exception):
                st_ae, ae_data = await relay_rpc_obj.call_peer(
                    peer.node_id,
                    "POST",
                    "/api/mesh/sync/anti-entropy",
                    {"num_buckets": local_ae["num_buckets"], "buckets": local_ae["buckets"], "limit": 500},
                    timeout_s=8.0,
                )
                if st_ae == 200 and isinstance(ae_data, dict):
                    truncated = bool(ae_data.get("truncated"))
                    await _apply_delta_payload(ae_data, merge_remote_vector=not truncated)
                    if truncated:
                        mismatched = [
                            int(b)
                            for b in (ae_data.get("mismatched_buckets") or ())
                            if isinstance(b, int) and not isinstance(b, bool)
                        ]
                        if not mismatched and isinstance(ae_data.get("buckets"), list):
                            rem_b = ae_data["buckets"]
                            mismatched = [
                                idx
                                for idx, lh in enumerate(local_ae["buckets"])
                                if (str(rem_b[idx]) if idx < len(rem_b) else "") != lh
                            ]
                        if len(mismatched) > 1:
                            for b_id in mismatched[:8]:
                                sub_st, sub_data = await relay_rpc_obj.call_peer(
                                    peer.node_id,
                                    "POST",
                                    "/api/mesh/sync/anti-entropy",
                                    {"num_buckets": local_ae["num_buckets"], "bucket_ids": [b_id], "limit": 500},
                                    timeout_s=8.0,
                                )
                                if sub_st == 200 and isinstance(sub_data, dict):
                                    await _apply_delta_payload(sub_data, merge_remote_vector=False)

        async def _apply_push_ack(
            body: dict[str, Any],
            active_route: str | None,
            *,
            merge_vector: dict[str, int] | None,
        ) -> str:
            remote_snap = (
                body.get("snapshot")
                if isinstance(body, dict) and isinstance(body.get("snapshot"), dict)
                else {}
            )
            if merge_vector:
                vec_updates = _extract_clean_vector(merge_vector)
                if vec_updates:
                    for ok, ov in vec_updates.items():
                        if ov > peer_vec.get(ok, -1):
                            peer_vec[ok] = ov
                    await asyncio.to_thread(st.update_peer_version_vector, peer.node_id, vec_updates)
            # Do not overwrite peer.last_sync_clock with skip_snapshot ack's newer lamport_clock:
            # concurrent writes on the remote peer after in_done must still be fetched on the next sync.
            await asyncio.to_thread(
                st.set_peer_status,
                peer.node_id,
                "online",
                active_route=active_route,
                sync_clock=None,
            )
            return str(remote_snap.get("anti_entropy_root") or "")

        max_pages = 100
        if peer.outbound_token:
            for route in routes:
                if self._transport_resolver is None:
                    await asyncio.to_thread(_assert_safe_mesh_route_dns, route)
                out_since = max(0, int(peer.last_sync_clock))
                in_since = out_since
                frozen_peer_vec = dict(peer_vec)
                out_cursor: Any = None
                in_cursor: Any = None
                out_done = False
                in_done = False
                deferred_in_vec: dict[str, int] = {}
                pushed_applied_vec: dict[str, int] = {}
                last_ae_root = ""
                synced_route = False
                route_failed = False
                for _page in range(max_pages):
                    req_vec_arg = dict(peer_vec) if in_done else frozen_peer_vec
                    delta, next_out_done, next_out_cursor = await _build_delta(
                        out_done=out_done,
                        out_since=out_since,
                        out_cursor=out_cursor,
                        out_vec=frozen_peer_vec,
                        in_done=in_done,
                        in_since=in_since,
                        in_cursor=in_cursor,
                        req_vec=req_vec_arg,
                    )
                    try:
                        async with self._make_client(route, token=peer.outbound_token, timeout_s=6.0) as client:
                            resp = await client.post("/api/mesh/sync/delta", json=delta)
                    except httpx.HTTPError as exc:
                        last_err = f"{route}: {exc.__class__.__name__}"
                        route_failed = True
                        break
                    if resp.status_code in (401, 403):
                        await asyncio.to_thread(st.set_peer_status, peer.node_id, "revoked")
                        raise MeshCoordinatorError(f"peer {node_id!r} rejected credential (HTTP {resp.status_code})")
                    if resp.status_code != 200:
                        last_err = f"{route}: HTTP {resp.status_code}"
                        route_failed = True
                        break
                    out_done, out_cursor = next_out_done, next_out_cursor
                    resp_body = resp.json()
                    _record_pushed_applied(resp_body, pushed_applied_vec)
                    if not in_done:
                        more, in_since, in_cursor, last_ae_root, snap_deferred_vec = await _apply_page_body(
                            resp_body,
                            in_since,
                            in_cursor,
                            active_route=route,
                            allow_merge_remote_vector=out_done,
                        )
                        if not more:
                            in_done = True
                            in_cursor = None
                            if snap_deferred_vec:
                                deferred_in_vec = snap_deferred_vec
                    else:
                        final_merge: dict[str, int] | None = None
                        if out_done:
                            final_merge = dict(deferred_in_vec)
                            for ok, ov in pushed_applied_vec.items():
                                final_merge[ok] = max(final_merge.get(ok, 0), ov)
                        ack_ae_root = await _apply_push_ack(
                            resp_body,
                            active_route=route,
                            merge_vector=final_merge,
                        )
                        if ack_ae_root:
                            last_ae_root = ack_ae_root
                    if out_done and in_done:
                        synced_route = True
                        break
                    await asyncio.sleep(0)
                if not route_failed and not synced_route:
                    synced_route = True
                if synced_route:
                    if last_ae_root:
                        async with self._make_client(route, token=peer.outbound_token, timeout_s=6.0) as ae_cli:
                            await _reconcile_anti_entropy_http(ae_cli, last_ae_root)
                    flushed = await self.flush_outbox(peer.node_id)
                    return {"ok": True, "node_id": peer.node_id, "applied": total_applied, "flushed_outbox": flushed}

        relay_rpc = self.get_relay_rpc()
        if relay_rpc is not None:
            out_since = max(0, int(peer.last_sync_clock))
            in_since = out_since
            frozen_peer_vec = dict(peer_vec)
            out_cursor = None
            in_cursor = None
            out_done = False
            in_done = False
            deferred_in_vec = {}
            pushed_applied_vec = {}
            last_ae_root = ""
            synced_relay = False
            relay_failed = False
            for _page in range(max_pages):
                req_vec_arg = dict(peer_vec) if in_done else frozen_peer_vec
                delta, next_out_done, next_out_cursor = await _build_delta(
                    out_done=out_done,
                    out_since=out_since,
                    out_cursor=out_cursor,
                    out_vec=frozen_peer_vec,
                    in_done=in_done,
                    in_since=in_since,
                    in_cursor=in_cursor,
                    req_vec=req_vec_arg,
                )
                try:
                    status, payload = await relay_rpc.call_peer(
                        peer.node_id,
                        "POST",
                        "/api/mesh/sync/delta",
                        delta,
                        timeout_s=8.0,
                    )
                except Exception as exc:
                    last_err = f"relay_rpc: {exc}"
                    relay_failed = True
                    break
                if status in (401, 403):
                    await asyncio.to_thread(st.set_peer_status, peer.node_id, "revoked")
                    raise MeshCoordinatorError(f"peer {node_id!r} rejected credential over relay (HTTP {status})")
                if status != 200:
                    last_err = f"relay_rpc: HTTP {status}"
                    relay_failed = True
                    break
                out_done, out_cursor = next_out_done, next_out_cursor
                _record_pushed_applied(payload, pushed_applied_vec)
                if not in_done:
                    more, in_since, in_cursor, last_ae_root, snap_deferred_vec = await _apply_page_body(
                        payload,
                        in_since,
                        in_cursor,
                        active_route=None,
                        allow_merge_remote_vector=out_done,
                    )
                    if not more:
                        in_done = True
                        in_cursor = None
                        if snap_deferred_vec:
                            deferred_in_vec = snap_deferred_vec
                else:
                    final_merge = None
                    if out_done:
                        final_merge = dict(deferred_in_vec)
                        for ok, ov in pushed_applied_vec.items():
                            final_merge[ok] = max(final_merge.get(ok, 0), ov)
                    ack_ae_root = await _apply_push_ack(
                        payload,
                        active_route=None,
                        merge_vector=final_merge,
                    )
                    if ack_ae_root:
                        last_ae_root = ack_ae_root
                if out_done and in_done:
                    synced_relay = True
                    break
                await asyncio.sleep(0)
            if not relay_failed and not synced_relay:
                synced_relay = True
            if synced_relay:
                if last_ae_root:
                    await _reconcile_anti_entropy_relay(relay_rpc, last_ae_root)
                flushed = await self.flush_outbox(peer.node_id)
                return {
                    "ok": True,
                    "node_id": peer.node_id,
                    "applied": total_applied,
                    "flushed_outbox": flushed,
                    "transport": "relay_rpc",
                }

        await asyncio.to_thread(st.set_peer_status, peer.node_id, "offline")
        raise MeshCoordinatorError(f"peer {node_id!r} unreachable: {last_err}")

    async def sync_all_peers(self) -> dict[str, Any]:
        results: dict[str, Any] = {}
        peers = await asyncio.to_thread(self.store().list_peers)
        for peer in peers:
            try:
                results[peer.node_id] = await self.sync_with_peer(peer.node_id)
            except MeshCoordinatorError as exc:
                results[peer.node_id] = {"ok": False, "error": str(exc)}
        return results

    async def apply_local_peer_teardown(self, node_id: str) -> None:
        """Tear down local relay, PTY, tunnels, continuity, visual drivers, vault refs & hooks for *node_id*."""
        nid = str(node_id or "").strip()
        if not nid:
            return
        st = self.store()
        from openprogram.operations.mesh.capability_proxy import get_mesh_capability_broker
        from openprogram.operations.mesh.continuity import get_mesh_continuity_hub
        from openprogram.operations.mesh.llm_mesh_bridge import get_mesh_inference_bridge
        from openprogram.operations.mesh.port_tunnel import get_mesh_port_tunnel_manager
        from openprogram.operations.mesh.pty_bridge import get_mesh_pty_manager
        from openprogram.operations.mesh.relay_tunnel import get_mesh_relay_broker
        from openprogram.operations.mesh.visual_proxy import get_mesh_peer_visual_host

        get_mesh_relay_broker().disconnect_node(nid)
        await get_mesh_pty_manager().revoke_peer(nid)
        await asyncio.to_thread(get_mesh_capability_broker().revoke_peer, nid)
        await asyncio.to_thread(get_mesh_port_tunnel_manager().revoke_peer, nid, store=st)
        await asyncio.to_thread(get_mesh_continuity_hub().revoke_peer, nid)
        await asyncio.to_thread(get_mesh_peer_visual_host().revoke_peer, nid)
        await asyncio.to_thread(get_mesh_inference_bridge(st).deregister_node_best_effort, nid)
        relay_rpc = self.get_relay_rpc()
        if relay_rpc is not None:
            try:
                relay_rpc.crypto.remove_peer(nid)
            except Exception:
                _log.debug("relay_rpc crypto remove_peer failed for %s", nid, exc_info=True)
            p2p = relay_rpc.get_p2p_transport() if hasattr(relay_rpc, "get_p2p_transport") else None
            if p2p is not None and hasattr(p2p, "evict_peer"):
                try:
                    p2p.evict_peer(nid)
                except Exception:
                    _log.debug("p2p UDP evict_peer failed for %s", nid, exc_info=True)
            p2p_tcp = relay_rpc.get_p2p_tcp_transport() if hasattr(relay_rpc, "get_p2p_tcp_transport") else None
            if p2p_tcp is not None and hasattr(p2p_tcp, "evict_peer"):
                try:
                    p2p_tcp.evict_peer(nid)
                except Exception:
                    _log.debug("p2p TCP evict_peer failed for %s", nid, exc_info=True)

        with _MESH_REVOKE_LOCK:
            extra_hooks = list(_MESH_REVOKE_HOOKS.values())
        for hook in extra_hooks:
            try:
                res = hook(nid)
                if inspect.isawaitable(res):
                    await res
            except Exception:
                _log.debug("mesh revoke hook failed for %s", nid, exc_info=True)
        self.publish_local_event({"type": "mesh.peer_revoked", "node_id": nid})

    async def revoke_node(self, node_id: str, *, reason: str = "") -> dict[str, Any]:
        st = self.store()
        rev = await asyncio.to_thread(st.revoke_peer, node_id, reason=reason)
        await self.apply_local_peer_teardown(node_id)

        propagated: list[str] = []
        peers = await asyncio.to_thread(st.list_peers)
        relay_rpc = self.get_relay_rpc()
        for peer in peers:
            delivered = False
            if peer.status == "online" and peer.outbound_token:
                route = peer.active_route or (peer.routes[0] if peer.routes else None)
                if route:
                    safe = True
                    if self._transport_resolver is None:
                        try:
                            await asyncio.to_thread(_assert_safe_mesh_route_dns, route)
                        except MeshCoordinatorError:
                            safe = False
                    if safe:
                        try:
                            async with self._make_client(route, token=peer.outbound_token, timeout_s=4.0) as client:
                                r = await client.post("/api/mesh/revocations", json=rev)
                                if r.status_code == 200:
                                    delivered = True
                        except httpx.HTTPError:
                            _log.debug("HTTP revocation broadcast failed for %s", peer.node_id, exc_info=True)
            if not delivered and relay_rpc is not None:
                try:
                    status, _resp = await relay_rpc.call_peer(
                        peer.node_id,
                        "POST",
                        "/api/mesh/revocations",
                        rev,
                        timeout_s=4.0,
                    )
                    if status == 200:
                        delivered = True
                except Exception:
                    _log.debug("P2P/relay revocation broadcast failed for %s", peer.node_id, exc_info=True)
            if delivered:
                propagated.append(peer.node_id)
        return {"revocation": rev, "propagated_to": propagated}

    async def _post_to_peer_or_relay(
        self,
        peer: MeshPeer,
        path: str,
        body: dict[str, Any],
        *,
        visited: tuple[str, ...],
    ) -> dict[str, Any] | None:
        st = self.store()
        ident = await asyncio.to_thread(st.get_identity)
        new_path = ",".join((*visited, ident.node_id))
        routes = list(dict.fromkeys([r for r in [peer.active_route, *peer.routes] if r]))
        if peer.outbound_token:
            for route in routes:
                if self._transport_resolver is None:
                    try:
                        await asyncio.to_thread(_assert_safe_mesh_route_dns, route)
                    except MeshCoordinatorError:
                        continue
                try:
                    async with self._make_client(route, token=peer.outbound_token, timeout_s=8.0) as client:
                        resp = await client.post(
                            path,
                            json=body,
                            headers={MESH_PATH_HEADER: new_path},
                        )
                    if resp.status_code == 200:
                        await asyncio.to_thread(st.set_peer_status, peer.node_id, "online", active_route=route)
                        return resp.json()
                    if resp.status_code in (401, 403):
                        await asyncio.to_thread(st.set_peer_status, peer.node_id, "revoked")
                        return None
                except httpx.HTTPError:
                    continue
        # E2EE NAT relay RPC fallback before plaintext third-party hop
        relay_rpc = self.get_relay_rpc()
        if relay_rpc is not None:
            try:
                status, payload = await relay_rpc.call_peer(peer.node_id, "POST", path, body, timeout_s=8.0)
                if status == 200:
                    await asyncio.to_thread(st.set_peer_status, peer.node_id, "online")
                    return payload
                if status in (401, 403):
                    return None
            except Exception:
                _log.debug("E2EE relay RPC fallback failed for %s", peer.node_id, exc_info=True)
        # 1-hop relay fallback through another online peer
        peers = await asyncio.to_thread(st.list_peers)
        for relay in peers:
            if relay.node_id in visited or relay.node_id in {peer.node_id, ident.node_id}:
                continue
            if relay.status != "online" or not relay.outbound_token:
                continue
            r_route = relay.active_route or (relay.routes[0] if relay.routes else None)
            if not r_route:
                continue
            if self._transport_resolver is None:
                try:
                    await asyncio.to_thread(_assert_safe_mesh_route_dns, r_route)
                except MeshCoordinatorError:
                    continue
            try:
                async with self._make_client(r_route, token=relay.outbound_token, timeout_s=8.0) as client:
                    resp = await client.post(
                        path,
                        json={**body, "target_node_id": peer.node_id},
                        headers={MESH_PATH_HEADER: new_path},
                    )
                if resp.status_code == 200:
                    return resp.json()
            except httpx.HTTPError:
                continue
        await asyncio.to_thread(st.set_peer_status, peer.node_id, "offline")
        return None

    async def broadcast_continuity_push(
        self,
        payload: dict[str, Any],
        *,
        timeout_s: float = 1.5,
    ) -> dict[str, Any]:
        """Fan out a continuity update directly to active peers via P2P UDP or direct LAN routes."""
        with contextlib.suppress(RuntimeError):
            self._main_loop = asyncio.get_running_loop()
        st = self.store()
        ident = await asyncio.to_thread(st.get_identity)
        peers = await asyncio.to_thread(st.list_peers)
        targets = [p for p in peers if p.node_id != ident.node_id and p.status != "revoked"]
        if not targets:
            return {"sent": 0, "ok": 0}
        relay_rpc = self.get_relay_rpc()
        p2p = relay_rpc.get_p2p_transport() if relay_rpc is not None and hasattr(relay_rpc, "get_p2p_transport") else None
        p2p_tcp = (
            relay_rpc.get_p2p_tcp_transport()
            if relay_rpc is not None and hasattr(relay_rpc, "get_p2p_tcp_transport")
            else None
        )
        sem = asyncio.Semaphore(8)

        def _is_direct_p2p(pid: str) -> bool:
            if p2p is not None and p2p.can_reach_peer(pid) in {"p2p_udp", "peer_hop"}:
                return True
            if p2p_tcp is not None and p2p_tcp.can_reach_peer(pid) in {"p2p_tcp", "p2p_tcp_candidate"}:
                return True
            return False

        async def _push_one(peer_obj: Any) -> bool:
            async with sem:
                pid = str(peer_obj.node_id)
                if relay_rpc is not None and _is_direct_p2p(pid):
                    try:
                        status, _body = await relay_rpc.call_peer(
                            pid,
                            "POST",
                            "/api/mesh/continuity/push",
                            payload,
                            timeout_s=timeout_s,
                        )
                        if 200 <= status < 300:
                            return True
                    except Exception:
                        _log.debug("P2P continuity push fallback for %s", pid, exc_info=True)
                routes = [r for r in [peer_obj.active_route, *peer_obj.routes] if r]
                if peer_obj.outbound_token and routes:
                    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
                    res = await self.request_peer_http(
                        pid,
                        "POST",
                        "/api/mesh/continuity/push",
                        headers={"content-type": "application/json"},
                        content=raw,
                        timeout_s=timeout_s,
                    )
                    if res is not None and 200 <= res[0] < 300:
                        return True
                return False

        results = await asyncio.gather(*(_push_one(p) for p in targets), return_exceptions=True)
        ok_cnt = sum(1 for r in results if r is True)
        return {"sent": len(targets), "ok": ok_cnt}

    def submit_continuity_push(
        self,
        payload: dict[str, Any],
        *,
        timeout_s: float = 1.5,
    ) -> dict[str, Any]:
        """Thread-safe wrapper to dispatch ``broadcast_continuity_push`` from sync or async contexts."""
        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None
        if running_loop is not None:
            self._main_loop = running_loop
            task = running_loop.create_task(self.broadcast_continuity_push(payload, timeout_s=timeout_s))
            with self._lock:
                if len(self._export_tasks) < 256:
                    self._export_tasks.add(task)
            task.add_done_callback(self._discard_bg_task)
            return {"queued": True, "sent": 0, "ok": 0}
        with self._lock:
            target_loop = self._main_loop
        if target_loop is not None and target_loop.is_running() and not target_loop.is_closed():
            try:
                fut = asyncio.run_coroutine_threadsafe(
                    self.broadcast_continuity_push(payload, timeout_s=timeout_s),
                    target_loop,
                )
                return dict(fut.result(timeout=max(0.5, float(timeout_s) + 0.75)))
            except Exception:
                _log.debug("threadsafe continuity push failed", exc_info=True)
                return {"sent": 0, "ok": 0}
        try:
            st = self.store()
            ident = st.get_identity()
            peers = [p for p in st.list_peers() if p.node_id != ident.node_id and p.status != "revoked"]
            if not peers:
                return {"sent": 0, "ok": 0}
            return dict(asyncio.run(self.broadcast_continuity_push(payload, timeout_s=timeout_s)))
        except Exception:
            _log.debug("sync continuity push failed", exc_info=True)
            return {"sent": 0, "ok": 0}

    def _discard_bg_task(self, task: asyncio.Task[Any]) -> None:
        with self._lock:
            self._export_tasks.discard(task)
        if not task.cancelled():
            with contextlib.suppress(Exception):
                task.exception()

    def schedule_session_export(
        self,
        session_id: str,
        *,
        delay_s: float = 0.2,
        push_continuity: bool = True,
    ) -> bool:
        """Debounce background ``export_session_to_mesh`` + continuity push after a local turn."""
        sid = str(session_id or "").strip()
        if not sid or self.get_session_store() is None:
            return False
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return False
        self._main_loop = loop
        eff_delay = max(0.0, min(10.0, float(delay_s)))

        async def _run_export(target_sid: str, do_push: bool) -> None:
            from openprogram.operations.mesh.session_sync import export_session_to_mesh

            try:
                ss = self.get_session_store()
                if ss is None:
                    return
                res = await asyncio.to_thread(
                    export_session_to_mesh,
                    target_sid,
                    mesh_store=self.store(),
                    session_store=ss,
                )
                if do_push and int((res or {}).get("exported") or 0) > 0:
                    ident = await asyncio.to_thread(self.store().get_identity)
                    await self.broadcast_continuity_push(
                        {
                            "type": "mesh.continuity.turn_exported",
                            "session_id": target_sid,
                            "owner_node_id": ident.node_id,
                            "exported": int(res["exported"]),
                        },
                        timeout_s=1.5,
                    )
            except Exception:
                _log.debug("background session export failed for %s", target_sid, exc_info=True)
            finally:
                with self._lock:
                    self._export_in_flight.discard(target_sid)

        def _launch(target_sid: str = sid, do_push: bool = push_continuity) -> None:
            with self._lock:
                self._export_debounce_handles.pop(target_sid, None)
                if len(self._export_tasks) >= 256:
                    return
                if target_sid in self._export_in_flight:
                    if not loop.is_closed():
                        self._export_debounce_handles[target_sid] = loop.call_later(
                            max(0.2, eff_delay),
                            lambda s=target_sid, p=do_push: _launch(s, p),
                        )
                    return
                self._export_in_flight.add(target_sid)
            if loop.is_closed():
                with self._lock:
                    self._export_in_flight.discard(target_sid)
                return
            task = loop.create_task(_run_export(target_sid, do_push))
            with self._lock:
                self._export_tasks.add(task)
            task.add_done_callback(self._discard_bg_task)

        with self._lock:
            prev = self._export_debounce_handles.pop(sid, None)
            if prev is not None:
                prev.cancel()
            if len(self._export_debounce_handles) >= 256:
                oldest = next(iter(self._export_debounce_handles))
                old_h = self._export_debounce_handles.pop(oldest, None)
                if old_h is not None:
                    old_h.cancel()
            self._export_debounce_handles[sid] = loop.call_later(eff_delay, _launch)
        return True

    async def sync_project_git_bundle(
        self,
        *,
        peer_node_id: str,
        remote_project_id: str,
        local_project_id: str,
        base_ref: str = "",
        max_commits: int = 32,
        target_branch: str = "",
        timeout_s: float = 25.0,
    ) -> dict[str, Any]:
        """Pull recent git commits from a paired peer via serverless P2P git-bundle exchange."""
        from urllib.parse import quote as _quote
        from openprogram.operations.mesh.remote_ops import import_local_git_bundle

        pid = str(peer_node_id or "").strip()
        r_proj = str(remote_project_id or "").strip()
        l_proj = str(local_project_id or "").strip()
        if not pid or not r_proj or not l_proj:
            raise MeshCoordinatorError("peer_node_id, remote_project_id, and local_project_id are required")
        st = self.store()
        if await asyncio.to_thread(st.is_revoked, pid):
            raise PermissionError(f"peer {pid!r} is revoked")
        peer = await asyncio.to_thread(st.get_peer, pid)
        if peer is None or peer.status == "revoked":
            raise PermissionError(f"unknown or revoked peer {pid!r}")

        req_body: dict[str, Any] = {
            "base_ref": str(base_ref or ""),
            "max_commits": max(1, min(64, int(max_commits or 32))),
        }
        ep = f"/api/mesh/projects/{_quote(r_proj, safe=':')}/git-bundle/export"
        exp_data: dict[str, Any] | None = None
        relay_rpc = self.get_relay_rpc()
        if relay_rpc is not None:
            try:
                status, data = await relay_rpc.call_peer(pid, "POST", ep, req_body, timeout_s=timeout_s)
                if 200 <= status < 300 and isinstance(data, dict) and data.get("bundle_b64"):
                    exp_data = data
                elif status >= 400:
                    raise RuntimeError(str((data or {}).get("error") or f"git-bundle export status {status}"))
            except (ConnectionError, TimeoutError):
                exp_data = None
        if exp_data is None and peer.outbound_token:
            raw = json.dumps(req_body, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
            http_res = await self.request_peer_http(
                pid,
                "POST",
                ep,
                headers={"content-type": "application/json"},
                content=raw,
                timeout_s=timeout_s,
            )
            if http_res is not None:
                h_status, _h_hdrs, h_body = http_res
                if 200 <= h_status < 300:
                    exp_data = json.loads(h_body.decode("utf-8"))
                else:
                    raise RuntimeError(f"git-bundle export HTTP {h_status}")
        if not isinstance(exp_data, dict) or not exp_data.get("bundle_b64"):
            raise MeshCoordinatorError(f"failed to export git bundle from peer {pid!r}")

        br = str(target_branch or exp_data.get("branch") or "head").strip() or "head"
        imp_res = await asyncio.to_thread(
            import_local_git_bundle,
            st,
            project_id=l_proj,
            bundle_b64=str(exp_data["bundle_b64"]),
            target_branch=br,
            origin_node_id=pid,
        )
        return {
            **imp_res,
            "source_node_id": pid,
            "remote_project_id": r_proj,
            "remote_head_sha": exp_data.get("head_sha"),
        }

    async def request_peer_http(
        self,
        peer_node_id: str,
        method: str,
        path: str,
        *,
        query_items: list[tuple[str, str]] | tuple[tuple[str, str], ...] = (),
        headers: dict[str, str] | None = None,
        content: bytes = b"",
        timeout_s: float = 30.0,
        visited: tuple[str, ...] = (),
    ) -> tuple[int, dict[str, str], bytes] | None:
        """Forward a raw HTTP request to *peer_node_id* using mesh trust, SSRF checks & relay fallback."""
        from urllib.parse import urlencode

        st = self.store()
        if await asyncio.to_thread(st.is_revoked, peer_node_id):
            return None
        peer = await asyncio.to_thread(st.get_peer, peer_node_id)
        if peer is None or peer.status == "revoked":
            return None
        ident = await asyncio.to_thread(st.get_identity)
        if ident.node_id in visited or len(visited) >= _MAX_HOPS:
            raise MeshCoordinatorError("forwarding loop detected in X-OpenProgram-Mesh-Path")

        qs = urlencode(list(query_items), doseq=True)
        full_path = f"{path}?{qs}" if qs else path
        fwd_headers = dict(headers or {})
        fwd_headers[MESH_PATH_HEADER] = ",".join((*visited, ident.node_id))
        fwd_headers["x-openprogram-remote-hop"] = "1"
        routes = list(dict.fromkeys([r for r in [peer.active_route, *peer.routes] if r]))
        if peer.outbound_token:
            for route in routes:
                if self._transport_resolver is None:
                    try:
                        await asyncio.to_thread(_assert_safe_mesh_route_dns, route)
                    except MeshCoordinatorError:
                        continue
                try:
                    async with self._make_client(route, token=peer.outbound_token, timeout_s=timeout_s) as client:
                        resp = await client.request(
                            method.upper(),
                            full_path,
                            headers=fwd_headers,
                            content=content,
                        )
                    await asyncio.to_thread(st.set_peer_status, peer.node_id, "online", active_route=route)
                    return resp.status_code, dict(resp.headers), resp.content
                except httpx.HTTPError:
                    continue

        relay_rpc = self.get_relay_rpc()
        if relay_rpc is not None and path.startswith("/api/mesh/"):
            import json as _json

            parsed_body: dict[str, Any] | None = None
            if content:
                try:
                    raw_obj = _json.loads(content.decode("utf-8"))
                    if isinstance(raw_obj, dict):
                        parsed_body = raw_obj
                except (UnicodeDecodeError, ValueError):
                    parsed_body = None
            try:
                r_status, r_payload = await relay_rpc.call_peer(
                    peer.node_id,
                    method.upper(),
                    full_path,
                    parsed_body,
                    timeout_s=timeout_s,
                )
                return (
                    int(r_status),
                    {"content-type": "application/json"},
                    _json.dumps(r_payload or {}).encode("utf-8"),
                )
            except Exception:
                _log.debug("E2EE relay HTTP proxy fallback failed for %s", peer.node_id, exc_info=True)
        return None

    async def dispatch_message(
        self,
        *,
        session_id: str,
        content: str,
        client_msg_id: str | None = None,
        mesh_project_id: str | None = None,
        target_node_id: str | None = None,
        queue_if_offline: bool = True,
        visited_path: tuple[str, ...] = (),
        origin_node_id: str | None = None,
        force_takeover: bool = False,
    ) -> dict[str, Any]:
        """Send a chat message identically from ANY connected computer (or phone)."""
        st = self.store()
        ident = await asyncio.to_thread(st.get_identity)
        if ident.node_id in visited_path or len(visited_path) >= _MAX_HOPS:
            raise MeshCoordinatorError("forwarding loop detected in X-OpenProgram-Mesh-Path")

        sid = str(session_id or "").strip()
        text = str(content or "")
        if not sid or not text.strip():
            raise MeshCoordinatorError("session_id and non-empty content are required")
        cid = str(client_msg_id or "").strip() or f"mmsg_{secrets.token_urlsafe(12)}"
        orig_nid = str(origin_node_id or ident.node_id)

        # Idempotent replay short-circuit if already executed anywhere
        existing = await asyncio.to_thread(st.get_message, cid)
        if existing is not None:
            return {"status": existing["status"], "deduplicated": True, "message": existing}

        if not force_takeover:
            def _check_lease() -> None:
                from openprogram.operations.mesh.continuity import MeshContinuityHub

                lease = MeshContinuityHub(store=st).get_lease(sid)
                if lease is None:
                    return
                holder = str(lease.holder_node_id or "").strip()
                if not holder or holder == orig_nid:
                    return
                if holder == ident.node_id:
                    raise PermissionError(f"session_lease_held_by_peer:{holder}")
                holder_peer = st.get_peer(holder)
                if holder_peer is not None and not st.is_revoked(holder) and holder_peer.status == "online":
                    raise PermissionError(f"session_lease_held_by_peer:{holder}")

            await asyncio.to_thread(_check_lease)

        owner_nid = str(target_node_id or "").strip() or (await asyncio.to_thread(st.resolve_session_owner, sid))
        if not owner_nid and mesh_project_id and ":" in mesh_project_id:
            owner_nid = mesh_project_id.split(":", 1)[0]
        if not owner_nid:
            owner_nid = ident.node_id

        if owner_nid == ident.node_id:
            from openprogram.operations.mesh.session_sync import _scrub_mesh_text

            clean_content, _ = _scrub_mesh_text(text)
            handler = self._get_local_handler()
            reply = handler(sid, text, mesh_project_id)
            if inspect.isawaitable(reply):
                reply = await reply
            clean_reply, _ = _scrub_mesh_text(str(reply))
            rec, created = await asyncio.to_thread(
                st.record_message,
                cid,
                session_id=sid,
                owner_node_id=ident.node_id,
                origin_node_id=orig_nid,
                role="user",
                content=clean_content,
                status="delivered",
                reply_text=clean_reply,
                mesh_project_id=mesh_project_id,
            )
            ss = self.get_session_store()
            if ss is not None:
                from openprogram.operations.mesh.session_sync import hydrate_mesh_session_into_store

                await asyncio.to_thread(
                    hydrate_mesh_session_into_store,
                    sid,
                    mesh_store=st,
                    session_store=ss,
                )
            if created:
                await self.broadcast_event_to_peers(
                    {
                        "type": "mesh.message_delivered",
                        "session_id": sid,
                        "owner_node_id": ident.node_id,
                        "message": rec,
                    },
                    required_permission="send_messages",
                )
            return {"status": "delivered", "deduplicated": not created, "message": rec}

        peer = await asyncio.to_thread(st.get_peer, owner_nid)
        if peer is None:
            raise MeshCoordinatorError(f"unknown owner node {owner_nid!r} for session {sid!r}")

        fwd_body = {
            "session_id": sid,
            "content": text,
            "client_msg_id": cid,
            "mesh_project_id": mesh_project_id,
            "target_node_id": owner_nid,
            "origin_node_id": orig_nid,
            "queue_if_offline": False,
        }
        remote_res = await self._post_to_peer_or_relay(
            peer,
            "/api/mesh/messages",
            fwd_body,
            visited=visited_path,
        )
        if remote_res is not None and isinstance(remote_res.get("message"), dict):
            msg_doc = remote_res["message"]
            raw_lts = msg_doc.get("lamport_ts")
            lts = int(raw_lts) if isinstance(raw_lts, int) and not isinstance(raw_lts, bool) else 0
            await asyncio.to_thread(
                st.record_message,
                str(msg_doc["client_msg_id"]),
                session_id=str(msg_doc["session_id"]),
                owner_node_id=owner_nid,
                origin_node_id=str(msg_doc.get("origin_node_id") or orig_nid),
                role="user",
                content=text,
                status="delivered",
                reply_text=msg_doc.get("reply_text"),
                lamport_ts=lts,
                mesh_project_id=mesh_project_id,
            )
            ss = self.get_session_store()
            if ss is not None:
                from openprogram.operations.mesh.session_sync import hydrate_mesh_session_into_store

                await asyncio.to_thread(
                    hydrate_mesh_session_into_store,
                    str(msg_doc["session_id"]),
                    mesh_store=st,
                    session_store=ss,
                )
            return remote_res

        if queue_if_offline:
            obx = await asyncio.to_thread(st.enqueue_outbox, owner_nid, sid, cid, fwd_body)
            self.publish_local_event({
                "type": "mesh.message_queued",
                "session_id": sid,
                "target_node_id": owner_nid,
                "client_msg_id": cid,
            })
            return {"status": "queued", "outbox": obx, "client_msg_id": cid}
        raise MeshCoordinatorError(f"target node {owner_nid!r} is unreachable")

    async def flush_outbox(self, target_node_id: str | None = None, *, force_due: bool = False) -> int:
        from urllib.parse import quote as _url_quote

        async with self._get_outbox_flush_lock():
            st = self.store()
            queued = await asyncio.to_thread(
                st.list_outbox,
                target_node_id=target_node_id,
                status="queued",
                due_only=not force_due,
            )
            delivered = 0
            ident = await asyncio.to_thread(st.get_identity)
            for item in queued:
                peer = await asyncio.to_thread(st.get_peer, item["target_node_id"])
                if peer is None or peer.status == "revoked" or await asyncio.to_thread(st.is_revoked, item["target_node_id"]):
                    await asyncio.to_thread(st.mark_outbox, item["outbox_id"], "failed", last_error="peer revoked or removed")
                    continue
                op_kind = str(item.get("op_kind") or "message")
                payload = item.get("payload") if isinstance(item.get("payload"), dict) else {}
                if op_kind == "message":
                    path = "/api/mesh/messages"
                elif op_kind == "approval_resolve":
                    path = "/api/mesh/approvals/resolve"
                elif op_kind == "crdt_push":
                    path = "/api/mesh/continuity/push"
                elif op_kind == "git_bundle":
                    pid = str(payload.get("project_id") or "").strip()
                    if not pid:
                        await asyncio.to_thread(st.mark_outbox, item["outbox_id"], "failed", last_error="missing git_bundle project_id")
                        continue
                    path = f"/api/mesh/projects/{_url_quote(pid, safe='')}/git-bundle/import"
                elif op_kind == "exec":
                    target_nid = str(item.get("target_node_id") or "").strip()
                    if not target_nid:
                        await asyncio.to_thread(st.mark_outbox, item["outbox_id"], "failed", last_error="missing exec target_node_id")
                        continue
                    path = f"/api/mesh/nodes/{_url_quote(target_nid, safe='')}/exec"
                elif op_kind == "workspace_delta":
                    pair_id = str(payload.get("pair_id") or "").strip()
                    if not pair_id:
                        await asyncio.to_thread(st.mark_outbox, item["outbox_id"], "failed", last_error="missing workspace_delta pair_id")
                        continue
                    from openprogram.operations.mesh.workspace_sync import reconcile_sync_pair_remote

                    try:
                        await reconcile_sync_pair_remote(self, pair_id, queue_if_offline=False)
                        await asyncio.to_thread(st.mark_outbox, item["outbox_id"], "delivered")
                        delivered += 1
                    except Exception as exc:
                        fresh_peer = await asyncio.to_thread(st.get_peer, item["target_node_id"])
                        if fresh_peer is None or fresh_peer.status == "revoked":
                            await asyncio.to_thread(st.mark_outbox, item["outbox_id"], "failed", last_error="peer revoked or removed")
                        else:
                            await asyncio.to_thread(st.mark_outbox, item["outbox_id"], "queued", last_error=f"{type(exc).__name__}: {exc}")
                    continue
                else:
                    await asyncio.to_thread(st.mark_outbox, item["outbox_id"], "failed", last_error=f"unsupported op_kind: {op_kind}")
                    continue
                res = await self._post_to_peer_or_relay(
                    peer,
                    path,
                    payload,
                    visited=(),
                )
                if op_kind == "message":
                    ok = res is not None and isinstance(res.get("message"), dict)
                else:
                    ok = res is not None and not res.get("error")
                if ok and res is not None:
                    await asyncio.to_thread(st.mark_outbox, item["outbox_id"], "delivered")
                    if op_kind == "message":
                        msg_doc = res["message"]
                        raw_lts = msg_doc.get("lamport_ts")
                        lts = int(raw_lts) if isinstance(raw_lts, int) and not isinstance(raw_lts, bool) else 0
                        await asyncio.to_thread(
                            st.record_message,
                            str(msg_doc["client_msg_id"]),
                            session_id=str(msg_doc["session_id"]),
                            owner_node_id=peer.node_id,
                            origin_node_id=str(msg_doc.get("origin_node_id") or ident.node_id),
                            role="user",
                            content=str(payload.get("content") or ""),
                            status="delivered",
                            reply_text=msg_doc.get("reply_text"),
                            lamport_ts=lts,
                        )
                    delivered += 1
                elif res is None:
                    fresh_peer = await asyncio.to_thread(st.get_peer, item["target_node_id"])
                    revoked_now = (
                        fresh_peer is None
                        or fresh_peer.status == "revoked"
                        or await asyncio.to_thread(st.is_revoked, item["target_node_id"])
                    )
                    if revoked_now:
                        await asyncio.to_thread(st.mark_outbox, item["outbox_id"], "failed", last_error="peer revoked or unauthorized")
                    else:
                        await asyncio.to_thread(
                            st.mark_outbox,
                            item["outbox_id"],
                            "queued",
                            last_error="peer unreachable",
                            defer_offline=True,
                        )
                else:
                    await asyncio.to_thread(
                        st.mark_outbox,
                        item["outbox_id"],
                        "queued",
                        last_error=str((res or {}).get("error") or "remote delivery rejected")[:240],
                        defer_offline=False,
                    )
            await asyncio.to_thread(st.prune_outbox)
            return delivered

    async def set_shared_state(
        self,
        namespace: str,
        key: str,
        value: Any,
        *,
        deleted: bool = False,
        origin_node_id: str | None = None,
    ) -> dict[str, Any]:
        st = self.store()
        entry, applied = await asyncio.to_thread(
            st.put_crdt,
            namespace,
            key,
            value,
            deleted=deleted,
            origin_node_id=origin_node_id,
        )
        if applied:
            await self.broadcast_event_to_peers({
                "type": "mesh.crdt_updated",
                "entry": entry.to_dict(),
            })
        return entry.to_dict()

    def permitted_search_kinds(
        self,
        *,
        requested_kinds: list[str] | None = None,
        allowed_permissions: set[str] | frozenset[str] | tuple[str, ...] | None = None,
    ) -> list[str]:
        default_kinds = ("projects", "sessions", "messages", "memory")
        all_kinds = (*default_kinds, "code")
        kind_perm = {
            "projects": "read_projects",
            "sessions": "read_projects",
            "memory": "sync_memory",
            "messages": "send_messages",
            "code": "read_files",
        }
        perms = set(allowed_permissions) if allowed_permissions is not None else None
        if requested_kinds is not None:
            norm = [k for k in all_kinds if k in {str(x).strip().lower() for x in requested_kinds}]
            if not norm:
                raise ValueError("no valid search kinds requested")
            if perms is not None:
                disallowed = [k for k in norm if kind_perm[k] not in perms]
                if disallowed:
                    raise PermissionError(
                        f"insufficient peer permissions for search kinds: {', '.join(disallowed)}"
                    )
            return norm
        if perms is not None:
            allowed = [k for k in default_kinds if kind_perm[k] in perms]
            if not allowed:
                raise PermissionError("insufficient peer permissions for search")
            return allowed
        return list(default_kinds)

    def unified_search(
        self,
        query: str,
        *,
        limit: int = 20,
        kinds: list[str] | None = None,
        for_peer: bool = False,
        allowed_permissions: set[str] | frozenset[str] | tuple[str, ...] | None = None,
    ) -> dict[str, Any]:
        q_raw = str(query or "").strip()
        q = q_raw.lower()
        all_kinds = ("projects", "sessions", "messages", "memory")
        allowed_kinds = tuple(
            self.permitted_search_kinds(
                requested_kinds=kinds,
                allowed_permissions=allowed_permissions,
            )
        )
        if not q or not allowed_kinds:
            return {k: [] for k in allowed_kinds} if kinds is not None or allowed_permissions is not None else {k: [] for k in all_kinds}

        st = self.store()
        eff_limit = max(1, min(100, int(limit)))

        from openprogram.state.safeguards.dlp import get_dlp_engine
        from openprogram.state.secrets.removal import PIIRedactor, remove_secrets

        pii = PIIRedactor()

        def _scrub(text: Any) -> tuple[str, bool]:
            raw = str(text or "")
            if not raw:
                return "", False
            clean = pii.redact_text(remove_secrets(raw))
            try:
                dec = get_dlp_engine().inspect_text(clean, workspace_id="default")
                if dec.blocked:
                    return "[REDACTED_BY_DLP]", True
                clean = dec.sanitized_text
            except Exception:
                _log.debug("mesh search DLP inspect skipped", exc_info=True)
            return clean, clean != raw

        def _contains_unscrubbed_query(scrubbed_fields: list[str]) -> bool:
            if not for_peer:
                return True
            joined = " ".join(s.lower() for s in scrubbed_fields if s)
            if q in joined:
                return True
            tokens = [tok for tok in q.split() if len(tok) >= 2]
            return bool(tokens) and all(tok in joined for tok in tokens)

        out: dict[str, Any] = {}
        if "projects" in allowed_kinds:
            projects = []
            for p in st.list_unified_projects():
                p_name, blk1 = _scrub(p.get("name"))
                p_wdir, blk2 = _scrub(p.get("workdir"))
                if for_peer and (blk1 or blk2):
                    if not (q in p_name.lower() or q in p_wdir.lower()):
                        continue
                elif not (q in p["name"].lower() or q in str(p.get("workdir") or "").lower()):
                    continue
                p_copy = dict(p)
                p_copy["name"] = p_name
                if p_copy.get("workdir"):
                    p_copy["workdir"] = p_wdir
                projects.append(p_copy)
                if len(projects) >= eff_limit:
                    break
            out["projects"] = projects

        if "sessions" in allowed_kinds:
            sessions = []
            for s in st.list_unified_sessions():
                s_title, b1 = _scrub(s.get("title"))
                s_prev, b2 = _scrub(s.get("last_message_preview"))
                s_id, b3 = _scrub(s.get("session_id"))
                if for_peer:
                    if not (q in s_title.lower() or q in s_prev.lower() or (not b3 and q in s_id.lower())):
                        continue
                elif not (q in s["title"].lower() or q in s["last_message_preview"].lower() or q in s["session_id"].lower()):
                    continue
                s_copy = dict(s)
                s_copy["title"] = s_title
                s_copy["last_message_preview"] = s_prev
                if b3:
                    s_copy["session_id"] = s_id
                sessions.append(s_copy)
                if len(sessions) >= eff_limit:
                    break
            out["sessions"] = sessions

        if "messages" in allowed_kinds:
            messages = []
            for m in st.search_messages_fts(q_raw, limit=eff_limit * 2 if for_peer else eff_limit):
                snip, b1 = _scrub(m.get("snippet"))
                sid_s, b2 = _scrub(m.get("session_id"))
                if for_peer and not _contains_unscrubbed_query([snip]):
                    continue
                m_copy = dict(m)
                m_copy["snippet"] = snip
                if b2:
                    m_copy["session_id"] = sid_s
                messages.append(m_copy)
                if len(messages) >= eff_limit:
                    break
            out["messages"] = messages

        if "memory" in allowed_kinds:
            memory = []
            for e in st.list_crdt():
                k_s, bk = _scrub(e.key)
                ns_s, bns = _scrub(e.namespace)
                raw_val = e.value
                raw_str = raw_val if isinstance(raw_val, str) else json.dumps(raw_val, ensure_ascii=False)
                val_s, bv = _scrub(raw_str)
                if for_peer:
                    if not (q in k_s.lower() or q in ns_s.lower() or q in val_s.lower()):
                        continue
                elif not (q in e.key.lower() or q in e.namespace.lower() or q in raw_str.lower()):
                    continue
                d = e.to_dict()
                d["key"] = k_s
                d["namespace"] = ns_s
                if isinstance(d.get("value"), str):
                    d["value"] = val_s
                elif d.get("value") is not None:
                    try:
                        d["value"] = json.loads(val_s) if not bv else val_s
                    except Exception:
                        d["value"] = val_s
                memory.append(d)
                if len(memory) >= eff_limit:
                    break
            out["memory"] = memory

        if "code" in allowed_kinds:
            from openprogram.state.code_index import get_pooled_repo_index

            code_hits: list[dict[str, Any]] = []
            ident = st.get_identity()
            for proj in st.list_unified_projects():
                if proj.get("owner_node_id") not in (None, "", ident.node_id):
                    continue
                wdir = str(proj.get("workdir") or "").strip()
                if not wdir or not os.path.isdir(wdir):
                    continue
                try:
                    idx = get_pooled_repo_index(wdir)
                    hits = idx.semantic_search(q_raw, limit=min(10, eff_limit))
                except Exception:
                    continue
                for h in hits:
                    item = dict(h)
                    if for_peer:
                        sig, blk = _scrub(item.get("signature"))
                        if blk:
                            continue
                        item["signature"] = sig
                        item.pop("snippet", None)
                        item.pop("docstring", None)
                    item["project_id"] = proj.get("project_id") or ""
                    item["project_name"] = proj.get("name") or ""
                    code_hits.append(item)
                    if len(code_hits) >= eff_limit:
                        break
                if len(code_hits) >= eff_limit:
                    break
            code_hits.sort(key=lambda x: float(x.get("score") or 0.0), reverse=True)
            out["code"] = code_hits[:eff_limit]

        return out

    async def federated_search(
        self,
        query: str,
        *,
        kinds: list[str] | None = None,
        limit: int = 20,
        include_peers: bool = True,
        timeout_s: float = 3.0,
        for_peer: bool = False,
        allowed_permissions: set[str] | frozenset[str] | tuple[str, ...] | None = None,
    ) -> dict[str, Any]:
        q_raw = str(query or "").strip()
        allowed_kinds = self.permitted_search_kinds(
            requested_kinds=kinds,
            allowed_permissions=allowed_permissions,
        )
        eff_limit = max(1, min(100, int(limit)))
        raw_t = float(timeout_s) if isinstance(timeout_s, (int, float)) and not isinstance(timeout_s, bool) and timeout_s == timeout_s else 3.0
        eff_timeout = max(0.5, min(10.0, raw_t))

        st = self.store()
        ident = await asyncio.to_thread(st.get_identity)
        if not q_raw:
            empty_res = {k: [] for k in allowed_kinds}
            return {
                "query": "",
                "node_id": ident.node_id,
                "results": empty_res,
                "counts": {k: 0 for k in allowed_kinds},
                "peers_queried": [],
                "peer_errors": {},
            }

        local_res = await asyncio.to_thread(
            self.unified_search,
            q_raw,
            limit=eff_limit,
            kinds=allowed_kinds,
            for_peer=for_peer,
            allowed_permissions=allowed_permissions,
        )
        merged: dict[str, list[dict[str, Any]]] = {k: [] for k in allowed_kinds}
        seen_keys: dict[str, set[tuple[Any, ...]]] = {k: set() for k in allowed_kinds}

        def _ingest(bucket: str, items: Any, source_node_id: str) -> None:
            if not isinstance(items, list):
                return
            for raw_item in items:
                if not isinstance(raw_item, dict):
                    continue
                item = dict(raw_item)
                item.setdefault("node_id", source_node_id)
                if bucket == "projects":
                    dedup = (str(item.get("owner_node_id") or item.get("node_id") or ""), str(item.get("project_id") or ""))
                elif bucket == "sessions":
                    dedup = (str(item.get("owner_node_id") or item.get("node_id") or ""), str(item.get("session_id") or ""))
                elif bucket == "messages":
                    dedup = (str(item.get("client_msg_id") or ""),)
                elif bucket == "code":
                    dedup = (str(item.get("node_id") or source_node_id), str(item.get("project_id") or ""), str(item.get("relpath") or ""), int(item.get("line") or 0))
                else:
                    dedup = (str(item.get("namespace") or ""), str(item.get("key") or ""))
                if dedup in seen_keys[bucket]:
                    continue
                seen_keys[bucket].add(dedup)
                merged[bucket].append(item)

        for bucket in allowed_kinds:
            _ingest(bucket, local_res.get(bucket), ident.node_id)

        peers_queried: list[str] = []
        peer_errors: dict[str, str] = {}
        if include_peers:
            peers = await asyncio.to_thread(st.list_peers)
            targets = [p for p in peers if p.node_id != ident.node_id and p.status != "revoked"]

            async def _query_peer(peer_obj: MeshPeer) -> tuple[str, dict[str, Any] | None, str | None]:
                try:
                    resp = await asyncio.wait_for(
                        self._post_to_peer_or_relay(
                            peer_obj,
                            "/api/mesh/search/federated",
                            {
                                "query": q_raw,
                                "kinds": allowed_kinds,
                                "limit": eff_limit,
                                "include_peers": False,
                            },
                            visited=(),
                        ),
                        timeout=eff_timeout,
                    )
                    if resp is None:
                        return peer_obj.node_id, None, "unreachable"
                    return peer_obj.node_id, resp, None
                except asyncio.TimeoutError:
                    return peer_obj.node_id, None, "timeout"
                except Exception as exc:
                    return peer_obj.node_id, None, f"{type(exc).__name__}: {exc}"

            if targets:
                peer_outcomes = await asyncio.gather(*(_query_peer(p) for p in targets))
                for nid, resp, err_str in peer_outcomes:
                    peers_queried.append(nid)
                    if err_str is not None or not isinstance(resp, dict):
                        peer_errors[nid] = err_str or "invalid_response"
                        continue
                    remote_results = resp.get("results") if isinstance(resp.get("results"), dict) else resp
                    for bucket in allowed_kinds:
                        _ingest(bucket, remote_results.get(bucket), nid)

        for bucket in allowed_kinds:
            if bucket == "messages":
                merged[bucket].sort(
                    key=lambda x: (float(x.get("score") or 0.0), float(x.get("created_at") or 0.0)),
                    reverse=True,
                )
            elif bucket == "memory":
                merged[bucket].sort(key=lambda x: int(x.get("lamport_ts") or 0), reverse=True)
            elif bucket == "code":
                merged[bucket].sort(key=lambda x: float(x.get("score") or 0.0), reverse=True)
            merged[bucket] = merged[bucket][:eff_limit]

        return {
            "query": q_raw,
            "node_id": ident.node_id,
            "results": merged,
            "counts": {k: len(v) for k, v in merged.items()},
            "peers_queried": peers_queried,
            "peer_errors": peer_errors,
        }


_DEFAULT_COORD: MeshCoordinator | None = None
_COORD_LOCK = threading.Lock()


def get_mesh_coordinator() -> MeshCoordinator:
    global _DEFAULT_COORD
    with _COORD_LOCK:
        if _DEFAULT_COORD is None:
            _DEFAULT_COORD = MeshCoordinator()
        return _DEFAULT_COORD


def reset_mesh_coordinator() -> None:
    global _DEFAULT_COORD
    with _COORD_LOCK:
        _DEFAULT_COORD = None


def set_local_message_handler(handler: LocalMessageHandler | None) -> None:
    get_mesh_coordinator().set_local_handler(handler)


__all__ = [
    "LocalMessageHandler",
    "MESH_PATH_HEADER",
    "MeshCoordinator",
    "MeshCoordinatorError",
    "TransportResolver",
    "build_mesh_pairing_link",
    "get_mesh_coordinator",
    "parse_mesh_pairing_input",
    "reset_mesh_coordinator",
    "set_local_message_handler",
]
