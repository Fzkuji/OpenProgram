"""Wave 21B Mesh Compute Scheduler, Node Hardware Telemetry & GPU Inference Pool REST routes."""
from __future__ import annotations

import asyncio
import base64
import binascii
import json
import logging
from typing import Any
from urllib.parse import quote
import uuid

from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from openprogram.interfaces.server.routes.identity.mesh import (
    _BadMeshInput,
    _parse_finite_float,
    _read_json_obj,
    _require_operator,
    _require_peer_or_operator,
)
from openprogram.interfaces.server.routes.identity.mesh_fabric import _is_scoped_key, _valid_safe_id
from openprogram.operations.mesh.coordinator import MeshCoordinator, get_mesh_coordinator
from openprogram.operations.mesh.llm_mesh_bridge import (
    MAX_INFERENCE_PROXY_BODY_BYTES,
    VALID_INFERENCE_BACKENDS,
    execute_local_inference_proxy,
    get_mesh_inference_bridge,
)
from openprogram.operations.mesh.scheduler import (
    MeshSchedulingError,
    PlacementSpec,
    get_mesh_compute_scheduler,
)
from openprogram.operations.mesh.telemetry import probe_local_hardware, publish_local_telemetry

_log = logging.getLogger(__name__)
_VALID_INF_BACKENDS = VALID_INFERENCE_BACKENDS
_MAX_INF_PROXY_BODY_BYTES = MAX_INFERENCE_PROXY_BODY_BYTES


