"""Outbound WebSocket client connecting NAT-isolated nodes to remote blind E2EE relay servers."""
from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import json
import logging
import math
import os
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
_RELAY_CRDT_NS = "mesh_relays_gossip"
_RELAY_HEALTH_LOCK = threading.Lock()
_RELAY_HEALTH: dict[str, dict[str, float]] = {}
_MAX_RELAY_HEALTH_ENTRIES = 256
_LOCAL_RELAY_SUFFIXES = (".local", ".localhost", ".lan", ".home", ".internal", ".corp", ".home.arpa")


def _canonical_relay_key(relay_url: str) -> str:
    parts = urlsplit(str(relay_url or "").strip())
    if parts.scheme.lower() in {"ws", "wss"}:
        http_s = "https" if parts.scheme.lower() == "wss" else "http"
        return f"{http_s}://{parts.netloc}".lower()
    if parts.scheme and parts.netloc:
        return f"{parts.scheme.lower()}://{parts.netloc}".lower()
    return str(relay_url or "").strip().lower()


def record_relay_outcome(
    relay_url: str,
    *,
    rtt_ms: float | None = None,
    ok: bool = True,
) -> None:
    """Record EWMA RTT and failure backoff for relay selection across CN/Global paths."""
    key = _canonical_relay_key(relay_url)
    if not key:
        return
    now = time.monotonic()
    with _RELAY_HEALTH_LOCK:
        cur = _RELAY_HEALTH.get(key) or {"ewma_rtt_ms": 0.0, "fails": 0.0, "cooldown_until": 0.0, "last_updated": now}
        if ok:
            cur["fails"] = 0.0
            cur["cooldown_until"] = 0.0
            if rtt_ms is not None and math.isfinite(rtt_ms) and rtt_ms >= 0.0:
                prev = float(cur.get("ewma_rtt_ms") or 0.0)
                cur["ewma_rtt_ms"] = round(rtt_ms if prev <= 0.0 else (0.7 * prev + 0.3 * rtt_ms), 2)
        else:
            fails = int(cur.get("fails") or 0) + 1
            cur["fails"] = float(fails)
            cur["cooldown_until"] = now + min(300.0, 5.0 * (2 ** min(5, fails - 1)))
        cur["last_updated"] = now
        if key not in _RELAY_HEALTH and len(_RELAY_HEALTH) >= _MAX_RELAY_HEALTH_ENTRIES:
            oldest_key = min(_RELAY_HEALTH, key=lambda k: float(_RELAY_HEALTH[k].get("last_updated") or 0.0))
            _RELAY_HEALTH.pop(oldest_key, None)
        _RELAY_HEALTH[key] = cur


def _relay_ewma_rtt(relay_url: str) -> float | None:
    key = _canonical_relay_key(relay_url)
    with _RELAY_HEALTH_LOCK:
        cur = _RELAY_HEALTH.get(key)
        if cur and cur.get("ewma_rtt_ms", 0.0) > 0.0:
            return float(cur["ewma_rtt_ms"])
    return None


