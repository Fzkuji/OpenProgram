"""Live Multi-Computer Unified OS Fabric routes: E2EE relay, multiplayer PTY, Merkle sync, tunnels, presence & clipboard."""
from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import hashlib
import json
import logging
from pathlib import Path
import re
import time
from typing import Any
from urllib.parse import quote as _quote, urlsplit
import uuid

from fastapi import APIRouter, FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, Response, StreamingResponse

from openprogram.interfaces.server.routes.identity.mesh import (
    _BadMeshInput,
    _parse_finite_float,
    _parse_int,
    _read_json_obj,
    _require_operator,
    _require_peer_or_operator,
)
from openprogram.operations.mesh.continuity import ask_listening_ports, get_mesh_continuity_hub
from openprogram.operations.mesh.coordinator import (
    MESH_PATH_HEADER,
    MeshCoordinator,
    MeshCoordinatorError,
    get_mesh_coordinator,
)
from openprogram.operations.mesh.port_tunnel import (
    _MAX_PROXY_BODY_BYTES,
    _hash_tunnel_token,
    get_mesh_port_tunnel_manager,
)
from openprogram.operations.mesh.pty_bridge import get_mesh_pty_manager
from openprogram.operations.mesh.remote_ops import _resolve_local_project_root, audit_denied_remote_op
from openprogram.operations.mesh.transport import open_for_pairing
from openprogram.operations.mesh.workspace_sync import (
    MeshSyncError,
    apply_remote_sync_items,
    build_snapshot_with_cdc,
    diff_sync_conflict,
    fetch_chunk_via_relay_rpc,
    find_missing_project_chunks,
    list_sync_conflicts,
    read_or_materialize_peer_chunk,
    read_verified_chunk,
    reconcile_sync_pair_remote,
    refused_sync_files,
    resolve_sync_conflict,
    store_chunk,
    subscribe_sync_events,
    sync_all_workspace_pairs,
    unsubscribe_sync_events,
)
from openprogram.state.authority import SCOPED_SPEAKER_KINDS, authority_has_scope
from openprogram.host._platform.lean_imports import on_use

# Imported where first used: binding the Worker's port does not load an HTTP client.
httpx = on_use("httpx")


def get_mesh_relay_broker():
    """The relay broker, loaded on first use: its end-to-end encryption loads
    cryptography, which the Worker need not load to bind."""
    from openprogram.operations.mesh.relay_tunnel import get_mesh_relay_broker as broker

    return broker()

_log = logging.getLogger(__name__)
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_SAFE_CHUNK_RE = re.compile(r"^[0-9a-f]{64}$")
_MAX_CHUNK_UPLOAD_BYTES = 4 * 1024 * 1024
#: The first look for computers waits this long: they answer the announcement it sends.
_FIRST_ANSWERS_SECONDS = 1.0


def _valid_safe_id(val: str) -> bool:
    return bool(val) and ".." not in val and _SAFE_ID_RE.fullmatch(val) is not None


def _load_p2p():
    from openprogram.operations.mesh.p2p_udp import P2PUDPTransport
    from openprogram.operations.mesh.relay_rpc import bootstrap_mesh_relay_rpc

    return P2PUDPTransport, bootstrap_mesh_relay_rpc


async def _ensure_p2p(coord: MeshCoordinator, loop: asyncio.AbstractEventLoop):
    """The relay channel and the direct UDP transport, opened if the mesh was not in use yet."""
    # Off the loop: the first caller loads the mesh's cryptography.
    P2PUDPTransport, bootstrap_mesh_relay_rpc = await asyncio.to_thread(_load_p2p)
    await open_for_pairing()
    rpc = coord.get_relay_rpc()
    if rpc is None:
        rpc = bootstrap_mesh_relay_rpc(coord, loop=loop, register_global_hook=True)
    p2p = rpc.get_p2p_transport() if hasattr(rpc, "get_p2p_transport") else None
    if p2p is None:
        p2p = P2PUDPTransport(rpc)
        rpc.attach_p2p_transport(p2p)
    return rpc, p2p


def _is_scoped_key(actor: dict[str, Any] | None) -> bool:
    return (
        isinstance(actor, dict)
        and actor.get("speaker_kind") in SCOPED_SPEAKER_KINDS
        and "*" not in (actor.get("scopes") or ())
    )


def _is_ws_owner(auth: dict[str, Any] | None) -> bool:
    if not isinstance(auth, dict) or auth.get("speaker_kind") == "mesh_peer":
        return False
    return (
        auth.get("speaker_kind") == "owner"
        or auth.get("authority_tier") == "owner"
        or auth.get("role") == "owner"
        or "*" in (auth.get("scopes") or ())
    )


def _ws_authority(ws: WebSocket) -> dict[str, Any] | None:
    state = ws.scope.get("state")
    if isinstance(state, dict):
        auth = state.get("authority")
        if isinstance(auth, dict):
            return auth
    return None


def _resolve_project_workdir(coord: MeshCoordinator, project_id: str, owner_node_id: str) -> Path:
    _proj, root = _resolve_local_project_root(coord.store(), project_id)
    return root


async def _stop_socket_tasks(tasks: tuple[asyncio.Task[Any], ...], leave: Any) -> None:
    """End a relay socket: ``leave()`` takes it off the broker first, so a cancellation of
    the handler while its reader and writer stop cannot skip that. They are awaited with
    ``asyncio.wait``, which passes the handler's own cancellation on; ``gather`` would
    raise a stopped task's CancelledError in its place, which the server cannot tell
    from a crash."""
    leave()
    for task in tasks:
        task.cancel()
    await asyncio.wait(tasks)
    for task in tasks:
        if not task.cancelled() and task.exception() is not None:
            _log.debug("mesh socket task ended with an error", exc_info=task.exception())