def register(app: FastAPI, *, coordinator: MeshCoordinator | None = None) -> None:
    """Mount Wave 21B mesh compute scheduling, telemetry, and GPU inference pool routes."""
    router = APIRouter(tags=["mesh"])

    def _coord() -> MeshCoordinator:
        if coordinator is not None:
            return coordinator
        attached = getattr(app.state, "mesh_coordinator", None)
        return attached if isinstance(attached, MeshCoordinator) else get_mesh_coordinator()

    @router.get("/api/mesh/compute/inventory")
    async def get_mesh_compute_inventory(request: Request, include_stale: bool = False):
        coord = _coord()
        _actor, _peer, err = await _require_peer_or_operator(
            request,
            coord,
            peer_permission="read_projects",
            operator_scope="mesh:read",
        )
        if err is not None:
            return err
        sched = get_mesh_compute_scheduler(coord.store())
        nodes = await asyncio.to_thread(sched.inventory, include_stale=bool(include_stale))
        return JSONResponse({"nodes": nodes})

    @router.post("/api/mesh/compute/telemetry")
    async def post_mesh_compute_telemetry(request: Request):
        coord = _coord()
        _actor, peer, err = await _require_peer_or_operator(
            request,
            coord,
            peer_permission="read_projects",
            operator_scope="mesh:admin",
        )
        if err is not None:
            return err
        body, perr = await _read_json_obj(request)
        if perr is not None:
            return perr
        assert body is not None

        st = coord.store()
        if peer is not None:
            raw_nid = str(body.get("node_id") or peer.node_id).strip()
            if raw_nid != peer.node_id:
                return JSONResponse({"error": "peer_impersonation_denied"}, status_code=403)
            # Peer cannot self-declare itself as a paid cloud burst node
            sanitized = dict(body)
            sanitized["node_id"] = peer.node_id
            sanitized["is_cloud_burst"] = False
            sanitized["cloud_burst_cost_per_hr"] = 0.0
            try:
                saved = await asyncio.to_thread(st.upsert_node_telemetry, peer.node_id, sanitized)
            except ValueError as exc:
                return JSONResponse({"error": str(exc)}, status_code=400)
            return JSONResponse({"telemetry": saved})

        # Operator path: either probe local hardware or register explicit node/cloud-burst telemetry
        if body.get("probe_local", False) and not body.get("telemetry"):
            snap = await asyncio.to_thread(
                probe_local_hardware,
                probe_local_llms=bool(body.get("probe_local_llms", False)),
            )
            saved = await asyncio.to_thread(publish_local_telemetry, st, snapshot=snap)
            return JSONResponse({"telemetry": saved})

        tele_payload = body.get("telemetry") if isinstance(body.get("telemetry"), dict) else body
        ident = await asyncio.to_thread(st.get_identity)
        target_nid = str(body.get("node_id") or tele_payload.get("node_id") or ident.node_id).strip()
        if not _valid_safe_id(target_nid):
            return JSONResponse({"error": "invalid node_id"}, status_code=400)
        try:
            saved = await asyncio.to_thread(st.upsert_node_telemetry, target_nid, tele_payload)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return JSONResponse({"telemetry": saved})

    @router.post("/api/mesh/compute/schedule")
    async def post_mesh_compute_schedule(request: Request):
        coord = _coord()
        actor, peer, err = await _require_peer_or_operator(
            request,
            coord,
            peer_permission="remote_exec",
            operator_scope="mesh:admin",
        )
        if err is not None:
            return err
        body, perr = await _read_json_obj(request)
        if perr is not None:
            return perr
        assert body is not None

        raw_placement = body.get("placement") if isinstance(body.get("placement"), dict) else body
        try:
            spec = PlacementSpec.from_dict(raw_placement)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

        job_id = str(body.get("job_id") or f"mjob_{uuid.uuid4().hex[:12]}").strip()
        req_ws = str(body.get("workspace_id") or "").strip()
        if peer is None and _is_scoped_key(actor):
            actor_ws = str((actor or {}).get("workspace_id") or "").strip() or "default"
            if req_ws and req_ws != actor_ws:
                return JSONResponse({"error": "forbidden"}, status_code=403)
            workspace_id = actor_ws
        else:
            workspace_id = req_ws or "default"
        if not _valid_safe_id(job_id) or not _valid_safe_id(workspace_id):
            return JSONResponse({"error": "invalid job_id or workspace_id"}, status_code=400)
        reserve = bool(body.get("reserve", True))

        st = coord.store()
        ident = await asyncio.to_thread(st.get_identity)
        owner_nid = peer.node_id if peer is not None else ident.node_id
        sched = get_mesh_compute_scheduler(st)
        try:
            decision = await asyncio.to_thread(
                sched.schedule,
                spec,
                job_id=job_id,
                workspace_id=workspace_id,
                owner_node_id=owner_nid,
                reserve=reserve,
            )
        except MeshSchedulingError as exc:
            return JSONResponse(
                {
                    "error": "no_eligible_compute_node",
                    "detail": str(exc),
                    "candidates": [c.to_dict() for c in exc.candidates],
                },
                status_code=409,
            )
        return JSONResponse({"decision": decision.to_dict()})

    @router.get("/api/mesh/compute/leases")
    async def get_mesh_compute_leases(
        request: Request,
        node_id: str | None = None,
        status: str | None = "active",
        workspace_id: str | None = None,
    ):
        coord = _coord()
        actor, peer, err = await _require_peer_or_operator(
            request,
            coord,
            peer_permission="read_projects",
            operator_scope="mesh:read",
        )
        if err is not None:
            return err
        req_ws = str(workspace_id or "").strip() or None
        if peer is None and _is_scoped_key(actor):
            actor_ws = str((actor or {}).get("workspace_id") or "").strip() or "default"
            if req_ws is not None and req_ws != actor_ws:
                return JSONResponse({"error": "forbidden"}, status_code=403)
            req_ws = actor_ws
        st = coord.store()
        await asyncio.to_thread(st.expire_stale_compute_leases)
        leases = await asyncio.to_thread(
            st.list_compute_leases,
            node_id=node_id,
            status=status,
            workspace_id=req_ws,
        )
        if peer is not None:
            leases = [
                ls
                for ls in leases
                if str(ls.get("owner_node_id") or "") == peer.node_id
                or str(ls.get("node_id") or "") == peer.node_id
            ]
        return JSONResponse({"leases": leases})

    def _lease_authorized(lease: dict, *, actor: dict | None, peer: Any) -> bool:
        if peer is not None:
            return str(lease.get("owner_node_id") or "") == peer.node_id
        if _is_scoped_key(actor):
            actor_ws = str((actor or {}).get("workspace_id") or "").strip() or "default"
            return str(lease.get("workspace_id") or "default") == actor_ws
        return True

    @router.post("/api/mesh/compute/leases/{lease_id}/heartbeat")
    async def post_mesh_lease_heartbeat(request: Request, lease_id: str):
        coord = _coord()
        actor, peer, err = await _require_peer_or_operator(
            request,
            coord,
            peer_permission="remote_exec",
            operator_scope="mesh:admin",
        )
        if err is not None:
            return err
        if not _valid_safe_id(lease_id):
            return JSONResponse({"error": "invalid lease_id"}, status_code=400)
        body, perr = await _read_json_obj(request)
        if perr is not None:
            return perr
        assert body is not None
        try:
            ttl_s = _parse_finite_float(body.get("ttl_s"), 300.0, minimum=1.0, maximum=86_400.0)
        except _BadMeshInput as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        st = coord.store()
        existing = await asyncio.to_thread(st.get_compute_lease, lease_id)
        if existing is None:
            return JSONResponse({"error": "lease_not_found_or_inactive"}, status_code=404)
        if not _lease_authorized(existing, actor=actor, peer=peer):
            return JSONResponse({"error": "forbidden"}, status_code=403)
        updated = await asyncio.to_thread(st.heartbeat_compute_lease, lease_id, ttl_s=ttl_s)
        if updated is None:
            return JSONResponse({"error": "lease_not_found_or_inactive"}, status_code=404)
        return JSONResponse({"lease": updated})

    @router.post("/api/mesh/compute/leases/{lease_id}/release")
    async def post_mesh_lease_release(request: Request, lease_id: str):
        coord = _coord()
        actor, peer, err = await _require_peer_or_operator(
            request,
            coord,
            peer_permission="remote_exec",
            operator_scope="mesh:admin",
        )
        if err is not None:
            return err
        if not _valid_safe_id(lease_id):
            return JSONResponse({"error": "invalid lease_id"}, status_code=400)
        body, perr = await _read_json_obj(request)
        if perr is not None:
            return perr
        assert body is not None
        st = coord.store()
        existing = await asyncio.to_thread(st.get_compute_lease, lease_id)
        if existing is None:
            return JSONResponse({"error": "lease_not_found"}, status_code=404)
        if not _lease_authorized(existing, actor=actor, peer=peer):
            return JSONResponse({"error": "forbidden"}, status_code=403)
        reason = str(body.get("reason") or "released").strip() or "released"
        released = await asyncio.to_thread(st.release_compute_lease, lease_id, reason=reason)
        if released is None:
            return JSONResponse({"error": "lease_not_found"}, status_code=404)
        return JSONResponse({"lease": released})

    def _local_origin_for(request: Request, coord: MeshCoordinator) -> str | None:
        if coord.get_relay_rpc() is None:
            return None
        return f"http://127.0.0.1:{request.url.port or 18100}"

    @router.get("/api/mesh/inference/nodes")
    async def get_mesh_inference_nodes(request: Request):
        _actor, err = _require_operator(request, required_scope="mesh:read")
        if err is not None:
            return err
        coord = _coord()
        bridge = get_mesh_inference_bridge(coord.store())
        local_origin = _local_origin_for(request, coord)
        nodes = await asyncio.to_thread(bridge.list_inference_nodes, local_bridge_origin=local_origin)
        return JSONResponse({"nodes": nodes})

    @router.post("/api/mesh/inference/nodes")
    async def post_mesh_inference_sync(request: Request):
        _actor, err = _require_operator(request, required_scope="mesh:admin")
        if err is not None:
            return err
        body, perr = await _read_json_obj(request)
        if perr is not None:
            return perr
        assert body is not None
        scope_type = str(body.get("scope_type") or "workspace").strip().lower()
        scope_id = str(body.get("scope_id") or "default").strip() or "default"
        raw_prio = body.get("priority", 10)
        if isinstance(raw_prio, bool) or not isinstance(raw_prio, int) or raw_prio < 0 or raw_prio > 10000:
            return JSONResponse({"error": "priority must be integer 0..10000"}, status_code=400)
        coord = _coord()
        bridge = get_mesh_inference_bridge(coord.store())
        local_origin = _local_origin_for(request, coord)
        try:
            result = await asyncio.to_thread(
                bridge.sync_to_provider_pool,
                scope_type=scope_type,
                scope_id=scope_id,
                priority=raw_prio,
                local_bridge_origin=local_origin,
            )
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return JSONResponse({"sync": result})

    async def _read_inference_body(request: Request) -> tuple[bytes | None, Response | None]:
        body_chunks: list[bytes] = []
        total_len = 0
        async for chunk in request.stream():
            total_len += len(chunk)
            if total_len > _MAX_INF_PROXY_BODY_BYTES:
                return None, JSONResponse({"error": "request_body_too_large"}, status_code=413)
            body_chunks.append(chunk)
        return b"".join(body_chunks), None

    async def _proxy_local_inference(request: Request, backend: str, model: str, subpath: str = ""):
        coord = _coord()
        _actor, _peer, err = await _require_peer_or_operator(
            request,
            coord,
            peer_permission="inference_host",
            operator_scope="mesh:admin",
        )
        if err is not None:
            return err
        body_bytes, err_resp = await _read_inference_body(request)
        if err_resp is not None:
            return err_resp
        assert body_bytes is not None
        fwd_hdrs = {
            k: v
            for k, v in request.headers.items()
            if k.lower() in {"content-type", "accept"}
        }
        test_transport = getattr(app.state, "mesh_inference_proxy_transport", None)
        status_code, ct, out_bytes = await execute_local_inference_proxy(
            coord,
            backend=backend,
            model=model,
            subpath=subpath or "v1/chat/completions",
            query=request.url.query,
            headers=fwd_hdrs,
            body=body_bytes,
            test_transport=test_transport,
        )
        return Response(content=out_bytes, status_code=status_code, media_type=ct)

    async def _proxy_node_p2p_inference(
        request: Request,
        node_id: str,
        backend: str,
        model: str,
        subpath: str = "",
    ):
        if not _valid_safe_id(node_id):
            return JSONResponse({"error": "invalid node_id"}, status_code=400)
        clean_backend = str(backend or "").strip().lower()
        clean_model = str(model or "").strip()
        if clean_backend not in _VALID_INF_BACKENDS or not clean_model:
            return JSONResponse({"error": "unsupported_backend_or_model"}, status_code=400)
        clean_sub = str(subpath or "v1/chat/completions").lstrip("/")
        if (
            not clean_sub
            or "\x00" in clean_sub
            or "\r" in clean_sub
            or "\n" in clean_sub
            or "\\" in clean_sub
            or ".." in clean_sub.split("/")
        ):
            return JSONResponse({"error": "invalid_subpath"}, status_code=400)

        auth = getattr(request.state, "authority", None)
        if isinstance(auth, dict) and auth.get("speaker_kind") == "local_p2p_inference":
            if str(auth.get("target_node_id") or "") != node_id:
                return JSONResponse({"error": "forbidden: target_node_id mismatch"}, status_code=403)
        else:
            _actor, err = _require_operator(request, required_scope="mesh:admin")
            if err is not None:
                return err

        coord = _coord()
        st = coord.store()
        ident = await asyncio.to_thread(st.get_identity)
        if node_id == ident.node_id:
            return await _proxy_local_inference(request, clean_backend, clean_model, subpath=clean_sub)

        peer = await asyncio.to_thread(st.get_peer, node_id)
        if peer is None:
            return JSONResponse({"error": "peer_not_found"}, status_code=404)
        if await asyncio.to_thread(st.is_revoked, node_id) or peer.status == "revoked":
            return JSONResponse({"error": "peer_revoked"}, status_code=403)
        if "inference_host" not in peer.permissions:
            return JSONResponse({"error": "peer_missing_inference_host_permission"}, status_code=403)
        rpc = coord.get_relay_rpc() if hasattr(coord, "get_relay_rpc") else None
        if rpc is None:
            return JSONResponse({"error": "peer_unreachable"}, status_code=502)

        body_bytes, err_resp = await _read_inference_body(request)
        if err_resp is not None:
            return err_resp
        assert body_bytes is not None

        is_stream = False
        if body_bytes:
            try:
                parsed_body = json.loads(body_bytes.decode("utf-8"))
                if isinstance(parsed_body, dict) and bool(parsed_body.get("stream", False)):
                    is_stream = True
            except (UnicodeDecodeError, ValueError):
                is_stream = False

        fwd_hdrs = {
            k.lower(): v
            for k, v in request.headers.items()
            if k.lower() in {"content-type", "accept"} and "\r" not in v and "\n" not in v and "\x00" not in v
        }
        rpc_req = {
            "backend": clean_backend,
            "model": clean_model,
            "subpath": clean_sub,
            "query": str(request.url.query or ""),
            "headers": fwd_hdrs,
            "body_b64": base64.b64encode(body_bytes).decode("ascii") if body_bytes else "",
        }

        if not is_stream:
            try:
                st_rpc, data = await rpc.call_peer(
                    node_id,
                    "POST",
                    "/api/mesh/inference/proxy/rpc",
                    rpc_req,
                    timeout_s=60.0,
                )
            except Exception:
                _log.debug("P2P inference RPC failed for %s", node_id, exc_info=True)
                return JSONResponse({"error": "peer_unreachable"}, status_code=502)
            if st_rpc >= 400 and "body_b64" not in data:
                return JSONResponse(data, status_code=st_rpc if 400 <= st_rpc <= 599 else 502)
            raw_b64 = str(data.get("body_b64") or "")
            try:
                out_bytes = base64.b64decode(raw_b64.encode("ascii"), validate=True) if raw_b64 else b""
            except (binascii.Error, UnicodeEncodeError, ValueError):
                return JSONResponse({"error": "invalid_inference_rpc_response"}, status_code=502)
            status_code = int(data.get("status_code") or st_rpc or 200)
            if status_code < 100 or status_code > 599:
                return JSONResponse({"error": "invalid_inference_status"}, status_code=502)
            ct = str(data.get("content_type") or "application/json").replace("\r", "").replace("\n", "")
            return Response(content=out_bytes[:_MAX_INF_PROXY_BODY_BYTES], status_code=status_code, media_type=ct)

        chunk_q: asyncio.Queue[tuple[int, str, bytes] | None] = asyncio.Queue(maxsize=256)

        async def _on_frame(fr: dict[str, Any]) -> None:
            ftype = str(fr.get("type") or "")
            if ftype == "inf.chunk":
                raw_chunk_b64 = str(fr.get("chunk_b64") or "")
                try:
                    raw_c = base64.b64decode(raw_chunk_b64.encode("ascii"), validate=True) if raw_chunk_b64 else b""
                except (binascii.Error, UnicodeEncodeError, ValueError):
                    return
                await chunk_q.put((
                    int(fr.get("status_code") or 200),
                    str(fr.get("content_type") or "text/event-stream").replace("\r", "").replace("\n", ""),
                    raw_c,
                ))
            elif ftype == "inf.done":
                await chunk_q.put(None)

        async def _drive_stream() -> None:
            try:
                await rpc.call_peer_stream(
                    node_id,
                    "POST",
                    "/api/mesh/inference/proxy/rpc",
                    rpc_req,
                    on_frame=_on_frame,
                    idle_timeout_s=60.0,
                )
            finally:
                await chunk_q.put(None)

        drive_task = asyncio.create_task(_drive_stream())
        first_item = await chunk_q.get()
        if first_item is None:
            try:
                await drive_task
            except Exception:
                _log.debug("P2P inference stream ended before first byte for %s", node_id, exc_info=True)
                return JSONResponse({"error": "peer_unreachable"}, status_code=502)
            return Response(content=b"", status_code=200, media_type="text/event-stream")

        first_status, first_ct, first_bytes = first_item
        if first_status < 100 or first_status > 599:
            drive_task.cancel()
            return JSONResponse({"error": "invalid_inference_status"}, status_code=502)
        if first_status >= 400:
            drive_task.cancel()
            return Response(content=first_bytes, status_code=first_status, media_type=first_ct)

        async def _gen():
            try:
                if first_bytes:
                    yield first_bytes
                while True:
                    nxt = await chunk_q.get()
                    if nxt is None:
                        break
                    if nxt[2]:
                        yield nxt[2]
                await drive_task
            finally:
                if not drive_task.done():
                    drive_task.cancel()

        return StreamingResponse(_gen(), status_code=first_status, media_type=first_ct)

    @router.post("/api/mesh/nodes/{node_id}/inference/proxy/{backend}/{model}")
    async def post_mesh_node_p2p_inference_root(request: Request, node_id: str, backend: str, model: str):
        return await _proxy_node_p2p_inference(request, node_id, backend, model, subpath="v1/chat/completions")

    @router.post("/api/mesh/nodes/{node_id}/inference/proxy/{backend}/{model}/{subpath:path}")
    async def post_mesh_node_p2p_inference_subpath(
        request: Request,
        node_id: str,
        backend: str,
        model: str,
        subpath: str,
    ):
        return await _proxy_node_p2p_inference(request, node_id, backend, model, subpath=subpath)

    @router.post("/api/mesh/inference/proxy/{backend}/{model}")
    async def post_mesh_inference_proxy_root(request: Request, backend: str, model: str):
        return await _proxy_local_inference(request, backend, model, subpath="v1/chat/completions")

    @router.post("/api/mesh/inference/proxy/{backend}/{model}/{subpath:path}")
    async def post_mesh_inference_proxy_subpath(request: Request, backend: str, model: str, subpath: str):
        return await _proxy_local_inference(request, backend, model, subpath=subpath)

    app.include_router(router)


__all__ = ["register"]