def rank_relay_endpoints(endpoints: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Order relay endpoint records by reachability (non-cooled-down) and EWMA RTT."""
    now = time.monotonic()
    with _RELAY_HEALTH_LOCK:
        snap = {k: dict(v) for k, v in _RELAY_HEALTH.items()}

    def _score(idx_row: tuple[int, dict[str, Any]]) -> tuple[int, float, int]:
        idx, row = idx_row
        raw_url = str(row.get("relay_url") or row.get("url") or "").strip()
        key = _canonical_relay_key(raw_url)
        rec = snap.get(key)
        in_cooldown = 1 if (rec and float(rec.get("cooldown_until") or 0.0) > now) else 0
        ewma = float(rec.get("ewma_rtt_ms") or 0.0) if rec else 0.0
        return (in_cooldown, ewma if ewma > 0.0 else 500.0, idx)

    indexed = [(i, row) for i, row in enumerate(endpoints) if isinstance(row, dict)]
    indexed.sort(key=_score)
    return [row for _i, row in indexed]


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


def _clean_front_token(value: str | None, *, allow_port: bool = False, field: str = "front_sni") -> str | None:
    clean = str(value or "").strip()
    if not clean:
        return None
    if "\r" in clean or "\n" in clean or "\x00" in clean or any(
        ord(c) < 0x20 or ord(c) == 0x7F or c in " \t/@" for c in clean
    ):
        raise ValueError(f"invalid {field}: control/whitespace/path characters forbidden")
    host_part = clean
    if allow_port and ":" in clean and not clean.startswith("["):
        host_part, _, port_s = clean.rpartition(":")
        if not port_s.isdigit() or not (1 <= int(port_s) <= 65535):
            raise ValueError(f"invalid {field} port: {port_s!r}")
    if not host_part or len(host_part) > 253:
        raise ValueError(f"invalid {field} host length")
    return clean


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
        front_sni: str | None = None,
        front_host: str | None = None,
    ) -> None:
        self.relay_url = str(relay_url or "").strip()
        self.channel = channel
        self.bearer_token = str(bearer_token or "").strip() or None
        self._ws_connector = ws_connector
        self._min_backoff_s = max(0.05, float(min_backoff_s))
        self._max_backoff_s = max(self._min_backoff_s, float(max_backoff_s))
        clean_proxy_mode = str(proxy_mode or "auto").strip().lower()
        self.proxy_mode = clean_proxy_mode if clean_proxy_mode in {"auto", "direct"} else "auto"
        raw_sni = front_sni if front_sni is not None else os.environ.get("OPENPROGRAM_MESH_RELAY_FRONT_SNI", "")
        raw_host = front_host if front_host is not None else os.environ.get("OPENPROGRAM_MESH_RELAY_FRONT_HOST", "")
        self.front_sni = _clean_front_token(raw_sni, allow_port=False, field="front_sni")
        self.front_host = _clean_front_token(raw_host, allow_port=True, field="front_host")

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
            ann = row.get("key_announcement") if isinstance(row.get("key_announcement"), dict) else None
            if not pid or pid == self.channel.node_id or (not pub and ann is None):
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
            cur_epoch = (
                self.channel.crypto.get_peer_epoch(pid)
                if hasattr(self.channel.crypto, "get_peer_epoch")
                else 0
            )
            ann = row.get("key_announcement") if isinstance(row.get("key_announcement"), dict) else None
            raw_epoch = ann.get("key_epoch") if ann is not None else None
            ann_epoch = raw_epoch if isinstance(raw_epoch, int) and not isinstance(raw_epoch, bool) else 0
            if ann is not None and (not existing or ann_epoch > cur_epoch):
                try:
                    await asyncio.to_thread(
                        self.channel.register_peer_key,
                        pid,
                        pub or str(ann.get("pubkey_b64") or ""),
                        key_announcement=ann,
                        allow_rotate=True,
                    )
                except Exception:
                    _log.debug("failed rotating relay peer pubkey %s", pid, exc_info=True)
            elif not existing:
                try:
                    await asyncio.to_thread(self.channel.register_peer_key, pid, pub)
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
            rtt_sample: float | None = None
            with self._lock:
                sent_at = self._last_ping_sent_at
                self._last_ping_sent_at = None
                if sent_at is not None:
                    self._rtt_ms = max(0.1, round((time.monotonic() - sent_at) * 1000.0, 2))
                    rtt_sample = self._rtt_ms
            record_relay_outcome(self._http_origin, rtt_ms=rtt_sample, ok=True)
            return
        if mtype in {"relay.ready", "relay.peers"}:
            rtt_sample = None
            if mtype == "relay.peers":
                with self._lock:
                    sent_at = self._last_ping_sent_at
                    if sent_at is not None:
                        self._last_ping_sent_at = None
                        self._rtt_ms = max(0.1, round((time.monotonic() - sent_at) * 1000.0, 2))
                        rtt_sample = self._rtt_ms
            if mtype == "relay.ready" or rtt_sample is not None:
                record_relay_outcome(self._http_origin, rtt_ms=rtt_sample, ok=True)
            peers = msg.get("peers")
            if isinstance(peers, list):
                await self._register_discovered_peers(peers, replace=True)
            if mtype == "relay.ready":
                with self._lock:
                    self._connected = True
                    self._reconnect_attempts = 0
                    self._last_connected_at = time.time()
                    ev = self._ready_event
                if hasattr(self.channel.crypto, "sign_key_announcement"):
                    with contextlib.suppress(Exception):
                        ann = self.channel.crypto.sign_key_announcement()
                        with self._lock:
                            ws = self._ws
                            slock = self._send_lock
                        if ws is not None:
                            if slock is not None:
                                async with slock:
                                    await ws.send_json({"type": "relay.announce", "key_announcement": ann})
                            else:
                                await ws.send_json({"type": "relay.announce", "key_announcement": ann})
                if ev is not None:
                    ev.set()
            return
        if mtype == "relay.peer_online":
            pid = str(msg.get("node_id") or "").strip()
            pub = str(msg.get("pubkey_b64") or "").strip()
            ann = msg.get("key_announcement") if isinstance(msg.get("key_announcement"), dict) else None
            if pid and (pub or ann is not None):
                await self._register_discovered_peers(
                    [{"node_id": pid, "pubkey_b64": pub, "key_announcement": ann}]
                )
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
    def _default_connector(
        ws_url: str,
        headers: dict[str, str],
        *,
        proxy: str | None = None,
        front_sni: str | None = None,
    ):
        from websockets.asyncio.client import connect

        from openprogram.host.security.websocket_proxy import client_connection

        kw: dict[str, Any] = {}
        if front_sni and ws_url.lower().startswith("wss://"):
            import ssl

            ssl_ctx = ssl.create_default_context()
            ssl_ctx.minimum_version = ssl.TLSVersion.TLSv1_2
            with contextlib.suppress(Exception):
                ssl_ctx.set_alpn_protocols(["h2", "http/1.1"])
            kw["ssl"] = ssl_ctx
            kw["server_hostname"] = front_sni

        return connect(
            ws_url,
            additional_headers=headers,
            open_timeout=15.0,
            ping_interval=15.0,
            ping_timeout=15.0,
            proxy=proxy,
            create_connection=client_connection(),
            **kw,
        )

    def _resolve_ws_proxy(self) -> str | None:
        if self.proxy_mode == "direct":
            return None
        from openprogram.host.security.http_proxy import proxy_for_url

        return proxy_for_url(self._ws_url)

    async def _connect_once(self) -> None:
        headers: dict[str, str] = {"Origin": self._http_origin}
        if self.front_host:
            headers["Host"] = self.front_host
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
            ws_ctx = self._default_connector(
                self._ws_url,
                headers,
                proxy=proxy_url,
                front_sni=self.front_sni,
            )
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
                record_relay_outcome(self._http_origin, ok=False)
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
        self._sync_gen = 0

    def add_client(self, client: OutboundMeshRelayClient) -> OutboundMeshRelayClient | None:
        key = client._ws_url
        with self._lock:
            prev = self._clients.get(key)
            self._clients[key] = client
            return prev if prev is not client else None

    @property
    def connected(self) -> bool:
        return any(c.connected for c in self.clients())

    def remove_client(self, ws_url: str) -> OutboundMeshRelayClient | None:
        with self._lock:
            return self._clients.pop(str(ws_url), None)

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

        def _client_rtt(cli: OutboundMeshRelayClient) -> float:
            if cli.rtt_ms is not None:
                return float(cli.rtt_ms)
            ewma = _relay_ewma_rtt(cli._http_origin)
            return ewma if ewma is not None else 100.0

        online_hits.sort(key=_client_rtt)
        others.sort(key=_client_rtt)
        return online_hits + others

    def best_client_for_peer(self, peer_node_id: str) -> OutboundMeshRelayClient | None:
        """Return the lowest-latency relay client currently able to reach *peer_node_id*."""
        cands = self.select_clients_for_peer(peer_node_id)
        return cands[0] if cands else None

    async def send_envelope(self, envelope: dict[str, Any]) -> bool:
        target = str(envelope.get("to_node_id") or "").strip()
        for cli in self.select_clients_for_peer(target):
            if await cli.send_envelope(envelope):
                return True
        return False

    async def stop_all(self, *, channel: Any | None = None) -> None:
        with self._lock:
            self._sync_gen += 1
            old = list(self._clients.values())
            self._clients.clear()
        for cli in old:
            if channel is not None and hasattr(channel, "detach_outbound_relay"):
                with contextlib.suppress(Exception):
                    channel.detach_outbound_relay(cli)
            with contextlib.suppress(Exception):
                await cli.stop()

    async def sync_endpoints(
        self,
        endpoints: list[dict[str, Any]],
        *,
        channel: MeshRelayRpcChannel,
        loop: asyncio.AbstractEventLoop | None = None,
        proxy_mode: str = "auto",
    ) -> dict[str, int]:
        """Reconcile active persisted/env relay endpoints against running outbound WS clients."""
        eff_loop = loop
        if eff_loop is None:
            eff_loop = asyncio.get_running_loop()

        desired: dict[str, tuple[str, str | None]] = {}
        for row in rank_relay_endpoints(endpoints):
            if not isinstance(row, dict):
                continue
            if not bool(row.get("active", True)):
                continue
            raw_url = str(row.get("relay_url") or row.get("url") or "").strip()
            if not raw_url:
                continue
            try:
                ws_url, _origin = _to_ws_tunnel_url(
                    raw_url,
                    node_id=channel.node_id,
                    pubkey_b64=channel.crypto.public_key_b64,
                )
            except Exception:
                _log.debug("skipping unsafe/invalid mesh relay endpoint %r", raw_url, exc_info=True)
                continue
            token = str(row.get("bearer_token") or "").strip() or None
            if ws_url not in desired:
                desired[ws_url] = (raw_url, token)

        to_stop: list[OutboundMeshRelayClient] = []
        to_start: list[OutboundMeshRelayClient] = []
        norm_proxy = str(proxy_mode or "auto").strip().lower()
        norm_proxy = norm_proxy if norm_proxy in {"auto", "direct"} else "auto"
        with self._lock:
            self._sync_gen += 1
            sync_gen = self._sync_gen
            for ws_url in list(self._clients.keys()):
                if ws_url not in desired:
                    cli = self._clients.pop(ws_url)
                    to_stop.append(cli)
            for ws_url, (raw_url, token) in desired.items():
                existing = self._clients.get(ws_url)
                if existing is not None:
                    if existing.bearer_token == token and existing.proxy_mode == norm_proxy:
                        channel.attach_outbound_relay(existing, replace=False)
                        continue
                    self._clients.pop(ws_url, None)
                    to_stop.append(existing)
                cli = OutboundMeshRelayClient(
                    relay_url=raw_url,
                    channel=channel,
                    bearer_token=token,
                    proxy_mode=norm_proxy,
                )
                self._clients[cli._ws_url] = cli
                to_start.append(cli)

        for cli in to_stop:
            if hasattr(channel, "detach_outbound_relay"):
                channel.detach_outbound_relay(cli)
            with contextlib.suppress(Exception):
                await cli.stop()

        started = 0
        for cli in to_start:
            with self._lock:
                stale = (self._sync_gen != sync_gen) or (self._clients.get(cli._ws_url) is not cli)
            if stale:
                continue
            channel.attach_outbound_relay(cli, replace=False)
            cli.start(eff_loop)
            started += 1

        return {"started": started, "stopped": len(to_stop), "active": len(desired)}

    def stats(self) -> list[dict[str, Any]]:
        return [c.stats() for c in self.clients()]


def parse_env_relay_endpoints(raw: str | None = None) -> list[dict[str, Any]]:
    """Parse comma-separated relay URLs from ``OPENPROGRAM_MESH_RELAY_URLS``."""
    import os

    val = os.environ.get("OPENPROGRAM_MESH_RELAY_URLS", "") if raw is None else str(raw or "")
    out: list[dict[str, Any]] = []
    for idx, part in enumerate(val.split(",")):
        url = part.strip().rstrip("/")
        if url:
            out.append({"relay_id": f"env_{idx}", "relay_url": url, "active": True})
    return out


def publish_active_relays_to_crdt(store: Any, relay_urls: list[str] | tuple[str, ...]) -> int:
    """Publish validated relay URLs into the peer-synced ``mesh_relays_gossip`` CRDT namespace."""
    published = 0
    seen: set[str] = set()
    for raw_url in relay_urls:
        try:
            clean_origin = validate_mesh_route(str(raw_url or "").strip())
        except Exception:
            continue
        if clean_origin in seen:
            continue
        seen.add(clean_origin)
        payload = json.dumps({"relay_url": clean_origin, "active": True, "ts": time.time()}, separators=(",", ":"))
        store.put_crdt(_RELAY_CRDT_NS, clean_origin, payload)
        published += 1
        if published >= 8:
            break
    return published


def _is_safe_public_gossip_relay(clean_origin: str) -> bool:
    """Reject plaintext/loopback/RFC1918 CRDT gossip relays unless explicitly permitted for dev."""
    allow_private = os.environ.get("OPENPROGRAM_ALLOW_PRIVATE_RELAYS", "").strip().lower() in {"1", "true", "yes", "on"}
    parts = urlsplit(clean_origin)
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").strip().lower().rstrip(".")
    if not host:
        return False
    if not allow_private and scheme != "https":
        return False
    if host == "localhost" or host.endswith(_LOCAL_RELAY_SUFFIXES):
        return allow_private
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return True
    return allow_private or ip.is_global


def discover_gossiped_relays(store: Any) -> list[dict[str, Any]]:
    """Return validated, RTT-ranked relay endpoints discovered via peer CRDT gossip."""
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for idx, entry in enumerate(store.list_crdt(_RELAY_CRDT_NS)):
        if entry.deleted:
            continue
        raw_val = entry.value
        if not isinstance(raw_val, str) or not raw_val.strip():
            continue
        try:
            doc = json.loads(raw_val)
            raw_url = str(doc.get("relay_url") or "") if isinstance(doc, dict) else ""
            clean_origin = validate_mesh_route(raw_url)
        except Exception:
            continue
        if not _is_safe_public_gossip_relay(clean_origin):
            continue
        if clean_origin in seen:
            continue
        seen.add(clean_origin)
        out.append({"relay_id": f"crdt_{idx}", "relay_url": clean_origin, "active": True})
        if len(out) >= 8:
            break
    return rank_relay_endpoints(out)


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


class FederatedRelayBridgeClient:
    """Blind relay-to-relay WebSocket bridge connecting this broker to a sibling relay."""

    def __init__(
        self,
        *,
        relay_url: str,
        broker: Any,
        bearer_token: str | None = None,
        peer_relay_id: str | None = None,
    ) -> None:
        parts = urlsplit(str(relay_url or "").strip())
        if parts.scheme.lower() not in {"http", "https", "ws", "wss"} or not parts.netloc:
            raise ValueError(f"invalid federated relay URL: {relay_url!r}")
        ws_scheme = {"http": "ws", "https": "wss", "ws": "ws", "wss": "wss"}[parts.scheme.lower()]
        clean_path = parts.path.rstrip("/")
        if not clean_path.endswith("/api/mesh/relays/federate"):
            clean_path = f"{clean_path}/api/mesh/relays/federate"
        self.broker = broker
        self.peer_relay_id = str(peer_relay_id or f"fed_{parts.netloc}").strip()[:96]
        self._ws_url = f"{ws_scheme}://{parts.netloc}{clean_path}"
        self._bearer = str(bearer_token or "").strip() or None
        self._stop = False
        self._task: asyncio.Task[None] | None = None

    def start(self, loop: asyncio.AbstractEventLoop | None = None) -> asyncio.Task[None]:
        eff_loop = loop or asyncio.get_running_loop()
        if self._task is None or self._task.done():
            self._stop = False
            self._task = eff_loop.create_task(self._run_loop(), name=f"fed-relay-{self.peer_relay_id}")
        return self._task

    async def stop(self) -> None:
        self._stop = True
        if self._task is not None and not self._task.done():
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task

    async def _run_loop(self) -> None:
        import websockets  # local import keeps lightweight CLI import fast

        from openprogram.host.security.websocket_proxy import client_connection

        backoff = 1.0
        while not self._stop:
            q = None
            reg_id = self.peer_relay_id
            try:
                headers = {"Authorization": f"Bearer {self._bearer}"} if self._bearer else None
                async with websockets.connect(
                    f"{self._ws_url}?relay_id={quote(str(self.broker.relay_id), safe='')}",
                    additional_headers=headers,
                    open_timeout=10.0,
                    close_timeout=5.0,
                    create_connection=client_connection(),
                ) as raw_ws:
                    ws = _WebSocketAdapter(raw_ws)
                    backoff = 1.0
                    first_msg = await asyncio.wait_for(ws.receive_json(), timeout=10.0)
                    if isinstance(first_msg, dict) and first_msg.get("type") == "relay.fed_ready":
                        remote_rid = str(first_msg.get("relay_id") or "").strip()
                        if remote_rid and remote_rid != self.broker.relay_id:
                            reg_id = remote_rid
                    q = self.broker.register_federated_relay(reg_id, replace=True)
                    if isinstance(first_msg, dict) and first_msg.get("type") == "relay.federated":
                        self.broker.forward_federated_frame(reg_id, first_msg)

                    async def _pump_out(out_q: Any = q, out_ws: Any = ws) -> None:
                        while not self._stop:
                            pkt = await out_q.get()
                            await out_ws.send_json(pkt)

                    out_task = asyncio.create_task(_pump_out())
                    try:
                        while not self._stop:
                            msg = await ws.receive_json()
                            if isinstance(msg, dict) and msg.get("type") == "relay.federated":
                                self.broker.forward_federated_frame(reg_id, msg)
                    finally:
                        out_task.cancel()
                        with contextlib.suppress(asyncio.CancelledError, Exception):
                            await out_task
            except asyncio.CancelledError:
                raise
            except Exception:
                _log.debug("federated relay bridge %s disconnected", self._ws_url, exc_info=True)
            finally:
                if q is not None:
                    self.broker.unregister_federated_relay(reg_id, queue=q)
            if self._stop:
                break
            await asyncio.sleep(backoff)
            backoff = min(30.0, backoff * 2.0)


def connect_federated_relays_from_env(
    broker: Any,
    *,
    loop: asyncio.AbstractEventLoop | None = None,
    raw: str | None = None,
) -> list[FederatedRelayBridgeClient]:
    """Start best-effort blind federation bridges from ``OPENPROGRAM_MESH_FEDERATED_RELAYS``."""
    import os

    val = os.environ.get("OPENPROGRAM_MESH_FEDERATED_RELAYS", "") if raw is None else str(raw or "")
    token = os.environ.get("OPENPROGRAM_MESH_FEDERATION_TOKEN", "").strip() or None
    clients: list[FederatedRelayBridgeClient] = []
    for part in val.split(","):
        url = part.strip().rstrip("/")
        if not url:
            continue
        try:
            cli = FederatedRelayBridgeClient(relay_url=url, broker=broker, bearer_token=token)
            cli.start(loop=loop)
            clients.append(cli)
        except Exception:
            _log.debug("failed starting federated relay bridge for %s", url, exc_info=True)
    return clients


__all__ = [
    "FederatedRelayBridgeClient",
    "MeshRelayClientPool",
    "OutboundMeshRelayClient",
    "connect_federated_relays_from_env",
    "discover_gossiped_relays",
    "parse_env_relay_endpoints",
    "publish_active_relays_to_crdt",
    "rank_relay_endpoints",
    "record_relay_outcome",
]
