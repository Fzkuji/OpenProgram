"""Wire-live E2EE RPC multiplex channel over MeshRelayBroker with zero-trust peer ACLs."""
from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import hashlib
import hmac
import inspect
import json
import logging
import math
import re
import secrets
import threading
import time
from typing import TYPE_CHECKING, Any, Awaitable, Callable

from openprogram.host.backend.mesh import register_mesh_relay_rpc_hook
from openprogram.operations.mesh.relay_tunnel import (
    E2EECryptoSession,
    MeshRelayBroker,
    get_mesh_relay_broker,
)
from openprogram.operations.mesh.remote_ops import audit_denied_remote_op
from openprogram.state.mesh_state import (
    OWNER_AUTHORITY_PERMISSION,
    MeshPeer,
    MeshStateStore,
    get_mesh_state_store,
)
from openprogram.state.trace_context import (
    bind_trace_context,
    current_traceparent,
    new_child_span,
    parse_traceparent,
)

if TYPE_CHECKING:
    from openprogram.operations.mesh.coordinator import MeshCoordinator

_log = logging.getLogger(__name__)

LocalRelayDispatch = Callable[
    [MeshPeer, str, str, dict[str, Any] | None],
    Awaitable[tuple[int, dict[str, Any]]] | tuple[int, dict[str, Any]],
]
MeshWsActionDispatcherHook = Callable[
    [str, str, dict[str, Any], tuple[str, ...]],
    Awaitable[list[dict[str, Any]]],
]

_WS_ACTION_LOCK = threading.Lock()
_WS_ACTION_DISPATCHER: MeshWsActionDispatcherHook | None = None

_MESH_WS_READ_ACTIONS = frozenset({
    "get_run_state",
    "get_running_sessions",
    "get_session_glance",
    "list_branches",
    "list_projects",
    "list_project_sessions",
    "load_session",
    "get_history",
    "search_session",
    "search_messages",
    "review_scope",
    "review_file_diff",
    "turn_history_state",
    "rewind_list",
    "rewind_marks",
    "project_file_tree",
    "project_file_read",
    "project_file_info",
    "project_file_search",
})
_MESH_WS_WRITE_ACTIONS = frozenset({
    "chat",
    "send_message",
    "stop_generation",
    "execution.cancel",
    "operation.cancel",
    "steer_message",
    "follow_up_answer",
    "switch_branch",
    "branch_session",
    "rename_branch",
    "delete_branch",
    "new_session",
    "rename_session",
    "revert_turn",
    "rewind",
    "reapply_turn",
})
# Of the write actions, the ones that put words into a turn that runs with the
# owner's authority: text added to a running turn, and the answer to a question
# it asked.
_MESH_WS_OWNER_ACTIONS = frozenset({"steer_message", "follow_up_answer"})
# And the ones that put a project's files back as an earlier turn left them.
_MESH_WS_FILE_ACTIONS = frozenset({"revert_turn", "reapply_turn", "rewind"})
_STRIPPED_WS_CMD_KEYS = frozenset({
    "authority",
    "speaker_kind",
    "speaker_id",
    "principal_id",
    "authority_tier",
    "machine_id",
    "remote_machine_id",
    "scopes",
})


def register_mesh_ws_action_dispatcher(hook: MeshWsActionDispatcherHook | None) -> None:
    """Register (or clear) the server-layer dispatcher for peer-forwarded WS actions."""
    global _WS_ACTION_DISPATCHER
    with _WS_ACTION_LOCK:
        _WS_ACTION_DISPATCHER = hook


def get_mesh_ws_action_dispatcher() -> MeshWsActionDispatcherHook | None:
    """Return the registered server-layer WS action dispatcher hook, if any."""
    with _WS_ACTION_LOCK:
        return _WS_ACTION_DISPATCHER


def allowed_permission_for_ws_action(action: str, cmd: Any = None) -> str | None:
    """Return required peer permission for a peer-forwarded WS action, or None if forbidden."""
    act = str(action or "").strip()
    if act in _MESH_WS_READ_ACTIONS:
        return "read_projects"
    if act in _MESH_WS_OWNER_ACTIONS:
        return OWNER_AUTHORITY_PERMISSION
    if act in _MESH_WS_FILE_ACTIONS:
        # A rewind that moves only the conversation changes no file.
        mode = str(cmd.get("mode") or "").strip() if isinstance(cmd, dict) else ""
        return "send_messages" if act == "rewind" and mode == "conversation" else "write_files"
    if act in _MESH_WS_WRITE_ACTIONS:
        return "send_messages"
    return None


def sanitize_ws_action_cmd(action: str, cmd: Any) -> dict[str, Any]:
    """Validate and strip identity/routing fields from a peer-forwarded WS command payload."""
    if not isinstance(cmd, dict):
        raise ValueError("ws action cmd must be a JSON object")
    clean = {k: v for k, v in cmd.items() if isinstance(k, str) and k not in _STRIPPED_WS_CMD_KEYS}
    clean["action"] = str(action or "").strip()
    encoded = json.dumps(clean, ensure_ascii=False, separators=(",", ":"))
    if len(encoded.encode("utf-8")) > 65_536:
        raise ValueError("ws action cmd exceeds 64 KiB limit")
    return clean