def register(app: FastAPI, *, coordinator: MeshCoordinator | None = None) -> None:
    """Mount Wave 21A live multi-computer unified OS fabric routes."""
    router = APIRouter(tags=["mesh"])

    def _coord() -> MeshCoordinator:
        if coordinator is not None:
            return coordinator
        attached = getattr(app.state, "mesh_coordinator", None)
        return attached if isinstance(attached, MeshCoordinator) else get_mesh_coordinator()

    _relay_connect_lock: asyncio.Lock | None = None
    _relay_connect_lock_loop: asyncio.AbstractEventLoop | None = None

    def _get_relay_lock() -> asyncio.Lock:
        nonlocal _relay_connect_lock, _relay_connect_lock_loop
        loop = asyncio.get_running_loop()
        if _relay_connect_lock is None or _relay_connect_lock_loop is not loop:
            _relay_connect_lock = asyncio.Lock()
            _relay_connect_lock_loop = loop
        return _relay_connect_lock

    # ── 1. Zero-Config E2EE NAT Relay WebSocket ──────────────────────────

    @router.get("/api/mesh/relays")
    async def list_mesh_relays(request: Request):
        _actor, err = _require_operator(request, required_scope="mesh:read")
        if err is not None:
            return err
        coord = _coord()
        persisted = await asyncio.to_thread(coord.store().list_relay_endpoints, active_only=True)
        connected = get_mesh_relay_broker().list_connected()
        return JSONResponse({"relays": persisted, "connected_nodes": connected})

    @router.post("/api/mesh/relays")
    async def register_mesh_relay(request: Request):
        _actor, err = _require_operator(request, required_scope="mesh:admin")
        if err is not None:
            return err
        body, perr = await _read_json_obj(request)
        if perr is not None:
            return perr
        assert body is not None
        try:
            rtt = _parse_finite_float(body.get("rtt_ms"), 0.0, minimum=0.0, maximum=60_000.0)
            row = await asyncio.to_thread(
                _coord().store().upsert_relay_endpoint,
                str(body.get("relay_id") or f"rly_{uuid.uuid4().hex[:10]}"),
                relay_url=str(body.get("relay_url") or ""),
                pubkey_b64=str(body.get("pubkey_b64") or ""),
                region=str(body.get("region") or "default"),
                rtt_ms=rtt,
                active=bool(body.get("active", True)),
            )
        except (ValueError, _BadMeshInput) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return JSONResponse({"relay": row})

    @router.websocket("/api/mesh/tunnel/connect")
    async def ws_mesh_tunnel_connect(websocket: WebSocket):
        coord = _coord()
        auth = _ws_authority(websocket)
        ident = await asyncio.to_thread(coord.store().get_identity)
        if isinstance(auth, dict) and auth.get("speaker_kind") == "mesh_peer":
            node_id = str(auth.get("peer_node_id") or "").strip()
            mesh_id = str(auth.get("peer_mesh_id") or ident.mesh_id)
            if not node_id or await asyncio.to_thread(coord.store().is_revoked, node_id):
                await websocket.close(code=4403)
                return
        elif _is_ws_owner(auth):
            req_nid = str(websocket.query_params.get("node_id") or ident.node_id).strip()
            if req_nid != ident.node_id:
                await websocket.close(code=4403)
                return
            node_id = ident.node_id
            mesh_id = ident.mesh_id
        else:
            await websocket.close(code=4401)
            return

        pubkey_b64 = str(websocket.query_params.get("pubkey_b64") or "")
        await websocket.accept()
        broker = get_mesh_relay_broker()
        q = broker.register_node(node_id, mesh_id=mesh_id, pubkey_b64=pubkey_b64)
        await websocket.send_json({
            "type": "relay.ready",
            "node_id": node_id,
            "mesh_id": mesh_id,
            "peers": broker.list_mesh_peers(mesh_id),
        })

        async def _writer() -> None:
            while True:
                ev = await q.get()
                await websocket.send_json(ev)
                if ev.get("type") == "relay.disconnected":
                    break

        async def _reader() -> None:
            while True:
                msg = await websocket.receive_json()
                if not isinstance(msg, dict):
                    continue
                if msg.get("type") == "ping":
                    await websocket.send_json({"type": "pong"})
                    continue
                if msg.get("type") == "relay.ping":
                    await websocket.send_json({"type": "relay.pong", "ts": msg.get("ts")})
                    continue
                if msg.get("type") == "peers.list":
                    await websocket.send_json({"type": "relay.peers", "peers": broker.list_mesh_peers(mesh_id)})
                    continue
                if msg.get("type") == "relay.announce":
                    from openprogram.operations.mesh.relay_tunnel import E2EECryptoSession

                    ann = msg.get("key_announcement")
                    if (
                        isinstance(ann, dict)
                        and str(ann.get("node_id") or "").strip() == node_id
                        and str(ann.get("mesh_id") or "").strip() == mesh_id
                    ):
                        peer_rec = await asyncio.to_thread(coord.store().get_peer, node_id)
                        pinned_static = (
                            str(getattr(peer_rec, "static_ed25519_pub_b64", "") or "").strip()
                            if peer_rec is not None
                            else ""
                        )
                        pinned_epoch = (
                            max(0, int(getattr(peer_rec, "key_epoch", 0) or 0))
                            if peer_rec is not None
                            else 0
                        )
                        raw_ep = ann.get("key_epoch")
                        ann_ep = raw_ep if isinstance(raw_ep, int) and not isinstance(raw_ep, bool) else 0
                        if (
                            E2EECryptoSession.verify_key_announcement(
                                ann,
                                expected_node_id=node_id,
                                expected_mesh_id=mesh_id,
                                expected_static_pubkey_b64=pinned_static or None,
                            )
                            and ann_ep >= pinned_epoch
                            and broker.update_key_announcement(node_id, ann)
                        ):
                            broker.broadcast_peer_online(node_id)
                    continue
                env = msg.get("envelope") if isinstance(msg.get("envelope"), dict) else msg
                try:
                    delivered = broker.forward_frame(node_id, env)
                    await websocket.send_json({"type": "relay.ack", "delivered": delivered, "seq": env.get("seq")})
                except (PermissionError, ValueError) as exc:
                    await websocket.send_json({"type": "relay.error", "error": str(exc)})

        w_task = asyncio.create_task(_writer())
        r_task = asyncio.create_task(_reader())
        try:
            done, _pending = await asyncio.wait({w_task, r_task}, return_when=asyncio.FIRST_COMPLETED)
            for d_task in done:
                exc = None if d_task.cancelled() else d_task.exception()
                if exc is not None and not isinstance(exc, WebSocketDisconnect):
                    raise exc
        except WebSocketDisconnect:
            pass
        finally:
            await _stop_socket_tasks((w_task, r_task), lambda: broker.disconnect_node(node_id, queue=q))

    @router.websocket("/api/mesh/relays/federate")
    async def ws_mesh_relay_federate(websocket: WebSocket):
        coord = _coord()
        auth = _ws_authority(websocket)
        expected_mesh_id: str | None = None
        if isinstance(auth, dict) and auth.get("speaker_kind") == "mesh_peer":
            peer_nid = str(auth.get("peer_node_id") or "").strip()
            if not peer_nid or await asyncio.to_thread(coord.store().is_revoked, peer_nid):
                await websocket.close(code=4403)
                return
            peer_rec = await asyncio.to_thread(coord.store().get_peer, peer_nid)
            if peer_rec is None or "relay_federation" not in getattr(peer_rec, "permissions", ()):
                if peer_rec is None or "tunnel" not in getattr(peer_rec, "permissions", ()):
                    await websocket.close(code=4403)
                    return
            # Derive federated peer relay ID strictly server-side so peers cannot spoof/hijack ?relay_id=
            raw_rid = f"peer_{peer_nid}"
            ident = await asyncio.to_thread(coord.store().get_identity)
            expected_mesh_id = str(auth.get("peer_mesh_id") or ident.mesh_id).strip()
        elif _is_ws_owner(auth) or (isinstance(auth, dict) and authority_has_scope(auth, "mesh:admin")):
            default_rid = f"fed_{uuid.uuid4().hex[:10]}"
            raw_rid = str(websocket.query_params.get("relay_id") or default_rid).strip()
        else:
            await websocket.close(code=4401)
            return

        broker = get_mesh_relay_broker()
        if not _valid_safe_id(raw_rid) or raw_rid == broker.relay_id:
            await websocket.close(code=4400)
            return
        try:
            q = broker.register_federated_relay(raw_rid, replace=False)
        except ValueError:
            await websocket.close(code=4409)
            return
        await websocket.accept()
        await websocket.send_json({"type": "relay.fed_ready", "relay_id": broker.relay_id})

        async def _fed_writer() -> None:
            while True:
                pkt = await q.get()
                await websocket.send_json(pkt)

        async def _fed_reader() -> None:
            while True:
                msg = await websocket.receive_json()
                if not isinstance(msg, dict):
                    continue
                if msg.get("type") == "ping":
                    await websocket.send_json({"type": "pong"})
                    continue
                if msg.get("type") == "relay.federated":
                    try:
                        broker.forward_federated_frame(raw_rid, msg, expected_mesh_id=expected_mesh_id)
                    except (PermissionError, ValueError) as exc:
                        await websocket.send_json({"type": "relay.error", "error": str(exc)})

        w_task = asyncio.create_task(_fed_writer())
        r_task = asyncio.create_task(_fed_reader())
        try:
            done, _pending = await asyncio.wait({w_task, r_task}, return_when=asyncio.FIRST_COMPLETED)
            for d_task in done:
                exc = None if d_task.cancelled() else d_task.exception()
                if exc is not None and not isinstance(exc, WebSocketDisconnect):
                    raise exc
        except WebSocketDisconnect:
            pass
        finally:
            await _stop_socket_tasks((w_task, r_task), lambda: broker.unregister_federated_relay(raw_rid, queue=q))

    # ── 2. Cross-Node Multiplayer Streaming PTY ──────────────────────────

    @router.post("/api/mesh/nodes/{node_id}/pty")
    async def post_mesh_pty(node_id: str, request: Request):
        if not _valid_safe_id(node_id):
            return JSONResponse({"error": "invalid node_id"}, status_code=400)
        coord = _coord()
        actor, peer, err = await _require_peer_or_operator(
            request,
            coord,
            peer_permission="pty_attach",
            operator_scope="mesh:admin",
        )
        if err is not None:
            return err
        assert actor is not None
        if peer is None and _is_scoped_key(actor):
            return JSONResponse({"error": "host_operator_required"}, status_code=403)
        st = coord.store()
        ident = await asyncio.to_thread(st.get_identity)
        if peer is not None and node_id != ident.node_id:
            await asyncio.to_thread(
                audit_denied_remote_op,
                "pty_spawn",
                origin_node_id=peer.node_id,
                detail="transitive peer PTY spawn forbidden",
            )
            return JSONResponse({"error": "transitive_pty_relay_forbidden"}, status_code=403)

        body, perr = await _read_json_obj(request)
        if perr is not None:
            return perr
        assert body is not None
        pid = str(body.get("project_id") or "").strip()
        if not pid:
            return JSONResponse({"error": "project_id is required"}, status_code=400)
        try:
            cols = _parse_int(body.get("cols"), 120, minimum=20, maximum=400)
            rows = _parse_int(body.get("rows"), 32, minimum=5, maximum=200)
        except _BadMeshInput as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        raw_cmd = body.get("command")
        if peer is not None and raw_cmd is not None:
            if not isinstance(raw_cmd, list) or not raw_cmd:
                return JSONResponse({"error": "command must be a non-empty list"}, status_code=400)
            if "remote_exec" not in peer.permissions:
                await asyncio.to_thread(
                    audit_denied_remote_op,
                    "pty_spawn",
                    origin_node_id=peer.node_id,
                    detail="custom PTY command requires remote_exec permission",
                )
                return JSONResponse({"error": "peer_missing_remote_exec_permission"}, status_code=403)
        cmd = [str(x) for x in raw_cmd] if isinstance(raw_cmd, list) and raw_cmd else None

        if node_id == ident.node_id:
            try:
                rec = await get_mesh_pty_manager().spawn_session(
                    project_id=pid,
                    command=cmd,
                    cols=cols,
                    rows=rows,
                    created_by_node_id=peer.node_id if peer is not None else ident.node_id,
                    store=st,
                )
                from openprogram.state.audit_chain import get_audit_chain_store

                await asyncio.to_thread(
                    get_audit_chain_store().append,
                    category="mesh",
                    action="mesh.pty.spawned",
                    outcome="success",
                    actor_principal=actor.get("principal_id") if isinstance(actor, dict) else None,
                    resource=rec["pty_id"],
                    metadata={"project_id": pid, "command": cmd[0] if cmd else "default", "node_id": node_id},
                )
                return JSONResponse({"pty": rec}, status_code=201)
            except FileNotFoundError as exc:
                return JSONResponse({"error": str(exc)}, status_code=404)
            except (RuntimeError, ValueError) as exc:
                return JSONResponse({"error": str(exc)}, status_code=400)

        target_peer = await asyncio.to_thread(st.get_peer, node_id)
        if target_peer is None:
            return JSONResponse({"error": "peer_not_found"}, status_code=404)
        route = target_peer.active_route or (target_peer.routes[0] if target_peer.routes else None)
        relay_rpc = coord.get_relay_rpc() if hasattr(coord, "get_relay_rpc") else None
        pty_body = {"project_id": pid, "command": cmd, "cols": cols, "rows": rows}
        if route and target_peer.outbound_token:
            try:
                async with coord._make_client(route, token=target_peer.outbound_token, timeout_s=10.0) as cli:
                    r = await cli.post(
                        f"/api/mesh/nodes/{_quote(node_id, safe='')}/pty",
                        json=pty_body,
                    )
                    return JSONResponse(r.json(), status_code=r.status_code)
            except Exception:
                if relay_rpc is None:
                    return JSONResponse({"error": "peer_unreachable"}, status_code=502)
        if relay_rpc is not None:
            try:
                st_code, payload = await relay_rpc.call_peer(
                    node_id,
                    "POST",
                    f"/api/mesh/nodes/{_quote(node_id, safe='')}/pty",
                    pty_body,
                    timeout_s=10.0,
                )
                return JSONResponse(payload, status_code=st_code)
            except Exception:
                _log.debug("P2P PTY spawn RPC failed for %s", node_id, exc_info=True)
        return JSONResponse({"error": "peer_unreachable"}, status_code=502)

    @router.get("/api/mesh/pty")
    async def list_mesh_ptys(request: Request, node_id: str = "", status: str = ""):
        _actor, err = _require_operator(request, required_scope="mesh:read")
        if err is not None:
            return err
        rows = await asyncio.to_thread(
            _coord().store().list_pty_sessions,
            owner_node_id=node_id.strip() or None,
            status=status.strip() or None,
        )
        return JSONResponse({"ptys": rows})

    @router.delete("/api/mesh/pty/{pty_id}")
    async def delete_mesh_pty(pty_id: str, request: Request):
        if not _valid_safe_id(pty_id):
            return JSONResponse({"error": "invalid pty_id"}, status_code=400)
        _actor, err = _require_operator(request, required_scope="mesh:admin")
        if err is not None:
            return err
        mgr = get_mesh_pty_manager()
        closed = await mgr.close_session(pty_id, store=_coord().store())
        if closed is None:
            return JSONResponse({"error": "pty_not_found"}, status_code=404)
        return JSONResponse({"pty": closed})

    @router.websocket("/api/mesh/nodes/{node_id}/pty/{pty_id}")
    async def ws_mesh_pty_attach(websocket: WebSocket, node_id: str, pty_id: str):
        if not _valid_safe_id(node_id) or not _valid_safe_id(pty_id):
            await websocket.close(code=4400)
            return
        coord = _coord()
        st = coord.store()
        ident = await asyncio.to_thread(st.get_identity)
        auth = _ws_authority(websocket)
        if node_id != ident.node_id:
            if not _is_ws_owner(auth):
                code = 4403 if isinstance(auth, dict) and auth.get("speaker_kind") == "mesh_peer" else 4401
                await websocket.close(code=code)
                return
            target_peer = await asyncio.to_thread(st.get_peer, node_id)
            if target_peer is None:
                await websocket.close(code=4404)
                return
            if await asyncio.to_thread(st.is_revoked, node_id) or target_peer.status == "revoked":
                await websocket.close(code=4403)
                return
            rpc = coord.get_relay_rpc() if hasattr(coord, "get_relay_rpc") else None
            if rpc is None:
                await websocket.close(code=4502)
                return

            await websocket.accept()
            pty_base = f"/api/mesh/nodes/{_quote(node_id, safe='')}/pty/{_quote(pty_id, safe='')}"

            async def _forward_frame(frame: dict[str, Any]) -> None:
                await websocket.send_json(frame)

            async def _run_remote_stream() -> None:
                try:
                    await rpc.call_peer_stream(
                        node_id,
                        "POST",
                        f"{pty_base}/stream",
                        {},
                        on_frame=_forward_frame,
                        idle_timeout_s=65.0,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    _log.debug("remote PTY P2P stream ended for %s/%s: %s", node_id, pty_id, exc)
                    try:
                        await websocket.send_json({"type": "pty.error", "error": str(exc)})
                    except Exception:
                        _log.debug("websocket send_json skipped on closed remote PTY WS", exc_info=True)

            stream_task = asyncio.create_task(_run_remote_stream())
            try:
                while True:
                    msg = await websocket.receive_json()
                    if not isinstance(msg, dict):
                        continue
                    mtype = str(msg.get("type") or "")
                    if mtype == "input":
                        if "data_b64" in msg:
                            raw_b64 = str(msg["data_b64"])
                            if len(raw_b64) > 90_000:
                                await websocket.send_json({"type": "pty.error", "error": "input_too_large"})
                                continue
                            payload = {"data_b64": raw_b64}
                        else:
                            raw_text = str(msg.get("data") or "")
                            if len(raw_text.encode("utf-8", errors="ignore")) > 65_536:
                                await websocket.send_json({"type": "pty.error", "error": "input_too_large"})
                                continue
                            payload = {"data": raw_text}
                        st_c, res_d = await rpc.call_peer(node_id, "POST", f"{pty_base}/input", payload, timeout_s=6.0)
                        if st_c >= 400:
                            await websocket.send_json({"type": "pty.error", "error": str(res_d.get("error") or st_c)})
                    elif mtype == "resize":
                        cols_v = msg.get("cols", 120)
                        rows_v = msg.get("rows", 32)
                        if isinstance(cols_v, bool) or isinstance(rows_v, bool):
                            await websocket.send_json({"type": "pty.error", "error": "cols and rows must be integers"})
                            continue
                        st_c, res_d = await rpc.call_peer(
                            node_id,
                            "POST",
                            f"{pty_base}/resize",
                            {"cols": int(cols_v), "rows": int(rows_v)},
                            timeout_s=6.0,
                        )
                        if st_c >= 400:
                            await websocket.send_json({"type": "pty.error", "error": str(res_d.get("error") or st_c)})
                    elif mtype == "close":
                        await rpc.call_peer(node_id, "DELETE", pty_base, None, timeout_s=6.0)
                        break
            except WebSocketDisconnect:
                pass
            finally:
                stream_task.cancel()
                try:
                    await stream_task
                except (asyncio.CancelledError, Exception):
                    _log.debug("remote PTY stream cleanup done for %s/%s", node_id, pty_id)
            return

        peer_nid: str | None = None
        if isinstance(auth, dict) and auth.get("speaker_kind") == "mesh_peer":
            peer_nid = str(auth.get("peer_node_id") or "").strip()
            peer = await asyncio.to_thread(st.get_peer, peer_nid)
            if (
                not peer_nid
                or peer is None
                or await asyncio.to_thread(st.is_revoked, peer_nid)
                or "pty_attach" not in peer.permissions
            ):
                await websocket.close(code=4403)
                return
            sess_rec = await asyncio.to_thread(st.get_pty_session, pty_id)
            if sess_rec is None:
                await websocket.close(code=4404)
                return
            if str(sess_rec.get("created_by_node_id") or "") != peer_nid:
                await websocket.close(code=4403)
                return
        elif _is_ws_owner(auth):
            pass
        else:
            await websocket.close(code=4401)
            return

        mgr = get_mesh_pty_manager()
        try:
            vid, replay, q = mgr.attach(pty_id, peer_node_id=peer_nid)
        except KeyError:
            await websocket.close(code=4404)
            return

        await websocket.accept()
        if replay:
            await websocket.send_json(
                {"type": "pty.replay", "pty_id": pty_id, "data_utf8": replay.decode("utf-8", errors="replace")}
            )

        async def _writer() -> None:
            while True:
                ev = await q.get()
                await websocket.send_json(ev)
                if ev.get("type") in {"pty.closed", "pty.revoked"}:
                    break

        w_task = asyncio.create_task(_writer())
        try:
            while True:
                msg = await websocket.receive_json()
                if not isinstance(msg, dict):
                    continue
                mtype = str(msg.get("type") or "")
                try:
                    if mtype == "input":
                        if "data_b64" in msg:
                            raw_in = base64.b64decode(str(msg["data_b64"]).encode("ascii"), validate=True)
                        else:
                            raw_in = str(msg.get("data") or "").encode("utf-8")
                        mgr.write_input(pty_id, raw_in)
                    elif mtype == "resize":
                        cols_v = msg.get("cols", 120)
                        rows_v = msg.get("rows", 32)
                        if isinstance(cols_v, bool) or isinstance(rows_v, bool):
                            raise ValueError("cols and rows must be integers")
                        mgr.resize(pty_id, int(cols_v), int(rows_v))
                    elif mtype == "close":
                        sess_rec = await asyncio.to_thread(st.get_pty_session, pty_id)
                        if peer_nid is not None and (sess_rec is None or str(sess_rec.get("created_by_node_id") or "") != peer_nid):
                            await websocket.send_json({"type": "pty.error", "error": "forbidden: cannot close another principal's PTY"})
                            continue
                        await mgr.close_session(pty_id)
                        break
                except (binascii.Error, ValueError, KeyError, TypeError, RuntimeError) as exc:
                    await websocket.send_json({"type": "pty.error", "error": str(exc)})
        except WebSocketDisconnect:
            pass
        finally:
            w_task.cancel()
            mgr.detach(pty_id, vid)

    # ── 3. Continuous Merkle Workspace Delta Sync ────────────────────────

    @router.post("/api/mesh/sync/pairs")
    async def create_sync_pair(request: Request):
        _actor, err = _require_operator(request, required_scope="mesh:write")
        if err is not None:
            return err
        body, perr = await _read_json_obj(request)
        if perr is not None:
            return perr
        assert body is not None
        proj_id = str(body.get("local_project_id") or body.get("project_id") or "").strip()
        peer_nid = str(body.get("peer_node_id") or "").strip()
        mode = str(body.get("mode") or "bidirectional").strip()
        if not proj_id or not peer_nid:
            return JSONResponse({"error": "local_project_id and peer_node_id are required"}, status_code=400)
        pair_id = str(body.get("pair_id") or f"pair_{uuid.uuid4().hex[:12]}")
        try:
            rec = await asyncio.to_thread(
                _coord().store().upsert_sync_pair,
                pair_id,
                repo_fingerprint=str(body.get("repo_fingerprint") or ""),
                local_project_id=proj_id,
                peer_node_id=peer_nid,
                mode=mode,
            )
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return JSONResponse({"pair": rec}, status_code=201)

    @router.get("/api/mesh/sync/pairs")
    async def list_sync_pairs(request: Request, project_id: str = "", peer_node_id: str = ""):
        _actor, err = _require_operator(request, required_scope="mesh:read")
        if err is not None:
            return err
        rows = await asyncio.to_thread(
            _coord().store().list_sync_pairs,
            project_id=project_id.strip() or None,
            peer_node_id=peer_node_id.strip() or None,
        )
        refused = await asyncio.to_thread(refused_sync_files, _coord().store())
        return JSONResponse({"pairs": [{**row, "refused_files": refused.get(row["pair_id"], {})} for row in rows]})

    @router.post("/api/mesh/nodes/{node_id}/sync/snapshot")
    async def post_node_sync_snapshot(node_id: str, request: Request):
        if not _valid_safe_id(node_id):
            return JSONResponse({"error": "invalid node_id"}, status_code=400)
        coord = _coord()
        actor, peer, err = await _require_peer_or_operator(
            request,
            coord,
            peer_permission="sync_workspace",
            operator_scope="mesh:read",
        )
        if err is not None:
            return err
        assert actor is not None
        if peer is None and _is_scoped_key(actor):
            return JSONResponse({"error": "host_operator_required"}, status_code=403)
        body, perr = await _read_json_obj(request)
        if perr is not None:
            return perr
        assert body is not None
        pid = str(body.get("project_id") or "").strip()
        if not pid:
            return JSONResponse({"error": "project_id is required"}, status_code=400)
        st = coord.store()
        ident = await asyncio.to_thread(st.get_identity)
        if node_id != ident.node_id:
            if peer is not None:
                return JSONResponse({"error": "transitive_sync_forbidden"}, status_code=403)
            target_peer = await asyncio.to_thread(st.get_peer, node_id)
            if (
                target_peer is None
                or target_peer.status == "revoked"
                or await asyncio.to_thread(st.is_revoked, node_id)
            ):
                return JSONResponse({"error": "peer_not_found"}, status_code=404)
            route = target_peer.active_route or (target_peer.routes[0] if target_peer.routes else None)
            rpc_path = f"/api/mesh/nodes/{_quote(node_id, safe='')}/sync/snapshot"
            if route and target_peer.outbound_token:
                try:
                    async with coord._make_client(route, token=target_peer.outbound_token, timeout_s=15.0) as cli:
                        r = await cli.post(rpc_path, json={"project_id": pid})
                        return JSONResponse(r.json(), status_code=r.status_code)
                except httpx.HTTPError:
                    _log.debug("direct sync snapshot HTTP route %s failed; falling back to E2EE relay", route, exc_info=True)
            relay_rpc = coord.get_relay_rpc()
            if relay_rpc is not None:
                st_code, payload = await relay_rpc.call_peer(
                    node_id, "POST", rpc_path, {"project_id": pid}, timeout_s=15.0,
                )
                return JSONResponse(payload, status_code=st_code)
            return JSONResponse({"error": "peer_unreachable"}, status_code=502)
        try:
            if peer is not None:
                pair = await asyncio.to_thread(st.get_sync_pair_for_peer_project, pid, peer.node_id)
                if pair is None:
                    return JSONResponse({"error": "sync_pair_required"}, status_code=403)
            root = await asyncio.to_thread(_resolve_project_workdir, coord, pid, ident.node_id)
            snap_dict = await asyncio.to_thread(build_snapshot_with_cdc, st, root, project_id=pid)
            return JSONResponse({"snapshot": snap_dict})
        except FileNotFoundError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)

    _staged_http_uploads: dict[tuple[str, str, str], dict[str, Any]] = {}

    @router.post("/api/mesh/nodes/{node_id}/sync/chunks/have")
    async def post_node_sync_chunks_have(node_id: str, request: Request):
        if not _valid_safe_id(node_id):
            return JSONResponse({"error": "invalid node_id"}, status_code=400)
        coord = _coord()
        actor, peer, err = await _require_peer_or_operator(
            request,
            coord,
            peer_permission="sync_workspace",
            operator_scope="mesh:read",
        )
        if err is not None:
            return err
        if peer is None and _is_scoped_key(actor):
            return JSONResponse({"error": "host_operator_required"}, status_code=403)
        body, perr = await _read_json_obj(request)
        if perr is not None:
            return perr
        assert body is not None
        pid = str(body.get("project_id") or "").strip()
        if not pid:
            return JSONResponse({"error": "project_id is required"}, status_code=400)
        hashes_in = body.get("hashes")
        if not isinstance(hashes_in, (list, tuple)):
            return JSONResponse({"error": "hashes must be a list"}, status_code=400)
        st = coord.store()
        ident = await asyncio.to_thread(st.get_identity)
        if node_id != ident.node_id:
            return JSONResponse({"error": "transitive_sync_forbidden"}, status_code=403)
        if peer is not None:
            pair = await asyncio.to_thread(st.get_sync_pair_for_peer_project, pid, peer.node_id)
            if pair is None:
                return JSONResponse({"error": "sync_pair_required"}, status_code=403)
        missing = await asyncio.to_thread(
            find_missing_project_chunks,
            st,
            pid,
            [str(h) for h in hashes_in[:4096]],
        )
        return JSONResponse({"missing": missing})

    @router.post("/api/mesh/nodes/{node_id}/sync/chunks/part")
    async def post_node_sync_chunk_part(node_id: str, request: Request):
        if not _valid_safe_id(node_id):
            return JSONResponse({"error": "invalid node_id"}, status_code=400)
        coord = _coord()
        actor, peer, err = await _require_peer_or_operator(
            request,
            coord,
            peer_permission="sync_workspace",
            operator_scope="mesh:write",
        )
        if err is not None:
            return err
        if peer is None and _is_scoped_key(actor):
            return JSONResponse({"error": "host_operator_required"}, status_code=403)
        body, perr = await _read_json_obj(request)
        if perr is not None:
            return perr
        assert body is not None
        pid = str(body.get("project_id") or "").strip()
        if not pid:
            return JSONResponse({"error": "project_id is required"}, status_code=400)
        st = coord.store()
        ident = await asyncio.to_thread(st.get_identity)
        if node_id != ident.node_id:
            return JSONResponse({"error": "must upload directly to owner node"}, status_code=403)
        if peer is not None:
            pair = await asyncio.to_thread(st.get_sync_pair_for_peer_project, pid, peer.node_id)
            if pair is None:
                return JSONResponse({"error": "sync_pair_required"}, status_code=403)
            if str(pair.get("mode") or "") == "push_only":
                return JSONResponse({"error": "sync_pair_mode_forbids_inbound_writes"}, status_code=403)
        ch = str(body.get("sha256") or "").strip().lower()
        if not _SAFE_CHUNK_RE.fullmatch(ch):
            return JSONResponse({"error": "invalid_chunk_hash"}, status_code=400)
        offset = body.get("offset")
        total_size = body.get("total_size")
        if (
            not isinstance(offset, int)
            or isinstance(offset, bool)
            or not isinstance(total_size, int)
            or isinstance(total_size, bool)
            or offset < 0
            or total_size < 0
            or offset > total_size
            or total_size > _MAX_CHUNK_UPLOAD_BYTES
        ):
            return JSONResponse({"error": "invalid offset or total_size"}, status_code=400)
        chunk_b64 = body.get("chunk_b64")
        if not isinstance(chunk_b64, str):
            return JSONResponse({"error": "chunk_b64 must be a string"}, status_code=400)
        try:
            raw_part = base64.b64decode(chunk_b64.encode("ascii"), validate=True)
        except (ValueError, binascii.Error):
            return JSONResponse({"error": "invalid_chunk_b64"}, status_code=400)
        if len(raw_part) > 256 * 1024:
            return JSONResponse({"error": "chunk_part_too_large"}, status_code=413)

        now = time.monotonic()
        for stale_key in [k for k, v in _staged_http_uploads.items() if (now - float(v.get("updated_at") or 0.0)) > 120.0]:
            _staged_http_uploads.pop(stale_key, None)
        actor_key = peer.node_id if peer is not None else "operator"
        key = (actor_key, pid, ch)
        if offset == 0:
            if key not in _staged_http_uploads and len(_staged_http_uploads) >= 64:
                oldest = min(_staged_http_uploads, key=lambda k: float(_staged_http_uploads[k].get("updated_at") or 0.0))
                _staged_http_uploads.pop(oldest, None)
            _staged_http_uploads[key] = {"buf": bytearray(), "total_size": total_size, "updated_at": now}
        entry = _staged_http_uploads.get(key)
        if entry is None or int(entry["total_size"]) != total_size or len(entry["buf"]) != offset:
            return JSONResponse({"error": "chunk_part_offset_mismatch"}, status_code=409)
        if len(entry["buf"]) + len(raw_part) > total_size:
            return JSONResponse({"error": "chunk_part_overflow"}, status_code=413)
        total_staged = sum(len(v["buf"]) for v in _staged_http_uploads.values())
        while total_staged + len(raw_part) > (16 * 1024 * 1024):
            evict_candidates = [k for k in _staged_http_uploads if k != key]
            if not evict_candidates:
                return JSONResponse({"error": "staged_sync_quota_exceeded"}, status_code=413)
            victim = min(evict_candidates, key=lambda k: float(_staged_http_uploads[k].get("updated_at") or 0.0))
            evicted = _staged_http_uploads.pop(victim)
            total_staged -= len(evicted["buf"])
        entry["buf"].extend(raw_part)
        entry["updated_at"] = now
        if bool(body.get("final", False)):
            _staged_http_uploads.pop(key, None)
            buf_bytes = bytes(entry["buf"])
            if len(buf_bytes) != total_size or hashlib.sha256(buf_bytes).hexdigest() != ch:
                return JSONResponse({"error": "chunk_digest_mismatch"}, status_code=400)
            await asyncio.to_thread(store_chunk, buf_bytes, store=st, project_id=pid)
            return JSONResponse({"ok": True, "stored": True, "sha256": ch, "size": total_size})
        return JSONResponse({"ok": True, "stored": False, "received": len(entry["buf"])})

    @router.get("/api/mesh/nodes/{node_id}/sync/chunks/{chunk_hash}")
    async def get_node_sync_chunk(node_id: str, chunk_hash: str, request: Request):
        if not _valid_safe_id(node_id) or not _SAFE_CHUNK_RE.fullmatch(chunk_hash):
            return JSONResponse({"error": "invalid node_id or chunk_hash"}, status_code=400)
        coord = _coord()
        actor, peer, err = await _require_peer_or_operator(
            request,
            coord,
            peer_permission="sync_workspace",
            operator_scope="mesh:read",
        )
        if err is not None:
            return err
        if peer is None and _is_scoped_key(actor):
            return JSONResponse({"error": "host_operator_required"}, status_code=403)
        st = coord.store()
        ident = await asyncio.to_thread(st.get_identity)
        if node_id != ident.node_id:
            if peer is not None:
                return JSONResponse({"error": "transitive_sync_forbidden"}, status_code=403)
            target_peer = await asyncio.to_thread(st.get_peer, node_id)
            if (
                target_peer is None
                or target_peer.status == "revoked"
                or await asyncio.to_thread(st.is_revoked, node_id)
            ):
                return JSONResponse({"error": "peer_not_found"}, status_code=404)
            route = target_peer.active_route or (target_peer.routes[0] if target_peer.routes else None)
            chunk_path = f"/api/mesh/nodes/{_quote(node_id, safe='')}/sync/chunks/{chunk_hash}"
            if route and target_peer.outbound_token:
                try:
                    async with coord._make_client(route, token=target_peer.outbound_token, timeout_s=15.0) as cli:
                        r = await cli.get(chunk_path)
                        return Response(content=r.content, status_code=r.status_code, media_type="application/octet-stream")
                except httpx.HTTPError:
                    _log.debug("direct sync chunk HTTP route %s failed; falling back to E2EE relay", route, exc_info=True)
            relay_rpc = coord.get_relay_rpc()
            if relay_rpc is not None:
                try:
                    raw = await fetch_chunk_via_relay_rpc(relay_rpc, node_id, chunk_hash, timeout_s=15.0)
                    return Response(content=raw, media_type="application/octet-stream")
                except MeshSyncError as exc:
                    return JSONResponse({"error": str(exc)}, status_code=exc.status_code)
            return JSONResponse({"error": "peer_unreachable"}, status_code=502)
        if peer is not None:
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
                    chunk_hash,
                    paired_project_ids=paired_pids,
                )
                return Response(content=data, media_type="application/octet-stream")
            except FileNotFoundError:
                return JSONResponse({"error": "chunk_not_found"}, status_code=404)
            except ValueError as exc:
                return JSONResponse({"error": str(exc)}, status_code=400)
        try:
            data = await asyncio.to_thread(read_verified_chunk, chunk_hash)
            return Response(content=data, media_type="application/octet-stream")
        except FileNotFoundError:
            pairs = await asyncio.to_thread(st.list_sync_pairs)
            all_pids = list(dict.fromkeys(str(p["local_project_id"]) for p in pairs if str(p.get("status") or "") != "revoked"))
            try:
                data = await asyncio.to_thread(
                    read_or_materialize_peer_chunk,
                    st,
                    chunk_hash,
                    paired_project_ids=all_pids,
                )
                return Response(content=data, media_type="application/octet-stream")
            except FileNotFoundError:
                return JSONResponse({"error": "chunk_not_found"}, status_code=404)
            except ValueError as exc:
                return JSONResponse({"error": str(exc)}, status_code=400)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    @router.post("/api/mesh/nodes/{node_id}/sync/apply")
    async def post_node_sync_apply(node_id: str, request: Request):
        if not _valid_safe_id(node_id):
            return JSONResponse({"error": "invalid node_id"}, status_code=400)
        coord = _coord()
        actor, peer, err = await _require_peer_or_operator(
            request,
            coord,
            peer_permission="sync_workspace",
            operator_scope="mesh:write",
        )
        if err is not None:
            return err
        if peer is None and _is_scoped_key(actor):
            return JSONResponse({"error": "host_operator_required"}, status_code=403)
        body, perr = await _read_json_obj(request)
        if perr is not None:
            return perr
        assert body is not None
        pid = str(body.get("project_id") or "").strip()
        if not pid:
            return JSONResponse({"error": "project_id is required"}, status_code=400)
        st = coord.store()
        ident = await asyncio.to_thread(st.get_identity)
        if node_id != ident.node_id:
            return JSONResponse({"error": "must apply directly on owner node"}, status_code=403)
        if peer is not None:
            pair = await asyncio.to_thread(st.get_sync_pair_for_peer_project, pid, peer.node_id)
            if pair is None:
                return JSONResponse({"error": "sync_pair_required"}, status_code=403)
            if str(pair.get("mode") or "") == "push_only":
                return JSONResponse({"error": "sync_pair_mode_forbids_inbound_writes"}, status_code=403)
        raw_writes = body.get("writes") or ()
        raw_conflicts = body.get("conflicts") or ()
        raw_deletes = body.get("deletes") or ()
        if not isinstance(raw_writes, (list, tuple)) or not isinstance(raw_conflicts, (list, tuple)) or not isinstance(raw_deletes, (list, tuple)):
            return JSONResponse({"error": "writes, conflicts, and deletes must be lists"}, status_code=400)
        if len(raw_writes) + len(raw_conflicts) > 500 or len(raw_deletes) > 1000:
            return JSONResponse({"error": "sync batch item count exceeded"}, status_code=413)
        try:
            root = await asyncio.to_thread(_resolve_project_workdir, coord, pid, ident.node_id)
            total_decoded = 0

            async def _prepare_http_items(raw_items: list[Any] | tuple[Any, ...], *, label: str) -> tuple[list[dict[str, Any]], JSONResponse | None]:
                nonlocal total_decoded
                out: list[dict[str, Any]] = []
                for item in raw_items:
                    if not isinstance(item, dict):
                        continue
                    rel_path = str(item.get("rel_path") or "")
                    ch = str(item.get("sha256") or "").strip().lower()
                    if not rel_path.strip() or not _SAFE_CHUNK_RE.fullmatch(ch):
                        return [], JSONResponse({"error": "invalid_sync_item"}, status_code=400)
                    b64 = item.get("content_b64")
                    cdc_raw = item.get("cdc_chunks")
                    if isinstance(b64, str):
                        raw = base64.b64decode(b64.encode("ascii"), validate=True)
                        if len(raw) > _MAX_CHUNK_UPLOAD_BYTES:
                            return [], JSONResponse({"error": f"{label} payload exceeds chunk size cap"}, status_code=413)
                        total_decoded += len(raw)
                        if total_decoded > 16 * 1024 * 1024:
                            return [], JSONResponse({"error": "total sync payload size exceeded"}, status_code=413)
                        await asyncio.to_thread(store_chunk, raw, store=st, project_id=pid)
                        out.append({"rel_path": rel_path, "sha256": ch, "raw_bytes": raw})
                    elif isinstance(cdc_raw, (list, tuple)) and 1 <= len(cdc_raw) <= 4096:
                        cdc_clean: list[str] = []
                        for sub_item in cdc_raw:
                            sub_h = str(sub_item or "").strip().lower()
                            if not _SAFE_CHUNK_RE.fullmatch(sub_h):
                                return [], JSONResponse({"error": "invalid_cdc_chunk_hash"}, status_code=400)
                            if peer is not None and not await asyncio.to_thread(st.chunk_belongs_to_projects, sub_h, [pid]):
                                return [], JSONResponse({"error": "cdc_chunk_not_found"}, status_code=404)
                            cdc_clean.append(sub_h)
                        out.append({"rel_path": rel_path, "sha256": ch, "raw_bytes": None, "cdc_chunks": cdc_clean})
                    else:
                        if peer is not None and not await asyncio.to_thread(st.chunk_belongs_to_projects, ch, [pid]):
                            return [], JSONResponse({"error": "chunk_not_found"}, status_code=404)
                        out.append({"rel_path": rel_path, "sha256": ch, "raw_bytes": None})
                return out, None

            writes_in, err_item = await _prepare_http_items(raw_writes, label="write")
            if err_item is not None:
                return err_item
            conflicts_in, err_item = await _prepare_http_items(raw_conflicts, label="conflict")
            if err_item is not None:
                return err_item
            raw_ftoks = body.get("fencing_tokens")
            fencing_tokens: dict[str, int] | None = None
            if raw_ftoks is not None:
                if not isinstance(raw_ftoks, dict) or len(raw_ftoks) > 1000:
                    return JSONResponse({"error": "fencing_tokens must be an object"}, status_code=400)
                fencing_tokens = {}
                for fk, fv in raw_ftoks.items():
                    fks = str(fk or "").strip()
                    if not fks or isinstance(fv, bool) or not isinstance(fv, int) or fv < 0:
                        return JSONResponse({"error": "invalid fencing_tokens entry"}, status_code=400)
                    fencing_tokens[fks] = int(fv)
            res = await asyncio.to_thread(
                apply_remote_sync_items,
                root,
                peer_node_id=peer.node_id if peer is not None else str(body.get("peer_node_id") or "operator"),
                lamport_ts=int(body.get("lamport_ts") or ident.lamport_clock + 1),
                writes=writes_in,
                deletes=[str(d) for d in raw_deletes],
                conflicts=conflicts_in,
                project_id=pid,
                fencing_tokens=fencing_tokens,
                reports_refused=body.get("reports_refused") is True,
            )
            return JSONResponse({"applied": res})
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except FileNotFoundError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except (ValueError, binascii.Error) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    @router.post("/api/mesh/sync/pairs/{pair_id}/reconcile")
    async def reconcile_sync_pair_route(pair_id: str, request: Request):
        if not _valid_safe_id(pair_id):
            return JSONResponse({"error": "invalid pair_id"}, status_code=400)
        _actor, err = _require_operator(request, required_scope="mesh:write")
        if err is not None:
            return err
        coord = _coord()
        try:
            report = await reconcile_sync_pair_remote(coord, pair_id)
            return JSONResponse(report)
        except FileNotFoundError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except MeshSyncError as exc:
            return JSONResponse({"error": str(exc)}, status_code=exc.status_code)

    @router.post("/api/mesh/sync/pairs/reconcile-all")
    async def reconcile_all_sync_pairs_route(request: Request):
        _actor, err = _require_operator(request, required_scope="mesh:write")
        if err is not None:
            return err
        res = await sync_all_workspace_pairs(_coord())
        return JSONResponse(res)

    @router.get("/api/mesh/sync/pairs/{pair_id}/conflicts")
    async def list_sync_pair_conflicts_route(
        pair_id: str,
        request: Request,
        rel_path: str | None = None,
        conflict_rel: str | None = None,
    ):
        if not _valid_safe_id(pair_id):
            return JSONResponse({"error": "invalid pair_id"}, status_code=400)
        _actor, err = _require_operator(request, required_scope="mesh:read")
        if err is not None:
            return err
        st = _coord().store()
        try:
            def _inspect() -> dict[str, Any]:
                pair = st.get_sync_pair(pair_id)
                if pair is None:
                    raise FileNotFoundError("pair_not_found")
                _, root = _resolve_local_project_root(st, str(pair["local_project_id"]))
                if rel_path:
                    return diff_sync_conflict(
                        st, pair_id, rel_path, local_root=root, conflict_rel=conflict_rel
                    )
                return {"pair_id": pair_id, "conflicts": list_sync_conflicts(st, pair_id, local_root=root)}

            out = await asyncio.to_thread(_inspect)
            return JSONResponse(out)
        except FileNotFoundError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except (ValueError, KeyError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    @router.post("/api/mesh/sync/pairs/{pair_id}/conflicts/resolve")
    async def resolve_sync_pair_conflict_route(pair_id: str, request: Request):
        if not _valid_safe_id(pair_id):
            return JSONResponse({"error": "invalid pair_id"}, status_code=400)
        _actor, err = _require_operator(request, required_scope="mesh:write")
        if err is not None:
            return err
        body, perr = await _read_json_obj(request)
        if perr is not None:
            return perr
        assert body is not None
        rel_path = str(body.get("rel_path") or "")  # Spaces around a file name belong to it.
        resolution = str(body.get("resolution") or "").strip()
        if not rel_path.strip() or not resolution:
            return JSONResponse({"error": "rel_path and resolution are required"}, status_code=400)
        st = _coord().store()
        try:
            def _resolve() -> dict[str, Any]:
                pair = st.get_sync_pair(pair_id)
                if pair is None:
                    raise FileNotFoundError("pair_not_found")
                _, root = _resolve_local_project_root(st, str(pair["local_project_id"]))
                return resolve_sync_conflict(
                    st,
                    pair_id,
                    rel_path,
                    local_root=root,
                    resolution=resolution,
                    conflict_rel=str(body["conflict_rel"]) if body.get("conflict_rel") else None,
                    custom_content=str(body["custom_content"]) if body.get("custom_content") is not None else None,
                )

            out = await asyncio.to_thread(_resolve)
            return JSONResponse(out)
        except FileNotFoundError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except (ValueError, KeyError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    @router.get("/api/mesh/sync/events")
    async def sse_mesh_sync_events(request: Request):
        _actor, err = _require_operator(request, required_scope="mesh:read")
        if err is not None:
            return err

        async def _gen():
            q = subscribe_sync_events()
            try:
                yield "event: sync.ready\ndata: {}\n\n"
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        ev = await asyncio.wait_for(q.get(), timeout=15.0)
                        yield f"event: {ev.get('type', 'sync.event')}\ndata: {json.dumps(ev)}\n\n"
                    except asyncio.TimeoutError:
                        yield ": keepalive\n\n"
            finally:
                unsubscribe_sync_events(q)

        return StreamingResponse(_gen(), media_type="text/event-stream")

    # ── 4. Signed Cross-Node Loopback Port Tunneling ─────────────────────

    @router.post("/api/mesh/tunnels")
    async def post_mesh_tunnel(request: Request):
        coord = _coord()
        actor, peer, err = await _require_peer_or_operator(
            request,
            coord,
            peer_permission="port_tunnel",
            operator_scope="mesh:admin",
        )
        if err is not None:
            return err
        if peer is None and _is_scoped_key(actor):
            return JSONResponse({"error": "host_operator_required"}, status_code=403)
        body, perr = await _read_json_obj(request)
        if perr is not None:
            return perr
        assert body is not None
        st = coord.store()
        ident = await asyncio.to_thread(st.get_identity)
        req_target = str(body.get("target_node_id") or "").strip() or ident.node_id
        if peer is not None and req_target != ident.node_id:
            return JSONResponse({"error": "peer_can_only_provision_local_target_tunnel"}, status_code=403)
        try:
            target_port = _parse_int(body.get("target_port"), 0, minimum=1, maximum=65535)
            ttl_s = _parse_finite_float(body.get("ttl_s"), 3600.0, minimum=60.0, maximum=86_400.0)
            tun = await asyncio.to_thread(
                get_mesh_port_tunnel_manager().open_tunnel,
                coord,
                target_node_id=req_target,
                target_port=target_port,
                ttl_s=ttl_s,
                protocol=str(body.get("protocol") or "http"),
                tunnel_id=str(body.get("tunnel_id") or "").strip() or None if peer is not None else None,
                signed_token_hash=str(body.get("signed_token_hash") or "").strip() or None if peer is not None else None,
                owner_node_id=peer.node_id if peer is not None else ident.node_id,
            )
            if peer is None and req_target != ident.node_id and tun.get("token"):
                tpeer = await asyncio.to_thread(st.get_peer, req_target)
                route = (tpeer.active_route or (tpeer.routes[0] if tpeer.routes else None)) if tpeer else None
                relay_rpc = coord.get_relay_rpc() if hasattr(coord, "get_relay_rpc") else None
                prov_payload = {
                    "target_node_id": req_target,
                    "target_port": target_port,
                    "ttl_s": ttl_s,
                    "protocol": str(body.get("protocol") or "http"),
                    "tunnel_id": tun["tunnel_id"],
                    "signed_token_hash": _hash_tunnel_token(str(tun["token"])),
                }
                provisioned = False
                if tpeer is not None and route and tpeer.outbound_token:
                    try:
                        async with coord._make_client(route, token=tpeer.outbound_token, timeout_s=5.0) as cli:
                            await cli.post("/api/mesh/tunnels", json=prov_payload)
                        provisioned = True
                    except Exception:
                        _log.debug("remote HTTP tunnel provisioning failed; checking P2P fallback", exc_info=True)
                if not provisioned and relay_rpc is not None:
                    try:
                        await relay_rpc.call_peer(req_target, "POST", "/api/mesh/tunnels", prov_payload, timeout_s=6.0)
                    except Exception:
                        _log.debug("remote P2P tunnel provisioning skipped", exc_info=True)
        except KeyError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except (ValueError, _BadMeshInput) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        if (
            peer is None
            and tun.get("token")
            and (bool(body.get("bind_local")) or body.get("local_bind_port") is not None)
        ):
            try:
                req_bind = _parse_int(body.get("local_bind_port"), 0, minimum=0, maximum=65535)
                bound_port = await get_mesh_port_tunnel_manager().start_local_listener(
                    coord,
                    tunnel_id=str(tun["tunnel_id"]),
                    token=str(tun["token"]),
                    bind_port=req_bind,
                )
                tun["local_bind_port"] = bound_port
                tun["local_url"] = f"http://127.0.0.1:{bound_port}"
            except (PermissionError, ValueError, _BadMeshInput, OSError) as exc:
                await asyncio.to_thread(get_mesh_port_tunnel_manager().close_tunnel, coord, str(tun["tunnel_id"]))
                return JSONResponse({"error": str(exc)}, status_code=400)
        return JSONResponse({"tunnel": tun}, status_code=201)

    @router.get("/api/mesh/tunnels")
    async def list_mesh_tunnels(request: Request, active_only: bool = True):
        _actor, err = _require_operator(request, required_scope="mesh:read")
        if err is not None:
            return err
        rows = await asyncio.to_thread(_coord().store().list_port_tunnels, active_only=bool(active_only))
        safe_rows = [{k: v for k, v in r.items() if k != "signed_token_hash"} for r in rows]
        return JSONResponse({"tunnels": safe_rows})

    @router.get("/api/mesh/tunnels/discover")
    async def discover_mesh_tunnels(request: Request, node_id: str | None = None):
        actor, err = _require_operator(request, required_scope="mesh:read")
        if err is not None:
            return err
        if _is_scoped_key(actor):
            return JSONResponse({"error": "forbidden: scoped key cannot inspect host-wide mesh fabric"}, status_code=403)
        from openprogram.operations.mesh.port_tunnel import discover_dev_ports

        if node_id is not None and not _valid_safe_id(node_id):
            return JSONResponse({"error": "invalid node_id"}, status_code=400)
        ports = await discover_dev_ports(_coord(), node_id=node_id)
        return JSONResponse({"ports": ports})

    @router.delete("/api/mesh/tunnels/{tunnel_id}")
    async def delete_mesh_tunnel(tunnel_id: str, request: Request):
        if not _valid_safe_id(tunnel_id):
            return JSONResponse({"error": "invalid tunnel_id"}, status_code=400)
        _actor, err = _require_operator(request, required_scope="mesh:admin")
        if err is not None:
            return err
        coord = _coord()
        await get_mesh_port_tunnel_manager().stop_local_listener(tunnel_id)
        res = await asyncio.to_thread(get_mesh_port_tunnel_manager().close_tunnel, coord, tunnel_id)
        if res is None:
            return JSONResponse({"error": "tunnel_not_found"}, status_code=404)
        tnid = str(res.get("target_node_id") or "").strip()
        ident = await asyncio.to_thread(coord.store().get_identity)
        if tnid and tnid != ident.node_id:
            relay_rpc = coord.get_relay_rpc() if hasattr(coord, "get_relay_rpc") else None
            if relay_rpc is not None:
                try:
                    await relay_rpc.call_peer(
                        tnid,
                        "DELETE",
                        f"/api/mesh/tunnels/{_quote(tunnel_id, safe='')}",
                        None,
                        timeout_s=4.0,
                    )
                except Exception:
                    _log.debug("remote P2P tunnel close skipped", exc_info=True)
        return JSONResponse({"tunnel": {k: v for k, v in res.items() if k != "signed_token_hash"}})

    @router.api_route(
        "/api/mesh/tunnels/{tunnel_id}/proxy/{rest:path}",
        methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
    )
    async def proxy_mesh_tunnel(tunnel_id: str, rest: str, request: Request):
        if not _valid_safe_id(tunnel_id):
            return JSONResponse({"error": "invalid tunnel_id"}, status_code=400)
        token = str(request.headers.get("x-tunnel-token") or request.query_params.get("token") or "").strip()
        body_chunks: list[bytes] = []
        body_len = 0
        async for chunk in request.stream():
            body_len += len(chunk)
            if body_len > _MAX_PROXY_BODY_BYTES:
                return JSONResponse({"error": "request_body_too_large"}, status_code=413)
            body_chunks.append(chunk)
        body = b"".join(body_chunks)
        raw_path = str(request.headers.get(MESH_PATH_HEADER) or "").strip()
        visited = tuple(p.strip() for p in raw_path.split(",") if p.strip())
        mgr = get_mesh_port_tunnel_manager()
        stream_it = mgr.proxy_http_stream(
            _coord(),
            tunnel_id=tunnel_id,
            token=token,
            method=request.method,
            rest_path=rest,
            query=request.url.query,
            headers=dict(request.headers),
            body=body,
            visited_path=visited,
        )
        head = await anext(stream_it, None)
        if head is None or head[0] != "head":
            return JSONResponse({"error": "tunnel_empty_response"}, status_code=502)
        status, hdrs = int(head[1]), dict(head[2])
        ctype = next((str(v) for k, v in hdrs.items() if k.lower() == "content-type"), "").lower()
        if "text/event-stream" in ctype:
            async def _sse_chunks():
                try:
                    async for ev_item in stream_it:
                        if ev_item[0] == "chunk" and ev_item[1]:
                            yield ev_item[1]
                finally:
                    with contextlib.suppress(Exception):
                        await stream_it.aclose()

            return StreamingResponse(_sse_chunks(), status_code=status, headers=hdrs)

        chunks: list[bytes] = []
        total = 0
        try:
            async for ev_item in stream_it:
                if ev_item[0] == "chunk" and ev_item[1]:
                    total += len(ev_item[1])
                    if total > _MAX_PROXY_BODY_BYTES:
                        return JSONResponse({"error": "tunnel_response_too_large"}, status_code=502)
                    chunks.append(ev_item[1])
        finally:
            with contextlib.suppress(Exception):
                await stream_it.aclose()
        return Response(content=b"".join(chunks), status_code=status, headers=hdrs)

    async def _ws_tunnel_bridge(websocket: WebSocket, tunnel_id: str, rest: str) -> None:
        if not _valid_safe_id(tunnel_id):
            await websocket.close(code=1008)
            return
        token = str(websocket.headers.get("x-tunnel-token") or websocket.query_params.get("token") or "").strip()
        coord = _coord()
        mgr = get_mesh_port_tunnel_manager()
        _rec, err_resp = await mgr._validate_active_tunnel(coord, tunnel_id=tunnel_id, token=token)
        if err_resp is not None:
            await websocket.close(code=1008)
            return
        await websocket.accept()
        ws_id: str | None = None
        try:
            ws_id = await mgr.open_ws_session(
                coord,
                tunnel_id=tunnel_id,
                token=token,
                rest_path=rest,
                query=websocket.url.query,
                headers=dict(websocket.headers),
            )

            async def _c2s() -> None:
                while True:
                    msg = await websocket.receive()
                    mtype = msg.get("type")
                    if mtype == "websocket.disconnect":
                        break
                    if msg.get("text") is not None:
                        await mgr.send_ws_frame(
                            coord,
                            tunnel_id=tunnel_id,
                            ws_session_id=ws_id,
                            opcode=0x1,
                            data=str(msg["text"]).encode("utf-8"),
                        )
                    elif msg.get("bytes") is not None:
                        await mgr.send_ws_frame(
                            coord,
                            tunnel_id=tunnel_id,
                            ws_session_id=ws_id,
                            opcode=0x2,
                            data=bytes(msg["bytes"]),
                        )

            async def _s2c() -> None:
                while True:
                    frames, closed = await mgr.poll_ws_frames(
                        coord,
                        tunnel_id=tunnel_id,
                        ws_session_id=ws_id,
                        timeout_s=0.4,
                    )
                    for fr in frames:
                        op = int(fr.get("opcode") or 1)
                        raw_b64 = str(fr.get("data_b64") or "")
                        raw_pl = base64.b64decode(raw_b64.encode("ascii")) if raw_b64 else b""
                        if op == 0x1:
                            await websocket.send_text(raw_pl.decode("utf-8", errors="replace"))
                        else:
                            await websocket.send_bytes(raw_pl)
                    if closed:
                        break

            t1 = asyncio.create_task(_c2s())
            t2 = asyncio.create_task(_s2c())
            try:
                await asyncio.wait({t1, t2}, return_when=asyncio.FIRST_COMPLETED)
            finally:
                await _stop_socket_tasks((t1, t2), lambda: None)
        except WebSocketDisconnect:
            pass
        except Exception:
            _log.debug("mesh tunnel WS route error on %s", tunnel_id, exc_info=True)
        finally:
            if ws_id is not None:
                await mgr.close_ws_session(coord, tunnel_id=tunnel_id, ws_session_id=ws_id)
            with contextlib.suppress(Exception):
                await websocket.close()

    @router.websocket("/api/mesh/tunnels/{tunnel_id}/ws/{rest:path}")
    async def ws_mesh_tunnel(websocket: WebSocket, tunnel_id: str, rest: str):
        await _ws_tunnel_bridge(websocket, tunnel_id, rest)

    @router.websocket("/api/mesh/tunnels/{tunnel_id}/ws")
    async def ws_mesh_tunnel_root(websocket: WebSocket, tunnel_id: str):
        await _ws_tunnel_bridge(websocket, tunnel_id, "")

    # ── 5. Live Presence, Turn-Steering Lease & DLP Universal Clipboard ──

    @router.get("/api/mesh/presence/{session_id}")
    async def get_mesh_presence(session_id: str, request: Request):
        if not _valid_safe_id(session_id):
            return JSONResponse({"error": "invalid session_id"}, status_code=400)
        coord = _coord()
        _actor, _peer, err = await _require_peer_or_operator(request, coord, operator_scope="mesh:read")
        if err is not None:
            return err
        return JSONResponse({"session_id": session_id, "devices": get_mesh_continuity_hub().list_presence(session_id)})

    @router.post("/api/mesh/presence/{session_id}")
    async def post_mesh_presence(session_id: str, request: Request):
        if not _valid_safe_id(session_id):
            return JSONResponse({"error": "invalid session_id"}, status_code=400)
        coord = _coord()
        _actor, peer, err = await _require_peer_or_operator(request, coord, operator_scope="mesh:write")
        if err is not None:
            return err
        body, perr = await _read_json_obj(request)
        if perr is not None:
            return perr
        assert body is not None
        ident = await asyncio.to_thread(coord.store().get_identity)
        nid = peer.node_id if peer is not None else str(body.get("node_id") or ident.node_id)
        try:
            devices = get_mesh_continuity_hub().update_presence(
                session_id,
                node_id=nid,
                device_name=str(body.get("device_name") or ident.display_name),
                active_file=body.get("active_file"),
                active_pty_id=body.get("active_pty_id"),
                follow_mode=bool(body.get("follow_mode", False)),
                cursor_line=body.get("cursor_line"),
            )
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return JSONResponse({"session_id": session_id, "devices": devices})

    @router.websocket("/api/mesh/presence/{session_id}")
    async def ws_mesh_presence(websocket: WebSocket, session_id: str):
        if not _valid_safe_id(session_id):
            await websocket.close(code=4400)
            return
        coord = _coord()
        auth = _ws_authority(websocket)
        if not isinstance(auth, dict):
            await websocket.close(code=4401)
            return
        peer_nid: str | None = None
        can_write = False
        if auth.get("speaker_kind") == "mesh_peer":
            peer_nid = str(auth.get("peer_node_id") or "").strip()
            peer = await asyncio.to_thread(coord.store().get_peer, peer_nid)
            if not peer_nid or peer is None or await asyncio.to_thread(coord.store().is_revoked, peer_nid):
                await websocket.close(code=4403)
                return
            can_write = True
        elif _is_ws_owner(auth):
            can_write = True
        elif authority_has_scope(auth, "mesh:read") or authority_has_scope(auth, "mesh:write"):
            can_write = authority_has_scope(auth, "mesh:write")
        else:
            await websocket.close(code=4403)
            return

        hub = get_mesh_continuity_hub()
        await websocket.accept()
        q = hub.subscribe_presence(session_id)
        await websocket.send_json({"type": "presence.snapshot", "session_id": session_id, "devices": hub.list_presence(session_id)})
        w_task = asyncio.create_task(_drain_ws_queue(websocket, q))
        try:
            while True:
                msg = await websocket.receive_json()
                if not isinstance(msg, dict) or not can_write:
                    continue
                eff_nid = peer_nid if peer_nid is not None else str(msg.get("node_id") or "").strip()
                if eff_nid:
                    hub.update_presence(
                        session_id,
                        node_id=eff_nid,
                        device_name=str(msg.get("device_name") or eff_nid),
                        active_file=msg.get("active_file"),
                        active_pty_id=msg.get("active_pty_id"),
                        follow_mode=bool(msg.get("follow_mode", False)),
                        cursor_line=msg.get("cursor_line"),
                    )
        except WebSocketDisconnect:
            pass
        finally:
            w_task.cancel()
            hub.unsubscribe_presence(session_id, q)

    @router.post("/api/mesh/presence/{session_id}/lease")
    async def post_mesh_steering_lease(session_id: str, request: Request):
        if not _valid_safe_id(session_id):
            return JSONResponse({"error": "invalid session_id"}, status_code=400)
        coord = _coord()
        _actor, peer, err = await _require_peer_or_operator(request, coord, operator_scope="mesh:write")
        if err is not None:
            return err
        body, perr = await _read_json_obj(request)
        if perr is not None:
            return perr
        assert body is not None
        ident = await asyncio.to_thread(coord.store().get_identity)
        nid = peer.node_id if peer is not None else str(body.get("node_id") or ident.node_id)
        action = str(body.get("action") or "acquire").strip().lower()
        hub = get_mesh_continuity_hub()
        if action == "release":
            released = hub.release_lease(session_id, node_id=nid)
            return JSONResponse({"released": released, "session_id": session_id})
        try:
            ttl = _parse_finite_float(body.get("ttl_s"), 30.0, minimum=5.0, maximum=300.0)
        except _BadMeshInput as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        granted, lease = hub.acquire_lease(session_id, node_id=nid, ttl_s=ttl)
        if not granted:
            return JSONResponse({"error": "steering_lease_conflict", "lease": lease.to_dict()}, status_code=409)
        return JSONResponse({"granted": True, "lease": lease.to_dict()})

    @router.get("/api/mesh/continuity/resource-leases")
    async def list_mesh_resource_leases(request: Request, project_id: str | None = None, resource_path: str | None = None):
        _actor, err = _require_operator(request, required_scope="mesh:read")
        if err is not None:
            return err
        hub = get_mesh_continuity_hub()
        leases = await asyncio.to_thread(hub.list_resource_leases, project_id=project_id)
        if resource_path:
            clean_p = str(resource_path).strip().lstrip("./").strip("/")
            leases = [lv for lv in leases if lv.scope == clean_p or lv.scope == "*" or clean_p.startswith(lv.scope + "/")]
        return JSONResponse({"leases": [lv.to_dict() for lv in leases]})

    @router.post("/api/mesh/continuity/resource-leases/acquire")
    async def acquire_mesh_resource_lease(request: Request):
        coord = _coord()
        actor, peer, err = await _require_peer_or_operator(
            request,
            coord,
            peer_permission="write_files",
            operator_scope="mesh:write",
        )
        if err is not None:
            return err
        body, perr = await _read_json_obj(request)
        if perr is not None:
            return perr
        assert body is not None
        ident = await asyncio.to_thread(coord.store().get_identity)
        pid = str(body.get("project_id") or "").strip()
        if peer is None and _is_scoped_key(actor):
            if not pid:
                return JSONResponse({"error": "forbidden: project_id required for scoped key"}, status_code=403)
            from openprogram.interfaces.server.rbac import resolve_project_workspace_id

            ws = await asyncio.to_thread(resolve_project_workspace_id, pid)
            if not authority_has_scope(actor, "files:write", workspace_id=ws):
                return JSONResponse({"error": "forbidden"}, status_code=403)
        scope = str(body.get("scope") or body.get("resource_path") or "*").strip() or "*"
        nid = peer.node_id if peer is not None else str(body.get("node_id") or ident.node_id)
        req_force = bool(body.get("force", body.get("preempt", False)))
        if req_force and (peer is not None or _is_scoped_key(actor)):
            return JSONResponse({"error": "forbidden: force preemption requires host operator"}, status_code=403)
        eff_force = req_force and peer is None and not _is_scoped_key(actor)
        try:
            ttl = _parse_finite_float(body.get("ttl_s"), 60.0, minimum=5.0, maximum=600.0)
            granted, lease = await asyncio.to_thread(
                get_mesh_continuity_hub().acquire_resource_lease,
                pid,
                scope,
                nid,
                ttl_s=ttl,
                reason=str(body.get("reason") or ""),
                force=eff_force,
            )
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        if not granted:
            return JSONResponse({"error": "resource_lease_conflict", "lease": lease.to_dict()}, status_code=409)
        return JSONResponse({"granted": True, "lease": lease.to_dict()})

    @router.post("/api/mesh/continuity/resource-leases/release")
    async def release_mesh_resource_lease(request: Request):
        coord = _coord()
        actor, peer, err = await _require_peer_or_operator(
            request,
            coord,
            peer_permission="write_files",
            operator_scope="mesh:write",
        )
        if err is not None:
            return err
        body, perr = await _read_json_obj(request)
        if perr is not None:
            return perr
        assert body is not None
        ident = await asyncio.to_thread(coord.store().get_identity)
        pid = str(body.get("project_id") or "").strip()
        if peer is None and _is_scoped_key(actor):
            if not pid:
                return JSONResponse({"error": "forbidden: project_id required for scoped key"}, status_code=403)
            from openprogram.interfaces.server.rbac import resolve_project_workspace_id

            ws = await asyncio.to_thread(resolve_project_workspace_id, pid)
            if not authority_has_scope(actor, "files:write", workspace_id=ws):
                return JSONResponse({"error": "forbidden"}, status_code=403)
        scope = str(body.get("scope") or body.get("resource_path") or "*").strip() or "*"
        nid = peer.node_id if peer is not None else str(body.get("node_id") or ident.node_id)
        raw_tok = body.get("fencing_token")
        tok: int | None = None
        if raw_tok is not None:
            if isinstance(raw_tok, bool) or not isinstance(raw_tok, int) or raw_tok < 1:
                return JSONResponse({"error": "fencing_token must be a positive integer"}, status_code=400)
            tok = int(raw_tok)
        try:
            released = await asyncio.to_thread(
                get_mesh_continuity_hub().release_resource_lease,
                pid,
                scope,
                nid,
                fencing_token=tok,
            )
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return JSONResponse({"released": released, "project_id": pid, "scope": scope})

    @router.get("/api/mesh/continuity/runtime-snapshots")
    async def list_mesh_runtime_snapshots(request: Request, node_id: str | None = None):
        actor, err = _require_operator(request, required_scope="mesh:read")
        if err is not None:
            return err
        if _is_scoped_key(actor):
            return JSONResponse({"error": "forbidden: scoped key cannot inspect host-wide mesh fabric"}, status_code=403)
        if node_id is not None and not _valid_safe_id(node_id):
            return JSONResponse({"error": "invalid node_id"}, status_code=400)
        snaps = await asyncio.to_thread(
            get_mesh_continuity_hub().list_runtime_snapshots,
            node_id=node_id,
        )
        ports = await ask_listening_ports(_coord(), node_id=node_id)
        return JSONResponse({"snapshots": [{**s.to_dict(), "listening_ports": ports.get(s.node_id, [])} for s in snaps]})

    @router.post("/api/mesh/clipboard")
    async def post_mesh_clipboard(request: Request):
        coord = _coord()
        actor, peer, err = await _require_peer_or_operator(
            request,
            coord,
            peer_permission="sync_clipboard",
            operator_scope="mesh:write",
        )
        if err is not None:
            return err
        body, perr = await _read_json_obj(request)
        if perr is not None:
            return perr
        assert body is not None
        req_ws = str(body.get("workspace_id") or "").strip()
        if peer is None and _is_scoped_key(actor):
            actor_ws = str((actor or {}).get("workspace_id") or "").strip() or "default"
            if req_ws and req_ws != actor_ws:
                return JSONResponse({"error": "forbidden"}, status_code=403)
            ws_id = actor_ws
        else:
            ws_id = req_ws or "default"
        ident = await asyncio.to_thread(coord.store().get_identity)
        src_nid = peer.node_id if peer is not None else ident.node_id
        try:
            item = await asyncio.to_thread(
                get_mesh_continuity_hub().push_clipboard,
                str(body.get("text") or ""),
                source_node_id=src_nid,
                workspace_id=ws_id,
                mime_type=str(body.get("mime_type") or "text/plain"),
            )
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return JSONResponse({"clipboard": item.to_dict()})

    @router.get("/api/mesh/clipboard/stream")
    async def sse_mesh_clipboard(request: Request, workspace_id: str | None = None):
        coord = _coord()
        actor, peer, err = await _require_peer_or_operator(
            request,
            coord,
            peer_permission="sync_clipboard",
            operator_scope="mesh:read",
        )
        if err is not None:
            return err
        req_ws = str(workspace_id or "").strip()
        if peer is None and _is_scoped_key(actor):
            actor_ws = str((actor or {}).get("workspace_id") or "").strip() or "default"
            if req_ws and req_ws != actor_ws:
                return JSONResponse({"error": "forbidden"}, status_code=403)
            ws_id = actor_ws
        else:
            ws_id = req_ws or "default"

        async def _gen():
            hub = get_mesh_continuity_hub()
            q = hub.subscribe_clipboard(workspace_id=ws_id)
            try:
                latest = hub.latest_clipboard(workspace_id=ws_id)
                init_ev = {"type": "clipboard.snapshot", "clipboard": latest.to_dict() if latest else None}
                yield f"event: clipboard.snapshot\ndata: {json.dumps(init_ev)}\n\n"
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        ev = await asyncio.wait_for(q.get(), timeout=15.0)
                        yield f"event: {ev.get('type', 'clipboard.update')}\ndata: {json.dumps(ev)}\n\n"
                    except asyncio.TimeoutError:
                        yield ": keepalive\n\n"
            finally:
                hub.unsubscribe_clipboard(q, workspace_id=ws_id)

        return StreamingResponse(_gen(), media_type="text/event-stream")

    @router.post("/api/mesh/nodes/{node_id}/visual/{op}")
    async def post_mesh_node_visual(node_id: str, op: str, request: Request):
        if not _valid_safe_id(node_id):
            return JSONResponse({"error": "invalid node_id"}, status_code=400)
        clean_op = str(op or "").strip().lower()
        if clean_op not in {"open", "action", "snapshot", "cdp", "close", "export_state", "import_state"}:
            return JSONResponse({"error": "unsupported visual operation"}, status_code=404)
        coord = _coord()
        actor, peer, err = await _require_peer_or_operator(
            request,
            coord,
            peer_permission="visual_control",
            operator_scope="mesh:admin",
        )
        if err is not None:
            return err
        assert actor is not None
        if peer is None and _is_scoped_key(actor):
            return JSONResponse({"error": "host_operator_required"}, status_code=403)
        st = coord.store()
        ident = await asyncio.to_thread(st.get_identity)
        if peer is not None and node_id != ident.node_id:
            await asyncio.to_thread(
                audit_denied_remote_op,
                f"visual_{clean_op}",
                origin_node_id=peer.node_id,
                detail="transitive peer visual pivot forbidden",
            )
            return JSONResponse({"error": "transitive_visual_relay_forbidden"}, status_code=403)
        if peer is None and node_id != ident.node_id:
            return JSONResponse(
                {"error": "remote peer visual sessions must be opened via /api/visual-sessions with host_kind=mesh_node"},
                status_code=400,
            )
        body, perr = await _read_json_obj(request)
        if perr is not None:
            return perr
        assert body is not None
        from openprogram.operations.mesh.visual_proxy import handle_local_mesh_visual_op

        origin_nid = peer.node_id if peer is not None else ident.node_id
        try:
            res = await asyncio.to_thread(
                handle_local_mesh_visual_op,
                coord,
                op=clean_op,
                body=body,
                origin_node_id=origin_nid,
            )
            return JSONResponse(res)
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except FileNotFoundError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except (ValueError, KeyError, RuntimeError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    @router.get("/api/mesh/discovery/lan")
    async def get_mesh_lan_discovery_peers(request: Request, max_age_s: float = 180.0):
        _actor, err = _require_operator(request, required_scope="mesh:read")
        if err is not None:
            return err
        from openprogram.operations.mesh.lan_discovery import get_mesh_lan_discovery

        try:
            eff_age = _parse_finite_float(max_age_s, 180.0, minimum=1.0, maximum=3600.0)
        except _BadMeshInput as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        # Asking is what makes this computer look, and answer the others that look, for a while.
        first = await open_for_pairing()
        discovery = get_mesh_lan_discovery()
        peers = await asyncio.to_thread(discovery.list_discovered_peers, max_age_s=eff_age)
        if first and not peers:
            await asyncio.to_thread(discovery.announce_once, _coord())
            await asyncio.sleep(_FIRST_ANSWERS_SECONDS)
            peers = await asyncio.to_thread(discovery.list_discovered_peers, max_age_s=eff_age)
        return JSONResponse({"discovered": peers})

    @router.post("/api/mesh/discovery/lan/pair")
    async def post_mesh_lan_pair(request: Request):
        actor, err = _require_operator(request, required_scope="mesh:admin")
        if err is not None:
            return err
        if _is_scoped_key(actor):
            return JSONResponse({"error": "host_operator_required"}, status_code=403)
        body, perr = await _read_json_obj(request)
        if perr is not None:
            return perr
        assert body is not None
        node_id = str(body.get("node_id") or "").strip()
        code = str(body.get("code") or "").strip()
        if not node_id or not code:
            return JSONResponse({"error": "node_id and code are required"}, status_code=400)
        from openprogram.operations.mesh.lan_discovery import get_mesh_lan_discovery
        from openprogram.operations.mesh.p2p_nat import is_rfc1918_ip

        await open_for_pairing()
        coord = _coord()
        if await asyncio.to_thread(coord.store().is_revoked, node_id):
            return JSONResponse({"error": "peer_revoked"}, status_code=403)
        discovered = await asyncio.to_thread(get_mesh_lan_discovery().list_discovered_peers, max_age_s=300.0)
        match = next((d for d in discovered if d.get("node_id") == node_id), None)
        if match is None or not (match.get("routes") or ()):
            return JSONResponse({"error": "lan_peer_not_discovered"}, status_code=404)
        src_ip = str(match.get("source_ip") or "").strip()
        if not is_rfc1918_ip(src_ip):
            return JSONResponse({"error": "lan_peer_invalid_source_ip"}, status_code=400)
        route = str(match["routes"][0])
        route_host = str(urlsplit(route).hostname or "").strip().strip("[]")
        if route_host != src_ip:
            return JSONResponse({"error": "lan_peer_route_host_mismatch"}, status_code=400)
        try:
            res = await coord.join_remote(route, code, expected_node_id=node_id)
        except MeshCoordinatorError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        rpc = coord.get_relay_rpc()
        p2p = rpc.get_p2p_transport() if rpc is not None and hasattr(rpc, "get_p2p_transport") else None
        udp_port = int(match.get("udp_port") or 0)
        if p2p is not None:
            peer_rec = await asyncio.to_thread(coord.store().get_peer, node_id)
            auth_pub = str(getattr(peer_rec, "pubkey_b64", "") or "").strip() if peer_rec is not None else ""
            if auth_pub and rpc is not None and hasattr(rpc, "register_peer_key"):
                with contextlib.suppress(Exception):
                    rpc.register_peer_key(node_id, auth_pub)
            if 1 <= udp_port <= 65535:
                p2p.register_peer_candidates(node_id, [(src_ip, udp_port)], merge=True)
                await p2p.punch_peer(node_id, timeout_s=1.0)
        return JSONResponse({"ok": True, "lan_paired": True, **res})

    @router.post("/api/mesh/relays/connect")
    async def post_mesh_relay_connect(request: Request):
        actor, err = _require_operator(request, required_scope="mesh:admin")
        if err is not None:
            return err
        if _is_scoped_key(actor):
            return JSONResponse({"error": "host_operator_required"}, status_code=403)
        body, perr = await _read_json_obj(request)
        if perr is not None:
            return perr
        assert body is not None
        relay_url = str(body.get("relay_url") or "").strip()
        bearer = str(body.get("bearer_token") or "").strip() or None
        if not relay_url:
            return JSONResponse({"error": "relay_url is required"}, status_code=400)

        from openprogram.operations.mesh.coordinator import MeshCoordinatorError
        from openprogram.operations.mesh.relay_client import OutboundMeshRelayClient
        from openprogram.operations.mesh.relay_rpc import bootstrap_mesh_relay_rpc

        await open_for_pairing()  # The connected relay then keeps the mesh running (mesh/use.py).
        async with _get_relay_lock():
            coord = _coord()
            rpc = coord.get_relay_rpc()
            if rpc is None:
                rpc = bootstrap_mesh_relay_rpc(coord, loop=asyncio.get_running_loop(), register_global_hook=True)
            try:
                client = OutboundMeshRelayClient(relay_url=relay_url, channel=rpc, bearer_token=bearer)
            except (ValueError, MeshCoordinatorError) as exc:
                return JSONResponse({"error": str(exc)}, status_code=400)

            keep_existing = bool(body.get("keep_existing", False))
            if not keep_existing:
                prev_list = (
                    list(rpc.get_outbound_relays())
                    if hasattr(rpc, "get_outbound_relays")
                    else ([rpc.get_outbound_relay()] if rpc.get_outbound_relay() is not None else [])
                )
                for prev in prev_list:
                    with contextlib.suppress(Exception):
                        await prev.stop()
            else:
                for existing in (rpc.get_outbound_relays() if hasattr(rpc, "get_outbound_relays") else ()):
                    if getattr(existing, "_ws_url", None) == client._ws_url:
                        with contextlib.suppress(Exception):
                            await existing.stop()
            rpc.attach_outbound_relay(client, replace=not keep_existing)
            client.start(loop=asyncio.get_running_loop())
            all_stats = [c.stats() for c in rpc.get_outbound_relays()] if hasattr(rpc, "get_outbound_relays") else [client.stats()]
            return JSONResponse({"relay": client.stats(), "relays": all_stats})

    # ── 7. Serverless P2P NAT Traversal, Global IPv6 & Hole-Punch Signaling ─

    def _parse_p2p_candidates(
        raw_cands: Any,
        *,
        allow_loopback: bool = True,
    ) -> list[tuple[str, int]]:
        import ipaddress as _ipa

        if not isinstance(raw_cands, list):
            return []
        parsed: list[tuple[str, int]] = []
        seen: set[tuple[str, int]] = set()
        for item in raw_cands[:16]:
            if not isinstance(item, dict):
                continue
            raw_ip = str(item.get("ip") or "").strip().split("%", 1)[0]
            try:
                ip_obj = _ipa.ip_address(raw_ip)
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
                or (not allow_loopback and ip_obj.is_loopback)
                or not (1 <= port_val <= 65535)
            ):
                continue
            ep = (str(ip_obj), port_val)
            if ep not in seen:
                seen.add(ep)
                parsed.append(ep)
        return parsed

    @router.get("/api/mesh/p2p/status")
    async def get_mesh_p2p_status(request: Request):
        _actor, err = _require_operator(request, required_scope="mesh:read")
        if err is not None:
            return err
        coord = _coord()
        rpc = coord.get_relay_rpc()
        p2p = rpc.get_p2p_transport() if (rpc is not None and hasattr(rpc, "get_p2p_transport")) else None
        from openprogram.operations.mesh.p2p_nat import discover_global_ipv6_addresses

        v6 = await asyncio.to_thread(discover_global_ipv6_addresses)
        return JSONResponse({
            "serverless": True,
            "global_ipv6": v6,
            "transport": p2p.stats() if p2p is not None else None,
        })

    @router.post("/api/mesh/p2p/probe")
    async def post_mesh_p2p_probe(request: Request):
        actor, err = _require_operator(request, required_scope="mesh:admin")
        if err is not None:
            return err
        if _is_scoped_key(actor):
            return JSONResponse({"error": "host_operator_required"}, status_code=403)

        coord = _coord()
        loop = asyncio.get_running_loop()
        _rpc, p2p = await _ensure_p2p(coord, loop)
        await p2p.start()
        nat = await p2p.probe_nat_on_socket()
        notify = await p2p.notify_endpoint_change(nat)
        return JSONResponse({
            "nat_profile": nat.to_dict(),
            "crdt_record": notify["crdt_record"],
            "endpoint_changed": notify["changed"],
            "notified_peers": notify["notified_peers"],
        })

    @router.post("/api/mesh/p2p/upgrade")
    async def post_mesh_p2p_upgrade(request: Request):
        actor, err = _require_operator(request, required_scope="mesh:admin")
        if err is not None:
            return err
        if _is_scoped_key(actor):
            return JSONResponse({"error": "host_operator_required"}, status_code=403)
        body, perr = await _read_json_obj(request)
        if perr is not None:
            return perr
        assert body is not None
        target_id = str(body.get("node_id") or "").strip()
        if not target_id or not _valid_safe_id(target_id):
            return JSONResponse({"error": "invalid node_id"}, status_code=400)
        via_id = body.get("via_node_id")
        if via_id is not None:
            via_id = str(via_id).strip()
            if not via_id or not _valid_safe_id(via_id):
                return JSONResponse({"error": "invalid via_node_id"}, status_code=400)
        try:
            timeout_s = _parse_finite_float(body.get("timeout_s"), 3.0, minimum=0.3, maximum=15.0)
        except _BadMeshInput as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        force = bool(body.get("force", True))

        coord = _coord()
        loop = asyncio.get_running_loop()
        _rpc, p2p = await _ensure_p2p(coord, loop)
        await p2p.start()
        await asyncio.to_thread(p2p.sync_peer_endpoints_from_crdt)
        route = await p2p.upgrade_peer_hop_to_direct(
            target_id,
            via_node_id=via_id,
            timeout_s=timeout_s,
            force=force,
        )
        return JSONResponse({
            "upgraded": route is not None,
            "node_id": target_id,
            "transport_mode": p2p.can_reach_peer(target_id) or "offline",
            "direct_route": {"ip": route.addr[0], "port": route.addr[1], "rtt_ms": route.rtt_ms} if route else None,
        })

    @router.post("/api/mesh/p2p/invite")
    async def post_mesh_p2p_invite(request: Request):
        actor, err = _require_operator(request, required_scope="mesh:admin")
        if err is not None:
            return err
        if _is_scoped_key(actor):
            return JSONResponse({"error": "host_operator_required"}, status_code=403)
        body, perr = await _read_json_obj(request)
        if perr is not None:
            return perr
        assert body is not None
        from openprogram.operations.mesh.p2p_pairing import create_serverless_p2p_invite

        coord = _coord()
        loop = asyncio.get_running_loop()
        _rpc, p2p = await _ensure_p2p(coord, loop)
        await p2p.start()
        nat = await p2p.probe_nat_on_socket(timeout_s=1.2) if bool(body.get("probe", False)) else None
        try:
            ttl_s = _parse_finite_float(body.get("ttl_s"), 600.0, minimum=30.0, maximum=3600.0)
        except _BadMeshInput as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        raw_perms = body.get("permissions")
        perms = [str(p) for p in raw_perms if isinstance(p, str)] if isinstance(raw_perms, list) else None
        res = await asyncio.to_thread(
            create_serverless_p2p_invite,
            coord,
            p2p,
            nat_profile=nat,
            ttl_s=ttl_s,
            permissions=perms,
        )
        return JSONResponse(res)

    @router.post("/api/mesh/p2p/join")
    async def post_mesh_p2p_join(request: Request):
        actor, err = _require_operator(request, required_scope="mesh:admin")
        if err is not None:
            return err
        if _is_scoped_key(actor):
            return JSONResponse({"error": "host_operator_required"}, status_code=403)
        body, perr = await _read_json_obj(request)
        if perr is not None:
            return perr
        assert body is not None
        from openprogram.operations.mesh.p2p_pairing import accept_serverless_p2p_invite

        coord = _coord()
        loop = asyncio.get_running_loop()
        _rpc, p2p = await _ensure_p2p(coord, loop)
        raw_perms = body.get("permissions")
        perms = [str(p) for p in raw_perms if isinstance(p, str)] if isinstance(raw_perms, list) else None
        try:
            res = await accept_serverless_p2p_invite(
                coord,
                p2p,
                str(body.get("invite_uri") or ""),
                punch_timeout_s=2.0,
                permissions=perms,
            )
            return JSONResponse(res)
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    @router.post("/api/mesh/p2p/punch/{node_id}")
    async def post_mesh_p2p_punch(node_id: str, request: Request):
        if not _valid_safe_id(node_id):
            return JSONResponse({"error": "invalid node_id"}, status_code=400)
        actor, err = _require_operator(request, required_scope="mesh:admin")
        if err is not None:
            return err
        if _is_scoped_key(actor):
            return JSONResponse({"error": "host_operator_required"}, status_code=403)
        body, perr = await _read_json_obj(request)
        if perr is not None:
            return perr
        assert body is not None

        raw_cands = body.get("candidates")
        explicit = _parse_p2p_candidates(raw_cands, allow_loopback=True) if isinstance(raw_cands, list) else None

        coord = _coord()
        loop = asyncio.get_running_loop()
        _rpc, p2p = await _ensure_p2p(coord, loop)
        await p2p.start()
        await asyncio.to_thread(p2p.sync_peer_endpoints_from_crdt)
        route = await p2p.punch_peer(node_id, candidates=explicit, timeout_s=3.0)
        return JSONResponse({
            "ok": route is not None,
            "node_id": node_id,
            "mode": p2p.can_reach_peer(node_id) or "offline",
            "direct_addr": {"ip": route.addr[0], "port": route.addr[1], "rtt_ms": route.rtt_ms} if route else None,
        })

    @router.post("/api/mesh/p2p/probe-paths")
    async def post_mesh_p2p_probe_paths(request: Request):
        actor, err = _require_operator(request, required_scope="mesh:admin")
        if err is not None:
            return err
        if _is_scoped_key(actor):
            return JSONResponse({"error": "host_operator_required"}, status_code=403)
        body, perr = await _read_json_obj(request)
        if perr is not None:
            return perr
        assert body is not None

        try:
            timeout_s = _parse_finite_float(body.get("timeout_s"), 1.0, minimum=0.1, maximum=5.0)
        except _BadMeshInput as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        force_raw = body.get("force")
        if force_raw is not None and not isinstance(force_raw, bool):
            return JSONResponse({"error": "force must be a boolean"}, status_code=400)
        force = True if force_raw is None else force_raw
        raw_nid = body.get("node_id")
        target_nid = str(raw_nid or "").strip() if raw_nid is not None else ""
        if raw_nid is not None and not _valid_safe_id(target_nid):
            return JSONResponse({"error": "invalid node_id"}, status_code=400)

        raw_cands = body.get("candidates")
        if target_nid and raw_cands is not None and not isinstance(raw_cands, list):
            return JSONResponse({"error": "candidates must be a list"}, status_code=400)

        coord = _coord()
        loop = asyncio.get_running_loop()
        _rpc, p2p = await _ensure_p2p(coord, loop)
        await p2p.start()
        await asyncio.to_thread(p2p.sync_peer_endpoints_from_crdt)

        if target_nid:
            explicit = _parse_p2p_candidates(raw_cands, allow_loopback=True) if isinstance(raw_cands, list) else None
            before = p2p.stats().get("direct_peers", {}).get(target_nid)
            after = await p2p.probe_better_route(target_nid, candidates=explicit, timeout_s=timeout_s)
            upgraded = bool(
                after is not None
                and (before is None or (before.get("ip"), before.get("port")) != (after.addr[0], after.addr[1]))
            )
            return JSONResponse({
                "ok": after is not None,
                "node_id": target_nid,
                "upgraded": upgraded,
                "direct_addr": (
                    {"ip": after.addr[0], "port": after.addr[1], "rtt_ms": after.rtt_ms}
                    if after is not None
                    else None
                ),
            })

        res = await p2p.probe_all_better_routes(timeout_s=timeout_s, force=force)
        return JSONResponse({"ok": True, **res})

    @router.post("/api/mesh/p2p/signal")
    async def post_mesh_p2p_signal(request: Request):
        coord = _coord()
        actor, peer, err = await _require_peer_or_operator(
            request,
            coord,
            peer_permission="read_projects",
            operator_scope="mesh:admin",
        )
        if err is not None:
            return err
        if peer is None and _is_scoped_key(actor):
            return JSONResponse({"error": "host_operator_required"}, status_code=403)
        body, perr = await _read_json_obj(request)
        if perr is not None:
            return perr
        assert body is not None

        from_nid = peer.node_id if peer is not None else str(body.get("from_node_id") or "").strip()
        if not _valid_safe_id(from_nid):
            return JSONResponse({"error": "invalid from_node_id"}, status_code=400)
        raw_cands = body.get("candidates")
        if not isinstance(raw_cands, list) or not raw_cands:
            return JSONResponse({"error": "candidates must be a non-empty list"}, status_code=400)
        allow_loopback = True
        if peer is not None:
            from urllib.parse import urlsplit

            active_host = (urlsplit(peer.active_route or "").hostname or "").strip("[]").lower()
            allow_loopback = active_host in {"127.0.0.1", "::1", "localhost"}
        parsed_cands = _parse_p2p_candidates(raw_cands, allow_loopback=allow_loopback)
        if not parsed_cands:
            return JSONResponse({"error": "no valid endpoint candidates"}, status_code=400)

        loop = asyncio.get_running_loop()
        _rpc, p2p = await _ensure_p2p(coord, loop)
        await p2p.start()
        p2p.register_peer_candidates(from_nid, parsed_cands)
        route = await p2p.punch_peer(from_nid, candidates=parsed_cands, timeout_s=2.0, rounds=2)
        return JSONResponse({
            "ok": True,
            "punched": route is not None,
            "from_node_id": from_nid,
            "direct_addr": {"ip": route.addr[0], "port": route.addr[1], "rtt_ms": route.rtt_ms} if route else None,
        })

    @router.post("/api/mesh/capabilities/egress")
    async def post_mesh_capability_egress(request: Request):
        coord = _coord()
        _actor, peer, err = await _require_peer_or_operator(
            request,
            coord,
            peer_permission="remote_exec",
            operator_scope="mesh:admin",
        )
        if err is not None:
            return err
        if peer is None:
            return JSONResponse({"error": "peer_authentication_required"}, status_code=403)
        body, perr = await _read_json_obj(request)
        if perr is not None:
            return perr
        assert body is not None
        raw_b64 = str(body.get("body_b64") or "")
        try:
            raw_body = base64.b64decode(raw_b64.encode("ascii"), validate=True) if raw_b64 else b""
        except (binascii.Error, UnicodeEncodeError, ValueError):
            return JSONResponse({"error": "invalid body_b64"}, status_code=400)
        raw_hdrs = body.get("headers") if isinstance(body.get("headers"), dict) else {}
        from openprogram.operations.mesh.capability_proxy import get_mesh_capability_broker

        st_code, out_hdrs, out_body = await get_mesh_capability_broker().execute_egress(
            peer_node_id=peer.node_id,
            lease_id=str(body.get("lease_id") or ""),
            lease_token=str(body.get("lease_token") or ""),
            method=str(body.get("method") or "GET"),
            url=str(body.get("url") or ""),
            headers={str(k): str(v) for k, v in raw_hdrs.items()},
            body=raw_body,
        )
        return JSONResponse({
            "status_code": int(st_code),
            "headers": out_hdrs,
            "body_b64": base64.b64encode(out_body).decode("ascii") if out_body else "",
        })

    app.include_router(router)


async def _drain_ws_queue(websocket: WebSocket, q: asyncio.Queue[dict[str, Any]]) -> None:
    while True:
        ev = await q.get()
        await websocket.send_json(ev)


__all__ = ["register"]
