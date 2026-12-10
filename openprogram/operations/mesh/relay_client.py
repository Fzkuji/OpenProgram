"""Outbound WebSocket client connecting NAT-isolated nodes to remote blind E2EE relay servers."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import threading
import time
from typing import TYPE_CHECKING, Any, Callable
from urllib.parse import quote, urlsplit

from openprogram.operations.mesh.coordinator import (
    MeshCoordinatorError,
    _assert_safe_mesh_route_dns,
    validate_mesh_route,
)

if TYPE_CHECKING:
    from openprogram.operations.mesh.relay_rpc import MeshRelayRpcChannel

_log = logging.getLogger(__name__)

_MAX_INBOUND_CONCURRENCY = 16
_RECV_PING_IDLE_S = 18.0
_PONG_GRACE_S = 10.0


def _to_ws_tunnel_url(relay_url: str, *, node_id: str, pubkey_b64: str) -> tuple[str, str]:
    """Validate *relay_url* and return ``(ws_tunnel_url, http_origin)``."""
    raw = str(relay_url or "").strip()
    if not raw:
        raise ValueError("relay_url is required")
    parts = urlsplit(raw)
    if parts.scheme.lower() in {"ws", "wss"}:
        http_scheme = "https" if parts.scheme.lower() == "wss" else "http"
        http_candidate = f"{http_scheme}://{parts.netloc}"
    else:
        http_candidate = raw
    clean_origin = validate_mesh_route(http_candidate)
    op = urlsplit(clean_origin)
    ws_scheme = "wss" if op.scheme == "https" else "ws"
    qs = f"node_id={quote(node_id, safe='')}&pubkey_b64={quote(pubkey_b64, safe='')}"
    return f"{ws_scheme}://{op.netloc}/api/mesh/tunnel/connect?{qs}", clean_origin


class OutboundMeshRelayClient:
    """Persistent async WebSocket E2EE relay tunnel client with automatic exponential-backoff reconnect."""

    def __init__(
        self,
        *,
        relay_url: str,
        channel: MeshRelayRpcChannel,
        bearer_token: str | None = None,
        ws_connector: Callable[[str, dict[str, str]], Any] | None = None,
        min_backoff_s: float = 0.5,
        max_backoff_s: float = 30.0,
        proxy_mode: str = "auto",
    ) -> None:
        self.relay_url = str(relay_url or "").strip()
        self.channel = channel
        self.bearer_token = str(bearer_token or "").strip() or None
        self._ws_connector = ws_connector
        self._min_backoff_s = max(0.05, float(min_backoff_s))
        self._max_backoff_s = max(self._min_backoff_s, float(max_backoff_s))
        clean_proxy_mode = str(proxy_mode or "auto").strip().lower()
        self.proxy_mode = clean_proxy_mode if clean_proxy_mode in {"auto", "direct"} else "auto"

        self._ws_url, self._http_origin = _to_ws_tunnel_url(
            self.relay_url,
            node_id=channel.node_id,
            pubkey_b64=channel.crypto.public_key_b64,
        )
        self._lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._send_lock: asyncio.Lock | None = None
        self._ws: Any | None = None
        self._task: asyncio.Task[None] | None = None
        self._inflight: set[asyncio.Task[None]] = set()
        self._stop_requested = False
        self._connected = False
        self._ready_event: asyncio.Event | None = None
        self._relay_peers: dict[str, str] = {}
        self._reconnect_attempts = 0
        self._frames_sent = 0
        self._frames_received = 0
        self._last_connected_at: float | None = None
        self._rtt_ms: float | None = None
        self._last_ping_sent_at: float | None = None

    @property
    def connected(self) -> bool:
        with self._lock:
            return self._connected and self._ws is not None

    @property
    def rtt_ms(self) -> float | None:
        with self._lock:
            return self._rtt_ms

    def peer_is_online(self, peer_node_id: str) -> bool:
        with self._lock:
            return peer_node_id in self._relay_peers

    def stats(self) -> dict[str, Any]:
        with self._lock:
            return {
                "relay_url": self._ws_url,
                "connected": self._connected,
                "rtt_ms": self._rtt_ms,
                "known_relay_peers": len(self._relay_peers),
                "reconnect_attempts": self._reconnect_attempts,
                "frames_sent": self._frames_sent,
                "frames_received": self._frames_received,
                "last_connected_at": self._last_connected_at,
            }

    def start(self, loop: asyncio.AbstractEventLoop | None = None) -> asyncio.Task[None]:
        eff_loop = loop or asyncio.get_running_loop()
        with self._lock:
            self._stop_requested = False
            if self._loop is not eff_loop:
                self._loop = eff_loop
                self._send_lock = asyncio.Lock()
                self._ready_event = asyncio.Event()
            else:
                if self._send_lock is None:
                    self._send_lock = asyncio.Lock()
                if self._ready_event is None:
                    self._ready_event = asyncio.Event()
            if self._task is None or self._task.done():
                self._task = eff_loop.create_task(self._run_loop())
            return self._task

    async def wait_ready(self, timeout_s: float = 5.0) -> bool:
        with self._lock:
            ev = self._ready_event
        if ev is None:
            return False
        try:
            await asyncio.wait_for(ev.wait(), timeout=timeout_s)
            return True
        except TimeoutError:
            return False

    async def stop(self) -> None:
        with self._lock:
            self._stop_requested = True
            self._connected = False
            task = self._task
            self._task = None
            ws = self._ws
            self._ws = None
            inflight = list(self._inflight)
            self._inflight.clear()
        if ws is not None:
            with contextlib.suppress(Exception):
                await ws.close()
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        for t in inflight:
            if not t.done():
                t.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await t

    async def _send_json(self, payload: dict[str, Any]) -> bool:
        with self._lock:
            ws = self._ws
            slock = self._send_lock
        if ws is None:
            return False
        try:
            if slock is not None:
                async with slock:
                    await ws.send_json(payload)
            else:
                await ws.send_json(payload)
            return True
        except Exception:
            _log.debug("outbound relay websocket send failed; closing half-open socket", exc_info=True)
            with self._lock:
                if self._ws is ws:
                    self._ws = None
                self._connected = False
            raw_ws = getattr(ws, "_raw", ws)
            with contextlib.suppress(Exception):
                await raw_ws.close()
            return False

    async def send_envelope(self, envelope: dict[str, Any]) -> bool:
        """Send an encrypted envelope over the live relay WebSocket."""
        ok = await self._send_json({"envelope": envelope})
        if ok:
            with self._lock:
                self._frames_sent += 1
        return ok

    async def send_ping(self) -> bool:
        return await self._send_json({"type": "relay.ping", "ts": time.time()})

    async def request_peers(self) -> bool:
        return await self._send_json({"type": "peers.list"})

    async def _register_discovered_peers(self, peers_list: list[dict[str, Any]], *, replace: bool = False) -> None:
        st = self.channel.store()
        new_peers: dict[str, str] = {}
        for row in peers_list:
            if not isinstance(row, dict):
                continue
            pid = str(row.get("node_id") or "").strip()
            pub = str(row.get("pubkey_b64") or "").strip()
            if not pid or pid == self.channel.node_id or not pub:
                continue
            if await asyncio.to_thread(st.is_revoked, pid):
                continue
            peer = await asyncio.to_thread(st.get_peer, pid)
            if peer is None or peer.status == "revoked":
                continue
            new_peers[pid] = pub
            existing = (
                self.channel.crypto.get_peer_pubkey(pid)
                if hasattr(self.channel.crypto, "get_peer_pubkey")
                else None
            )
            if not existing:
                try:
                    self.channel.register_peer_key(pid, pub)
                except Exception:
                    _log.debug("failed registering relay peer pubkey %s", pid, exc_info=True)
        with self._lock:
            if replace:
                self._relay_peers = new_peers
            else:
                self._relay_peers.update(new_peers)

    async def _handle_inbound_msg(self, msg: dict[str, Any], sem: asyncio.Semaphore) -> None:
        mtype = str(msg.get("type") or "")
        if mtype == "relay.pong":
            with self._lock:
                sent_at = self._last_ping_sent_at
                self._last_ping_sent_at = None
                if sent_at is not None:
                    self._rtt_ms = max(0.1, round((time.monotonic() - sent_at) * 1000.0, 2))
            return
        if mtype in {"relay.ready", "relay.peers"}:
            if mtype == "relay.peers":
                with self._lock:
                    sent_at = self._last_ping_sent_at
                    if sent_at is not None:
                        self._last_ping_sent_at = None
                        self._rtt_ms = max(0.1, round((time.monotonic() - sent_at) * 1000.0, 2))
            peers = msg.get("peers")
            if isinstance(peers, list):
                await self._register_discovered_peers(peers, replace=True)
            if mtype == "relay.ready":
                with self._lock:
                    self._connected = True
                    self._reconnect_attempts = 0
                    self._last_connected_at = time.time()
                    ev = self._ready_event
                if ev is not None:
                    ev.set()
            return
        if mtype == "relay.peer_online":
            pid = str(msg.get("node_id") or "").strip()
            pub = str(msg.get("pubkey_b64") or "").strip()
            if pid and pub:
                await self._register_discovered_peers([{"node_id": pid, "pubkey_b64": pub}])
            return
        if mtype == "relay.disconnected":
            pid = str(msg.get("node_id") or "").strip()
            if pid:
                with self._lock:
                    self._relay_peers.pop(pid, None)
            return
        if mtype == "relay.frame" and isinstance(msg.get("envelope"), dict):
            with self._lock:
                self._frames_received += 1
            env = msg["envelope"]
            if str(env.get("kind") or "") == "rpc.resp":
                try:
                    await self.channel.handle_incoming_envelope(env)
                except Exception:
                    _log.debug("outbound relay dropped rpc.resp for %s", self.channel.node_id, exc_info=True)
            else:
                async def _run_req() -> None:
                    async with sem:
                        try:
                            await self.channel.handle_incoming_envelope(env)
                        except Exception:
                            _log.debug("outbound relay dropped rpc.req for %s", self.channel.node_id, exc_info=True)

                t = asyncio.create_task(_run_req())
                with self._lock:
                    self._inflight.add(t)
                t.add_done_callback(lambda done: self._inflight.discard(done))

    @staticmethod
    def _default_connector(ws_url: str, headers: dict[str, str], *, proxy: str | None = None):
        from websockets.asyncio.client import connect

        return connect(
            ws_url,
            additional_headers=headers,
            open_timeout=15.0,
            ping_interval=15.0,
            ping_timeout=15.0,
            proxy=proxy,
        )

    def _resolve_ws_proxy(self) -> str | None:
        if self.proxy_mode == "direct":
            return None
        from openprogram.host.security.http_proxy import proxy_for_url

        return proxy_for_url(self._ws_url)

    async def _connect_once(self) -> None:
        headers: dict[str, str] = {"Origin": self._http_origin}
        if self.bearer_token:
            headers["Authorization"] = f"Bearer {self.bearer_token}"
        if self._ws_connector is None:
            try:
                await asyncio.to_thread(_assert_safe_mesh_route_dns, self._http_origin)
            except MeshCoordinatorError as exc:
                raise ConnectionError(f"relay URL blocked by DNS SSRF check: {exc}") from exc

        if self._ws_connector is not None:
            ws_ctx = self._ws_connector(self._ws_url, headers)
        else:
            proxy_url = await asyncio.to_thread(self._resolve_ws_proxy)
            ws_ctx = self._default_connector(self._ws_url, headers, proxy=proxy_url)
        sem = asyncio.Semaphore(_MAX_INBOUND_CONCURRENCY)
        async with ws_ctx as ws:
            wrapped = _WebSocketAdapter(ws)
            with self._lock:
                self._ws = wrapped
                self._connected = True
            try:
                while True:
                    try:
                        msg = await asyncio.wait_for(wrapped.receive_json(), timeout=_RECV_PING_IDLE_S)
                    except TimeoutError:
                        with self._lock:
                            self._last_ping_sent_at = time.monotonic()
                        if not await self.send_ping():
                            break
                        msg = await asyncio.wait_for(wrapped.receive_json(), timeout=_PONG_GRACE_S)
                    if isinstance(msg, dict):
                        await self._handle_inbound_msg(msg, sem)
            finally:
                with self._lock:
                    if self._ws is wrapped:
                        self._ws = None
                    self._connected = False
                    self._relay_peers.clear()
                    self._last_ping_sent_at = None
                    if self._ready_event is not None:
                        self._ready_event.clear()

    async def _run_loop(self) -> None:
        import random

        attempt = 0
        while True:
            with self._lock:
                if self._stop_requested:
                    return
            try:
                await self._connect_once()
                attempt = 0
            except asyncio.CancelledError:
                return
            except Exception:
                _log.debug("outbound relay connection loop reconnect for %s", self.channel.node_id, exc_info=True)
            with self._lock:
                if self._stop_requested:
                    return
                attempt += 1
                self._reconnect_attempts = attempt
            base_delay = min(self._max_backoff_s, self._min_backoff_s * (2 ** max(0, attempt - 1)))
            jitter = base_delay * random.uniform(-0.2, 0.2)
            await asyncio.sleep(max(0.05, base_delay + jitter))


class MeshRelayClientPool:
    """Multi-homed pool of E2EE outbound relay clients (e.g. CN + Global edges) with RTT failover."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._clients: dict[str, OutboundMeshRelayClient] = {}

    def add_client(self, client: OutboundMeshRelayClient) -> OutboundMeshRelayClient | None:
        key = client._ws_url
        with self._lock:
            prev = self._clients.get(key)
            self._clients[key] = client
            return prev if prev is not client else None

    def clear(self) -> list[OutboundMeshRelayClient]:
        with self._lock:
            old = list(self._clients.values())
            self._clients.clear()
            return old

    def clients(self) -> list[OutboundMeshRelayClient]:
        with self._lock:
            return list(self._clients.values())

    def primary(self) -> OutboundMeshRelayClient | None:
        with self._lock:
            vals = list(self._clients.values())
        if not vals:
            return None
        vals.sort(key=lambda c: (not c.connected, c.rtt_ms if c.rtt_ms is not None else 9999.0))
        return vals[0]

    def peer_is_online(self, peer_node_id: str) -> bool:
        return any(c.connected and c.peer_is_online(peer_node_id) for c in self.clients())

    def select_clients_for_peer(self, peer_node_id: str) -> list[OutboundMeshRelayClient]:
        connected = [c for c in self.clients() if c.connected]
        if not connected:
            return self.clients()
        online_hits = [c for c in connected if c.peer_is_online(peer_node_id)]
        others = [c for c in connected if not c.peer_is_online(peer_node_id)]
        online_hits.sort(key=lambda c: c.rtt_ms if c.rtt_ms is not None else 100.0)
        others.sort(key=lambda c: c.rtt_ms if c.rtt_ms is not None else 100.0)
        return online_hits + others

    async def send_envelope(self, envelope: dict[str, Any]) -> bool:
        target = str(envelope.get("to_node_id") or "").strip()
        for cli in self.select_clients_for_peer(target):
            if await cli.send_envelope(envelope):
                return True
        return False

    async def stop_all(self) -> None:
        for cli in self.clear():
            with contextlib.suppress(Exception):
                await cli.stop()

    def stats(self) -> list[dict[str, Any]]:
        return [c.stats() for c in self.clients()]


class _WebSocketAdapter:
    """Normalize ``websockets`` JSON strings & custom async socket test doubles to ``send_json`` / ``receive_json``."""

    def __init__(self, raw: Any) -> None:
        self._raw = raw

    async def send_json(self, obj: dict[str, Any]) -> None:
        if hasattr(self._raw, "send_json"):
            await self._raw.send_json(obj)
            return
        import json

        await self._raw.send(json.dumps(obj, ensure_ascii=False, separators=(",", ":")))

    async def receive_json(self) -> Any:
        if hasattr(self._raw, "receive_json"):
            return await self._raw.receive_json()
        import json

        raw = await self._raw.recv()
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8")
        return json.loads(raw) if isinstance(raw, str) else raw

    async def close(self) -> None:
        if hasattr(self._raw, "close"):
            await self._raw.close()


__all__ = [
    "OutboundMeshRelayClient",
]