async def dispatch_mesh_ws_action(peer: MeshPeer, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """Enforce WS action ACLs and run the registered WS dispatcher for an inbound mesh peer."""
    action = str(body.get("action") or "").strip()
    req_perm = allowed_permission_for_ws_action(action, body.get("cmd"))
    if req_perm is None:
        return 403, {"error": f"ws action {action!r} not allowed over mesh"}
    if req_perm not in peer.permissions:
        await asyncio.to_thread(
            audit_denied_remote_op,
            "mesh_ws_action",
            origin_node_id=peer.node_id,
            detail=f"missing permission {req_perm!r} for ws action {action!r}",
        )
        return 403, {"error": f"peer lacks permission {req_perm!r}"}
    try:
        cmd = sanitize_ws_action_cmd(action, body.get("cmd") if "cmd" in body else {})
    except ValueError as exc:
        return 400, {"error": str(exc)}
    dispatcher = get_mesh_ws_action_dispatcher()
    if dispatcher is None:
        return 503, {"error": "mesh_ws_dispatcher_unavailable"}
    from openprogram.runtime.permissions.authority import release_mesh_peer, serve_mesh_peer

    serving = serve_mesh_peer(
        peer.node_id,
        peer.display_name,
        as_owner=OWNER_AUTHORITY_PERMISSION in peer.permissions,
    )
    try:
        frames = await dispatcher(peer.node_id, action, cmd, tuple(peer.permissions or ()))
    finally:
        release_mesh_peer(serving)
    return 200, {"ok": True, "action": action, "frames": list(frames or ())}


def _infer_rpc_p2p_priority(path: str, payload_len: int) -> int:
    clean_p = str(path or "").split("?", 1)[0]
    if "/continuity/" in clean_p or "/events/" in clean_p or "/p2p/" in clean_p or "/waits/" in clean_p:
        return 0  # PRIORITY_CONTROL
    if "/sync/" in clean_p or "/chunks/" in clean_p or "/git-bundle/" in clean_p or payload_len > 16_384:
        return 2  # PRIORITY_BULK
    return 1  # PRIORITY_INTERACTIVE


def required_permission_for_mesh_path(method: str, path: str) -> str | None:
    """Return the mandatory peer permission for an inbound E2EE relay RPC path, or None if denied."""
    from urllib.parse import unquote as _unquote

    clean_method = str(method or "POST").strip().upper()
    raw_path = str(path or "").split("?", 1)[0].split("#", 1)[0]
    if "\\" in raw_path or "\x00" in raw_path or "//" in raw_path:
        return None
    if not raw_path.startswith("/api/mesh/"):
        return None
    if clean_method not in {"GET", "POST", "PUT", "DELETE"}:
        return None
    raw_parts = raw_path.strip("/").split("/")
    for seg_idx, seg in enumerate(raw_parts):
        if "%" in seg:
            # Allow only %3A (colon for <node>:<proj>) in /api/mesh/projects/<pid>/...
            if seg_idx != 3 or raw_parts[:3] != ["api", "mesh", "projects"]:
                return None
            if "%" in seg.replace("%3A", ":").replace("%3a", ":"):
                return None
    parts = [_unquote(p) for p in raw_parts]
    if any(p in ("", ".", "..") or "/" in p for p in parts):
        return None
    # /api/mesh/nodes/<nid>/...
    if len(parts) >= 5 and parts[:3] == ["api", "mesh", "nodes"]:
        sub = parts[4].lower()
        if sub == "exec":
            return "remote_exec"
        if sub == "pty":
            return "pty_attach"
        if sub == "sync":
            if len(parts) == 6 and parts[5] in {"snapshot", "apply"} and clean_method == "POST":
                return "sync_workspace"
            if len(parts) == 7 and parts[5] == "chunks" and parts[6] == "part" and clean_method == "POST":
                return "sync_workspace"
            if len(parts) == 7 and parts[5] == "chunks" and clean_method == "GET":
                return "sync_workspace"
            if (
                len(parts) == 8
                and parts[5] == "chunks"
                and parts[7] == "stream"
                and clean_method == "POST"
            ):
                return "sync_workspace"
            return None
        if sub == "visual":
            vis_op = parts[5].lower() if len(parts) == 6 else ""
            if vis_op in {"open", "action", "snapshot", "cdp", "close", "export_state", "import_state"} and clean_method == "POST":
                return "visual_control"
            return None
        if sub == "files":
            action = parts[5].lower() if len(parts) == 6 else ("read" if len(parts) == 5 else "")
            if action in {"write", "delete"}:
                return "write_files"
            if action in {"read", "list", "stat", "grep", "diff", "code-graph", "lsp"}:
                return "read_files"
            return None
        return None
    if (
        len(parts) == 6
        and parts[:3] == ["api", "mesh", "projects"]
        and parts[4] == "git-bundle"
        and clean_method == "POST"
    ):
        if parts[5] == "export":
            return "read_files"
        if parts[5] == "import":
            return "write_files"
        return None
    if raw_path in {"/api/mesh/messages", "/api/mesh/messages/stream"}:
        return "send_messages"
    if raw_path == "/api/mesh/ws/action" and clean_method == "POST":
        return "read_projects"
    if raw_path == "/api/mesh/forward/http" and clean_method == "POST":
        return "read_projects"
    if (
        len(parts) == 5
        and parts[:3] == ["api", "mesh", "waits"]
        and parts[4] == "resolve"
        and clean_method == "POST"
    ):
        # The decision is recorded as the owner's and releases the call it approves.
        return OWNER_AUTHORITY_PERMISSION
    if (
        len(parts) == 5
        and parts[:3] == ["api", "mesh", "sessions"]
        and parts[4] == "messages"
        and clean_method == "GET"
    ):
        return "read_projects"
    if (
        len(parts) == 6
        and parts[:3] == ["api", "mesh", "sessions"]
        and parts[4:] == ["handoff", "accept"]
        and clean_method == "POST"
    ):
        return "send_messages"
    if raw_path == "/api/mesh/revocations" and clean_method == "POST":
        return "revoke_peers"
    if raw_path == "/api/mesh/peers/introduce" and clean_method == "POST":
        return "transitive_introduce"
    if raw_path in {
        "/api/mesh/sync/delta",
        "/api/mesh/sync/anti-entropy",
        "/api/mesh/projects",
        "/api/mesh/sessions",
        "/api/mesh/events/ingest",
        "/api/mesh/p2p/signal",
        "/api/mesh/continuity/push",
        "/api/mesh/continuity/ports",
        "/api/mesh/search/federated",
    }:
        return "read_projects"
    if raw_path.startswith("/api/mesh/inference/proxy/"):
        return "inference_host"
    if raw_path == "/api/mesh/tunnels":
        return "port_tunnel"
    if len(parts) == 4 and parts[:3] == ["api", "mesh", "tunnels"] and clean_method == "DELETE":
        return "port_tunnel"
    if (
        len(parts) == 5
        and parts[:3] == ["api", "mesh", "tunnels"]
        and parts[4] == "rpc-proxy"
        and clean_method == "POST"
    ):
        return "port_tunnel"
    if raw_path == "/api/mesh/capabilities/egress" and clean_method == "POST":
        return "remote_exec"
    if (
        len(parts) == 6
        and parts[:3] == ["api", "mesh", "tunnels"]
        and parts[4] == "ws"
        and parts[5] in {"open", "send", "poll", "close"}
        and clean_method == "POST"
    ):
        return "port_tunnel"
    if (
        len(parts) == 6
        and parts[:3] == ["api", "mesh", "tunnels"]
        and parts[4] == "tcp"
        and parts[5] in {"open", "send", "poll", "close"}
        and clean_method == "POST"
    ):
        return "port_tunnel"
    return None


class MeshRelayRpcChannel:
    """E2EE encrypted request/response multiplex channel running over blind MeshRelayBroker frames."""

    def __init__(
        self,
        *,
        node_id: str,
        mesh_id: str = "default",
        broker: MeshRelayBroker | None = None,
        store: MeshStateStore | None = None,
        local_dispatch: LocalRelayDispatch | None = None,
        static_ed25519_priv_bytes: bytes | None = None,
        key_epoch: int | None = None,
    ) -> None:
        self.node_id = str(node_id or "").strip()
        if not self.node_id:
            raise ValueError("node_id is required")
        self.mesh_id = str(mesh_id or "default").strip() or "default"
        self.broker = broker if broker is not None else get_mesh_relay_broker()
        self._store = store
        self._local_dispatch = local_dispatch
        ed_priv = static_ed25519_priv_bytes
        eff_epoch = int(key_epoch) if key_epoch is not None else 1
        if ed_priv is None and store is not None:
            try:
                if hasattr(store, "get_identity_ed25519_private_bytes"):
                    ed_priv = store.get_identity_ed25519_private_bytes()
                if key_epoch is None and hasattr(store, "bump_identity_key_epoch"):
                    eff_epoch = int(store.bump_identity_key_epoch())
            except Exception:
                _log.debug("failed loading persistent mesh Ed25519 key; falling back to ephemeral", exc_info=True)
        self.crypto = E2EECryptoSession(
            self.node_id,
            mesh_id=self.mesh_id,
            static_ed25519_priv_bytes=ed_priv,
            key_epoch=eff_epoch,
        )
        self.queue = self.broker.register_node(
            self.node_id,
            mesh_id=self.mesh_id,
            pubkey_b64=self.crypto.public_key_b64,
            key_announcement=self.crypto.sign_key_announcement(),
        )
        self._lock = threading.Lock()
        self._pending: dict[
            str, tuple[str, asyncio.AbstractEventLoop, asyncio.Future[tuple[int, dict[str, Any]]]]
        ] = {}
        self._stream_pending: dict[
            str, tuple[str, asyncio.AbstractEventLoop, asyncio.Queue[dict[str, Any] | None]]
        ] = {}
        self._loop: asyncio.AbstractEventLoop | None = None
        self._task: asyncio.Task[None] | None = None
        self._inflight_tasks: set[asyncio.Task[None]] = set()
        self._rpc_sem: asyncio.Semaphore | None = None
        self._outbound_relay: Any | None = None
        self._relay_clients: dict[str, Any] = {}
        self._path_health: dict[str, dict[str, tuple[float, int]]] = {}
        self._p2p_transport: Any | None = None
        self._p2p_tcp_transport: Any | None = None
        self._p2p_quic_transport: Any | None = None
        self._rpc_dedup_cache: dict[tuple[str, str], tuple[float, int, Any]] = {}
        self._rpc_inflight: dict[tuple[str, str], asyncio.Future[tuple[int, dict[str, Any]]]] = {}

    def attach_p2p_transport(self, transport: Any | None) -> None:
        """Attach a serverless ``P2PUDPTransport`` for direct hole-punched & peer-hop E2EE delivery."""
        with self._lock:
            self._p2p_transport = transport
        if (
            transport is not None
            and hasattr(transport, "register_stream_handler")
            and not getattr(transport, "_openprogram_cas_stream_bound", False)
        ):
            transport.register_stream_handler(self._handle_cas_p2p_stream)
            transport._openprogram_cas_stream_bound = True

    async def _handle_cas_p2p_stream(self, sender_node_id: str, stream_id: str, payload: bytes) -> None:
        """Persist verified CAS chunk bytes arriving over direct P2P SACK binary streams."""
        sid = str(stream_id or "")
        if not sid.startswith("cas_put:"):
            return
        rest = sid[len("cas_put:") :]
        sha, sep, pid = rest.partition(":")
        sha = sha.strip().lower()
        pid = pid.strip()
        st = self._store
        if sep != ":" or not pid or st is None:
            return
        from openprogram.operations.mesh.workspace_sync import (
            _CHUNK_HASH_RE,
            _MAX_SINGLE_CHUNK_BYTES,
            store_chunk,
        )

        if not _CHUNK_HASH_RE.fullmatch(sha) or len(payload) > _MAX_SINGLE_CHUNK_BYTES:
            return
        if hashlib.sha256(payload).hexdigest() != sha:
            return
        peer = await asyncio.to_thread(st.get_peer, sender_node_id)
        if peer is None or peer.status == "revoked" or await asyncio.to_thread(st.is_revoked, sender_node_id):
            return
        if "sync_workspace" not in peer.permissions:
            return
        pair = await asyncio.to_thread(st.get_sync_pair_for_peer_project, pid, sender_node_id)
        if pair is None or str(pair.get("status") or "") == "revoked" or str(pair.get("mode") or "") == "push_only":
            return
        await asyncio.to_thread(store_chunk, payload, store=st, project_id=pid)

    def get_p2p_transport(self) -> Any | None:
        with self._lock:
            return self._p2p_transport

    def attach_p2p_tcp_transport(self, transport: Any | None) -> None:
        """Attach a serverless ``P2PTCPTransport`` for direct TCP fallback when UDP is blocked."""
        with self._lock:
            self._p2p_tcp_transport = transport
        if (
            transport is not None
            and hasattr(transport, "register_stream_handler")
            and not getattr(transport, "_openprogram_cas_stream_bound", False)
        ):
            transport.register_stream_handler(self._handle_cas_p2p_stream)
            transport._openprogram_cas_stream_bound = True

    def get_p2p_tcp_transport(self) -> Any | None:
        with self._lock:
            return self._p2p_tcp_transport

    def attach_p2p_quic_transport(self, transport: Any | None) -> None:
        """Attach a serverless ``P2PQUICTransport`` for 0-RTT multiplexed QUIC transport."""
        with self._lock:
            self._p2p_quic_transport = transport

    def get_p2p_quic_transport(self) -> Any | None:
        with self._lock:
            return self._p2p_quic_transport

    def attach_outbound_relay(self, client: Any | None, *, replace: bool = True) -> None:
        """Attach one or more ``OutboundMeshRelayClient`` instances for NAT-isolated relay delivery."""
        with self._lock:
            if client is None:
                self._outbound_relay = None
                self._relay_clients.clear()
                return
            if replace:
                self._relay_clients.clear()
            key = str(getattr(client, "_ws_url", None) or getattr(client, "relay_url", None) or id(client))
            self._relay_clients[key] = client
            self._outbound_relay = client

    def detach_outbound_relay(self, client_or_key: Any) -> Any | None:
        """Detach a specific outbound relay client without clearing other active edges."""
        target_key = str(
            getattr(client_or_key, "_ws_url", None)
            or getattr(client_or_key, "relay_url", None)
            or client_or_key
            or ""
        )
        with self._lock:
            removed = self._relay_clients.pop(target_key, None)
            if removed is None:
                for k, val in list(self._relay_clients.items()):
                    if val is client_or_key:
                        removed = self._relay_clients.pop(k)
                        break
            if self._outbound_relay is removed or (
                removed is None and getattr(self._outbound_relay, "_ws_url", None) == target_key
            ):
                self._outbound_relay = next(iter(self._relay_clients.values()), None)
            return removed

    def get_outbound_relay(self) -> Any | None:
        with self._lock:
            return self._outbound_relay

    def get_outbound_relays(self) -> list[Any]:
        with self._lock:
            vals = list(self._relay_clients.values())
            if self._outbound_relay is not None and self._outbound_relay not in vals:
                vals.insert(0, self._outbound_relay)
            return vals

    def _ordered_relays_for(self, target_node_id: str) -> list[Any]:
        relays = self.get_outbound_relays()
        if len(relays) <= 1:
            return relays
        online_hits = [r for r in relays if getattr(r, "connected", False) and r.peer_is_online(target_node_id)]
        connected_other = [r for r in relays if getattr(r, "connected", False) and r not in online_hits]
        rest = [r for r in relays if r not in online_hits and r not in connected_other]
        online_hits.sort(key=lambda c: getattr(c, "rtt_ms", None) if getattr(c, "rtt_ms", None) is not None else 100.0)
        connected_other.sort(key=lambda c: getattr(c, "rtt_ms", None) if getattr(c, "rtt_ms", None) is not None else 100.0)
        return online_hits + connected_other + rest

    def _record_path_outcome(self, target_node_id: str, path_name: str, ok: bool, rtt_ms: float) -> None:
        with self._lock:
            table = self._path_health.setdefault(target_node_id, {})
            prev_score, prev_fails = table.get(path_name, (100.0, 0))
            if ok:
                new_score = (prev_score * 0.7) + (max(1.0, rtt_ms) * 0.3)
                table[path_name] = (new_score, 0)
            else:
                fails = min(prev_fails + 1, 10)
                new_score = min(30000.0, (prev_score * 0.7) + 400.0 * fails)
                table[path_name] = (new_score, fails)

    async def _deliver_outbound_envelope(
        self,
        envelope: dict[str, Any],
        *,
        priority: int | None = None,
    ) -> bool:
        target = str(envelope.get("to_node_id") or "").strip()
        relays = self._ordered_relays_for(target)
        relay_ready = any(
            getattr(r, "connected", False) and r.peer_is_online(target)
            for r in relays
        )
        p2p = self.get_p2p_transport()
        p2p_tcp = self.get_p2p_tcp_transport()
        p2p_quic = self.get_p2p_quic_transport()

        candidates: list[tuple[str, float, Callable[[], Any]]] = []
        if p2p is not None:
            p2p_timeout = 1.5 if (relay_ready or p2p_tcp is not None or p2p_quic is not None) else 5.0
            candidates.append(
                ("p2p", 0.0, lambda _p=p2p, _t=p2p_timeout: _p.send_envelope(envelope, timeout_s=_t, priority=priority))
            )
        if p2p_quic is not None:
            quic_timeout = 1.5 if (relay_ready or p2p_tcp is not None) else 3.5
            candidates.append(
                ("p2p_quic", 5.0, lambda _pq=p2p_quic, _t=quic_timeout: _pq.send_envelope(envelope, timeout_s=_t, priority=priority))
            )
        if p2p_tcp is not None:
            tcp_timeout = 1.5 if relay_ready else 3.5
            candidates.append(
                ("p2p_tcp", 10.0, lambda _pt=p2p_tcp, _t=tcp_timeout: _pt.send_envelope(envelope, timeout_s=_t, priority=priority))
            )
        if relays or self.broker is not None:
            async def _try_broker_then_relays() -> bool:
                if self.broker.forward_frame(self.node_id, envelope):
                    return True
                for relay_cli in relays:
                    if await relay_cli.send_envelope(envelope):
                        return True
                return False

            candidates.append(("relay", 50.0, _try_broker_then_relays))

        if not candidates:
            return False

        with self._lock:
            health = dict(self._path_health.get(target, {}))
        if health:
            candidates.sort(
                key=lambda item: (
                    health[item[0]][1] > 0 if item[0] in health else False,
                    health[item[0]][0] if item[0] in health else item[1],
                    item[1],
                )
            )

        if len(candidates) == 1:
            pname, _base, fn = candidates[0]
            t0 = time.monotonic()
            ok = bool(await fn())
            self._record_path_outcome(target, pname, ok, (time.monotonic() - t0) * 1000.0)
            return ok

        # RFC 8305 Happy-Eyeballs staggered concurrent multipath race (200ms stagger).
        stagger_s = 0.20
        idx = 0
        pending: set[asyncio.Task[tuple[str, float, bool]]] = set()

        def _spawn_next() -> None:
            nonlocal idx
            if idx >= len(candidates):
                return
            pname, _base, fn = candidates[idx]
            idx += 1
            started_at = time.monotonic()

            async def _run_probe(n: str = pname, call: Callable[[], Any] = fn, ts: float = started_at) -> tuple[str, float, bool]:
                try:
                    res = bool(await call())
                except asyncio.CancelledError:
                    raise
                except Exception:
                    res = False
                return n, (time.monotonic() - ts) * 1000.0, res

            pending.add(asyncio.create_task(_run_probe()))

        try:
            _spawn_next()
            while pending or idx < len(candidates):
                if not pending:
                    _spawn_next()
                wait_timeout = stagger_s if idx < len(candidates) else None
                done, pending = await asyncio.wait(
                    pending,
                    timeout=wait_timeout,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for task in done:
                    if task.cancelled():
                        continue
                    try:
                        pname, elapsed_ms, ok = task.result()
                    except Exception:
                        continue
                    self._record_path_outcome(target, pname, ok, elapsed_ms)
                    if ok:
                        for rem in pending:
                            rem.cancel()
                        if pending:
                            await asyncio.gather(*pending, return_exceptions=True)
                        return True
                if idx < len(candidates):
                    _spawn_next()
            return False
        finally:
            for rem in pending:
                if not rem.done():
                    rem.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)

    def store(self) -> MeshStateStore:
        return self._store if self._store is not None else get_mesh_state_store()

    def register_peer_key(
        self,
        peer_node_id: str,
        pubkey_b64: str,
        *,
        key_announcement: dict[str, Any] | None = None,
        key_epoch: int | None = None,
        static_pubkey_b64: str | None = None,
        allow_rotate: bool = False,
        persist: bool = True,
        allow_unannounced_initial: bool = False,
    ) -> bool:
        """Bind or rotate peer X25519 public key into this node's monotonic AES-256-GCM session."""
        pnid = str(peer_node_id or "").strip()
        eff_pub = str(pubkey_b64 or "").strip()
        eff_epoch = key_epoch
        eff_static = str(static_pubkey_b64 or "").strip()
        st = self._store
        pinned_static = ""
        pinned_epoch = 0
        pinned_pub = ""
        if st is not None:
            with contextlib.suppress(Exception):
                peer_rec = st.get_peer(pnid)
                if peer_rec is not None:
                    pinned_static = str(getattr(peer_rec, "static_ed25519_pub_b64", "") or "").strip()
                    pinned_epoch = max(0, int(getattr(peer_rec, "key_epoch", 0) or 0))
                    pinned_pub = str(getattr(peer_rec, "pubkey_b64", "") or "").strip()
        if not pinned_static and hasattr(self.crypto, "get_peer_static_pubkey"):
            pinned_static = str(self.crypto.get_peer_static_pubkey(pnid) or "").strip()

        if key_announcement is not None:
            if not E2EECryptoSession.verify_key_announcement(
                key_announcement,
                expected_node_id=pnid,
                expected_mesh_id=self.mesh_id,
                expected_static_pubkey_b64=pinned_static or None,
            ):
                raise ValueError(f"invalid Ed25519 key announcement for peer {pnid!r}")
            eff_pub = str(key_announcement.get("pubkey_b64") or eff_pub).strip()
            eff_static = str(key_announcement.get("static_pubkey_b64") or eff_static).strip()
            eff_epoch = int(key_announcement.get("key_epoch") or 1)
            allow_rotate = True
        else:
            if pinned_static and eff_static and not hmac.compare_digest(pinned_static, eff_static):
                raise ValueError(f"peer {pnid!r} static Ed25519 public key mismatch")
            if pinned_static and not allow_unannounced_initial:
                raise ValueError(f"signed key_announcement required for Ed25519-pinned peer {pnid!r}")

        cand_epoch = int(eff_epoch or 1)
        if pinned_epoch > 0 and not allow_unannounced_initial:
            if cand_epoch < pinned_epoch:
                raise ValueError(f"peer {pnid!r} key_epoch {cand_epoch} < pinned {pinned_epoch}")
            if (
                cand_epoch == pinned_epoch
                and pinned_pub
                and eff_pub
                and not hmac.compare_digest(pinned_pub, eff_pub)
            ):
                raise ValueError(f"peer {pnid!r} X25519 key mismatch at epoch {cand_epoch}")

        changed = self.crypto.register_peer_pubkey(
            pnid,
            eff_pub,
            key_epoch=eff_epoch,
            static_pubkey_b64=eff_static or pinned_static or None,
            allow_rotate=allow_rotate,
        )
        if persist and st is not None and hasattr(st, "update_peer_crypto_keys"):
            with contextlib.suppress(Exception):
                st.update_peer_crypto_keys(
                    pnid,
                    pubkey_b64=eff_pub or None,
                    static_ed25519_pub_b64=(eff_static or pinned_static) or None,
                    key_epoch=eff_epoch,
                )
        return changed

    def sync_peer_keys_from_broker(self) -> int:
        """Discover connected broker & persisted peers, binding initial or higher-epoch X25519 keys."""
        if hasattr(self.broker, "update_key_announcement"):
            with contextlib.suppress(Exception):
                self.broker.update_key_announcement(self.node_id, self.crypto.sign_key_announcement())
        st = self.store()
        bound = 0
        for peer_rec in st.list_peers():
            if peer_rec.node_id == self.node_id or peer_rec.status == "revoked" or st.is_revoked(peer_rec.node_id):
                continue
            cached_pub = str(getattr(peer_rec, "pubkey_b64", "") or "").strip()
            cached_static = str(getattr(peer_rec, "static_ed25519_pub_b64", "") or "").strip()
            cached_epoch = int(getattr(peer_rec, "key_epoch", 0) or 0)
            if cached_pub and not self.crypto.has_peer(peer_rec.node_id):
                with contextlib.suppress(Exception):
                    if self.register_peer_key(
                        peer_rec.node_id,
                        cached_pub,
                        key_epoch=cached_epoch,
                        static_pubkey_b64=cached_static or None,
                        allow_rotate=False,
                        persist=False,
                        allow_unannounced_initial=True,
                    ):
                        bound += 1

        for row in self.broker.list_connected(mesh_id=self.mesh_id):
            cid = str(row.get("node_id") or "").strip()
            pub = str(row.get("pubkey_b64") or "").strip()
            ann = row.get("key_announcement") if isinstance(row.get("key_announcement"), dict) else None
            if not cid or cid == self.node_id or (not pub and ann is None):
                continue
            if st.is_revoked(cid):
                continue
            peer = st.get_peer(cid)
            if peer is None or peer.status == "revoked":
                continue
            existing_pub = self.crypto.get_peer_pubkey(cid) if hasattr(self.crypto, "get_peer_pubkey") else None
            cur_epoch = self.crypto.get_peer_epoch(cid) if hasattr(self.crypto, "get_peer_epoch") else 0
            if ann is not None:
                ann_epoch = int(ann.get("key_epoch") or 0) if not isinstance(ann.get("key_epoch"), bool) and isinstance(ann.get("key_epoch"), int) else 0
                if not existing_pub or ann_epoch > cur_epoch:
                    try:
                        if self.register_peer_key(cid, pub or str(ann.get("pubkey_b64") or ""), key_announcement=ann, allow_rotate=True):
                            bound += 1
                    except Exception:
                        _log.debug("relay peer key rotation skipped for %s", cid, exc_info=True)
            elif not existing_pub and pub:
                try:
                    self.register_peer_key(cid, pub)
                    bound += 1
                except Exception:
                    _log.debug("relay peer key registration skipped for %s", cid, exc_info=True)
        return bound

    def start(self, loop: asyncio.AbstractEventLoop | None = None) -> asyncio.Task[None]:
        eff_loop = loop or asyncio.get_running_loop()
        with self._lock:
            self._loop = eff_loop
            if self._task is None or self._task.done():
                self._task = eff_loop.create_task(self._pump_loop())
            return self._task

    async def stop(self) -> None:
        with self._lock:
            task = self._task
            self._task = None
            pending = list(self._pending.values())
            self._pending.clear()
            stream_pending = list(self._stream_pending.values())
            self._stream_pending.clear()
            inflight = list(self._inflight_tasks)
            self._inflight_tasks.clear()
            relays = list(self._relay_clients.values())
            if self._outbound_relay is not None and self._outbound_relay not in relays:
                relays.append(self._outbound_relay)
            self._outbound_relay = None
            self._relay_clients.clear()
        for r in relays:
            with contextlib.suppress(Exception):
                await r.stop()
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        for t in inflight:
            if not t.done():
                t.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await t
        self.broker.disconnect_node(self.node_id, queue=self.queue)
        for _expected_peer, lp, fut in pending:
            if not fut.done() and not lp.is_closed():
                lp.call_soon_threadsafe(fut.cancel)
        for _expected_peer, lp, q in stream_pending:
            if not lp.is_closed():
                with contextlib.suppress(RuntimeError):
                    lp.call_soon_threadsafe(lambda q_ref=q: q_ref.put_nowait(None) if not q_ref.full() else None)

    async def _run_inbound_envelope(self, envelope: dict[str, Any], sem: asyncio.Semaphore) -> None:
        async with sem:
            try:
                await self.handle_incoming_envelope(envelope)
            except Exception:
                _log.debug("relay rpc inbound envelope rejected for %s", self.node_id, exc_info=True)

    async def _pump_loop(self) -> None:
        sem = self._rpc_sem or asyncio.Semaphore(16)
        self._rpc_sem = sem
        while True:
            ev = await self.queue.get()
            etype = ev.get("type")
            if etype == "relay.disconnected":
                return
            if etype != "relay.frame" or not isinstance(ev.get("envelope"), dict):
                continue
            env = ev["envelope"]
            kind = str(env.get("kind") or "")
            if kind in {"rpc.resp", "rpc.stream"}:
                try:
                    await self.handle_incoming_envelope(env)
                except Exception:
                    _log.debug("relay rpc response/stream dropped for %s", self.node_id, exc_info=True)
            else:
                task = asyncio.create_task(self._run_inbound_envelope(env, sem))
                with self._lock:
                    self._inflight_tasks.add(task)
                task.add_done_callback(lambda t: self._inflight_tasks.discard(t))

    async def handle_incoming_envelope(self, envelope: dict[str, Any]) -> dict[str, Any] | None:
        """Decrypt an inbound relay envelope, enforce peer ACLs, and route request/response."""
        sender_hint = str(envelope.get("from_node_id") or "").strip()
        if sender_hint and not self.crypto.has_peer(sender_hint) if hasattr(self.crypto, "has_peer") else False:
            await asyncio.to_thread(self.sync_peer_keys_from_broker)
        elif sender_hint:
            # Refresh broker peer keys on demand if sender is not yet in this crypto session.
            with self.crypto._lock:
                known = sender_hint in self.crypto._peers
            if not known:
                await asyncio.to_thread(self.sync_peer_keys_from_broker)
        plaintext = self.crypto.decrypt_envelope(envelope)
        msg = json.loads(plaintext.decode("utf-8"))
        if not isinstance(msg, dict):
            raise ValueError("relay RPC payload must be a JSON object")

        kind = str(envelope.get("kind") or "")
        rpc_id = str(msg.get("rpc_id") or "")
        sender = str(envelope.get("from_node_id") or "").strip()

        if kind == "rpc.stream":
            st = self.store()
            if await asyncio.to_thread(st.is_revoked, sender):
                _log.warning("dropping relay rpc stream frame from revoked peer %s", sender)
                return None
            with self._lock:
                stream_entry = self._stream_pending.get(rpc_id)
            if stream_entry is None:
                return None
            expected_peer, lp, stream_q = stream_entry
            if sender != expected_peer:
                _log.warning(
                    "relay rpc stream sender mismatch: expected %s got %s",
                    expected_peer,
                    sender,
                )
                return None
            frame = msg.get("frame")
            final = bool(msg.get("final", False))

            def _push_q() -> None:
                if isinstance(frame, dict):
                    with contextlib.suppress(asyncio.QueueFull):
                        stream_q.put_nowait(frame)
                if final:
                    if stream_q.full():
                        with contextlib.suppress(asyncio.QueueEmpty):
                            stream_q.get_nowait()
                    with contextlib.suppress(asyncio.QueueFull):
                        stream_q.put_nowait(None)

            if not lp.is_closed():
                try:
                    cur_lp = asyncio.get_running_loop()
                except RuntimeError:
                    cur_lp = None
                if cur_lp is lp:
                    _push_q()
                else:
                    with contextlib.suppress(RuntimeError):
                        lp.call_soon_threadsafe(_push_q)
            return None

        if kind == "rpc.resp":
            st = self.store()
            if await asyncio.to_thread(st.is_revoked, sender):
                _log.warning("dropping relay rpc response from revoked peer %s", sender)
                return None
            with self._lock:
                entry = self._pending.get(rpc_id)
                if entry is not None:
                    expected_peer, lp, fut = entry
                    if sender != expected_peer:
                        _log.warning(
                            "relay rpc response sender mismatch: expected %s got %s",
                            expected_peer,
                            sender,
                        )
                        return None
                    self._pending.pop(rpc_id, None)
                    status = int(msg.get("status") or 500)
                    body = msg.get("body") if isinstance(msg.get("body"), dict) else {}
                    if not fut.done() and not lp.is_closed():
                        try:
                            cur_lp = asyncio.get_running_loop()
                        except RuntimeError:
                            cur_lp = None
                        if cur_lp is lp:
                            fut.set_result((status, body))
                        else:
                            lp.call_soon_threadsafe(fut.set_result, (status, body))
            return None

        if kind != "rpc.req":
            return None

        method = str(msg.get("method") or "POST").upper()
        path = str(msg.get("path") or "")
        req_body = msg.get("body") if isinstance(msg.get("body"), dict) else None
        raw_tp = msg.get("traceparent")
        parsed_tp = parse_traceparent(raw_tp) if isinstance(raw_tp, str) else None
        dedup_key = (sender, rpc_id) if rpc_id else None
        created_fut: asyncio.Future[tuple[int, dict[str, Any]]] | None = None
        wait_fut: asyncio.Future[tuple[int, dict[str, Any]]] | None = None
        cached_resp: tuple[int, Any] | None = None
        if dedup_key is not None:
            now_mono = time.monotonic()
            lp = asyncio.get_running_loop()
            with self._lock:
                for dk in list(self._rpc_dedup_cache.keys()):
                    if (now_mono - self._rpc_dedup_cache[dk][0]) > 120.0:
                        self._rpc_dedup_cache.pop(dk, None)
                    else:
                        break
                cached = self._rpc_dedup_cache.get(dedup_key)
                if cached is not None:
                    cached_resp = (cached[1], cached[2])
                else:
                    existing_fut = self._rpc_inflight.get(dedup_key)
                    if existing_fut is not None and not existing_fut.done():
                        wait_fut = existing_fut
                    else:
                        created_fut = lp.create_future()
                        self._rpc_inflight[dedup_key] = created_fut

        if cached_resp is not None:
            status, resp_body = cached_resp
        elif wait_fut is not None:
            status, resp_body = await wait_fut
        else:
            try:
                with contextlib.ExitStack() as tp_stack:
                    if parsed_tp is not None:
                        tp_stack.enter_context(
                            bind_trace_context(trace_id=parsed_tp[0], span_id=parsed_tp[1])
                        )
                        tp_stack.enter_context(new_child_span())
                    status, resp_body = await self._authorize_and_dispatch(sender, method, path, req_body)
            except BaseException as exc:
                if dedup_key is not None:
                    with self._lock:
                        self._rpc_inflight.pop(dedup_key, None)
                    if created_fut is not None and not created_fut.done():
                        created_fut.set_exception(exc)
                raise
            if dedup_key is not None:
                with self._lock:
                    self._rpc_inflight.pop(dedup_key, None)
                    self._rpc_dedup_cache[dedup_key] = (time.monotonic(), status, resp_body)
                    while len(self._rpc_dedup_cache) > 512:
                        self._rpc_dedup_cache.pop(next(iter(self._rpc_dedup_cache)), None)
                if created_fut is not None and not created_fut.done():
                    created_fut.set_result((status, resp_body))

        resp_bytes = json.dumps(
            {"rpc_id": rpc_id, "status": status, "body": resp_body},
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        resp_env = self.crypto.encrypt_envelope(sender, resp_bytes, kind="rpc.resp")
        await self._deliver_outbound_envelope(resp_env)
        return resp_env

    async def _authorize_and_dispatch(
        self,
        sender: str,
        method: str,
        path: str,
        body: dict[str, Any] | None,
    ) -> tuple[int, dict[str, Any]]:
        st = self.store()
        if await asyncio.to_thread(st.is_revoked, sender):
            return 403, {"error": "peer_revoked"}
        peer = await asyncio.to_thread(st.get_peer, sender)
        if peer is None or peer.status == "revoked":
            return 403, {"error": "unknown_or_revoked_peer"}

        req_perm = required_permission_for_mesh_path(method, path)
        if req_perm is None:
            await asyncio.to_thread(
                audit_denied_remote_op,
                "relay_rpc",
                origin_node_id=sender,
                detail=f"forbidden relay RPC path {method} {path}",
            )
            return 403, {"error": "relay_path_forbidden"}
        if req_perm not in peer.permissions:
            await asyncio.to_thread(
                audit_denied_remote_op,
                f"relay_{req_perm}",
                origin_node_id=sender,
                detail=f"missing {req_perm} permission for {path}",
            )
            return 403, {"error": f"peer_missing_{req_perm}_permission"}

        # Block transitive pivot for mutating / remote exec / sync relay paths onto 3rd-party nodes.
        clean_parts = str(path or "").split("?", 1)[0].strip("/").split("/")
        if len(clean_parts) >= 5 and clean_parts[:3] == ["api", "mesh", "nodes"]:
            target_nid = clean_parts[3]
            if target_nid != self.node_id and req_perm in {
                "read_files",
                "write_files",
                "remote_exec",
                "pty_attach",
                "sync_workspace",
                "port_tunnel",
                "visual_control",
            }:
                await asyncio.to_thread(
                    audit_denied_remote_op,
                    f"relay_transitive_{req_perm}",
                    origin_node_id=sender,
                    detail=f"transitive pivot to {target_nid} denied on {path}",
                )
                return 403, {"error": "transitive_relay_op_forbidden"}

        if self._local_dispatch is None:
            return 501, {"error": "relay_dispatch_not_configured"}
        from openprogram.runtime.permissions.authority import release_mesh_peer, serve_mesh_peer

        serving = serve_mesh_peer(
            peer.node_id,
            peer.display_name,
            as_owner=OWNER_AUTHORITY_PERMISSION in peer.permissions,
        )
        try:
            res = self._local_dispatch(peer, method, path, body)
            if inspect.isawaitable(res):
                res = await res
        finally:
            release_mesh_peer(serving)
        return int(res[0]), dict(res[1] or {})

    async def call_peer(
        self,
        peer_node_id: str,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        *,
        timeout_s: float = 10.0,
    ) -> tuple[int, dict[str, Any]]:
        """Send an encrypted RPC request over the blind relay and await its E2EE response."""
        loop = asyncio.get_running_loop()
        st = self.store()
        if await asyncio.to_thread(st.is_revoked, peer_node_id):
            raise PermissionError(f"peer {peer_node_id!r} is revoked")
        await asyncio.to_thread(self.sync_peer_keys_from_broker)

        rpc_id = f"rpc_{secrets.token_hex(8)}"
        fut: asyncio.Future[tuple[int, dict[str, Any]]] = loop.create_future()
        with self._lock:
            self._pending[rpc_id] = (peer_node_id, loop, fut)
        rpc_msg: dict[str, Any] = {
            "rpc_id": rpc_id,
            "method": str(method or "POST").upper(),
            "path": str(path or ""),
            "body": body,
        }
        if tp := current_traceparent():
            rpc_msg["traceparent"] = tp
        payload = json.dumps(
            rpc_msg,
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        try:
            env = self.crypto.encrypt_envelope(peer_node_id, payload, kind="rpc.req")
            prio = _infer_rpc_p2p_priority(path, len(payload))
            delivered = await self._deliver_outbound_envelope(env, priority=prio)
            if not delivered:
                raise ConnectionError(f"peer {peer_node_id!r} is not connected to relay broker")
            return await asyncio.wait_for(fut, timeout=max(0.5, float(timeout_s)))
        finally:
            with self._lock:
                self._pending.pop(rpc_id, None)

    async def push_stream_frame(
        self,
        peer_node_id: str,
        rpc_id: str,
        frame: dict[str, Any],
        *,
        final: bool = False,
    ) -> bool:
        """Push a single E2EE live stream frame over P2P UDP or relay to the waiting caller."""
        payload = json.dumps(
            {"rpc_id": str(rpc_id), "frame": dict(frame), "final": bool(final)},
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        env = self.crypto.encrypt_envelope(peer_node_id, payload, kind="rpc.stream")
        return await self._deliver_outbound_envelope(env, priority=1)

    async def call_peer_stream(
        self,
        peer_node_id: str,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        *,
        on_frame: Callable[[dict[str, Any]], Any] | None = None,
        idle_timeout_s: float = 30.0,
    ) -> tuple[int, dict[str, Any]]:
        """Invoke a peer RPC and stream live ``rpc.stream`` token frames until final completion."""
        loop = asyncio.get_running_loop()
        st = self.store()
        if await asyncio.to_thread(st.is_revoked, peer_node_id):
            raise PermissionError(f"peer {peer_node_id!r} is revoked")
        await asyncio.to_thread(self.sync_peer_keys_from_broker)

        rpc_id = f"rpc_{secrets.token_hex(8)}"
        fut: asyncio.Future[tuple[int, dict[str, Any]]] = loop.create_future()
        stream_q: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue(maxsize=1024)
        with self._lock:
            self._pending[rpc_id] = (peer_node_id, loop, fut)
            if len(self._stream_pending) >= 128:
                oldest = next(iter(self._stream_pending))
                self._stream_pending.pop(oldest, None)
            self._stream_pending[rpc_id] = (peer_node_id, loop, stream_q)

        req_body = {
            **(dict(body) if isinstance(body, dict) else {}),
            "mode": "rpc_stream",
            "stream_rpc_id": rpc_id,
        }
        rpc_msg: dict[str, Any] = {
            "rpc_id": rpc_id,
            "method": str(method or "POST").upper(),
            "path": str(path or ""),
            "body": req_body,
        }
        if tp := current_traceparent():
            rpc_msg["traceparent"] = tp
        payload = json.dumps(
            rpc_msg,
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")

        async def _emit(fr: dict[str, Any]) -> None:
            if on_frame is not None:
                res = on_frame(fr)
                if inspect.isawaitable(res):
                    await res

        try:
            env = self.crypto.encrypt_envelope(peer_node_id, payload, kind="rpc.req")
            prio = _infer_rpc_p2p_priority(path, len(payload))
            delivered = await self._deliver_outbound_envelope(env, priority=prio)
            if not delivered:
                raise ConnectionError(f"peer {peer_node_id!r} is not connected to relay broker")

            timeout = max(0.5, float(idle_timeout_s))
            stream_ended = False
            while not fut.done():
                if stream_ended:
                    await asyncio.wait_for(asyncio.shield(fut), timeout=timeout)
                    break
                get_task = asyncio.create_task(stream_q.get())
                try:
                    done, _ = await asyncio.wait(
                        {fut, get_task},
                        timeout=timeout,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    if not done:
                        raise TimeoutError(f"peer stream {peer_node_id!r} exceeded idle_timeout_s={timeout}")
                    if get_task in done:
                        item = get_task.result()
                        if item is None:
                            stream_ended = True
                        else:
                            await _emit(item)
                finally:
                    if not get_task.done():
                        get_task.cancel()
                        with contextlib.suppress(asyncio.CancelledError):
                            await get_task

            while not stream_q.empty():
                trailing = stream_q.get_nowait()
                if trailing is not None:
                    await _emit(trailing)
            return fut.result()
        finally:
            with self._lock:
                self._pending.pop(rpc_id, None)
                self._stream_pending.pop(rpc_id, None)

    def call_peer_sync(
        self,
        peer_node_id: str,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        timeout_s: float = 10.0,
    ) -> tuple[int, dict[str, Any]]:
        """Bridge synchronous workers (``MeshExecutionBackend``) onto this relay channel's loop."""
        with self._lock:
            loop = self._loop
        if loop is None or loop.is_closed() or not loop.is_running():
            raise ConnectionError("relay RPC channel event loop is not running")
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            raise RuntimeError("cannot call_peer_sync synchronously inside relay RPC loop thread")
        fut = asyncio.run_coroutine_threadsafe(
            self.call_peer(peer_node_id, method, path, body, timeout_s=timeout_s),
            loop,
        )
        return fut.result(timeout=max(1.0, float(timeout_s) + 1.0))

    def as_sync_hook(self):
        """Return a hook compatible with ``openprogram.host.backend.mesh.MeshRelayRpcHook``."""
        def _hook(
            node_id: str,
            method: str,
            path: str,
            body: dict[str, Any] | None,
            timeout_s: float,
        ) -> tuple[int, dict[str, Any]]:
            return self.call_peer_sync(node_id, method, path, body, timeout_s=timeout_s)

        return _hook


_P2P_INLINE_CHUNK_MAX_BYTES = 300 * 1024
_P2P_STREAM_SLICE_BYTES = 192 * 1024
_P2P_PART_MAX_BYTES = 256 * 1024
_MAX_STAGED_SYNC_UPLOADS = 16
_MAX_STAGED_SYNC_TOTAL_BYTES = 16 * 1024 * 1024
_STAGED_SYNC_TTL_S = 120.0
_MAX_SYNC_APPLY_TOTAL_BYTES = 16 * 1024 * 1024
_SAFE_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")


def build_local_mesh_relay_dispatch(coord: MeshCoordinator) -> LocalRelayDispatch:
    """Build the inbound E2EE relay RPC dispatcher backing remote exec, files, sync & handoff."""
    staged_sync_uploads: dict[tuple[str, str, str], dict[str, Any]] = {}

    async def _handle_node_sync(
        peer: MeshPeer,
        clean_method: str,
        parts: list[str],
        req: dict[str, Any],
        st: MeshStateStore,
    ) -> tuple[int, dict[str, Any]]:
        from openprogram.operations.mesh.continuity import get_mesh_continuity_hub
        from openprogram.operations.mesh.remote_ops import _resolve_local_project_root
        from openprogram.operations.mesh.workspace_sync import (
            _CHUNK_HASH_RE,
            _MAX_SINGLE_CHUNK_BYTES,
            apply_remote_sync_items,
            build_snapshot_with_cdc,
            find_missing_project_chunks,
            read_or_materialize_peer_chunk,
            read_verified_chunk,
            store_chunk,
        )

        local_ident = await asyncio.to_thread(st.get_identity)
        if parts[3] != local_ident.node_id:
            await asyncio.to_thread(
                audit_denied_remote_op,
                "relay_transitive_sync",
                origin_node_id=peer.node_id,
                detail=f"transitive sync to {parts[3]} forbidden",
            )
            return 403, {"error": "transitive_sync_forbidden"}

        # POST /api/mesh/nodes/<nid>/sync/snapshot
        if len(parts) == 6 and parts[5] == "snapshot" and clean_method == "POST":
            pid = str(req.get("project_id") or "").strip()
            if not pid:
                return 400, {"error": "project_id is required"}
            pair = await asyncio.to_thread(st.get_sync_pair_for_peer_project, pid, peer.node_id)
            if pair is None:
                return 403, {"error": "sync_pair_required"}
            _proj, root = await asyncio.to_thread(_resolve_local_project_root, st, pid)
            snap_dict = await asyncio.to_thread(build_snapshot_with_cdc, st, root, project_id=pid)
            return 200, {"snapshot": snap_dict}

        # POST /api/mesh/nodes/<nid>/sync/chunks/have
        if len(parts) == 7 and parts[5] == "chunks" and parts[6] == "have" and clean_method == "POST":
            pid = str(req.get("project_id") or "").strip()
            if not pid:
                return 400, {"error": "project_id is required"}
            pair = await asyncio.to_thread(st.get_sync_pair_for_peer_project, pid, peer.node_id)
            if pair is None:
                return 403, {"error": "sync_pair_required"}
            hashes_in = req.get("hashes")
            if not isinstance(hashes_in, (list, tuple)):
                return 400, {"error": "hashes must be a list"}
            missing = await asyncio.to_thread(
                find_missing_project_chunks,
                st,
                pid,
                [str(h) for h in hashes_in[:4096]],
            )
            return 200, {"missing": missing}

        # GET /api/mesh/nodes/<nid>/sync/chunks/<hash>
        if len(parts) == 7 and parts[5] == "chunks" and clean_method == "GET":
            ch = parts[6].strip().lower()
            if not _CHUNK_HASH_RE.fullmatch(ch):
                return 400, {"error": "invalid_chunk_hash"}
            can_workspace = "sync_workspace" in peer.permissions
            can_clipboard = "sync_clipboard" in peer.permissions
            if not (can_workspace or can_clipboard):
                return 403, {"error": "peer_lacks_sync_permission"}
            data: bytes | None = None
            if can_workspace:
                pairs = await asyncio.to_thread(st.list_sync_pairs)
                paired_pids = [
                    str(p["local_project_id"])
                    for p in pairs
                    if str(p.get("peer_node_id") or "") == peer.node_id and str(p.get("status") or "") != "revoked"
                ]
                try:
                    data = await asyncio.to_thread(
                        read_or_materialize_peer_chunk,
                        st,
                        ch,
                        paired_project_ids=paired_pids,
                    )
                except FileNotFoundError:
                    data = None
            if data is None and can_clipboard:
                if await asyncio.to_thread(get_mesh_continuity_hub().has_clipboard_chunk, ch):
                    try:
                        data = await asyncio.to_thread(read_verified_chunk, ch)
                    except FileNotFoundError:
                        data = None
            if data is None:
                return 404, {"error": "chunk_not_found"}
            if len(data) <= _P2P_INLINE_CHUNK_MAX_BYTES:
                return 200, {
                    "content_b64": base64.b64encode(data).decode("ascii"),
                    "size": len(data),
                    "complete": True,
                }
            return 200, {
                "size": len(data),
                "complete": False,
                "stream_required": True,
            }

        # POST /api/mesh/nodes/<nid>/sync/chunks/<hash>/stream
        if len(parts) == 8 and parts[5] == "chunks" and parts[7] == "stream" and clean_method == "POST":
            ch = parts[6].strip().lower()
            if not _CHUNK_HASH_RE.fullmatch(ch):
                return 400, {"error": "invalid_chunk_hash"}
            can_workspace = "sync_workspace" in peer.permissions
            can_clipboard = "sync_clipboard" in peer.permissions
            if not (can_workspace or can_clipboard):
                return 403, {"error": "peer_lacks_sync_permission"}
            data: bytes | None = None
            if can_workspace:
                pairs = await asyncio.to_thread(st.list_sync_pairs)
                paired_pids = [
                    str(p["local_project_id"])
                    for p in pairs
                    if str(p.get("peer_node_id") or "") == peer.node_id and str(p.get("status") or "") != "revoked"
                ]
                try:
                    data = await asyncio.to_thread(
                        read_or_materialize_peer_chunk,
                        st,
                        ch,
                        paired_project_ids=paired_pids,
                    )
                except FileNotFoundError:
                    data = None
            if data is None and can_clipboard:
                if await asyncio.to_thread(get_mesh_continuity_hub().has_clipboard_chunk, ch):
                    try:
                        data = await asyncio.to_thread(read_verified_chunk, ch)
                    except FileNotFoundError:
                        data = None
            if data is None:
                return 404, {"error": "chunk_not_found"}
            chan = coord.get_relay_rpc()
            stream_rpc_id = str(req.get("stream_rpc_id") or "").strip()
            if chan is None or not stream_rpc_id:
                return 400, {"error": "rpc_stream_required"}
            total = len(data)
            for off in range(0, total, _P2P_STREAM_SLICE_BYTES):
                piece = data[off : off + _P2P_STREAM_SLICE_BYTES]
                await chan.push_stream_frame(
                    peer.node_id,
                    stream_rpc_id,
                    {
                        "offset": off,
                        "total_size": total,
                        "chunk_b64": base64.b64encode(piece).decode("ascii"),
                    },
                    final=False,
                )
            await chan.push_stream_frame(
                peer.node_id,
                stream_rpc_id,
                {"done": True, "size": total, "sha256": ch},
                final=True,
            )
            return 200, {"streamed": True, "size": total, "sha256": ch}

        # POST /api/mesh/nodes/<nid>/sync/chunks/part
        if len(parts) == 7 and parts[5] == "chunks" and parts[6] == "part" and clean_method == "POST":
            pid = str(req.get("project_id") or "").strip()
            if not pid:
                return 400, {"error": "project_id is required"}
            pair = await asyncio.to_thread(st.get_sync_pair_for_peer_project, pid, peer.node_id)
            if pair is None:
                return 403, {"error": "sync_pair_required"}
            if str(pair.get("mode") or "") == "push_only":
                return 403, {"error": "sync_pair_mode_forbids_inbound_writes"}
            ch = str(req.get("sha256") or "").strip().lower()
            if not _CHUNK_HASH_RE.fullmatch(ch):
                return 400, {"error": "invalid_chunk_hash"}
            offset = req.get("offset")
            total_size = req.get("total_size")
            if (
                not isinstance(offset, int)
                or isinstance(offset, bool)
                or not isinstance(total_size, int)
                or isinstance(total_size, bool)
                or offset < 0
                or total_size < 0
                or offset > total_size
                or total_size > _MAX_SINGLE_CHUNK_BYTES
            ):
                return 400, {"error": "invalid offset or total_size"}
            chunk_b64 = req.get("chunk_b64")
            if not isinstance(chunk_b64, str):
                return 400, {"error": "chunk_b64 must be a string"}
            try:
                raw_part = base64.b64decode(chunk_b64.encode("ascii"), validate=True)
            except (ValueError, binascii.Error):
                return 400, {"error": "invalid_chunk_b64"}
            if len(raw_part) > _P2P_PART_MAX_BYTES:
                return 413, {"error": "chunk_part_too_large"}

            now = time.monotonic()
            for stale_key in [
                k for k, v in staged_sync_uploads.items() if (now - float(v.get("updated_at") or 0.0)) > _STAGED_SYNC_TTL_S
            ]:
                staged_sync_uploads.pop(stale_key, None)

            key = (peer.node_id, pid, ch)
            if offset == 0:
                if key not in staged_sync_uploads and len(staged_sync_uploads) >= _MAX_STAGED_SYNC_UPLOADS:
                    oldest_key = min(
                        staged_sync_uploads,
                        key=lambda k: float(staged_sync_uploads[k].get("updated_at") or 0.0),
                    )
                    staged_sync_uploads.pop(oldest_key, None)
                staged_sync_uploads[key] = {"buf": bytearray(), "total_size": total_size, "updated_at": now}
            entry = staged_sync_uploads.get(key)
            if entry is None:
                return 409, {"error": "chunk_part_offset_mismatch"}
            if int(entry["total_size"]) != total_size or len(entry["buf"]) != offset:
                return 409, {"error": "chunk_part_offset_mismatch"}
            if len(entry["buf"]) + len(raw_part) > total_size:
                return 413, {"error": "chunk_part_overflow"}
            total_staged = sum(len(v["buf"]) for v in staged_sync_uploads.values())
            while total_staged + len(raw_part) > _MAX_STAGED_SYNC_TOTAL_BYTES:
                evict_candidates = [k for k in staged_sync_uploads if k != key]
                if not evict_candidates:
                    return 413, {"error": "staged_sync_quota_exceeded"}
                victim = min(
                    evict_candidates,
                    key=lambda k: float(staged_sync_uploads[k].get("updated_at") or 0.0),
                )
                evicted = staged_sync_uploads.pop(victim)
                total_staged -= len(evicted["buf"])
            entry["buf"].extend(raw_part)
            entry["updated_at"] = now

            if bool(req.get("final", False)):
                staged_sync_uploads.pop(key, None)
                buf_bytes = bytes(entry["buf"])
                if len(buf_bytes) != total_size or hashlib.sha256(buf_bytes).hexdigest() != ch:
                    return 400, {"error": "chunk_digest_mismatch"}
                await asyncio.to_thread(store_chunk, buf_bytes, store=st, project_id=pid)
                return 200, {"ok": True, "stored": True, "sha256": ch, "size": total_size}
            return 200, {"ok": True, "stored": False, "received": len(entry["buf"])}

        # POST /api/mesh/nodes/<nid>/sync/apply
        if len(parts) == 6 and parts[5] == "apply" and clean_method == "POST":
            pid = str(req.get("project_id") or "").strip()
            if not pid:
                return 400, {"error": "project_id is required"}
            pair = await asyncio.to_thread(st.get_sync_pair_for_peer_project, pid, peer.node_id)
            if pair is None:
                return 403, {"error": "sync_pair_required"}
            if str(pair.get("mode") or "") == "push_only":
                return 403, {"error": "sync_pair_mode_forbids_inbound_writes"}

            raw_writes = req.get("writes") or ()
            raw_conflicts = req.get("conflicts") or ()
            raw_deletes = req.get("deletes") or ()
            if (
                not isinstance(raw_writes, (list, tuple))
                or not isinstance(raw_conflicts, (list, tuple))
                or not isinstance(raw_deletes, (list, tuple))
            ):
                return 400, {"error": "writes, conflicts, and deletes must be lists"}
            if len(raw_writes) + len(raw_conflicts) > 500 or len(raw_deletes) > 1000:
                return 413, {"error": "sync batch item count exceeded"}

            _proj, root = await asyncio.to_thread(_resolve_local_project_root, st, pid)
            total_decoded = 0

            async def _prepare_items(raw_items: list[Any] | tuple[Any, ...]) -> tuple[list[dict[str, Any]], tuple[int, dict[str, Any]] | None]:
                nonlocal total_decoded
                out: list[dict[str, Any]] = []
                for item in raw_items:
                    if not isinstance(item, dict):
                        continue
                    rel_path = item.get("rel_path")
                    if not isinstance(rel_path, str) or not rel_path.strip():
                        return [], (400, {"error": "invalid_rel_path"})
                    ch = str(item.get("sha256") or "").strip().lower()
                    if not _CHUNK_HASH_RE.fullmatch(ch):
                        return [], (400, {"error": "invalid_chunk_hash"})
                    b64 = item.get("content_b64")
                    cdc_raw = item.get("cdc_chunks")
                    if isinstance(b64, str):
                        try:
                            raw = base64.b64decode(b64.encode("ascii"), validate=True)
                        except (ValueError, binascii.Error):
                            return [], (400, {"error": "invalid_content_b64"})
                        if len(raw) > _MAX_SINGLE_CHUNK_BYTES:
                            return [], (413, {"error": "write payload exceeds chunk size cap"})
                        total_decoded += len(raw)
                        if total_decoded > _MAX_SYNC_APPLY_TOTAL_BYTES:
                            return [], (413, {"error": "total sync payload size exceeded"})
                        if hashlib.sha256(raw).hexdigest() != ch:
                            return [], (400, {"error": "chunk_digest_mismatch"})
                        await asyncio.to_thread(store_chunk, raw, store=st, project_id=pid)
                        out.append({"rel_path": rel_path, "sha256": ch, "raw_bytes": raw})
                    elif isinstance(cdc_raw, (list, tuple)) and 1 <= len(cdc_raw) <= 4096:
                        cdc_clean: list[str] = []
                        for sub_item in cdc_raw:
                            sub_h = str(sub_item or "").strip().lower()
                            if not _CHUNK_HASH_RE.fullmatch(sub_h):
                                return [], (400, {"error": "invalid_cdc_chunk_hash"})
                            if not await asyncio.to_thread(st.chunk_belongs_to_projects, sub_h, [pid]):
                                return [], (404, {"error": "cdc_chunk_not_found"})
                            cdc_clean.append(sub_h)
                        out.append({"rel_path": rel_path, "sha256": ch, "raw_bytes": None, "cdc_chunks": cdc_clean})
                    else:
                        if not await asyncio.to_thread(st.chunk_belongs_to_projects, ch, [pid]):
                            return [], (404, {"error": "chunk_not_found"})
                        out.append({"rel_path": rel_path, "sha256": ch, "raw_bytes": None})
                return out, None

            writes_in, err_resp = await _prepare_items(raw_writes)
            if err_resp is not None:
                return err_resp
            conflicts_in, err_resp = await _prepare_items(raw_conflicts)
            if err_resp is not None:
                return err_resp

            if any(not isinstance(d, str) or not d.strip() for d in raw_deletes):
                return 400, {"error": "invalid_delete_path"}
            raw_ftoks = req.get("fencing_tokens")
            fencing_tokens: dict[str, int] | None = None
            if raw_ftoks is not None:
                if not isinstance(raw_ftoks, dict) or len(raw_ftoks) > 1000:
                    return 400, {"error": "invalid_fencing_tokens"}
                fencing_tokens = {}
                for fk, fv in raw_ftoks.items():
                    fks = str(fk or "").strip()
                    if not fks or isinstance(fv, bool) or not isinstance(fv, int) or fv < 0:
                        return 400, {"error": "invalid_fencing_tokens"}
                    fencing_tokens[fks] = int(fv)
            raw_lts = req.get("lamport_ts")
            lts = int(raw_lts) if isinstance(raw_lts, int) and not isinstance(raw_lts, bool) else local_ident.lamport_clock + 1
            res = await asyncio.to_thread(
                apply_remote_sync_items,
                root,
                peer_node_id=peer.node_id,
                lamport_ts=lts,
                writes=writes_in,
                deletes=list(raw_deletes),
                conflicts=conflicts_in,
                project_id=pid,
                fencing_tokens=fencing_tokens,
                reports_refused=req.get("reports_refused") is True,
            )
            return 200, {"applied": res}

        return 404, {"error": "relay_rpc_route_not_found"}

    async def _dispatch(
        peer: MeshPeer,
        method: str,
        path: str,
        body: dict[str, Any] | None,
    ) -> tuple[int, dict[str, Any]]:
        from openprogram.operations.mesh.continuity import get_mesh_continuity_hub
        from openprogram.operations.mesh.remote_ops import (
            accept_session_handoff,
            dispatch_node_exec,
            dispatch_node_file_op,
        )
        from openprogram.operations.mesh.session_sync import (
            export_local_sessions_to_mesh,
            hydrate_mesh_sessions_into_store,
        )

        clean_method = str(method or "POST").strip().upper()
        clean_path = str(path or "").split("?", 1)[0].split("#", 1)[0]
        parts = clean_path.strip("/").split("/")
        req = body if isinstance(body, dict) else {}
        st = coord.store()

        try:
            # /api/mesh/nodes/<nid>/exec
            if len(parts) == 5 and parts[:3] == ["api", "mesh", "nodes"] and parts[4] == "exec":
                local_ident = await asyncio.to_thread(st.get_identity)
                if parts[3] != local_ident.node_id:
                    return 403, {"error": "transitive_exec_relay_forbidden"}
                exec_res = await dispatch_node_exec(
                    coord,
                    node_id=parts[3],
                    project_id=str(req.get("project_id") or ""),
                    command=req.get("command") or [],
                    timeout_s=float(req.get("timeout_s") or 30.0),
                    origin_node_id=peer.node_id,
                    capability_lease=req.get("capability_lease") if isinstance(req.get("capability_lease"), dict) else None,
                    trash=req.get("trash"),
                )
                return 200, exec_res

            if clean_path == "/api/mesh/capabilities/egress" and clean_method == "POST":
                from openprogram.operations.mesh.capability_proxy import get_mesh_capability_broker

                raw_b64 = str(req.get("body_b64") or "")
                try:
                    raw_body = base64.b64decode(raw_b64.encode("ascii"), validate=True) if raw_b64 else b""
                except (binascii.Error, UnicodeEncodeError, ValueError):
                    return 400, {"error": "invalid body_b64"}
                raw_hdrs = req.get("headers") if isinstance(req.get("headers"), dict) else {}
                st_code, out_hdrs, out_body = await get_mesh_capability_broker().execute_egress(
                    peer_node_id=peer.node_id,
                    lease_id=str(req.get("lease_id") or ""),
                    lease_token=str(req.get("lease_token") or ""),
                    method=str(req.get("method") or "GET"),
                    url=str(req.get("url") or ""),
                    headers={str(k): str(v) for k, v in raw_hdrs.items()},
                    body=raw_body,
                )
                return 200, {
                    "status_code": int(st_code),
                    "headers": out_hdrs,
                    "body_b64": base64.b64encode(out_body).decode("ascii") if out_body else "",
                }

            # /api/mesh/nodes/<nid>/files/<action>
            if len(parts) == 6 and parts[:3] == ["api", "mesh", "nodes"] and parts[4] == "files":
                f_opts = dict(req.get("options")) if isinstance(req.get("options"), dict) else {}
                if "fencing_token" in req and "fencing_token" not in f_opts:
                    f_opts["fencing_token"] = req.get("fencing_token")
                res = await dispatch_node_file_op(
                    coord,
                    node_id=parts[3],
                    action=parts[5].lower(),
                    project_id=str(req.get("project_id") or ""),
                    path=str(req.get("path") or ""),
                    content=req.get("content") if isinstance(req.get("content"), str) else None,
                    pattern=req.get("pattern") if isinstance(req.get("pattern"), str) else None,
                    max_bytes=int(req.get("max_bytes") or 262_144),
                    options=f_opts or None,
                    origin_node_id=peer.node_id,
                )
                return 200, res

            # /api/mesh/nodes/<nid>/visual/<op>
            if len(parts) == 6 and parts[:3] == ["api", "mesh", "nodes"] and parts[4] == "visual":
                from openprogram.operations.mesh.visual_proxy import handle_local_mesh_visual_op

                vis_res = await asyncio.to_thread(
                    handle_local_mesh_visual_op,
                    coord,
                    op=parts[5].lower(),
                    body=req,
                    origin_node_id=peer.node_id,
                )
                return 200, vis_res

            # /api/mesh/nodes/<nid>/sync[...]
            if len(parts) >= 5 and parts[:3] == ["api", "mesh", "nodes"] and parts[4] == "sync":
                return await _handle_node_sync(peer, clean_method, parts, req, st)

            # /api/mesh/nodes/<nid>/pty[...]
            if len(parts) >= 5 and parts[:3] == ["api", "mesh", "nodes"] and parts[4] == "pty":
                from openprogram.operations.mesh.pty_bridge import default_shell_argv, get_mesh_pty_manager

                local_ident = await asyncio.to_thread(st.get_identity)
                if parts[3] != local_ident.node_id:
                    await asyncio.to_thread(
                        audit_denied_remote_op,
                        "pty_spawn",
                        origin_node_id=peer.node_id,
                        detail=f"transitive PTY relay to {parts[3]} forbidden",
                    )
                    return 403, {"error": "transitive_pty_relay_forbidden"}

                mgr = get_mesh_pty_manager()
                if len(parts) == 5 and clean_method == "POST":
                    pid = str(req.get("project_id") or "").strip()
                    if not pid:
                        return 400, {"error": "project_id is required"}
                    raw_cols = req.get("cols", 120)
                    raw_rows = req.get("rows", 32)
                    if isinstance(raw_cols, bool) or isinstance(raw_rows, bool):
                        return 400, {"error": "cols and rows must be integers"}
                    try:
                        cols = max(20, min(int(raw_cols), 400))
                        rows = max(5, min(int(raw_rows), 200))
                    except (TypeError, ValueError):
                        return 400, {"error": "cols and rows must be integers"}
                    raw_cmd = req.get("command")
                    if raw_cmd is not None:
                        if not isinstance(raw_cmd, list) or not raw_cmd or not all(isinstance(x, str) and x for x in raw_cmd):
                            return 400, {"error": "command must be a non-empty list"}
                        cmd = [str(x) for x in raw_cmd]
                    else:
                        cmd = default_shell_argv()
                    rec = await mgr.spawn_session(
                        project_id=pid,
                        command=cmd,
                        cols=cols,
                        rows=rows,
                        created_by_node_id=peer.node_id,
                        store=st,
                    )
                    try:
                        from openprogram.state.audit_chain import get_audit_chain_store

                        await asyncio.to_thread(
                            get_audit_chain_store().append,
                            category="mesh",
                            action="mesh.pty.spawned",
                            outcome="success",
                            actor_principal=f"mesh:{peer.node_id}/owner",
                            resource=rec["pty_id"],
                            metadata={"project_id": pid, "command": cmd[0], "node_id": parts[3]},
                        )
                    except Exception:
                        _log.debug("PTY RPC spawn audit skipped", exc_info=True)
                    return 201, {"pty": rec}

                if len(parts) >= 6:
                    pty_id = parts[5]
                    sess_rec = await asyncio.to_thread(st.get_pty_session, pty_id)
                    if sess_rec is None:
                        return 404, {"error": "pty_not_found"}
                    if str(sess_rec.get("created_by_node_id") or "") != peer.node_id:
                        return 403, {"error": "forbidden: cannot access another principal's PTY"}
                    if len(parts) == 6 and clean_method == "DELETE":
                        closed = await mgr.close_session(pty_id, store=st)
                        if closed is None:
                            return 404, {"error": "pty_not_found"}
                        return 200, {"pty": closed}
                    if len(parts) == 7 and clean_method == "POST":
                        sub_op = parts[6]
                        if sub_op == "input":
                            if "data_b64" in req:
                                try:
                                    raw_in = base64.b64decode(str(req["data_b64"]).encode("ascii"), validate=True)
                                except (binascii.Error, UnicodeEncodeError, ValueError):
                                    return 400, {"error": "invalid data_b64"}
                            else:
                                raw_in = str(req.get("data") or "").encode("utf-8")
                            mgr.write_input(pty_id, raw_in)
                            return 200, {"ok": True}
                        if sub_op == "resize":
                            raw_cols = req.get("cols", 120)
                            raw_rows = req.get("rows", 32)
                            if isinstance(raw_cols, bool) or isinstance(raw_rows, bool):
                                return 400, {"error": "cols and rows must be integers"}
                            mgr.resize(pty_id, int(raw_cols), int(raw_rows))
                            return 200, {"ok": True}
                        if sub_op == "stream":
                            stream_rpc_id = str(req.get("stream_rpc_id") or "").strip()
                            rpc_chan = coord.get_relay_rpc() if hasattr(coord, "get_relay_rpc") else None
                            if not stream_rpc_id or rpc_chan is None or not hasattr(rpc_chan, "push_stream_frame"):
                                return 400, {"error": "stream_rpc_id_required"}
                            raw_idle = req.get("idle_timeout_s", 60.0)
                            raw_max_dur = req.get("max_duration_s", 300.0)
                            if isinstance(raw_idle, bool) or isinstance(raw_max_dur, bool):
                                return 400, {"error": "invalid stream timeout"}
                            try:
                                idle_val = float(60.0 if raw_idle is None else raw_idle)
                                max_dur_val = float(300.0 if raw_max_dur is None else raw_max_dur)
                            except (TypeError, ValueError):
                                return 400, {"error": "invalid stream timeout"}
                            if not (math.isfinite(idle_val) and math.isfinite(max_dur_val)):
                                return 400, {"error": "stream timeout must be finite"}
                            try:
                                vid, replay, q = mgr.attach(pty_id, peer_node_id=peer.node_id)
                            except KeyError:
                                return 404, {"error": "pty_not_found"}
                            idle_s = max(0.5, min(idle_val, 300.0))
                            max_dur_s = max(1.0, min(max_dur_val, 600.0))
                            deadline = time.monotonic() + max_dur_s
                            try:
                                if replay:
                                    await rpc_chan.push_stream_frame(
                                        peer.node_id,
                                        stream_rpc_id,
                                        {
                                            "type": "pty.replay",
                                            "pty_id": pty_id,
                                            "data_utf8": replay.decode("utf-8", errors="replace"),
                                        },
                                        final=False,
                                    )
                                while True:
                                    rem = deadline - time.monotonic()
                                    if rem <= 0.0:
                                        await rpc_chan.push_stream_frame(
                                            peer.node_id,
                                            stream_rpc_id,
                                            {"type": "pty.stream_end", "pty_id": pty_id, "reason": "timeout"},
                                            final=True,
                                        )
                                        break
                                    try:
                                        ev = await asyncio.wait_for(q.get(), timeout=min(idle_s, rem))
                                    except TimeoutError:
                                        await rpc_chan.push_stream_frame(
                                            peer.node_id,
                                            stream_rpc_id,
                                            {"type": "pty.stream_end", "pty_id": pty_id, "reason": "idle_timeout"},
                                            final=True,
                                        )
                                        break
                                    is_final = ev.get("type") in {"pty.closed", "pty.revoked"}
                                    await rpc_chan.push_stream_frame(
                                        peer.node_id,
                                        stream_rpc_id,
                                        ev,
                                        final=is_final,
                                    )
                                    if is_final:
                                        break
                            finally:
                                mgr.detach(pty_id, vid)
                            return 200, {"pty_id": pty_id, "streamed": True}

            # /api/mesh/tunnels, /api/mesh/tunnels/<tid>, /api/mesh/tunnels/<tid>/rpc-proxy
            if clean_path == "/api/mesh/tunnels" and clean_method == "POST":
                from openprogram.operations.mesh.port_tunnel import get_mesh_port_tunnel_manager

                local_ident = await asyncio.to_thread(st.get_identity)
                req_target = str(req.get("target_node_id") or "").strip() or local_ident.node_id
                if req_target != local_ident.node_id:
                    return 403, {"error": "peer_can_only_provision_local_target_tunnel"}
                raw_port = req.get("target_port")
                raw_ttl = req.get("ttl_s", 3600.0)
                if isinstance(raw_port, bool) or isinstance(raw_ttl, bool):
                    return 400, {"error": "invalid tunnel parameters"}
                try:
                    target_port = int(raw_port)
                    ttl_s = float(raw_ttl)
                except (TypeError, ValueError):
                    return 400, {"error": "invalid tunnel parameters"}
                if target_port < 1 or target_port > 65535 or ttl_s < 60.0 or ttl_s > 86_400.0:
                    return 400, {"error": "tunnel parameter out of range"}
                tun = await asyncio.to_thread(
                    get_mesh_port_tunnel_manager().open_tunnel,
                    coord,
                    target_node_id=local_ident.node_id,
                    target_port=target_port,
                    ttl_s=ttl_s,
                    protocol=str(req.get("protocol") or "http"),
                    tunnel_id=str(req.get("tunnel_id") or "").strip() or None,
                    signed_token_hash=str(req.get("signed_token_hash") or "").strip() or None,
                    owner_node_id=peer.node_id,
                )
                return 201, {"tunnel": tun}

            if (
                len(parts) == 5
                and parts[:3] == ["api", "mesh", "tunnels"]
                and parts[4] == "rpc-proxy"
                and clean_method == "POST"
            ):
                from openprogram.operations.mesh.port_tunnel import (
                    _MAX_PROXY_BODY_BYTES,
                    get_mesh_port_tunnel_manager,
                )

                local_ident = await asyncio.to_thread(st.get_identity)
                tun_rec = await asyncio.to_thread(st.get_port_tunnel, parts[3])
                if tun_rec is None:
                    return 404, {"error": "tunnel_not_found"}
                if str(tun_rec.get("target_node_id") or "") != local_ident.node_id:
                    return 403, {"error": "transitive_tunnel_proxy_forbidden"}
                if str(tun_rec.get("owner_node_id") or "") != peer.node_id:
                    return 403, {"error": "forbidden: tunnel owned by another peer"}
                method_up = str(req.get("method") or "GET").strip().upper()
                if method_up not in {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"}:
                    return 400, {"error": "invalid tunnel proxy method"}

                raw_b64 = req.get("body_b64")
                if raw_b64:
                    try:
                        raw_body = base64.b64decode(str(raw_b64).encode("ascii"), validate=True)
                    except (binascii.Error, UnicodeEncodeError, ValueError):
                        return 400, {"error": "invalid body_b64"}
                else:
                    raw_body = b""
                if len(raw_body) > _MAX_PROXY_BODY_BYTES:
                    return 413, {"error": "request_body_too_large"}
                raw_hdrs = req.get("headers")
                hdrs = (
                    {
                        str(k): str(v)
                        for k, v in raw_hdrs.items()
                        if (
                            isinstance(k, str)
                            and "\r" not in k
                            and "\n" not in k
                            and "\x00" not in k
                            and "\r" not in str(v)
                            and "\n" not in str(v)
                            and "\x00" not in str(v)
                            and k.lower() not in {"host", "x-tunnel-token", "authorization"}
                        )
                    }
                    if isinstance(raw_hdrs, dict)
                    else {}
                )
                raw_visited = req.get("visited_path") or []
                visited = (
                    tuple(str(x).strip() for x in raw_visited[:4] if isinstance(x, str) and str(x).strip())
                    if isinstance(raw_visited, list)
                    else ()
                )
                st_code, out_hdrs, out_body = await get_mesh_port_tunnel_manager().proxy_http(
                    coord,
                    tunnel_id=parts[3],
                    token=str(req.get("token") or ""),
                    method=method_up,
                    rest_path=str(req.get("rest_path") or ""),
                    query=str(req.get("query") or ""),
                    headers=hdrs,
                    body=raw_body,
                    visited_path=visited,
                )
                return 200, {
                    "status_code": int(st_code),
                    "headers": dict(out_hdrs),
                    "body_b64": base64.b64encode(out_body).decode("ascii"),
                }

            if len(parts) == 4 and parts[:3] == ["api", "mesh", "tunnels"] and clean_method == "DELETE":
                from openprogram.operations.mesh.port_tunnel import get_mesh_port_tunnel_manager

                rec = await asyncio.to_thread(st.get_port_tunnel, parts[3])
                if rec is None:
                    return 404, {"error": "tunnel_not_found"}
                if str(rec.get("owner_node_id") or "") != peer.node_id:
                    return 403, {"error": "forbidden: cannot close another principal's tunnel"}
                closed = await asyncio.to_thread(get_mesh_port_tunnel_manager().close_tunnel, coord, parts[3])
                return 200, {"tunnel": closed}

            if (
                len(parts) == 6
                and parts[:3] == ["api", "mesh", "tunnels"]
                and parts[4] == "ws"
                and parts[5] in {"open", "send", "poll", "close"}
                and clean_method == "POST"
            ):
                from openprogram.operations.mesh.port_tunnel import (
                    _MAX_WS_FRAME_BYTES,
                    get_mesh_port_tunnel_manager,
                )

                local_ident = await asyncio.to_thread(st.get_identity)
                tun_rec = await asyncio.to_thread(st.get_port_tunnel, parts[3])
                if tun_rec is None:
                    return 404, {"error": "tunnel_not_found"}
                if str(tun_rec.get("target_node_id") or "") != local_ident.node_id:
                    return 403, {"error": "transitive_tunnel_proxy_forbidden"}
                if str(tun_rec.get("owner_node_id") or "") != peer.node_id:
                    return 403, {"error": "forbidden: tunnel owned by another peer"}

                mgr = get_mesh_port_tunnel_manager()
                tok = str(req.get("token") or "")
                _, err_resp = await mgr._validate_active_tunnel(coord, tunnel_id=parts[3], token=tok)
                if err_resp is not None:
                    return err_resp[0], {"error": json.loads(err_resp[2].decode("utf-8")).get("error", "tunnel_error")}

                ws_op = parts[5]
                if ws_op == "open":
                    raw_hdrs = req.get("headers") if isinstance(req.get("headers"), dict) else {}
                    hdrs = {
                        str(k): str(v)
                        for k, v in raw_hdrs.items()
                        if (
                            isinstance(k, str)
                            and "\r" not in k
                            and "\n" not in k
                            and "\x00" not in k
                            and "\r" not in str(v)
                            and "\n" not in str(v)
                            and "\x00" not in str(v)
                        )
                    }
                    try:
                        ws_id = await mgr.open_ws_session(
                            coord,
                            tunnel_id=parts[3],
                            token=tok,
                            rest_path=str(req.get("rest_path") or ""),
                            query=str(req.get("query") or ""),
                            headers=hdrs,
                        )
                    except ValueError as exc:
                        return 400, {"error": str(exc)}
                    return 200, {"ws_session_id": ws_id}
                ws_id = str(req.get("ws_session_id") or "").strip()
                if not ws_id:
                    return 400, {"error": "missing ws_session_id"}
                if ws_op == "send":
                    raw_b64 = str(req.get("data_b64") or "")
                    try:
                        data = base64.b64decode(raw_b64.encode("ascii"), validate=True) if raw_b64 else b""
                    except (binascii.Error, UnicodeEncodeError, ValueError):
                        return 400, {"error": "invalid data_b64"}
                    if len(data) > _MAX_WS_FRAME_BYTES:
                        return 413, {"error": "ws frame exceeds max size"}
                    await mgr.send_ws_frame(
                        coord,
                        tunnel_id=parts[3],
                        ws_session_id=ws_id,
                        opcode=int(req.get("opcode") or 1),
                        data=data,
                    )
                    return 200, {"ok": True}
                if ws_op == "poll":
                    frames, closed = await mgr.poll_ws_frames(
                        coord,
                        tunnel_id=parts[3],
                        ws_session_id=ws_id,
                        timeout_s=float(req.get("timeout_s") or 0.5),
                    )
                    return 200, {"frames": frames, "closed": closed}
                await mgr.close_ws_session(coord, tunnel_id=parts[3], ws_session_id=ws_id)
                return 200, {"ok": True}

            # /api/mesh/tunnels/<tid>/tcp/{open,send,poll,close}
            if (
                len(parts) == 6
                and parts[:3] == ["api", "mesh", "tunnels"]
                and parts[4] == "tcp"
                and parts[5] in {"open", "send", "poll", "close"}
                and clean_method == "POST"
            ):
                from openprogram.operations.mesh.port_tunnel import (
                    _MAX_TCP_CHUNK_BYTES,
                    get_mesh_port_tunnel_manager,
                )

                local_ident = await asyncio.to_thread(st.get_identity)
                tun_rec = await asyncio.to_thread(st.get_port_tunnel, parts[3])
                if tun_rec is None:
                    return 404, {"error": "tunnel_not_found"}
                if str(tun_rec.get("target_node_id") or "") != local_ident.node_id:
                    return 403, {"error": "transitive_tunnel_proxy_forbidden"}
                if str(tun_rec.get("owner_node_id") or "") != peer.node_id:
                    return 403, {"error": "forbidden: tunnel owned by another peer"}
                if str(tun_rec.get("protocol") or "http").strip().lower() != "tcp":
                    return 400, {"error": "tunnel_protocol_mismatch"}

                mgr = get_mesh_port_tunnel_manager()
                tok = str(req.get("token") or "")
                _, err_resp = await mgr._validate_active_tunnel(coord, tunnel_id=parts[3], token=tok)
                if err_resp is not None:
                    return err_resp[0], {"error": json.loads(err_resp[2].decode("utf-8")).get("error", "tunnel_error")}

                tcp_op = parts[5]
                if tcp_op == "open":
                    tcp_id = await mgr.open_tcp_session(
                        coord,
                        tunnel_id=parts[3],
                        token=tok,
                    )
                    return 200, {"tcp_session_id": tcp_id}
                tcp_id = str(req.get("tcp_session_id") or "").strip()
                if not tcp_id:
                    return 400, {"error": "missing tcp_session_id"}
                if tcp_op == "send":
                    raw_b64 = str(req.get("data_b64") or "")
                    try:
                        data = base64.b64decode(raw_b64.encode("ascii"), validate=True) if raw_b64 else b""
                    except (binascii.Error, UnicodeEncodeError, ValueError):
                        return 400, {"error": "invalid data_b64"}
                    if len(data) > _MAX_TCP_CHUNK_BYTES:
                        return 413, {"error": "tcp chunk exceeds max size"}
                    await mgr.send_tcp_chunk(
                        coord,
                        tunnel_id=parts[3],
                        tcp_session_id=tcp_id,
                        data=data,
                    )
                    return 200, {"ok": True}
                if tcp_op == "poll":
                    raw_to = req.get("timeout_s", 0.5)
                    if isinstance(raw_to, bool):
                        return 400, {"error": "invalid timeout_s"}
                    try:
                        poll_to = float(0.5 if raw_to is None else raw_to)
                    except (TypeError, ValueError):
                        return 400, {"error": "invalid timeout_s"}
                    if not math.isfinite(poll_to):
                        return 400, {"error": "invalid timeout_s"}
                    chunks_b64, closed = await mgr.poll_tcp_chunks(
                        coord,
                        tunnel_id=parts[3],
                        tcp_session_id=tcp_id,
                        timeout_s=poll_to,
                    )
                    return 200, {"chunks": chunks_b64, "closed": closed}
                await mgr.close_tcp_session(coord, tunnel_id=parts[3], tcp_session_id=tcp_id)
                return 200, {"ok": True}

            # /api/mesh/inference/proxy/rpc or /api/mesh/inference/proxy/<backend>/<model>[/<subpath...>]
            if (
                parts[:4] == ["api", "mesh", "inference", "proxy"]
                and clean_method == "POST"
                and (
                    (len(parts) == 5 and parts[4] == "rpc")
                    or len(parts) >= 6
                )
            ):
                from openprogram.operations.mesh.llm_mesh_bridge import (
                    MAX_INFERENCE_PROXY_BODY_BYTES,
                    execute_local_inference_proxy,
                )

                if len(parts) == 5 and parts[4] == "rpc":
                    backend_name = str(req.get("backend") or "").strip()
                    model_name = str(req.get("model") or "").strip()
                    subpath = str(req.get("subpath") or "v1/chat/completions").strip() or "v1/chat/completions"
                else:
                    backend_name = parts[4]
                    model_name = parts[5]
                    subpath = "/".join(parts[6:]) if len(parts) > 6 else "v1/chat/completions"
                raw_b64 = req.get("body_b64")
                if raw_b64:
                    try:
                        raw_body = base64.b64decode(str(raw_b64).encode("ascii"), validate=True)
                    except (binascii.Error, UnicodeEncodeError, ValueError):
                        return 400, {"error": "invalid body_b64"}
                elif isinstance(req.get("json_body"), dict):
                    raw_body = json.dumps(req["json_body"], ensure_ascii=False).encode("utf-8")
                else:
                    raw_body = b""
                if len(raw_body) > MAX_INFERENCE_PROXY_BODY_BYTES:
                    return 413, {"error": "request_body_too_large"}

                raw_hdrs = req.get("headers")
                hdrs = (
                    {
                        str(k).lower(): str(v)
                        for k, v in raw_hdrs.items()
                        if (
                            isinstance(k, str)
                            and k.lower() in {"content-type", "accept"}
                            and "\r" not in str(v)
                            and "\n" not in str(v)
                            and "\x00" not in str(v)
                        )
                    }
                    if isinstance(raw_hdrs, dict)
                    else {}
                )
                query_str = str(req.get("query") or "")
                stream_mode = str(req.get("mode") or "").strip().lower()
                stream_rpc_id = str(req.get("stream_rpc_id") or "").strip()
                rpc_chan = coord.get_relay_rpc() if hasattr(coord, "get_relay_rpc") else None
                if (
                    stream_mode == "rpc_stream"
                    and stream_rpc_id
                    and rpc_chan is not None
                    and hasattr(rpc_chan, "push_stream_frame")
                ):
                    async def _on_chunk(chunk: bytes, ct: str, st_code: int) -> None:
                        await rpc_chan.push_stream_frame(
                            peer.node_id,
                            stream_rpc_id,
                            {
                                "type": "inf.chunk",
                                "status_code": int(st_code),
                                "content_type": str(ct or "text/event-stream"),
                                "chunk_b64": base64.b64encode(chunk).decode("ascii"),
                            },
                            final=False,
                        )

                    st_code, ct, out_err = await execute_local_inference_proxy(
                        coord,
                        backend=backend_name,
                        model=model_name,
                        subpath=subpath,
                        query=query_str,
                        headers=hdrs,
                        body=raw_body,
                        on_stream_chunk=_on_chunk,
                    )
                    if out_err:
                        await rpc_chan.push_stream_frame(
                            peer.node_id,
                            stream_rpc_id,
                            {
                                "type": "inf.chunk",
                                "status_code": int(st_code),
                                "content_type": str(ct or "application/json"),
                                "chunk_b64": base64.b64encode(out_err).decode("ascii"),
                            },
                            final=False,
                        )
                    await rpc_chan.push_stream_frame(
                        peer.node_id,
                        stream_rpc_id,
                        {
                            "type": "inf.done",
                            "status_code": int(st_code),
                            "content_type": str(ct or "text/event-stream"),
                        },
                        final=True,
                    )
                    return 200, {"status_code": int(st_code), "content_type": str(ct), "streamed": True}

                st_code, ct, out_bytes = await execute_local_inference_proxy(
                    coord,
                    backend=backend_name,
                    model=model_name,
                    subpath=subpath,
                    query=query_str,
                    headers=hdrs,
                    body=raw_body,
                )
                return 200, {
                    "status_code": int(st_code),
                    "content_type": str(ct or "application/json"),
                    "body_b64": base64.b64encode(out_bytes).decode("ascii"),
                }

            # /api/mesh/ws/action
            if clean_path == "/api/mesh/ws/action" and clean_method == "POST":
                return await dispatch_mesh_ws_action(peer, req)

            # /api/mesh/forward/http
            if clean_path == "/api/mesh/forward/http" and clean_method == "POST":
                fwd_res = await coord.handle_forwarded_http(peer, req)
                return 200, fwd_res

            # /api/mesh/messages/stream
            if clean_path == "/api/mesh/messages/stream" and clean_method == "POST":
                from openprogram.operations.mesh.turn_stream import get_mesh_turn_stream_broker

                local_ident = await asyncio.to_thread(st.get_identity)
                tgt_nid = str(req.get("target_node_id") or "").strip()
                if tgt_nid and tgt_nid != local_ident.node_id:
                    await asyncio.to_thread(
                        audit_denied_remote_op,
                        "relay_transitive_message",
                        origin_node_id=peer.node_id,
                        detail=f"transitive message stream to {tgt_nid} forbidden",
                    )
                    return 403, {"error": "transitive_message_relay_forbidden"}
                stream_mode = str(req.get("mode") or "").strip().lower()
                stream_rpc_id = str(req.get("stream_rpc_id") or "").strip()
                rpc_chan = coord.get_relay_rpc() if hasattr(coord, "get_relay_rpc") else None
                on_stream_frame = None
                if stream_mode == "rpc_stream" and stream_rpc_id and rpc_chan is not None and hasattr(rpc_chan, "push_stream_frame"):
                    async def _push_frame(frame: dict[str, Any]) -> None:
                        ft = str(frame.get("frame_type") or "")
                        await rpc_chan.push_stream_frame(
                            peer.node_id,
                            stream_rpc_id,
                            frame,
                            final=ft in {"done", "error"},
                        )

                    on_stream_frame = _push_frame
                stream_res = await get_mesh_turn_stream_broker().stream_local_turn(
                    coord,
                    session_id=str(req.get("session_id") or ""),
                    content=str(req.get("content") or ""),
                    project_id=req.get("project_id") or req.get("mesh_project_id"),
                    client_msg_id=req.get("client_msg_id"),
                    origin_node_id=peer.node_id,
                    force_takeover=bool(req.get("force_takeover", False)),
                    on_frame=on_stream_frame,
                )
                if on_stream_frame is not None:
                    return 200, {
                        "stream_id": stream_res.get("stream_id"),
                        "session_id": stream_res.get("session_id"),
                        "status": stream_res.get("status"),
                        "reply_text": stream_res.get("reply_text"),
                        "frames_count": stream_res.get("frames_count", 0),
                        "streamed": True,
                    }
                return 200, stream_res

            # /api/mesh/waits/<wait_id>/resolve
            if (
                len(parts) == 5
                and parts[:3] == ["api", "mesh", "waits"]
                and parts[4] == "resolve"
                and clean_method == "POST"
            ):
                from openprogram.operations.mesh.approval_bridge import get_mesh_approval_bridge

                res = await asyncio.to_thread(
                    get_mesh_approval_bridge().handle_incoming_wait_resolution,
                    parts[3],
                    decision=str(req.get("decision") or "approve"),
                    reason=str(req.get("reason") or ""),
                    scope=str(req.get("scope") or "once"),
                    actor_principal=f"mesh:{peer.node_id}/owner",
                    answer=req.get("answer"),
                    peer_node_id=peer.node_id,
                    coord=coord,
                )
                return 200, res

            # /api/mesh/sessions/<sid>/messages
            if (
                len(parts) == 5
                and parts[:3] == ["api", "mesh", "sessions"]
                and parts[4] == "messages"
                and clean_method == "GET"
            ):
                sid = parts[3].strip()
                if not _SAFE_SESSION_ID_RE.fullmatch(sid):
                    return 400, {"error": "invalid_session_id"}
                local_ident = await asyncio.to_thread(st.get_identity)
                owner = await asyncio.to_thread(st.resolve_session_owner, sid)
                if owner is not None and owner != local_ident.node_id:
                    return 403, {"error": "transitive_session_read_forbidden"}
                ss = coord.get_session_store()
                if ss is not None:
                    await asyncio.to_thread(
                        export_local_sessions_to_mesh,
                        mesh_store=st,
                        session_store=ss,
                    )
                msgs = await asyncio.to_thread(st.list_messages, sid, limit=200)
                owned_msgs = [
                    m for m in msgs
                    if str(m.get("owner_node_id") or "") == local_ident.node_id
                ]
                return 200, {"messages": owned_msgs}

            # /api/mesh/messages
            if clean_path == "/api/mesh/messages" and clean_method == "POST":
                local_ident = await asyncio.to_thread(st.get_identity)
                tgt_nid = str(req.get("target_node_id") or "").strip()
                if tgt_nid and tgt_nid != local_ident.node_id:
                    await asyncio.to_thread(
                        audit_denied_remote_op,
                        "relay_transitive_message",
                        origin_node_id=peer.node_id,
                        detail=f"transitive message relay to {tgt_nid} forbidden",
                    )
                    return 403, {"error": "transitive_message_relay_forbidden"}
                msg_res = await coord.dispatch_message(
                    session_id=str(req.get("session_id") or ""),
                    content=str(req.get("content") or ""),
                    client_msg_id=req.get("client_msg_id"),
                    mesh_project_id=req.get("mesh_project_id"),
                    target_node_id=local_ident.node_id,
                    queue_if_offline=False,
                    visited_path=(peer.node_id,),
                    origin_node_id=peer.node_id,
                )
                return 200, msg_res

            # /api/mesh/sessions/<sid>/handoff/accept
            if len(parts) == 6 and parts[:3] == ["api", "mesh", "sessions"] and parts[4:] == ["handoff", "accept"]:
                if bool(req.get("apply_patch", False)) and "write_files" not in peer.permissions:
                    await asyncio.to_thread(
                        audit_denied_remote_op,
                        "handoff_apply_patch",
                        origin_node_id=peer.node_id,
                        detail="missing write_files permission for apply_patch handoff",
                    )
                    return 403, {"error": "peer lacks write_files permission for apply_patch"}
                h_res = await accept_session_handoff(
                    coord,
                    session_id=parts[3],
                    from_node_id=peer.node_id,
                    payload=req,
                )
                return 200, h_res

            # /api/mesh/sync/delta
            if clean_path == "/api/mesh/sync/delta" and clean_method == "POST":
                since_clk = max(0, int(req.get("peer_known_clock") or 0))
                remote_clk = max(0, int(req.get("lamport_clock") or 0))
                allow_projs = "read_projects" in peer.permissions
                allow_crdt = "sync_memory" in peer.permissions
                allow_msgs = "send_messages" in peer.permissions
                allow_revs = "revoke_peers" in peer.permissions
                ss = coord.get_session_store()
                if ss is not None and allow_projs:
                    await asyncio.to_thread(
                        export_local_sessions_to_mesh,
                        mesh_store=st,
                        session_store=ss,
                    )
                applied = await asyncio.to_thread(
                    st.apply_delta_snapshot,
                    peer.node_id,
                    req,
                    source_peer_node_id=peer.node_id,
                    allow_crdt=allow_crdt,
                    allow_messages=allow_msgs,
                    allow_revocations=allow_revs,
                )
                if ss is not None and (
                    int(applied.get("messages") or 0) > 0 or int(applied.get("sessions") or 0) > 0
                ):
                    await asyncio.to_thread(
                        hydrate_mesh_sessions_into_store,
                        mesh_store=st,
                        session_store=ss,
                    )
                if int(applied.get("crdt") or 0) > 0:
                    from openprogram.operations.mesh.telemetry import sync_telemetry_from_crdt

                    await asyncio.to_thread(sync_telemetry_from_crdt, st)
                    await asyncio.to_thread(get_mesh_continuity_hub().sync_from_crdt, st)
                for rev_nid in applied.get("revoked_node_ids") or ():
                    await coord.apply_local_peer_teardown(str(rev_nid))
                raw_vec = req.get("peer_version_vector")
                req_vec: dict[str, int] | None = None
                if isinstance(raw_vec, dict):
                    req_vec = {
                        str(k): int(v)
                        for k, v in raw_vec.items()
                        if str(k or "").strip() and isinstance(v, int) and not isinstance(v, bool) and v >= 0
                    }
                raw_cur = req.get("delta_cursor")
                msg_cursor: tuple[int, str] | None = None
                if (
                    isinstance(raw_cur, (list, tuple))
                    and len(raw_cur) == 2
                    and isinstance(raw_cur[0], int)
                    and not isinstance(raw_cur[0], bool)
                    and isinstance(raw_cur[1], str)
                ):
                    msg_cursor = (int(raw_cur[0]), str(raw_cur[1]))
                snap = await asyncio.to_thread(
                    st.export_delta_snapshot,
                    since_lamport=since_clk,
                    since_vector=req_vec,
                    message_cursor=msg_cursor,
                    include_projects=allow_projs,
                    include_crdt=allow_crdt,
                    include_messages=allow_msgs,
                    include_crdt_on_page=(msg_cursor is None),
                )
                applied_vec = dict(applied.get("applied_vector") or {})
                if applied_vec:
                    await asyncio.to_thread(st.update_peer_version_vector, peer.node_id, applied_vec)
                await asyncio.to_thread(st.set_peer_status, peer.node_id, "online", sync_clock=remote_clk)
                return 200, {"applied": applied, "snapshot": snap}

            # /api/mesh/sync/anti-entropy
            if clean_path == "/api/mesh/sync/anti-entropy" and clean_method == "POST":
                raw_nb = req.get("num_buckets", 32)
                raw_lim = req.get("limit", 500)
                if isinstance(raw_nb, bool) or isinstance(raw_lim, bool):
                    return 400, {"error": "invalid anti-entropy num_buckets or limit"}
                try:
                    num_buckets = max(4, min(128, int(raw_nb)))
                    limit = max(1, min(1000, int(raw_lim)))
                except (TypeError, ValueError):
                    return 400, {"error": "invalid anti-entropy num_buckets or limit"}
                local_ident = await asyncio.to_thread(st.get_identity)
                allow_crdt = "sync_memory" in peer.permissions
                allow_msgs = "send_messages" in peer.permissions
                local_ae = await asyncio.to_thread(
                    st.compute_anti_entropy_buckets,
                    num_buckets=num_buckets,
                    include_crdt=allow_crdt,
                    include_messages=allow_msgs,
                )
                mismatched: list[int] = []
                caller_buckets = req.get("buckets")
                if isinstance(caller_buckets, list):
                    for idx, local_h in enumerate(local_ae["buckets"]):
                        rem_h = str(caller_buckets[idx]) if idx < len(caller_buckets) else ""
                        if rem_h != local_h:
                            mismatched.append(idx)
                explicit_ids = req.get("bucket_ids")
                if isinstance(explicit_ids, list):
                    for raw_id in explicit_ids:
                        if isinstance(raw_id, int) and not isinstance(raw_id, bool) and 0 <= raw_id < num_buckets:
                            if raw_id not in mismatched:
                                mismatched.append(raw_id)
                repair = await asyncio.to_thread(
                    st.export_anti_entropy_buckets,
                    mismatched,
                    num_buckets=num_buckets,
                    limit=limit,
                    include_crdt=allow_crdt,
                    include_messages=allow_msgs,
                )
                return 200, {
                    "lamport_clock": local_ident.lamport_clock,
                    "root_hash": local_ae["root_hash"],
                    "num_buckets": local_ae["num_buckets"],
                    "buckets": local_ae["buckets"],
                    "mismatched_buckets": mismatched,
                    "version_vector": await asyncio.to_thread(st.local_version_vector),
                    **repair,
                }

            # /api/mesh/events/ingest
            if clean_path == "/api/mesh/events/ingest" and clean_method == "POST":
                local_ident = await asyncio.to_thread(st.get_identity)
                ev_type = str(req.get("type") or "mesh.event").strip()[:64]
                sanitized_ev = {**req, "type": ev_type, "source_node_id": peer.node_id}
                if ev_type == "mesh.crdt_updated" and isinstance(req.get("entry"), dict):
                    if "sync_memory" not in peer.permissions:
                        return 403, {"error": "peer lacks sync_memory permission"}
                    ent = req["entry"]
                    if ent.get("namespace") and ent.get("key"):
                        orig = str(ent.get("origin_node_id") or peer.node_id).strip()
                        if orig == local_ident.node_id or await asyncio.to_thread(st.is_revoked, orig):
                            return 403, {"error": "spoofed origin_node_id"}
                        known_ids = {p.node_id for p in await asyncio.to_thread(st.list_peers)}
                        await asyncio.to_thread(
                            st.put_crdt,
                            str(ent["namespace"]),
                            str(ent["key"]),
                            ent.get("value"),
                            deleted=bool(ent.get("deleted", False)),
                            lamport_ts=max(0, int(ent.get("lamport_ts") or 0)),
                            origin_node_id=peer.node_id if orig not in known_ids else orig,
                        )
                elif ev_type == "mesh.message_delivered" and isinstance(req.get("message"), dict):
                    if "send_messages" not in peer.permissions:
                        return 403, {"error": "peer lacks send_messages permission"}
                    msg = req["message"]
                    if msg.get("client_msg_id") and msg.get("session_id"):
                        onid = str(msg.get("owner_node_id") or req.get("owner_node_id") or peer.node_id).strip()
                        orig = str(msg.get("origin_node_id") or peer.node_id).strip()
                        if onid == local_ident.node_id or onid != peer.node_id or await asyncio.to_thread(st.is_revoked, onid):
                            return 403, {"error": "spoofed owner_node_id"}
                        if orig == local_ident.node_id:
                            return 403, {"error": "spoofed origin_node_id"}
                        await asyncio.to_thread(
                            st.record_message,
                            str(msg["client_msg_id"]),
                            session_id=str(msg["session_id"]),
                            owner_node_id=onid,
                            origin_node_id=orig,
                            role=str(msg.get("role") or "user"),
                            content=str(msg.get("content") or ""),
                            status=str(msg.get("status") or "delivered"),
                            reply_text=msg.get("reply_text"),
                            lamport_ts=max(0, int(msg.get("lamport_ts") or 0)),
                        )
                elif ev_type == "mesh.session_handed_off" and req.get("session_id"):
                    sid = str(req.get("session_id") or "").strip()
                    from_nid = str(req.get("from_node_id") or "").strip()
                    to_nid = str(req.get("to_node_id") or "").strip()
                    if (
                        sid
                        and from_nid
                        and to_nid
                        and from_nid != local_ident.node_id
                        and to_nid != local_ident.node_id
                        and not await asyncio.to_thread(st.is_revoked, to_nid)
                    ):
                        if peer.node_id not in {from_nid, to_nid}:
                            return 403, {"error": "spoofed session handoff event"}
                        lts = max(0, int(req.get("lamport_ts") or 0))
                        await asyncio.to_thread(
                            st.transfer_session_owner,
                            sid,
                            to_nid,
                            mesh_project_id=str(req["mesh_project_id"]) if req.get("mesh_project_id") else None,
                            lamport_ts=lts if lts > 0 else None,
                            expected_prev_owner_node_id=from_nid,
                        )
                coord.publish_local_event(sanitized_ev)
                return 200, {"ok": True}

            # /api/mesh/revocations & /api/mesh/peers/introduce
            if clean_path == "/api/mesh/revocations" and clean_method == "POST":
                target_nid = str(req.get("node_id") or "").strip()
                if not target_nid:
                    return 400, {"error": "node_id is required"}
                raw_lts = req.get("lamport_ts", 0)
                if isinstance(raw_lts, bool):
                    return 400, {"error": "invalid lamport_ts"}
                try:
                    lamport_ts = int(raw_lts)
                except (TypeError, ValueError):
                    return 400, {"error": "invalid lamport_ts"}
                if lamport_ts < 0:
                    return 400, {"error": "lamport_ts must be non-negative"}
                changed = await asyncio.to_thread(
                    st.apply_revocation,
                    target_nid,
                    revoked_by_node_id=peer.node_id,
                    reason=str(req.get("reason") or ""),
                    lamport_ts=lamport_ts,
                )
                if changed:
                    await coord.apply_local_peer_teardown(target_nid)
                return 200, {"ok": True, "applied": changed}

            if clean_path == "/api/mesh/peers/introduce" and clean_method == "POST":
                res, status, err_msg = await coord.handle_peer_introduction(
                    introducer_peer=peer,
                    payload=req,
                )
                if status == 200 and res is not None:
                    return 200, res
                return status, {"error": err_msg or "introduction_failed"}

            if clean_path == "/api/mesh/continuity/push" and clean_method == "POST":
                from openprogram.operations.mesh.continuity import get_mesh_continuity_hub

                if len(json.dumps(req, separators=(",", ":"), ensure_ascii=False).encode("utf-8")) > 80 * 1024:
                    return 413, {"error": "continuity push payload too large"}
                c_kind = str(req.get("kind") or "").strip().lower()
                if c_kind not in {"presence", "lease", "clipboard", "resource_lease", "runtime_snapshot"}:
                    return 400, {"error": "unsupported continuity push kind"}
                c_data = req.get("data")
                if not isinstance(c_data, dict):
                    return 400, {"error": "data must be an object"}
                c_res = await asyncio.to_thread(
                    get_mesh_continuity_hub().apply_remote_push,
                    peer.node_id,
                    kind=c_kind,
                    data=c_data,
                    deleted=bool(req.get("deleted", False)),
                    allowed_permissions=peer.permissions,
                )
                return 200, {"ok": True, **c_res}

            if clean_path == "/api/mesh/continuity/ports" and clean_method == "POST":
                from openprogram.operations.mesh.continuity import collect_listening_ports

                return 200, {"ports": await asyncio.to_thread(collect_listening_ports, st)}

            if clean_path == "/api/mesh/search/federated" and clean_method == "POST":
                raw_limit = req.get("limit")
                try:
                    eff_limit = max(1, min(100, int(20 if raw_limit is None else raw_limit)))
                except (TypeError, ValueError):
                    return 400, {"error": "invalid limit"}
                raw_kinds = req.get("kinds")
                kinds = [str(k).strip().lower() for k in raw_kinds] if isinstance(raw_kinds, list) else None
                try:
                    res = await coord.federated_search(
                        str(req.get("query") or ""),
                        kinds=kinds,
                        limit=eff_limit,
                        include_peers=False,
                        for_peer=True,
                        allowed_permissions=peer.permissions,
                    )
                except PermissionError as exc:
                    return 403, {"error": str(exc)}
                except ValueError as exc:
                    return 400, {"error": str(exc)}
                return 200, res

            if (
                len(parts) == 6
                and parts[:3] == ["api", "mesh", "projects"]
                and parts[4] == "git-bundle"
                and parts[5] in {"export", "import"}
                and clean_method == "POST"
            ):
                from urllib.parse import unquote as _unquote
                from openprogram.operations.mesh.remote_ops import (
                    export_local_git_bundle,
                    import_local_git_bundle,
                )

                proj_id = _unquote(parts[3])
                if len(json.dumps(req, separators=(",", ":"), ensure_ascii=False).encode("utf-8")) > 2 * 1024 * 1024:
                    return 413, {"error": "git bundle payload too large"}
                if parts[5] == "export":
                    raw_mc = req.get("max_commits", 32)
                    if isinstance(raw_mc, bool):
                        return 400, {"error": "invalid max_commits"}
                    b_res = await asyncio.to_thread(
                        export_local_git_bundle,
                        st,
                        project_id=proj_id,
                        base_ref=str(req.get("base_ref") or ""),
                        max_commits=int(raw_mc or 32),
                        origin_node_id=peer.node_id,
                    )
                    return 200, b_res
                i_res = await asyncio.to_thread(
                    import_local_git_bundle,
                    st,
                    project_id=proj_id,
                    bundle_b64=str(req.get("bundle_b64") or ""),
                    target_branch=str(req.get("target_branch") or ""),
                    origin_node_id=peer.node_id,
                )
                return 200, i_res

            # /api/mesh/projects & /api/mesh/sessions
            if clean_path == "/api/mesh/projects" and clean_method == "GET":
                return 200, {"projects": await asyncio.to_thread(st.list_unified_projects)}
            if clean_path == "/api/mesh/sessions" and clean_method == "GET":
                return 200, {"sessions": await asyncio.to_thread(st.list_unified_sessions)}

            return 404, {"error": "relay_rpc_route_not_found"}
        except PermissionError as exc:
            err_txt = str(exc)
            status_code = 409 if "lease conflict" in err_txt.lower() else 403
            return status_code, {"error": err_txt}
        except FileNotFoundError as exc:
            return 404, {"error": str(exc)}
        except (ValueError, KeyError, RuntimeError) as exc:
            return 400, {"error": str(exc)}
        except Exception:
            _log.warning("unexpected relay RPC dispatch error on %s %s", clean_method, clean_path, exc_info=True)
            return 500, {"error": "relay_dispatch_error"}

    return _dispatch


def bootstrap_mesh_relay_rpc(
    coord: MeshCoordinator,
    *,
    broker: MeshRelayBroker | None = None,
    loop: asyncio.AbstractEventLoop | None = None,
    register_global_hook: bool = True,
) -> MeshRelayRpcChannel:
    """Attach a live E2EE ``MeshRelayRpcChannel`` + local dispatch onto *coord* and host backend hook."""
    st = coord.store()
    ident = st.get_identity()
    existing = coord.get_relay_rpc()
    if (
        isinstance(existing, MeshRelayRpcChannel)
        and existing.node_id == ident.node_id
        and existing.mesh_id == ident.mesh_id
        and (broker is None or existing.broker is broker)
    ):
        chan = existing
        if chan._local_dispatch is None:
            chan._local_dispatch = build_local_mesh_relay_dispatch(coord)
    else:
        chan = MeshRelayRpcChannel(
            node_id=ident.node_id,
            mesh_id=ident.mesh_id,
            broker=broker,
            store=st,
            local_dispatch=build_local_mesh_relay_dispatch(coord),
        )
        coord.set_relay_rpc(chan)

    chan.sync_peer_keys_from_broker()
    eff_loop = loop
    if eff_loop is None:
        with contextlib.suppress(RuntimeError):
            eff_loop = asyncio.get_running_loop()
    if eff_loop is not None and not eff_loop.is_closed():
        chan.start(eff_loop)

    if register_global_hook:
        from openprogram.host.backend.mesh import register_mesh_subagent_runner

        def _safe_sync_hook(
            node_id: str,
            method: str,
            path: str,
            body: dict[str, Any] | None,
            timeout_s: float,
        ) -> tuple[int, dict[str, Any]] | None:
            try:
                return chan.call_peer_sync(node_id, method, path, body, timeout_s=timeout_s)
            except PermissionError as exc:
                return 403, {"error": str(exc)}
            except (ConnectionError, TimeoutError, ValueError, RuntimeError):
                return None

        def _mesh_subagent_hook(
            node_id: str,
            prompt: str,
            session_id: str,
            project_id: str,
            agent_name: str,
            *,
            timeout_s: float = 300.0,
            on_frame: Any = None,
        ) -> dict[str, Any]:
            from openprogram.operations.mesh.turn_stream import get_mesh_turn_stream_broker

            with chan._lock:
                target_loop = chan._loop
            if target_loop is None or target_loop.is_closed():
                raise RuntimeError("mesh relay RPC event loop is not active")
            try:
                running_loop = asyncio.get_running_loop()
            except RuntimeError:
                running_loop = None
            if running_loop is target_loop:
                raise RuntimeError("cannot block mesh relay RPC event loop with synchronous subagent call")

            peer = st.get_peer(node_id)
            if peer is None or peer.status == "revoked" or st.is_revoked(node_id):
                raise PermissionError(f"unknown or revoked peer node {node_id!r}")
            if "send_messages" not in peer.permissions:
                raise PermissionError(f"peer {node_id!r} lacks send_messages permission")

            prefixed_prompt = f"[Delegated Subagent ({agent_name})]\n\n{prompt}" if agent_name else prompt
            eff_timeout = max(5.0, min(600.0, float(timeout_s or 300.0)))

            async def _run_turn() -> dict[str, Any]:
                return await get_mesh_turn_stream_broker().dispatch_streaming_turn(
                    coord,
                    session_id=session_id,
                    content=prefixed_prompt,
                    target_node_id=node_id,
                    project_id=project_id or "default",
                    on_frame=on_frame if callable(on_frame) else None,
                )

            fut = asyncio.run_coroutine_threadsafe(_run_turn(), target_loop)
            try:
                return fut.result(timeout=eff_timeout)
            finally:
                if not fut.done():
                    fut.cancel()

        register_mesh_relay_rpc_hook(_safe_sync_hook)
        register_mesh_subagent_runner(_mesh_subagent_hook)
    return chan


__all__ = [
    "LocalRelayDispatch",
    "MeshRelayRpcChannel",
    "MeshWsActionDispatcherHook",
    "allowed_permission_for_ws_action",
    "bootstrap_mesh_relay_rpc",
    "build_local_mesh_relay_dispatch",
    "dispatch_mesh_ws_action",
    "get_mesh_ws_action_dispatcher",
    "register_mesh_ws_action_dispatcher",
    "required_permission_for_mesh_path",
    "sanitize_ws_action_cmd",
]
